"""Pre-socket SSRF Firewall and secure HTTP transport (Invariant 3).

Blocks private, loopback, link-local, carrier-grade NAT, multicast and reserved IP ranges
before any socket is opened. Defends against DNS rebinding, redirect hops,
IPv4-mapped IPv6 literals, and alternative integer/hex IP encodings.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
from typing import Any, List
from urllib.parse import urlparse

import httpx

logger = logging.getLogger("ytc.edge.ssrf")

BLOCKED_NETWORKS = [
    ipaddress.ip_network("0.0.0.0/8"),          # Current network
    ipaddress.ip_network("10.0.0.0/8"),         # RFC 1918 Private
    ipaddress.ip_network("100.64.0.0/10"),      # Carrier-Grade NAT
    ipaddress.ip_network("127.0.0.0/8"),        # Loopback
    ipaddress.ip_network("169.254.0.0/16"),     # Link-Local / Cloud Metadata
    ipaddress.ip_network("172.16.0.0/12"),      # RFC 1918 Private
    ipaddress.ip_network("192.0.0.0/24"),       # IETF Protocol Assignments
    ipaddress.ip_network("192.0.2.0/24"),       # TEST-NET-1
    ipaddress.ip_network("192.168.0.0/16"),     # RFC 1918 Private
    ipaddress.ip_network("198.18.0.0/15"),      # Network benchmark tests
    ipaddress.ip_network("198.51.100.0/24"),    # TEST-NET-2
    ipaddress.ip_network("203.0.113.0/24"),     # TEST-NET-3
    ipaddress.ip_network("224.0.0.0/4"),        # Multicast
    ipaddress.ip_network("240.0.0.0/4"),        # Reserved / Future use
    ipaddress.ip_network("255.255.255.255/32"), # Broadcast
    # Specific cloud metadata endpoints
    ipaddress.ip_network("169.254.169.254/32"), # AWS / GCP / Azure IMDS
    ipaddress.ip_network("100.100.100.200/32"), # Alibaba Cloud IMDS
    # IPv6
    ipaddress.ip_network("::1/128"),            # Loopback
    ipaddress.ip_network("::/128"),             # Unspecified
    ipaddress.ip_network("::/96"),              # IPv4-compatible IPv6 (deprecated)
    ipaddress.ip_network("::ffff:0:0/96"),      # IPv4-mapped IPv6
    ipaddress.ip_network("64:ff9b::/96"),       # NAT64 prefix (RFC 6052)
    ipaddress.ip_network("2001::/32"),          # Teredo tunneling (RFC 4380)
    ipaddress.ip_network("2002::/16"),          # 6to4 transition (RFC 3056)
    ipaddress.ip_network("fc00::/7"),           # Unique Local (ULA)
    ipaddress.ip_network("fe80::/10"),          # Link-Local Unicast
    ipaddress.ip_network("ff00::/8"),           # Multicast
    ipaddress.ip_network("2001:db8::/32"),      # Documentation
]


class SSRFError(ValueError):
    """Raised when an ingestion URL resolves to a prohibited internal IP address."""


def parse_ip(address_str: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Parse an IP literal, unwrapping IPv4-mapped, 6to4, NAT64 and Teredo embedded IPv4s."""
    ip = ipaddress.ip_address(address_str)
    # Check for IPv4-mapped IPv6 (::ffff:192.0.2.128)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped:
            return ip.ipv4_mapped
        # Unpack 6to4 (2002::/16): bits 16..48 represent an embedded IPv4 address
        if ip in ipaddress.ip_network("2002::/16"):
            v4_int = (int(ip) >> 80) & 0xFFFFFFFF
            v4 = ipaddress.IPv4Address(v4_int)
            if is_ip_blocked(v4):
                return v4
        # Unpack NAT64 (64:ff9b::/96): last 32 bits represent an embedded IPv4 address
        if ip in ipaddress.ip_network("64:ff9b::/96"):
            v4_int = int(ip) & 0xFFFFFFFF
            v4 = ipaddress.IPv4Address(v4_int)
            if is_ip_blocked(v4):
                return v4
        # Unpack Teredo (2001::/32): last 32 bits XORed with 0xFFFFFFFF
        if ip in ipaddress.ip_network("2001::/32"):
            v4_int = (int(ip) & 0xFFFFFFFF) ^ 0xFFFFFFFF
            v4 = ipaddress.IPv4Address(v4_int)
            if is_ip_blocked(v4):
                return v4
    return ip


def is_ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Check if an IP address belongs to any prohibited network range or RFC classification."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local:  # fec0::/10, deprecated
        return True
    if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
        return True
    for network in BLOCKED_NETWORKS:
        if ip in network:
            return True
    return False


def validate_ip_address(address_str: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address:
    """Validate a parsed IP string; raises SSRFError if blocked."""
    ip = parse_ip(address_str)
    if is_ip_blocked(ip):
        raise SSRFError(f"Prohibited IP address: {ip} is within a forbidden network range")
    return ip


def resolve_and_validate_host(hostname: str) -> List[str]:
    """Resolve a hostname via DNS and ensure every resolved IP is permitted.
    
    Returns a list of validated IP strings.
    """
    # Check if hostname itself is an IP literal (including integer or hex format)
    try:
        # Check standard format
        ip = parse_ip(hostname)
        if is_ip_blocked(ip):
            raise SSRFError(f"Prohibited destination IP: {ip}")
        return [str(ip)]
    except (ValueError, ipaddress.AddressValueError) as exc:
        if isinstance(exc, SSRFError):
            raise

    # Check decimal integer encoding (e.g., 2130706433 for 127.0.0.1)
    if hostname.isdigit():
        try:
            ip = ipaddress.IPv4Address(int(hostname))
            if is_ip_blocked(ip):
                raise SSRFError(f"Prohibited decimal IP literal: {ip}")
            return [str(ip)]
        except (ValueError, ipaddress.AddressValueError) as exc:
            if isinstance(exc, SSRFError):
                raise

    # Check hex integer encoding (e.g., 0x7f000001 for 127.0.0.1)
    if hostname.lower().startswith("0x"):
        try:
            ip = ipaddress.IPv4Address(int(hostname, 16))
            if is_ip_blocked(ip):
                raise SSRFError(f"Prohibited hex IP literal: {ip}")
            return [str(ip)]
        except (ValueError, ipaddress.AddressValueError) as exc:
            if isinstance(exc, SSRFError):
                raise

    # Resolve via socket.getaddrinfo
    try:
        addrinfo = socket.getaddrinfo(hostname, None, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise SSRFError(f"Failed to resolve hostname '{hostname}': {exc}") from exc

    resolved_ips: List[str] = []
    for family, socktype, proto, canonname, sockaddr in addrinfo:
        ip_str = sockaddr[0]
        ip = parse_ip(ip_str)
        if is_ip_blocked(ip):
            raise SSRFError(f"Hostname '{hostname}' resolved to prohibited address: {ip}")
        resolved_ips.append(str(ip))

    if not resolved_ips:
        raise SSRFError(f"No IP addresses found for hostname '{hostname}'")

    return resolved_ips


def validate_url(url: str) -> str:
    """Parse and validate a full URL against SSRF rules before any connection is made."""
    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https"):
        raise SSRFError(f"Unsupported URI scheme: '{parsed.scheme}'. Only HTTP and HTTPS are permitted.")

    hostname = parsed.hostname
    if not hostname:
        raise SSRFError("Ingestion URL must contain a valid host name")

    resolve_and_validate_host(hostname)
    return url


def validate_ytdlp_url(url: str) -> str:
    """Validate media URL prior to passing to yt-dlp: https, default port, no userinfo."""
    parsed = urlparse(url)
    if parsed.scheme.lower() != "https" or parsed.port not in (None, 443) or "@" in parsed.netloc:
        raise SSRFError("platform URLs must be plain https URLs")
    return validate_url(url)


class SSRFSafeTransport(httpx.AsyncHTTPTransport):
    """Custom HTTPX transport enforcing pre-socket IP validation on every request and redirect."""

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        parsed = urlparse(url_str)
        hostname = parsed.hostname
        if not hostname:
            raise SSRFError("Request URL has no hostname")

        # Resolve and validate IPs to prevent TOCTOU and DNS rebinding
        # DNS is blocking: never stall the event loop (lease renewals run on it).
        valid_ips = await asyncio.to_thread(resolve_and_validate_host, hostname)
        chosen_ip = valid_ips[0]

        # Ensure socket connects directly to validated IP to defend against DNS rebinding
        original_host = hostname
        port_suffix = f":{parsed.port}" if parsed.port and parsed.port not in (80, 443) else ""
        if "host" not in request.headers:
            request.headers["host"] = f"{original_host}{port_suffix}"

        # If hostname is not already an IP, rewrite request destination to validated IP
        try:
            parse_ip(hostname)
            is_literal = True
        except Exception:
            is_literal = False

        if not is_literal:
            # Set SNI extension for TLS if HTTPS
            if parsed.scheme.lower() == "https":
                request.extensions["sni_hostname"] = original_host
            # Format IP for URL (bracket IPv6)
            ip_for_url = f"[{chosen_ip}]" if ":" in chosen_ip else chosen_ip
            new_url = request.url.copy_with(host=ip_for_url)
            request.url = new_url

        response = await super().handle_async_request(request)
        return response


def create_safe_client(**kwargs: Any) -> httpx.AsyncClient:
    """Create an httpx.AsyncClient with SSRF pre-socket firewall and redirect hooks."""
    transport = SSRFSafeTransport(verify=True)

    async def on_response(response: httpx.Response) -> None:
        if response.is_redirect:
            location = response.headers.get("location")
            if location:
                # Resolve relative redirect URLs against the base URL
                redirect_url = str(response.url.join(location))
                await asyncio.to_thread(validate_url, redirect_url)

    client = httpx.AsyncClient(
        transport=transport,
        event_hooks={"response": [on_response]},
        follow_redirects=True,
        **kwargs,
    )
    return client
