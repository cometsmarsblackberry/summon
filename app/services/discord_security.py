"""Cryptographic verification, throttling, and text safety helpers for Discord."""

from __future__ import annotations

import re
import time
from collections import deque

from nacl.exceptions import BadSignatureError
from nacl.signing import VerifyKey

ALLOWED_MENTIONS_NONE = {"parse": []}

_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX_128_RE = re.compile(r"^[0-9a-fA-F]{128}$")
_TIMESTAMP_RE = re.compile(r"^[1-9][0-9]{0,11}$")
_SNOWFLAKE_RE = re.compile(r"^[0-9]{17,20}$")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x1f\x7f]")
_MARKDOWN_ESCAPE_RE = re.compile(r"([\\*_~`|<>@\[\]()>#-])")


def is_valid_snowflake(value: object) -> bool:
    """Return True if value is a Discord snowflake string."""
    return isinstance(value, str) and bool(_SNOWFLAKE_RE.fullmatch(value))


def verify_discord_signature(
    raw_body: bytes,
    signature_hex: str | None,
    timestamp: str | None,
    public_key_hex: str,
    *,
    now: float | None = None,
    max_age_seconds: int = 300,
) -> bool:
    """Verify Discord's Ed25519 request signature and timestamp freshness."""
    if not signature_hex or not timestamp or not public_key_hex:
        return False
    if not _HEX_64_RE.fullmatch(public_key_hex):
        return False
    if not _HEX_128_RE.fullmatch(signature_hex):
        return False
    if not _TIMESTAMP_RE.fullmatch(timestamp):
        return False

    try:
        ts = int(timestamp, 10)
    except ValueError:
        return False
    current = time.time() if now is None else now
    if abs(current - ts) > max_age_seconds:
        return False

    try:
        verify_key = VerifyKey(bytes.fromhex(public_key_hex))
        verify_key.verify(timestamp.encode("ascii") + raw_body, bytes.fromhex(signature_hex))
        return True
    except (BadSignatureError, ValueError, TypeError):
        return False


def sanitize_discord_text(text: str | None, *, max_length: int = 120) -> str:
    """Strip control characters and collapse whitespace for safe display."""
    if not text:
        return ""
    cleaned = _CONTROL_CHARS_RE.sub("", str(text))
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:max_length]


def escape_discord_markdown(text: str | None, *, max_length: int = 120) -> str:
    """Escape Discord markdown, mentions, and angle-bracket syntax."""
    cleaned = sanitize_discord_text(text, max_length=max_length)
    return _MARKDOWN_ESCAPE_RE.sub(r"\\\1", cleaned)


def discord_timestamp(unix_seconds: int, style: str = "t") -> str:
    """Format a localized Discord timestamp token."""
    return f"<t:{int(unix_seconds)}:{style}>"


class DiscordRateLimiter:
    """Bounded in-memory sliding-window throttle keyed by (scope, id)."""

    def __init__(self, *, max_keys: int = 10_000) -> None:
        self._max_keys = max_keys
        self._buckets: dict[str, deque[float]] = {}
        self._last_prune: float = 0.0

    def _prune(self, now: float, max_window: float) -> None:
        cutoff = now - max_window
        expired = [k for k, dq in self._buckets.items() if not dq or dq[-1] < cutoff]
        for key in expired:
            self._buckets.pop(key, None)
        self._last_prune = now

    def allow(
        self,
        key: str,
        *,
        limit: int,
        window_seconds: float,
        now: float | None = None,
    ) -> bool:
        """Return True and record the hit if within quota; False if throttled."""
        current = time.monotonic() if now is None else now
        if current - self._last_prune >= 60.0 or len(self._buckets) >= self._max_keys:
            self._prune(current, max(window_seconds, 60.0))

        dq = self._buckets.get(key)
        if dq is None:
            if len(self._buckets) >= self._max_keys:
                return False
            dq = deque()
            self._buckets[key] = dq

        cutoff = current - window_seconds
        while dq and dq[0] <= cutoff:
            dq.popleft()
        if len(dq) >= limit:
            return False
        dq.append(current)
        return True

    def clear(self) -> None:
        self._buckets.clear()
        self._last_prune = 0.0
