"""Signed, expiring media tokens for public filetrans downloads.

filetrans mode hands the whole recording to the ASR engine by URL, so the
audio must be reachable from the public internet (Tailscale Funnel etc.)
WITHOUT a login session. Instead of exposing anything, each material gets a
short-lived HMAC-SHA256 token over "<material_id>:<expiry>" signed with a
server-persistent secret; the token in the query string IS the credential.

The primitives live here (not in server.py) so they can be unit-tested
without importing the FastAPI app (which touches the real data dir).
"""
from __future__ import annotations

import hashlib
import hmac
import secrets
from pathlib import Path


def load_or_create_secret(secret_file: Path) -> bytes:
    """Load the server-persistent signing secret, creating it on first use.

    Persisted to disk so tokens survive restarts; rotated only if the file
    is deleted (which silently invalidates every outstanding URL).
    """
    try:
        data = secret_file.read_bytes()
        if len(data) >= 32:
            return data
    except OSError:
        pass
    data = secrets.token_bytes(32)
    secret_file.parent.mkdir(parents=True, exist_ok=True)
    secret_file.write_bytes(data)
    return data


def make_media_token(secret: bytes, mid: str, exp: int) -> str:
    """HMAC-SHA256 over f"{mid}:{exp}" with the persistent server secret."""
    msg = f"{mid}:{exp}".encode("utf-8")
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()


def verify_media_token(secret: bytes, mid: str, token: str, exp: int) -> bool:
    """Constant-time token check (wrong mid, wrong token both -> False)."""
    expected = make_media_token(secret, mid, exp)
    return hmac.compare_digest(str(token or ""), expected)
