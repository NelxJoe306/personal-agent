from __future__ import annotations

import hmac
import secrets
from collections.abc import Sequence

LOOPBACK_HOSTS: frozenset[str] = frozenset({"127.0.0.1", "localhost", "::1"})

DEFAULT_ALLOWED_ORIGINS: tuple[str, ...] = (
    "http://127.0.0.1:3000",
    "http://localhost:3000",
    "app://personal-agent",
)


def generate_server_token() -> str:
    """Generate a cryptographically random 256-bit one-time Bearer token for local IPC."""
    return secrets.token_urlsafe(32)


def validate_loopback_host(host: str, *, allow_non_loopback: bool = False) -> str:
    clean = host.strip().lower()
    if not clean:
        return "127.0.0.1"
    if not allow_non_loopback and clean not in LOOPBACK_HOSTS:
        raise ValueError(
            f"Refused non-loopback bind host '{host}'; M6 local server only binds to 127.0.0.1 / localhost / ::1."
        )
    return clean


def verify_bearer_header(authorization: str | None, expected_token: str) -> bool:
    """Constant-time Bearer token check; rejects empty/missing tokens or wrong scheme."""
    if not authorization or not expected_token:
        return False
    scheme, _, candidate = authorization.strip().partition(" ")
    if scheme.lower() != "bearer":
        return False
    token = candidate.strip()
    if not token:
        return False
    return hmac.compare_digest(token.encode("utf-8"), expected_token.encode("utf-8"))


def is_allowed_host_header(
    host_header: str | None,
    *,
    client_host: str | None = None,
    allow_testclient_host: bool = False,
) -> bool:
    """Reject DNS-rebinding Host headers; only allow loopback hosts (plus in-process TestClient when enabled)."""
    raw = (host_header or "").strip().lower()
    if not raw:
        return True
    if raw.startswith("["):
        host_only = raw.partition("]")[0].lstrip("[")
    else:
        host_only = raw.partition(":")[0]
    if host_only in LOOPBACK_HOSTS:
        return True
    if allow_testclient_host and host_only == "testserver" and (client_host or "").lower() == "testclient":
        return True
    return False


def normalize_allowed_origins(origins: Sequence[str] | None) -> tuple[str, ...]:
    if not origins:
        return DEFAULT_ALLOWED_ORIGINS
    cleaned: list[str] = []
    for raw in origins:
        val = raw.strip().rstrip("/")
        if not val or val == "*":
            # Never allow wildcard CORS on an authenticated local agent API
            continue
        if val not in cleaned:
            cleaned.append(val)
    return tuple(cleaned) or DEFAULT_ALLOWED_ORIGINS
