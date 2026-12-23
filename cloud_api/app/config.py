"""Fail-closed runtime configuration for the cloud control plane."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Mapping, Optional
from urllib.parse import urlparse


class ConfigurationError(RuntimeError):
    """Raised at startup when required configuration is missing or unsafe."""


def _int(env: Mapping[str, str], name: str, default: int, lo: int, hi: int) -> int:
    raw = env.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigurationError(f"{name} must be an integer") from exc
    if not lo <= value <= hi:
        raise ConfigurationError(f"{name} must be between {lo} and {hi}")
    return value


def _optional(env: Mapping[str, str], name: str) -> Optional[str]:
    value = env.get(name, "").strip()
    return value or None


@dataclass(frozen=True)
class Settings:
    database_url: str
    pairing_pepper: bytes
    public_api_base_url: str
    environment: str = "production"
    supabase_url: Optional[str] = None
    supabase_service_role_key: Optional[str] = field(default=None, repr=False)
    supabase_jwt_secret: Optional[str] = field(default=None, repr=False)
    #: Public anon/publishable key; the Realtime gateway requires it on the socket URL.
    supabase_anon_key: Optional[str] = None
    supabase_jwt_audience: str = "authenticated"
    cors_allowed_origins: tuple[str, ...] = ()
    trusted_proxy_hops: int = 0
    db_pool_min: int = 1
    db_pool_max: int = 3
    db_statement_cache_size: int = 0
    lease_ttl_seconds: int = 120
    pairing_ttl_seconds: int = 900
    max_open_pairing_sessions: int = 5
    realtime_token_ttl_seconds: int = 3600
    max_clock_skew_seconds: int = 300
    preview_bucket: str = "previews"
    #: Installer payload (wheels + lock), built into the image by Dockerfile.cloud.
    dist_dir: str = "/app/dist"
    housekeeping_interval_seconds: int = 6 * 3600

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def storage_configured(self) -> bool:
        return bool(self.supabase_url and self.supabase_service_role_key)

    @property
    def realtime_configured(self) -> bool:
        return bool(self.supabase_url and self.supabase_jwt_secret and self.supabase_anon_key)

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        missing = [name for name in ("DATABASE_URL", "PAIRING_CODE_PEPPER", "PUBLIC_API_BASE_URL") if not env.get(name)]
        if missing:
            raise ConfigurationError(f"missing required environment variables: {', '.join(missing)}")

        pepper = env["PAIRING_CODE_PEPPER"].encode("utf-8")
        if len(pepper) < 32:
            raise ConfigurationError("PAIRING_CODE_PEPPER must be at least 32 bytes of random material")

        environment = env.get("ENVIRONMENT", "production").strip().lower()
        base_url = env["PUBLIC_API_BASE_URL"].rstrip("/")
        supabase_url = _optional(env, "SUPABASE_URL")
        if environment == "production":
            for name, url in (("PUBLIC_API_BASE_URL", base_url), ("SUPABASE_URL", supabase_url)):
                if url and urlparse(url).scheme != "https":
                    raise ConfigurationError(f"{name} must use https in production")

        origins = tuple(o.strip().rstrip("/") for o in env.get("CORS_ALLOWED_ORIGINS", "").split(",") if o.strip())
        if "*" in origins:
            raise ConfigurationError("CORS_ALLOWED_ORIGINS must list explicit origins, not '*'")

        jwt_secret = _optional(env, "SUPABASE_JWT_SECRET")
        if jwt_secret is not None and len(jwt_secret) < 32:
            raise ConfigurationError("SUPABASE_JWT_SECRET is too short to be a real Supabase JWT secret")

        pool_min = _int(env, "DB_POOL_MIN", 1, 0, 10)
        pool_max = _int(env, "DB_POOL_MAX", 3, 1, 20)
        if pool_min > pool_max:
            raise ConfigurationError("DB_POOL_MIN cannot exceed DB_POOL_MAX")

        return cls(
            database_url=env["DATABASE_URL"],
            pairing_pepper=pepper,
            public_api_base_url=base_url,
            environment=environment,
            supabase_url=supabase_url.rstrip("/") if supabase_url else None,
            supabase_service_role_key=_optional(env, "SUPABASE_SERVICE_ROLE_KEY"),
            supabase_jwt_secret=jwt_secret,
            supabase_anon_key=_optional(env, "SUPABASE_ANON_KEY"),
            cors_allowed_origins=origins,
            trusted_proxy_hops=_int(env, "TRUSTED_PROXY_HOPS", 0, 0, 5),
            db_pool_min=pool_min,
            db_pool_max=pool_max,
            db_statement_cache_size=_int(env, "DB_STATEMENT_CACHE_SIZE", 0, 0, 1000),
            lease_ttl_seconds=_int(env, "LEASE_TTL_SECONDS", 120, 30, 900),
            pairing_ttl_seconds=_int(env, "PAIRING_TTL_SECONDS", 900, 60, 900),
            realtime_token_ttl_seconds=_int(env, "REALTIME_TOKEN_TTL_SECONDS", 3600, 300, 86400),
            max_clock_skew_seconds=_int(env, "MAX_CLOCK_SKEW_SECONDS", 300, 30, 900),
            dist_dir=env.get("YTC_DIST_DIR", "/app/dist").strip() or "/app/dist",
            preview_bucket=env.get("PREVIEW_BUCKET", "previews").strip() or "previews",
        )
