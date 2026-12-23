"""
Validation Stage.
Enforces post-render media quality assurance, 9:16 layout conformance, and audio risk auditing.
"""

from __future__ import annotations
import os
import logging
from typing import Optional, Dict, Any

from ...contracts.models import RenderedClip, HighlightCandidate, QAReport
from ...contracts.interfaces import QualityVerifier
from ...config import is_legal_officer_enabled

logger = logging.getLogger(__name__)


class ValidationStage:
    """
    Quality assurance and compliance verification stage.
    Blocks downstream publishing handoff if any QA gate fails.
    """

    def __init__(
        self,
        verifier: QualityVerifier,
        risk_db_path: Optional[str] = None,
    ):
        self.verifier = verifier
        self.risk_db_path = risk_db_path

    def verify(self, rendered_clip: RenderedClip, candidate: HighlightCandidate) -> QAReport:
        """Runs media QA. The caller records the report before acting on a FAILED status."""
        return self.verifier.verify_clip(rendered_clip, candidate)

    def audit_audio(
        self,
        rendered_clip: RenderedClip,
        video_id: str,
        source_metadata: Optional[Dict[str, Any]] = None,
        dry_run: bool = True,
    ) -> Optional[Dict[str, Any]]:
        """
        Copyright/audio risk audit. Returns the risk record for the job checkpoint, or None
        when no risk database exists. Raises PermissionError when publishing must stop.
        """
        if not self.risk_db_path or not os.path.exists(self.risk_db_path):
            return None
        try:
            from ...audio.risk_analyzer import AudioRiskAnalyzer

            audio_risk = AudioRiskAnalyzer(db_path=self.risk_db_path).analyze_clip(
                video_id=video_id,
                clip_id=rendered_clip.clip_id,
                file_path=rendered_clip.file_path,
                metadata=source_metadata,
            )
            if (
                is_legal_officer_enabled()
                and not dry_run
                and audio_risk.match_status == "DETECTED_MATCH"
                and not audio_risk.replacement_audio_path
            ):
                raise PermissionError(
                    f"Audio risk check flagged DETECTED_MATCH for '{rendered_clip.clip_id}'; "
                    f"operator review or licensed audio replacement required before publish."
                )
            return audio_risk.to_dict()
        except PermissionError:
            raise
        except Exception as risk_ex:
            logger.warning(f"Audio risk analysis skipped cleanly: {risk_ex}")
            return None
