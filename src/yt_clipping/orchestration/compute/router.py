"""
Compute Provider Router & Factory.
Resolves the active ComputeProvider based on CLI flags, environment variables, and defaults.
"""

from __future__ import annotations
import os
import logging
from typing import Optional, Any

from .base import ComputeProvider
from .local import LocalComputeProvider
from .remote import RemoteComputeProvider

logger = logging.getLogger(__name__)

SUPPORTED_PROVIDERS = {"local", "remote"}


def resolve_provider_name(explicit_choice: Optional[str] = None) -> str:
    """
    Resolves compute provider name with strict precedence:
    1. Explicit CLI argument (--compute)
    2. Environment variable (COMPUTE_PROVIDER)
    3. Default ("local")
    """
    if explicit_choice is not None and explicit_choice.strip():
        chosen = explicit_choice.strip().lower()
        if chosen not in SUPPORTED_PROVIDERS:
            raise ValueError(
                f"Unsupported compute provider '{explicit_choice}'. "
                f"Supported options: {sorted(list(SUPPORTED_PROVIDERS))}"
            )
        return chosen

    env_choice = os.environ.get("COMPUTE_PROVIDER", "").strip().lower()
    if env_choice:
        if env_choice not in SUPPORTED_PROVIDERS:
            logger.warning(
                f"Invalid COMPUTE_PROVIDER env value '{env_choice}'. Falling back to 'local'."
            )
            return "local"
        return env_choice

    return "local"


def get_compute_provider(
    provider_type: Optional[str] = None,
    renderer: Optional[Any] = None,
    local_renderer: Optional[Any] = None,
    endpoint_url: Optional[str] = None,
    api_key: Optional[str] = None,
    timeout_seconds: float = 300.0,
    **kwargs: Any,
) -> ComputeProvider:
    """
    Instantiates and returns the configured ComputeProvider.
    """
    resolved_name = resolve_provider_name(provider_type)

    if resolved_name == "remote":
        return RemoteComputeProvider(
            endpoint_url=endpoint_url,
            api_key=api_key,
            timeout_seconds=timeout_seconds,
        )

    return LocalComputeProvider(renderer=renderer or local_renderer)
