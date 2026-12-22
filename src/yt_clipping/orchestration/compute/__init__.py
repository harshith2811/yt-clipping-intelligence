"""
Pluggable Compute Architecture Package.
Exposes ComputeProvider, LocalComputeProvider, RemoteComputeProvider, and get_compute_provider.
"""

from .base import ComputeProvider, RenderResult, HealthStatus
from .local import LocalComputeProvider
from .remote import RemoteComputeProvider
from .router import get_compute_provider, resolve_provider_name, SUPPORTED_PROVIDERS

__all__ = [
    "ComputeProvider",
    "RenderResult",
    "HealthStatus",
    "LocalComputeProvider",
    "RemoteComputeProvider",
    "get_compute_provider",
    "resolve_provider_name",
    "SUPPORTED_PROVIDERS",
]
