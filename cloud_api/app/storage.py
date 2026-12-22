"""Minimal Supabase Storage client: issues signed *upload* URLs for 720p micro-proxies.

The Render API never receives media bytes (Invariant 10); the edge worker PUTs
the proxy straight to Supabase Storage using the short-lived signed URL.
"""

from __future__ import annotations

from typing import Optional
from urllib.parse import quote

import httpx


class StorageError(RuntimeError):
    """Storage call failed. Messages never include keys or signed URLs."""


class SupabaseStorage:
    def __init__(
        self,
        supabase_url: str,
        service_role_key: str,
        *,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._base = supabase_url.rstrip("/") + "/storage/v1"
        self._key = service_role_key
        self._client = httpx.AsyncClient(
            timeout=timeout_seconds,
            transport=transport,
            follow_redirects=False,
            headers={"apikey": service_role_key, "Authorization": f"Bearer {service_role_key}"},
        )

    async def create_signed_upload_url(self, bucket: str, object_path: str) -> str:
        url = f"{self._base}/object/upload/sign/{quote(bucket, safe='')}/{quote(object_path, safe='/')}"
        try:
            response = await self._client.post(url, json={}, headers={"x-upsert": "false"})
        except httpx.HTTPError as exc:
            raise StorageError(f"storage request failed: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise StorageError(f"storage rejected signed upload request (HTTP {response.status_code})")
        try:
            signed = response.json()["url"]
        except (ValueError, KeyError, TypeError):
            raise StorageError("storage returned an unexpected signed upload payload") from None
        if not isinstance(signed, str) or not signed:
            raise StorageError("storage returned an empty signed upload URL")
        if signed.startswith("http://") or signed.startswith("https://"):
            return signed
        return self._base + (signed if signed.startswith("/") else "/" + signed)

    async def create_signed_download_url(self, bucket: str, object_path: str, expires_in: int = 600) -> str:
        """Short-lived read URL so a reviewer's browser can play a preview without storage keys."""
        url = f"{self._base}/object/sign/{quote(bucket, safe='')}/{quote(object_path, safe='/')}"
        try:
            response = await self._client.post(url, json={"expiresIn": int(expires_in)})
        except httpx.HTTPError as exc:
            raise StorageError(f"storage request failed: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise StorageError(f"storage rejected signed download request (HTTP {response.status_code})")
        try:
            body = response.json()
            signed = body.get("signedURL") or body.get("signedUrl")
        except (ValueError, AttributeError):
            raise StorageError("storage returned an unexpected signed download payload") from None
        if not isinstance(signed, str) or not signed:
            raise StorageError("storage returned an empty signed download URL")
        if signed.startswith("http://") or signed.startswith("https://"):
            return signed
        return self._base + (signed if signed.startswith("/") else "/" + signed)

    async def object_size(self, bucket: str, object_path: str) -> Optional[int]:
        """Size in bytes of a stored object, or ``None`` when it does not exist."""
        url = f"{self._base}/object/info/{quote(bucket, safe='')}/{quote(object_path, safe='/')}"
        try:
            response = await self._client.get(url)
        except httpx.HTTPError as exc:
            raise StorageError(f"storage request failed: {type(exc).__name__}") from None
        # Supabase answers 400 with a not_found body for missing objects on some versions.
        if response.status_code == 404 or (response.status_code == 400 and "not" in response.text.lower()):
            return None
        if response.status_code != 200:
            raise StorageError(f"storage rejected object lookup (HTTP {response.status_code})")
        try:
            body = response.json()
            size = body.get("size")
            if size is None:
                size = (body.get("metadata") or {}).get("size")
            return int(size)
        except (ValueError, TypeError, AttributeError):
            raise StorageError("storage returned unexpected object info") from None

    async def delete_objects(self, bucket: str, object_paths: list[str]) -> None:
        """Delete objects. Already-missing objects are not an error."""
        url = f"{self._base}/object/{quote(bucket, safe='')}"
        try:
            response = await self._client.request("DELETE", url, json={"prefixes": object_paths})
        except httpx.HTTPError as exc:
            raise StorageError(f"storage request failed: {type(exc).__name__}") from None
        if response.status_code not in (200, 204):
            raise StorageError(f"storage rejected deletion (HTTP {response.status_code})")

    async def aclose(self) -> None:
        await self._client.aclose()
