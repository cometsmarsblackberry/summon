"""MGE duel logs uploaded by the MGE Logs plugin.

Game servers with MGE Logs upload each finished MGE duel to the MGE log site
set by MGE_LOGS_URL (https://github.com/cometsmarsblackberry/summon-logs) and
report the link it returns. This module checks those links and reads the
site's summary of each duel, so the reservation page can name it.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlparse

import httpx

from app.config import get_settings

logger = logging.getLogger(__name__)

SUMMARY_TIMEOUT_SECONDS = 3.0
MAX_TITLE_LENGTH = 200
_LOG_ID_RE = r"/([1-9][0-9]{0,9})"


def mge_logs_base_url() -> str:
    """The MGE log site's base URL without a trailing slash, or "" when unset."""
    return get_settings().mge_logs_url.strip().rstrip("/")


def mge_logs_configured() -> bool:
    settings = get_settings()
    return bool(mge_logs_base_url() and settings.mge_logs_apikey.strip())


def mge_logs_upload_url() -> str:
    """Where game servers upload duel logs, or "" when MGE logs are not set up."""
    if not mge_logs_configured():
        return ""
    return f"{mge_logs_base_url()}/api/v1/logs/upload"


def mge_logs_site_label() -> str:
    """How the UI names the site: its host, plus its path when it has one.

    "https://logs.example.com" -> "logs.example.com" and
    "https://example.com/logs/" -> "example.com/logs", so a site under a path
    isn't mistaken for the main site on that host.
    """
    site = urlparse(mge_logs_base_url())
    return site.netloc + site.path


def mge_log_url(log_id: int) -> str:
    return f"{mge_logs_base_url()}/{log_id}"


def parse_mge_log_url(url: str) -> int | None:
    """Return the log ID of a link to a log on the configured site, else None.

    The Summon plugin rewrites http:// links to https://, so https is always
    accepted; the site's own scheme is accepted too for local setups.
    """
    base = mge_logs_base_url()
    if not base:
        return None
    site = urlparse(base)
    link = urlparse((url or "").strip())
    if link.scheme not in ("https", site.scheme):
        return None
    if not link.netloc or link.netloc.lower() != site.netloc.lower():
        return None
    if link.params or link.query or link.fragment:
        return None
    match = re.fullmatch(re.escape(site.path.rstrip("/")) + _LOG_ID_RE, link.path)
    return int(match.group(1)) if match else None


def clean_arena_name(arena: str | None) -> str | None:
    """"Badlands Middle 4 [1v1 MGE]" -> "Badlands Middle", as the log site shows it."""
    if not arena:
        return None
    cleaned = re.sub(r"\s*\[[^\]]*\]\s*", " ", arena)
    cleaned = re.sub(r"\s+\d+\s*$", "", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or None


def _side(players: list[dict], fallback_team: str) -> tuple[str, int] | None:
    if not players:
        return None
    names = " & ".join(str(p.get("name") or "?") for p in players)
    score = max(int(p.get("score") or 0) for p in players)
    return names or fallback_team, score


def duel_title(summary: dict) -> str | None:
    """A one-line description such as "Alice 20–15 Bob · Badlands Middle"."""
    players = summary.get("players")
    if not isinstance(players, list) or not players:
        return None
    players = [p for p in players if isinstance(p, dict)]

    winners = [p for p in players if p.get("won")]
    losers = [p for p in players if not p.get("won")]
    if summary.get("aborted") or not winners or not losers:
        winners = [p for p in players if p.get("team") == "Red"]
        losers = [p for p in players if p.get("team") == "Blue"]

    left = _side(winners, "RED")
    right = _side(losers, "BLU")
    if not left or not right:
        return None

    title = f"{left[0]} {left[1]}–{right[1]} {right[0]}"
    arena = clean_arena_name(summary.get("arena") if isinstance(summary.get("arena"), str) else None)
    if arena:
        title += f" · {arena}"
    # Player names come from the game; drop control characters.
    title = re.sub(r"[\x00-\x1f\x7f]", "", title)
    return title[:MAX_TITLE_LENGTH]


async def fetch_duel_title(log_id: int) -> str | None:
    """Read a log's summary from the site and describe the duel, or None."""
    url = f"{mge_logs_base_url()}/api/v1/logs/{log_id}"
    try:
        async with httpx.AsyncClient(timeout=SUMMARY_TIMEOUT_SECONDS) as client:
            response = await client.get(url, headers={"Accept": "application/json"})
        if response.status_code != 200:
            logger.warning("MGE log summary %s returned HTTP %s", url, response.status_code)
            return None
        summary = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        logger.warning("Could not read MGE log summary %s: %s", url, exc)
        return None
    if not isinstance(summary, dict):
        return None
    return duel_title(summary)
