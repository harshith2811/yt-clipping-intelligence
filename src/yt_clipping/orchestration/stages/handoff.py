"""
Handoff Stage.
Prepares rendered deliverables, metadata packages, and routes to social publishing channels.
"""

from __future__ import annotations
import logging

from ...contracts.models import (
    RenderedClip,
    HighlightCandidate,
    RightsManifest,
    QAReport,
    HandoffReceipt,
)
from ...contracts.interfaces import HandoffPublisher

logger = logging.getLogger(__name__)


class HandoffStage:
    """
    Downstream publishing and distribution handoff stage.
    """

    def __init__(self, publisher: HandoffPublisher):
        self.publisher = publisher

    def execute(
        self,
        rendered_clip: RenderedClip,
        candidate: HighlightCandidate,
        rights_manifest: RightsManifest,
        qa_report: QAReport,
        dry_run: bool = True,
    ) -> HandoffReceipt:
        """
        Dispatches clip to watched inbox, social webhook, or OmniPost publisher.
        """
        return self.publisher.publish_clip(
            rendered_clip=rendered_clip,
            candidate=candidate,
            rights_manifest=rights_manifest,
            qa_report=qa_report,
            dry_run=dry_run,
        )
