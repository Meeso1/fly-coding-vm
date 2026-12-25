"""Mint GitHub App installation tokens scoped to a single repository.

The token is requested with the `repositories` parameter of the
access_tokens endpoint, so GitHub itself enforces the repo boundary.
Requested permissions are intersected with the permissions actually granted
to the installation (returned by GET /repos/{repo}/installation): GitHub
rejects (HTTP 422) any requested permission the installation does not grant
at >= the requested level, so a minimal `contents: write` + `metadata: read`
installation works without a `pull_requests` grant. Tokens expire after 1 hour.

``get_or_mint_token(repo)`` returns a stored token from the shared state DB
(``tokens`` table) while it is unexpired and otherwise mints and stores a fresh
one. The old single ``/data/state/gh_token`` file is not used: it was global,
so parallel workers on different repos overwrote each other.
"""

from __future__ import annotations

import base64
import json
import os
import time
from datetime import datetime

import httpx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.hashes import SHA256

from shared import SqliteStore

API = "https://api.github.com"
API_VERSION = "2022-11-28"

DEFAULT_PERMISSIONS = {
    "contents": "write",
    "metadata": "read",
    "pull_requests": "write",
}

# GitHub installation tokens live 1 hour; a stored one is reused only while
# at least this much of its lifetime remains, so it cannot expire mid-clone.
TOKEN_LIFETIME_S = 3600
TOKEN_MARGIN_S = 60

_LEVELS = {"read": 0, "write": 1, "admin": 2}


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def intersect_permissions(
    requested: dict[str, str], granted: dict[str, str]
) -> dict[str, str]:
    """Clamp ``requested`` permissions to those granted to the installation.

    Keys absent from ``granted`` are dropped; a requested level higher than the
    granted level is downgraded. GitHub returns HTTP 422 ("The permissions
    requested are not granted to this installation") for anything wider, so an
    installation that grants only ``contents: write`` + ``metadata: read`` must
    not be asked for ``pull_requests``.
    """
    out: dict[str, str] = {}
    for key, want in requested.items():
        have = granted.get(key)
        if have is None:
            continue
        out[key] = want if _LEVELS.get(want, 0) <= _LEVELS.get(have, 0) else have
    return out


def make_jwt(app_id: str, private_key_pem: str, *, lifetime_s: int = 540) -> str:
    """Sign a GitHub App JWT (RS256). Max allowed lifetime is 10 minutes."""
    key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    payload = _b64url(
        json.dumps({"iat": now - 60, "exp": now + lifetime_s, "iss": app_id}).encode()
    )
    signature = key.sign(f"{header}.{payload}".encode(), padding.PKCS1v15(), SHA256())
    return f"{header}.{payload}.{_b64url(signature)}"


def _env(name: str) -> str:
    """A required GitHub App secret from the environment, with a clear error."""
    value = os.environ.get(name, "")
    if not value:
        raise RuntimeError(f"{name} is not set")
    return value


def _expires_at(value: object, *, fallback: float) -> float:
    """Epoch seconds of GitHub's ISO-8601 ``expires_at`` (e.g. ...Z), or ``fallback``."""
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return fallback


def mint_token_with_expiry(
    repo: str,
    *,
    app_id: str | None = None,
    private_key: str | None = None,
    permissions: dict | None = None,
) -> tuple[str, float]:
    """``(token, expires_at)``: a 1h installation access token for owner/repo only."""
    app_id = app_id or _env("GITHUB_APP_ID")
    private_key = private_key or _env("GITHUB_APP_PRIVATE_KEY")
    repo_name = repo.split("/", 1)[1]
    wanted = DEFAULT_PERMISSIONS if permissions is None else permissions

    jwt = make_jwt(app_id, private_key)
    headers = {
        "Authorization": f"Bearer {jwt}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": API_VERSION,
    }
    with httpx.Client(timeout=30) as client:
        resp = client.get(f"{API}/repos/{repo}/installation", headers=headers)
        resp.raise_for_status()
        installation = resp.json()
        installation_id = installation["id"]
        granted = installation.get("permissions") or {}
        perms = intersect_permissions(wanted, granted)

        payload = {"repositories": [repo_name]}
        if perms:
            payload["permissions"] = perms
        resp = client.post(
            f"{API}/app/installations/{installation_id}/access_tokens",
            headers={**headers, "Content-Type": "application/json"},
            json=payload,
        )
        resp.raise_for_status()
        data = resp.json()
        # sanity: never hand out a token wider than requested
        assert data.get("repository_selection") in ("selected", None), data
        expires_at = _expires_at(data.get("expires_at"), fallback=time.time() + TOKEN_LIFETIME_S)
        return data["token"], expires_at


def mint_token(
    repo: str,
    *,
    app_id: str | None = None,
    private_key: str | None = None,
    permissions: dict | None = None,
) -> str:
    """Return a 1h installation access token (ghs_...) for owner/repo only."""
    token, _ = mint_token_with_expiry(
        repo, app_id=app_id, private_key=private_key, permissions=permissions
    )
    return token


def get_or_mint_token(
    repo: str,
    *,
    store: SqliteStore | None = None,
    now: float | None = None,
) -> str:
    """A usable repo-scoped token: the stored one while unexpired, else a fresh mint.

    The result (and its GitHub ``expires_at``) is persisted in the shared
    ``tokens`` table, so a later call — or the worker's ``vm-tools token`` —
    reuses it until shortly before it expires.
    """
    store = store or SqliteStore()
    now = time.time() if now is None else now
    row = store.get_token(repo)
    if row is not None and float(row.get("expires_at") or 0) > now + TOKEN_MARGIN_S:
        token = row.get("token")
        if token:
            return str(token)
    token, expires_at = mint_token_with_expiry(repo)
    store.set_token(repo, token, expires_at)
    return token
