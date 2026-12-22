"""Social access tokens, read only from the workstation's credential store.

A secret is either a bare access token, or JSON with a refresh token:
    {"refresh_token": "...", "client_id": "...", "client_secret": "..."}
The second form (Google) is exchanged for a short-lived access token on demand.
"""

from __future__ import annotations

import json
from typing import Any, Optional

import httpx

from .common import NotSentError

GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"


def secret_name(platform: str, destination_ref: str) -> list[str]:
    """Most specific first. The generic token is only valid for the 'default' destination."""
    names = [f"{platform}_token:{destination_ref}"]
    if destination_ref == "default":
        names.append(f"{platform}_token")
    return names


async def access_token(secrets: Any, platform: str, destination_ref: str,
                       client: Optional[httpx.AsyncClient] = None) -> Optional[str]:
    raw = next((value for name in secret_name(platform, destination_ref) if (value := secrets.get(name))), None)
    if raw is None:
        return None
    try:
        data = json.loads(raw)
    except ValueError:
        return raw
    if not isinstance(data, dict):
        return raw
    if "refresh_token" not in data:
        return data.get("access_token")
    own = client is None
    http = client or httpx.AsyncClient(timeout=30.0)
    try:
        resp = await http.post(GOOGLE_TOKEN_URL, data={
            "grant_type": "refresh_token", "refresh_token": data["refresh_token"],
            "client_id": data.get("client_id", ""), "client_secret": data.get("client_secret", "")})
    except httpx.HTTPError as exc:
        raise NotSentError(f"token refresh failed: {type(exc).__name__}", retryable=True) from exc
    finally:
        if own:
            await http.aclose()
    if resp.status_code != 200:
        raise NotSentError(f"token refresh was refused (HTTP {resp.status_code}); reconnect the account",
                           retryable=resp.status_code >= 500)
    return resp.json().get("access_token")
