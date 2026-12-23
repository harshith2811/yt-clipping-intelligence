"""
Rights Stage.
Validates rights manifests, creator policy, and compliance constraints at pipeline boundaries.
"""

from __future__ import annotations
import logging
from typing import Optional

from ...contracts.models import RightsManifest, ComplianceProfile
from ...contracts.interfaces import RightsPolicy, RightsPolicyViolationError
from ...config import is_legal_officer_enabled

logger = logging.getLogger(__name__)


class RightsStage:
    """
    Executes fresh rights verification against the ledger/policy engine.
    Ensures mid-flight revocation or compliance violations immediately halt the pipeline.
    """

    def __init__(
        self,
        rights_policy: RightsPolicy,
        compliance_profile: Optional[ComplianceProfile] = None,
    ):
        self.rights_policy = rights_policy
        self.compliance_profile = compliance_profile or ComplianceProfile.REVIEW_REQUIRED

    def execute(self, video_id: str, stage_name: str) -> RightsManifest:
        """
        Asserts rights are valid for the given video at the specified lifecycle stage.
        """
        if hasattr(self.rights_policy, "assert_can_process"):
            return self.rights_policy.assert_can_process(
                video_id, stage=stage_name, profile=self.compliance_profile
            )

        manifest = self.rights_policy.check_rights(video_id)
        if not is_legal_officer_enabled():
            return manifest

        if not self.rights_policy.verify_rights(manifest):
            raise RightsPolicyViolationError(
                f"Rights check failed during stage '{stage_name}' for '{video_id}'. "
                f"Status: {manifest.status.value}. Basis: {manifest.basis.value}."
            )
        return manifest
