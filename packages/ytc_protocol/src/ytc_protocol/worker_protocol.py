"""
Edge <-> Cloud worker protocol contracts (Architecture V3.1, protocol version 1).

These Pydantic v2 models are the single source of truth for every JSON payload
exchanged between the edge worker and the cloud control plane.
Both sides import this module; it deliberately depends on nothing heavier than
``pydantic`` so the cloud image stays free of media/ML dependencies.

Design rules:
  * ``extra="forbid"`` everywhere: unknown fields are a protocol violation.
  * Every mutation that touches a leased job carries the monotonic ``fence``.
  * Clip identifiers follow the immutable ``{video_id}_c{idx}`` standard.
  * Nothing in here may ever carry a social-platform credential (Invariant 1).
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime
from enum import Enum
from typing import Annotated, Any, Literal, Optional, Union
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .job_spec import JobSpec, CAPABILITY_PATTERN

PROTOCOL_VERSION = 1

#: ``{video_id}_c{idx}`` — video ids are URL-safe tokens (YouTube ids are 11 chars).
CLIP_ID_PATTERN = r"^[A-Za-z0-9_-]{1,64}_c[0-9]{1,3}$"
#: Unambiguous pairing alphabet (no 0/O, 1/I/L, U).
PAIRING_ALPHABET = "ABCDEFGHJKMNPQRSTVWXYZ23456789"
PAIRING_CODE_PATTERN = r"^PAIR-[ABCDEFGHJKMNPQRSTVWXYZ23456789]{6}$"
EVENT_ID_PATTERN = r"^evt_[A-Za-z0-9_-]{8,48}$"
SHA256_HEX_PATTERN = r"^[0-9a-f]{64}$"
HOSTNAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$"

#: Header carrying the 256-bit device bearer token.
WORKER_TOKEN_HEADER = "X-Worker-Token"
IDEMPOTENCY_HEADER = "Idempotency-Key"
IDEMPOTENCY_KEY_PATTERN = r"^[A-Za-z0-9_.:-]{16,128}$"

#: Hard ceilings for remote preview objects (Invariant 10: proxies only, never masters).
PREVIEW_MAX_WIDTH = 720
PREVIEW_MAX_HEIGHT = 1280
PREVIEW_VIDEO_MAX_BYTES = 2_621_440  # 2.5 MiB hard cap (target ~1.5 MB)
PREVIEW_POSTER_MAX_BYTES = 262_144  # 256 KiB
PREVIEW_MAX_DURATION_S = 180.0

_CAP_RE = re.compile(CAPABILITY_PATTERN)


class _Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, populate_by_name=True)


def canonical_json(data: Any) -> bytes:
    """Deterministic JSON encoding used for signatures and request fingerprints."""
    return json.dumps(data, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


# --------------------------------------------------------------------------- credential firewall (Invariant 1)

_CREDENTIAL_KEY_RE = re.compile(
    r"(?i)^(?:.*[_-])?(?:token|password|passwd|secret|api[_-]?key|apikey|credentials?|authorization|cookie)$"
)
_CREDENTIAL_VALUE_RE = re.compile(
    r"(?:ya29\.[A-Za-z0-9_-]{10,}|1//0[A-Za-z0-9_-]{20,}|EAA[A-Za-z0-9]{30,}|IGQ[A-Za-z0-9_-]{30,}"
    r"|eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}|(?i:bearer)\s+[A-Za-z0-9._~+/=-]{16,})"
)


def find_credential(data: Any, path: str = "$") -> Optional[str]:
    """Return the location of the first credential-looking key or value, or ``None``.

    Job payloads live in the cloud database and are readable by every workspace
    member, so nothing secret may ever be placed in one. The returned path never
    contains the offending value.
    """
    if isinstance(data, dict):
        for key, value in data.items():
            here = f"{path}.{key}"
            if _CREDENTIAL_KEY_RE.match(str(key)):
                return here
            found = find_credential(value, here)
            if found:
                return found
    elif isinstance(data, (list, tuple)):
        for index, value in enumerate(data):
            found = find_credential(value, f"{path}[{index}]")
            if found:
                return found
    elif isinstance(data, str) and _CREDENTIAL_VALUE_RE.search(data):
        return path
    return None


#: Publish-step inputs a human approves. Anything outside this set cannot reach a platform.
PUBLISH_METADATA_FIELDS = ("title", "description", "tags", "caption", "privacy")


def publish_metadata(inputs: dict[str, Any]) -> dict[str, Any]:
    return {k: inputs[k] for k in PUBLISH_METADATA_FIELDS if inputs.get(k) not in (None, "", [])}


def publish_metadata_hash(platform: str, destination_ref: str, metadata: dict[str, Any]) -> str:
    """SHA-256 binding what is posted, where, and with which visible metadata."""
    body = {"v": 1, "platform": platform, "destination_ref": destination_ref, "metadata": publish_metadata(metadata)}
    return hashlib.sha256(canonical_json(body)).hexdigest()


# --------------------------------------------------------------------------- enums


class JobType(str, Enum):
    ANALYZE = "ANALYZE"
    RENDER = "RENDER"
    GENERATE_PREVIEW = "GENERATE_PREVIEW"
    PUBLISH = "PUBLISH"
    RECONCILE = "RECONCILE"
    CUSTOM = "CUSTOM"


class JobState(str, Enum):
    QUEUED = "QUEUED"
    LEASED = "LEASED"
    RUNNING = "RUNNING"
    SUCCEEDED = "SUCCEEDED"
    FAILED = "FAILED"
    RETRY_WAIT = "RETRY_WAIT"
    BLOCKED_RESOURCE = "BLOCKED_RESOURCE"
    BLOCKED_NETWORK = "BLOCKED_NETWORK"
    BLOCKED_POLICY = "BLOCKED_POLICY"
    CANCELED = "CANCELED"


ACTIVE_LEASE_STATES = frozenset({JobState.LEASED, JobState.RUNNING})
CLAIMABLE_STATES = frozenset(
    {JobState.QUEUED, JobState.RETRY_WAIT, JobState.BLOCKED_RESOURCE, JobState.BLOCKED_NETWORK}
)


class WorkerStage(str, Enum):
    QUEUED = "QUEUED"
    DOWNLOADING = "DOWNLOADING"
    TRANSCRIBING = "TRANSCRIBING"
    ANALYZING = "ANALYZING"
    SELECTING = "SELECTING"
    REFRAMING = "REFRAMING"
    RENDERING = "RENDERING"
    CAPTIONING = "CAPTIONING"
    QUALITY_CHECK = "QUALITY_CHECK"
    PREVIEW_UPLOAD = "PREVIEW_UPLOAD"
    PUBLISHING = "PUBLISHING"
    RECONCILING = "RECONCILING"
    COMPLETED = "COMPLETED"
    RUNNING = "RUNNING"


class WorkerEventType(str, Enum):
    STAGE_PROGRESS = "STAGE_PROGRESS"
    STAGE_COMPLETED = "STAGE_COMPLETED"
    JOB_SUCCEEDED = "JOB_SUCCEEDED"
    JOB_FAILED = "JOB_FAILED"
    JOB_BLOCKED = "JOB_BLOCKED"
    JOB_CANCELED = "JOB_CANCELED"


class BlockedReason(str, Enum):
    RESOURCE = "RESOURCE"
    NETWORK = "NETWORK"
    POLICY = "POLICY"


class BatteryState(str, Enum):
    AC_POWER = "AC_POWER"
    BATTERY = "BATTERY"
    UNKNOWN = "UNKNOWN"


class NetworkMode(str, Enum):
    UNMETERED = "unmetered"
    METERED = "metered"


class WorkerProfile(str, Enum):
    BALANCED = "balanced"
    HYBRID_LOW_VRAM = "hybrid_low_vram"
    ECO_CPU = "eco_cpu"
    MINIMAL = "minimal"
    APPLE_SILICON = "apple_silicon"
    LINUX_CPU = "linux_cpu"


class VideoEncoder(str, Enum):
    H264_NVENC = "h264_nvenc"
    H264_QSV = "h264_qsv"
    H264_AMF = "h264_amf"
    H264_VIDEOTOOLBOX = "h264_videotoolbox"
    LIBX264 = "libx264"


class CommandType(str, Enum):
    CANCEL_JOB = "CANCEL_JOB"
    ABANDON_JOB = "ABANDON_JOB"


class RejectionCode(str, Enum):
    STALE_LEASE = "STALE_LEASE"
    UNKNOWN_JOB = "UNKNOWN_JOB"
    INVALID_TRANSITION = "INVALID_TRANSITION"


class ApiErrorCode(str, Enum):
    VALIDATION_FAILED = "VALIDATION_FAILED"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    FORBIDDEN = "FORBIDDEN"
    NOT_FOUND = "NOT_FOUND"
    PAIRING_CODE_INVALID = "PAIRING_CODE_INVALID"
    PAIRING_SIGNATURE_INVALID = "PAIRING_SIGNATURE_INVALID"
    CLOCK_SKEW = "CLOCK_SKEW"
    STALE_LEASE = "STALE_LEASE"
    DEVICE_LIMIT_REACHED = "DEVICE_LIMIT_REACHED"
    QUOTA_EXCEEDED = "QUOTA_EXCEEDED"
    RATE_LIMITED = "RATE_LIMITED"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    UNSUPPORTED_MEDIA_TYPE = "UNSUPPORTED_MEDIA_TYPE"
    IDEMPOTENCY_KEY_REQUIRED = "IDEMPOTENCY_KEY_REQUIRED"
    IDEMPOTENCY_CONFLICT = "IDEMPOTENCY_CONFLICT"
    PROTOCOL_VERSION_UNSUPPORTED = "PROTOCOL_VERSION_UNSUPPORTED"
    STORAGE_NOT_CONFIGURED = "STORAGE_NOT_CONFIGURED"
    INSTALLER_UNAVAILABLE = "INSTALLER_UNAVAILABLE"
    STORAGE_UNAVAILABLE = "STORAGE_UNAVAILABLE"
    APPROVAL_HASH_MISMATCH = "APPROVAL_HASH_MISMATCH"
    INVALID_STATE = "INVALID_STATE"
    INTERNAL_ERROR = "INTERNAL_ERROR"


# --------------------------------------------------------------------------- shared


class ApiErrorBody(_Contract):
    code: ApiErrorCode
    message: str
    request_id: Optional[str] = None
    #: Structured validation detail (field locations and messages, never raw input).
    details: Optional[list[dict[str, Any]]] = None


class ApiErrorResponse(_Contract):
    error: ApiErrorBody


class HardwareProfile(_Contract):
    os: str = Field(min_length=1, max_length=64)
    cpu: str = Field(min_length=1, max_length=128)
    cpu_threads: Optional[int] = Field(default=None, ge=1, le=512)
    ram_gb: float = Field(gt=0, le=4096)
    gpu_name: Optional[str] = Field(default=None, max_length=128)
    vram_mb: Optional[int] = Field(default=None, ge=0, le=262_144)
    cuda_driver: Optional[str] = Field(default=None, max_length=32)
    avx2: Optional[bool] = None
    encoder_supported: VideoEncoder
    free_disk_gb: Optional[float] = Field(default=None, ge=0)

    def fingerprint(self) -> str:
        return hashlib.sha256(canonical_json(self.model_dump(mode="json"))).hexdigest()


class RealtimeGrant(_Contract):
    """Short-lived Supabase Realtime credential scoped (via RLS) to this device's jobs.

    ``apikey`` is the project's *public* anon key: the Realtime gateway requires it
    on the socket URL, while ``access_token`` is what RLS evaluates on channel join.
    """

    url: str
    access_token: str
    expires_at: datetime
    topic: str
    apikey: str
    filter: str


# --------------------------------------------------------------------------- pairing


class SealedEnvelope(_Contract):
    """X25519-ECDH + HKDF-SHA256 + AES-256-GCM sealed payload (see pairing_crypto)."""

    alg: Literal["X25519-HKDF-SHA256-AES256GCM"] = "X25519-HKDF-SHA256-AES256GCM"
    ephemeral_public_key: str = Field(min_length=40, max_length=64)
    nonce: str = Field(min_length=16, max_length=16)
    ciphertext: str = Field(min_length=16, max_length=4096)


class WorkerPairRequest(_Contract):
    pairing_code: str = Field(pattern=PAIRING_CODE_PATTERN)
    #: Ed25519 identity key, DER SubjectPublicKeyInfo, standard base64.
    public_key: str = Field(min_length=40, max_length=64)
    #: X25519 key the device token is sealed to, DER SubjectPublicKeyInfo, standard base64.
    box_public_key: str = Field(min_length=40, max_length=64)
    hostname: str = Field(pattern=HOSTNAME_PATTERN)
    hardware_profile: HardwareProfile
    worker_version: str = Field(min_length=1, max_length=32)
    client_time: datetime
    #: Ed25519 signature (standard base64) over :meth:`signing_message`.
    signature: str = Field(min_length=80, max_length=100)

    @field_validator("client_time")
    @classmethod
    def _tz_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("client_time must be timezone-aware")
        return value

    def signing_message(self) -> bytes:
        return build_pair_signing_message(
            pairing_code=self.pairing_code,
            public_key=self.public_key,
            box_public_key=self.box_public_key,
            hostname=self.hostname,
            hardware_profile=self.hardware_profile,
            worker_version=self.worker_version,
            client_time=self.client_time,
        )


def build_pair_signing_message(
    *,
    pairing_code: str,
    public_key: str,
    box_public_key: str,
    hostname: str,
    hardware_profile: HardwareProfile,
    worker_version: str,
    client_time: datetime,
) -> bytes:
    """Canonical byte string both the worker (signer) and cloud (verifier) build."""
    return "\n".join(
        [
            "ytc-pair-v1",
            pairing_code,
            public_key,
            box_public_key,
            hostname,
            hardware_profile.fingerprint(),
            worker_version,
            client_time.isoformat(),
        ]
    ).encode("utf-8")


class WorkerPairResponse(_Contract):
    device_id: UUID
    workspace_id: UUID
    sealed_device_token: SealedEnvelope
    assigned_profile: WorkerProfile
    sync_endpoint: str
    preview_grant_endpoint: str
    lease_ttl_seconds: int
    realtime: Optional[RealtimeGrant] = None


class PairStartRequest(_Contract):
    #: Optional when the caller administers exactly one workspace.
    workspace_id: Optional[UUID] = None


class PairStartResponse(_Contract):
    pairing_code: str
    expires_at: datetime
    api_base_url: str
    pair_command: str


# --------------------------------------------------------------------------- sync


class WorkerCapacity(_Contract):
    heavy_slots_free: int = Field(ge=0, le=4)
    battery_state: BatteryState = BatteryState.UNKNOWN
    network_mode: NetworkMode = NetworkMode.UNMETERED
    free_disk_gb: float = Field(ge=0)
    gpu_vram_free_mb: Optional[int] = Field(default=None, ge=0)


class WorkerHeartbeat(_Contract):
    worker_version: str = Field(min_length=1, max_length=32)
    uptime_seconds: int = Field(ge=0)
    active_job_ids: list[UUID] = Field(default_factory=list, max_length=4)
    realtime_connected: bool = False


class LeaseRef(_Contract):
    job_id: UUID
    fence: int = Field(ge=1)


class WorkerClaimRequest(_Contract):
    max_jobs: int = Field(default=1, ge=0, le=2)
    job_types: list[JobType] = Field(
        default_factory=lambda: [t for t in JobType], min_length=1, max_length=len(JobType)
    )


class _EventBase(_Contract):
    event_id: str = Field(pattern=EVENT_ID_PATTERN)
    job_id: UUID
    fence: int = Field(ge=1)
    seq: int = Field(ge=0)
    occurred_at: datetime


class WorkerProgress(_EventBase):
    type: Literal[WorkerEventType.STAGE_PROGRESS, WorkerEventType.STAGE_COMPLETED]
    stage: WorkerStage
    progress_percent: int = Field(ge=0, le=100)
    message: str = Field(default="", max_length=280)


class PublishState(str, Enum):
    REVIEW_REQUIRED = "REVIEW_REQUIRED"
    APPROVED = "APPROVED"
    PUBLISHING = "PUBLISHING"
    PUBLISHED = "PUBLISHED"
    RECONCILE_REQUIRED = "RECONCILE_REQUIRED"
    FAILED = "FAILED"
    CANCELED = "CANCELED"


class PublishPlatform(str, Enum):
    YOUTUBE = "youtube"
    INSTAGRAM = "instagram"
    FACEBOOK = "facebook"


class PublishIntentGrant(_Contract):
    """Cloud-issued proof that a human approved exactly this artifact and metadata.

    Delivered only inside a freshly fenced claim. ``state`` is ``APPROVED`` for a
    publish step, or ``RECONCILE_REQUIRED`` for a reconcile step.
    """

    intent_id: UUID
    clip_id: str = Field(pattern=CLIP_ID_PATTERN)
    platform: PublishPlatform
    destination_ref: str
    state: PublishState
    artifact_sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    metadata_hash: str = Field(pattern=SHA256_HEX_PATTERN)
    approved_by: UUID
    approved_at: datetime


class PublishResult(_Contract):
    """Definite outcome of one publish/reconcile step, reported with the terminal event.

    ``APPROVED`` means "provably not sent; safe to try again". A publish step that
    ends without a result is treated by the cloud as RECONCILE_REQUIRED.
    """

    intent_id: UUID
    state: Literal[
        PublishState.PUBLISHED, PublishState.APPROVED, PublishState.FAILED, PublishState.RECONCILE_REQUIRED
    ]
    provider_video_id: Optional[str] = Field(default=None, max_length=128)
    detail: Optional[str] = Field(default=None, max_length=280)


class ArtifactManifest(_Contract):
    """Describes a finished artifact held on the edge. Never contains file paths."""

    clip_id: str = Field(pattern=CLIP_ID_PATTERN)
    sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    duration_s: float = Field(gt=0, le=3600)
    width: int = Field(gt=0, le=7680)
    height: int = Field(gt=0, le=7680)
    byte_size: int = Field(gt=0)


class WorkerCompletePayload(_EventBase):
    type: Literal[
        WorkerEventType.JOB_SUCCEEDED,
        WorkerEventType.JOB_FAILED,
        WorkerEventType.JOB_BLOCKED,
        WorkerEventType.JOB_CANCELED,
    ]
    artifacts: list[ArtifactManifest] = Field(default_factory=list, max_length=50)
    error_code: Optional[str] = Field(default=None, pattern=r"^[A-Z][A-Z0-9_]{1,63}$")
    error_message: Optional[str] = Field(default=None, max_length=500)
    retryable: bool = False
    blocked_reason: Optional[BlockedReason] = None
    publish_results: list[PublishResult] = Field(default_factory=list, max_length=32)

    @model_validator(mode="after")
    def _consistency(self) -> "WorkerCompletePayload":
        if self.type == WorkerEventType.JOB_SUCCEEDED and (self.error_code or self.blocked_reason):
            raise ValueError("JOB_SUCCEEDED must not carry error_code or blocked_reason")
        if self.type == WorkerEventType.JOB_FAILED and not self.error_code:
            raise ValueError("JOB_FAILED requires error_code")
        if self.type == WorkerEventType.JOB_BLOCKED and self.blocked_reason is None:
            raise ValueError("JOB_BLOCKED requires blocked_reason")
        if self.type != WorkerEventType.JOB_BLOCKED and self.blocked_reason is not None:
            raise ValueError("blocked_reason is only valid for JOB_BLOCKED")
        if self.type != WorkerEventType.JOB_SUCCEEDED and self.artifacts:
            raise ValueError("artifacts are only valid for JOB_SUCCEEDED")
        return self


WorkerEvent = Annotated[Union[WorkerProgress, WorkerCompletePayload], Field(discriminator="type")]


class WorkerSyncRequest(_Contract):
    protocol_version: int
    device_id: UUID
    cursor: Optional[str] = Field(default=None, max_length=64)
    capacity: WorkerCapacity
    heartbeat: WorkerHeartbeat
    leases: list[LeaseRef] = Field(default_factory=list, max_length=8)
    events: list[WorkerEvent] = Field(default_factory=list, max_length=200)
    claim: Optional[WorkerClaimRequest] = None
    capabilities: Optional[list[str]] = Field(default=None, max_length=128)

    @field_validator("capabilities")
    @classmethod
    def _validate_caps(cls, caps: Optional[list[str]]) -> Optional[list[str]]:
        if caps is not None:
            for cap in caps:
                if not _CAP_RE.match(cap):
                    raise ValueError(f"Invalid capability format: '{cap}' (must match {CAPABILITY_PATTERN})")
        return caps

    @model_validator(mode="after")
    def _unique_ids(self) -> "WorkerSyncRequest":
        ids = [e.event_id for e in self.events]
        if len(ids) != len(set(ids)):
            raise ValueError("duplicate event_id within a single sync batch")
        lease_ids = [lease.job_id for lease in self.leases]
        if len(lease_ids) != len(set(lease_ids)):
            raise ValueError("duplicate job_id within leases")
        return self


class EventRejection(_Contract):
    event_id: str
    code: RejectionCode
    detail: str = ""


class LeaseGrant(_Contract):
    job_id: UUID
    fence: int
    expires_at: datetime


class ClaimedJob(_Contract):
    job_id: UUID
    workspace_id: UUID
    job_type: JobType
    fence: int
    lease_expires_at: datetime
    attempt: int
    max_attempts: int
    priority: int
    payload: dict[str, Any]
    publish_intents: list[PublishIntentGrant] = Field(default_factory=list)
    required_capabilities: list[str] = Field(default_factory=list, max_length=128)


class WorkerCommand(_Contract):
    type: CommandType
    job_id: UUID
    reason: str


class WorkerSyncResponse(_Contract):
    server_time: datetime
    cursor: Optional[str] = None
    acked_event_ids: list[str]
    rejected_event_ids: list[str]
    rejections: list[EventRejection]
    leases: list[LeaseGrant]
    claimed_jobs: list[ClaimedJob]
    commands: list[WorkerCommand]
    next_sync_seconds: int
    policy_version: int
    realtime: Optional[RealtimeGrant] = None


# --------------------------------------------------------------------------- previews


class PreviewKind(str, Enum):
    VIDEO = "video"
    POSTER = "poster"


class PreviewGrantRequest(_Contract):
    job_id: UUID
    fence: int = Field(ge=1)
    clip_id: str = Field(pattern=CLIP_ID_PATTERN)
    kind: PreviewKind
    content_type: Literal["video/mp4", "image/webp"]
    byte_size: int = Field(gt=0)
    width: int = Field(gt=0, le=PREVIEW_MAX_WIDTH)
    height: int = Field(gt=0, le=PREVIEW_MAX_HEIGHT)
    duration_s: Optional[float] = Field(default=None, gt=0, le=PREVIEW_MAX_DURATION_S)
    sha256: str = Field(pattern=SHA256_HEX_PATTERN)

    @model_validator(mode="after")
    def _kind_rules(self) -> "PreviewGrantRequest":
        if self.kind == PreviewKind.VIDEO:
            if self.content_type != "video/mp4":
                raise ValueError("video previews must be video/mp4")
            if self.byte_size > PREVIEW_VIDEO_MAX_BYTES:
                raise ValueError(f"video preview exceeds {PREVIEW_VIDEO_MAX_BYTES} bytes")
            if self.duration_s is None:
                raise ValueError("video previews require duration_s")
        else:
            if self.content_type != "image/webp":
                raise ValueError("poster previews must be image/webp")
            if self.byte_size > PREVIEW_POSTER_MAX_BYTES:
                raise ValueError(f"poster preview exceeds {PREVIEW_POSTER_MAX_BYTES} bytes")
            if self.duration_s is not None:
                raise ValueError("poster previews must not declare duration_s")
        return self


class PreviewGrantResponse(_Contract):
    preview_id: UUID
    object_path: str
    upload_url: str
    upload_method: Literal["PUT"] = "PUT"
    upload_headers: dict[str, str]
    retention_expires_at: datetime


class PreviewCompleteRequest(_Contract):
    job_id: UUID
    fence: int = Field(ge=1)
    clip_id: str = Field(pattern=CLIP_ID_PATTERN)
    kind: PreviewKind
    sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    byte_size: int = Field(ge=1, le=PREVIEW_VIDEO_MAX_BYTES)
    #: Identifies the exact grant; when omitted the grant is matched by sha256.
    preview_id: Optional[UUID] = None


class PreviewCompleteResponse(_Contract):
    preview_id: UUID
    status: Literal["UPLOADED"] = "UPLOADED"


# --------------------------------------------------------------------------- jobs & approvals


class CreateJobRequest(_Contract):
    workspace_id: Optional[UUID] = None
    job_type: JobType = JobType.CUSTOM
    priority: int = Field(default=5, ge=1, le=10)
    required_capabilities: list[str] = Field(default_factory=list, max_length=128)
    payload: dict[str, Any]

    @field_validator("required_capabilities")
    @classmethod
    def _validate_caps(cls, caps: list[str]) -> list[str]:
        for cap in caps:
            if not _CAP_RE.match(cap):
                raise ValueError(f"Invalid capability format: '{cap}'")
        return caps

    @model_validator(mode="after")
    def _validate_payload(self) -> "CreateJobRequest":
        where = find_credential(self.payload)
        if where:
            raise ValueError(f"job payloads must not contain credentials (found at {where})")
        # Every job type runs through the same executor, so every payload must be a JobSpec.
        JobSpec.model_validate(self.payload)
        return self


class CreateJobResponse(_Contract):
    job_id: UUID
    state: JobState
    created_at: datetime


class CreatePublishIntentRequest(_Contract):
    workspace_id: UUID
    platform: PublishPlatform
    destination_ref: str = Field(min_length=1, max_length=128)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _metadata_rules(self) -> "CreatePublishIntentRequest":
        unknown = sorted(set(self.metadata) - set(PUBLISH_METADATA_FIELDS))
        if unknown:
            raise ValueError(f"unknown metadata fields: {', '.join(unknown)}")
        where = find_credential(self.metadata)
        if where:
            raise ValueError(f"metadata must not contain credentials (found at {where})")
        return self


class PublishIntentResponse(_Contract):
    intent_id: UUID
    workspace_id: UUID
    clip_id: str
    platform: PublishPlatform
    destination_ref: str
    state: PublishState
    metadata_hash: str


class ClipApprovalRequest(_Contract):
    #: The exact intent being approved; a clip may have one per platform/destination.
    intent_id: UUID
    artifact_sha256: str = Field(pattern=SHA256_HEX_PATTERN)
    metadata_hash: str = Field(pattern=SHA256_HEX_PATTERN)


class ResolveIntentRequest(_Contract):
    """A human's answer for an intent whose outcome could not be determined automatically."""

    intent_id: UUID
    outcome: Literal[PublishState.PUBLISHED, PublishState.FAILED]
    provider_video_id: Optional[str] = Field(default=None, max_length=128)


class CancelIntentRequest(_Contract):
    """A reviewer rejects an intent before publishing starts."""

    intent_id: UUID


class ClipApprovalResponse(_Contract):
    intent_id: UUID
    clip_id: str
    approved: bool
    approved_by: UUID
    approved_at: datetime
