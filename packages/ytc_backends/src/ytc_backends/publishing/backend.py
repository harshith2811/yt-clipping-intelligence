"""Social Publishing Backend for ytc-edge.

A job supplies only an intent id and the visible metadata. What may be published, where,
and from which file comes from the cloud's :class:`PublishIntentGrant`; the token comes
from the local credential store.
"""

from __future__ import annotations

import logging
from typing import Any, Dict, Type

import httpx
from pydantic import BaseModel

from ytc_edge.backend_api import Backend, ProbeResult, StepContext, StepResult
from ytc_edge.db import PublishStateConflict
from ytc_protocol.job_spec import StepSpec
from ytc_protocol.worker_protocol import (
    BlockedReason,
    PublishIntentGrant,
    PublishState,
    publish_metadata,
    publish_metadata_hash,
)

from .common import ApprovalHashMismatchError, NotSentError, OutcomeUnknownError
from .facebook import reconcile_facebook, upload_facebook_reel
from .instagram import reconcile_instagram, upload_instagram_reel
from .quota import QuotaExceededError
from .tokens import access_token
from .youtube import reconcile_youtube, upload_youtube_short

logger = logging.getLogger("ytc.backends.publishing")

_PLATFORMS = ("youtube", "instagram", "facebook")


class SocialPublishBackend(Backend):
    """Executes residential social media publishing with fail-closed approval enforcement."""

    def __init__(self, name: str = "publishing") -> None:
        self.name = name

    def input_model(self, capability: str) -> Type[BaseModel]:
        return BaseModel

    def probe(self) -> ProbeResult:
        return ProbeResult(self.name, True, [f"{verb}.{p}" for verb in ("publish", "reconcile") for p in _PLATFORMS])

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        verb, _, platform = step.capability.partition(".")
        if verb not in ("publish", "reconcile") or platform not in _PLATFORMS:
            return self._refuse(step, f"Unsupported capability: {step.capability}", "UNSUPPORTED")
        if ctx.db is None:
            return self._refuse(step, "publishing requires the durable edge database", "INTERNAL")

        grant = ctx.publish_intents.get(str(step.inputs.get("intent_id", "")))
        wanted = PublishState.APPROVED if verb == "publish" else PublishState.RECONCILE_REQUIRED
        if grant is None or grant.state != wanted or grant.platform.value != platform:
            return self._refuse(step, "MANDATORY_APPROVAL_REQUIRED: the cloud granted no matching approved intent",
                                "APPROVAL_REQUIRED")
        try:
            token = await access_token(ctx.secrets, platform, grant.destination_ref)
            if not token:
                return self._refuse(step, f"no {platform} credential for this destination in the local credential store",
                                    "MISSING_CREDENTIAL")
            if verb == "reconcile":
                return await self._reconcile(step, ctx, grant, token)
            return await self._publish(step, ctx, grant, token)
        except (ApprovalHashMismatchError, PublishStateConflict, OutcomeUnknownError) as exc:
            # The durable local state decides what is reported; none of these may be retried automatically.
            code = {ApprovalHashMismatchError: "APPROVAL_HASH_MISMATCH"}.get(type(exc), "OUTCOME_UNKNOWN")
            return self._refuse(step, str(exc), code)
        except QuotaExceededError as exc:
            return StepResult(step.id, "failed", error=str(exc), error_code="QUOTA_EXCEEDED",
                              blocked_reason=BlockedReason.RESOURCE)
        except NotSentError as exc:
            return StepResult(step.id, "failed", error=str(exc), error_code="PUBLISH_NOT_SENT", retryable=exc.retryable)

    @staticmethod
    def _refuse(step: StepSpec, message: str, code: str) -> StepResult:
        return StepResult(step.id, "failed", error=message, error_code=code, retryable=False,
                          blocked_reason=BlockedReason.POLICY)

    async def _publish(self, step: StepSpec, ctx: StepContext, grant: PublishIntentGrant, token: str) -> StepResult:
        metadata = publish_metadata(step.inputs)
        if publish_metadata_hash(grant.platform.value, grant.destination_ref, metadata) != grant.metadata_hash:
            return self._refuse(step, "metadata differs from what was approved", "APPROVAL_HASH_MISMATCH")
        artifact = ctx.db.find_artifact(grant.clip_id, grant.artifact_sha256)
        if artifact is None:
            return self._refuse(step, "the approved artifact was not rendered on this workstation", "ARTIFACT_NOT_HERE")

        common: Dict[str, Any] = dict(
            video_path=artifact["path"], access_token=token, approval_sha256=grant.artifact_sha256, db=ctx.db,
            intent_id=str(grant.intent_id), clip_id=grant.clip_id, metadata_hash=grant.metadata_hash,
        )
        ctx.progress(10, f"Publishing {grant.clip_id} to {grant.platform.value}")
        if grant.platform.value == "youtube":
            result = await upload_youtube_short(
                **common, title=str(metadata.get("title", grant.clip_id)), description=str(metadata.get("description", "")),
                tags=metadata.get("tags"), privacy_status=str(metadata.get("privacy", "private")))
        elif grant.platform.value == "instagram":
            result = await upload_instagram_reel(**common, ig_user_id=grant.destination_ref,
                                                 caption=str(metadata.get("caption", "")))
        else:
            result = await upload_facebook_reel(**common, page_id=grant.destination_ref,
                                                title=str(metadata.get("title", "")),
                                                description=str(metadata.get("description", "")))
        return StepResult(step.id, "completed", result)

    async def _reconcile(self, step: StepSpec, ctx: StepContext, grant: PublishIntentGrant, token: str) -> StepResult:
        """Ask the platform what happened. Never sends anything."""
        local = ctx.db.get_publish_intent(str(grant.intent_id))
        if local is None:
            return self._refuse(step, "this workstation has no record of the attempt", "OUTCOME_UNKNOWN")
        if local["state"] in ("PUBLISHED", "NOT_SENT"):
            return StepResult(step.id, "completed", {"state": local["state"]})
        async with httpx.AsyncClient(timeout=60.0) as client:
            if grant.platform.value == "youtube":
                state, provider_id = await reconcile_youtube(local["detail"], client)
            elif grant.platform.value == "instagram":
                state, provider_id = await reconcile_instagram(local["detail"], token, client)
            else:
                state, provider_id = await reconcile_facebook(local["detail"], token, client)
        ctx.db.update_publish_intent_state(str(grant.intent_id), state,
                                           {"provider_id": provider_id} if provider_id else None)
        return StepResult(step.id, "completed", {"state": state, "provider_id": provider_id})
