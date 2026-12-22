"""
Remote Compute Provider.
Serializes JobPlan specifications and dispatches rendering to remote worker infrastructure.
Configurable, decoupled, and inactive unless explicitly requested.
"""

from __future__ import annotations
import os
import json
import time
import logging
import urllib.request
import urllib.error
from typing import List, Optional

from .base import RenderResult, HealthStatus
from ..job_plan import JobPlan

logger = logging.getLogger(__name__)


class RemoteComputeProvider:
    """
    Remote execution provider that dispatches JobPlan objects to an external worker service.
    Requires explicit endpoint configuration. Never mocks or falsifies completion without work.
    """

    def __init__(
        self,
        endpoint_url: Optional[str] = None,
        api_key: Optional[str] = None,
        timeout_seconds: float = 300.0,
    ):
        self.endpoint_url = (
            endpoint_url
            or os.environ.get("COMPUTE_REMOTE_URL")
            or os.environ.get("COMPUTE_REMOTE_ENDPOINT")
            or ""
        ).rstrip("/")
        self.api_key = api_key or os.environ.get("COMPUTE_REMOTE_KEY") or os.environ.get("COMPUTE_REMOTE_API_KEY") or ""
        self.timeout_seconds = timeout_seconds
        self.provider_name = "remote"

    def is_configured(self) -> bool:
        return bool(self.endpoint_url)

    def get_capabilities(self) -> List[str]:
        return [
            "remote_worker",
            "distributed_rendering",
            "job_plan_v1",
            "cloud_queue",
        ]

    def probe_health(self) -> HealthStatus:
        if not self.is_configured():
            return HealthStatus(
                status="UNCONFIGURED",
                provider=self.provider_name,
                available=False,
                capabilities=self.get_capabilities(),
                details={"error": "COMPUTE_REMOTE_URL or endpoint_url is not set"},
            )

        health_url = f"{self.endpoint_url}/health"
        req = urllib.request.Request(health_url, method="GET")
        if self.api_key:
            # urllib copies ordinary headers to whatever host a redirect names.
            req.add_unredirected_header("Authorization", f"Bearer {self.api_key}")

        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                status_code = resp.getcode()
                raw = resp.read().decode("utf-8")
                data = json.loads(raw) if raw else {}
                available = 200 <= status_code < 300
                return HealthStatus(
                    status="HEALTHY" if available else "DEGRADED",
                    provider=self.provider_name,
                    available=available,
                    capabilities=self.get_capabilities(),
                    details={"status_code": status_code, "remote_data": data},
                )
        except Exception as exc:
            return HealthStatus(
                status="UNHEALTHY",
                provider=self.provider_name,
                available=False,
                capabilities=self.get_capabilities(),
                details={"endpoint": self.endpoint_url, "error": str(exc)},
            )

    def execute_render(self, plan: JobPlan) -> RenderResult:
        """
        Transmits JobPlan to remote execution endpoint and retrieves execution result.
        Paths in the plan and the result must be reachable from both machines (shared storage);
        RenderStage checks the returned file and its hash before anything downstream sees it.
        """
        start_time = time.perf_counter()

        if not self.is_configured():
            err = (
                "RemoteComputeProvider execution failed: endpoint is not configured. "
                "Specify --compute local or set COMPUTE_REMOTE_URL environment variable."
            )
            logger.error(err)
            return RenderResult(
                success=False,
                output_path="",
                clip_id=plan.intelligence.candidate_id,
                duration_seconds=0.0,
                file_hash="",
                file_size_bytes=0,
                provider_name=self.provider_name,
                execution_time_seconds=round(time.perf_counter() - start_time, 3),
                error_message=err,
            )

        submit_url = f"{self.endpoint_url}/api/v1/compute/render"
        payload_bytes = plan.to_json().encode("utf-8")

        req = urllib.request.Request(
            submit_url,
            data=payload_bytes,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "YTClipping-ComputeClient/1.0",
            },
            method="POST",
        )
        if self.api_key:
            # urllib copies ordinary headers to whatever host a redirect names.
            req.add_unredirected_header("Authorization", f"Bearer {self.api_key}")

        try:
            with urllib.request.urlopen(req, timeout=self.timeout_seconds) as resp:
                status_code = resp.getcode()
                raw = resp.read().decode("utf-8")
                res_data = json.loads(raw) if raw else {}

                elapsed = round(time.perf_counter() - start_time, 3)

                if 200 <= status_code < 300 and res_data.get("success", False):
                    return RenderResult(
                        success=True,
                        output_path=res_data.get("output_path", ""),
                        clip_id=res_data.get("clip_id", plan.intelligence.candidate_id),
                        duration_seconds=float(res_data.get("duration_seconds", 0.0)),
                        file_hash=res_data.get("file_hash", ""),
                        file_size_bytes=int(res_data.get("file_size_bytes", 0)),
                        provider_name=self.provider_name,
                        execution_time_seconds=elapsed,
                        telemetry={
                            "candidate_id": plan.intelligence.candidate_id,
                            **(res_data.get("telemetry") or {}),
                        },
                    )
                else:
                    err_msg = res_data.get("error_message") or f"Remote HTTP status {status_code}"
                    return RenderResult(
                        success=False,
                        output_path="",
                        clip_id=plan.intelligence.candidate_id,
                        duration_seconds=0.0,
                        file_hash="",
                        file_size_bytes=0,
                        provider_name=self.provider_name,
                        execution_time_seconds=elapsed,
                        error_message=err_msg,
                    )
        except urllib.error.HTTPError as h_err:
            elapsed = round(time.perf_counter() - start_time, 3)
            err_body = h_err.read().decode("utf-8", errors="replace")
            logger.error(f"[RemoteComputeProvider] HTTP error {h_err.code}: {err_body}")
            return RenderResult(
                success=False,
                output_path="",
                clip_id=plan.intelligence.candidate_id,
                duration_seconds=0.0,
                file_hash="",
                file_size_bytes=0,
                provider_name=self.provider_name,
                execution_time_seconds=elapsed,
                error_message=f"Remote worker HTTP {h_err.code}: {err_body}",
            )
        except Exception as exc:
            elapsed = round(time.perf_counter() - start_time, 3)
            logger.error(f"[RemoteComputeProvider] Connection or execution error: {exc}")
            return RenderResult(
                success=False,
                output_path="",
                clip_id=plan.intelligence.candidate_id,
                duration_seconds=0.0,
                file_hash="",
                file_size_bytes=0,
                provider_name=self.provider_name,
                execution_time_seconds=elapsed,
                error_message=str(exc),
            )
