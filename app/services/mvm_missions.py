"""Private storage, rate limiting, and desired-state tracking for custom MvM missions."""

from __future__ import annotations

import logging
import os
import re
import secrets
import shutil
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import func, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.models.mvm_mission import MvMMissionRevision
from app.models.reservation import Reservation


logger = logging.getLogger(__name__)

REVISION_ID_RE = re.compile(r"^[0-9a-f]{16}$")
STAGED_POPFILE_RE = re.compile(r"_summon_([0-9a-f]{16})$")
ACTION_COOLDOWN_SECONDS = 10.0
MAX_MISSIONS_PER_RESERVATION = 10


@dataclass
class DesiredMissionState:
    seq: int = 0
    action: str | None = None  # "load" | "replace" | "restore" | None
    revision_id: str | None = None
    map_name: str | None = None
    name: str | None = None
    sha256: str | None = None
    size_bytes: int = 0
    last_action_at: float = 0.0
    # Live server-reported MvM telemetry from plugin heartbeats
    mvm_mode: bool | None = None
    mvm_popfile: str | None = None
    mvm_wave: int | None = None
    mvm_max_waves: int | None = None
    mvm_between_waves: bool | None = None
    mvm_custom_revision: str | None = None
    mvm_custom_status: str | None = None  # stock | selected | active | failed | quarantined
    mvm_custom_error: str | None = None
    mvm_ack_seq: int = 0
    reported_map: str | None = None
    updated_at: str | None = None


_states: dict[int, DesiredMissionState] = {}


def get_mvm_missions_root() -> Path:
    """Return private storage root for canonical custom .pop revisions."""
    settings = get_settings()
    if settings.mvm_missions_dir:
        root = Path(settings.mvm_missions_dir)
    elif settings.database_url.startswith("sqlite"):
        db_path = settings.database_url.split("///")[-1]
        root = Path(db_path).parent / "mvm_missions"
    else:
        root = Path("/data/mvm_missions")
    return root.resolve()


def generate_revision_id() -> str:
    return secrets.token_hex(8)


def is_valid_revision_id(value: str | None) -> bool:
    return bool(value and REVISION_ID_RE.fullmatch(value))


def sanitize_display_label(filename: str | None) -> str:
    """Produce a safe display-only label from an uploaded filename.

    Never used in filesystem paths or console commands. An upload replaces the
    mission with the same label, so keep different names different.
    """
    base = Path((filename or "mission.pop").replace("\\", "/")).name
    cleaned = "".join(char if char.isprintable() else "_" for char in base).strip(" .")
    if not cleaned:
        cleaned = "mission.pop"
    return cleaned[:100]


def mission_name(display_label: str, map_name: str) -> str:
    """Shorten a label for chat the way the game names missions: "foo" for mvm_decoy_foo.pop."""
    name = display_label
    if name.lower().endswith(".pop"):
        name = name[:-4].rstrip()
    prefix = f"{map_name}_"
    if name.lower().startswith(prefix.lower()):
        name = name[len(prefix):].strip() or name
    return name


def _reservation_dir(reservation_id: int) -> Path:
    root = get_mvm_missions_root()
    target = (root / str(int(reservation_id))).resolve()
    if target.parent != root:
        raise ValueError("Invalid reservation storage path")
    return target


def _revision_path(reservation_id: int, revision_id: str) -> Path:
    if not is_valid_revision_id(revision_id):
        raise ValueError("Invalid revision ID")
    res_dir = _reservation_dir(reservation_id)
    path = (res_dir / f"{revision_id}.pop").resolve()
    if path.parent != res_dir:
        raise ValueError("Invalid revision storage path")
    return path


def store_revision_bytes(reservation_id: int, revision_id: str, data: bytes) -> Path:
    """Atomically store canonical .pop bytes privately with mode 0600."""
    res_dir = _reservation_dir(reservation_id)
    res_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(res_dir, 0o700)
    except OSError:
        pass
    dest = _revision_path(reservation_id, revision_id)
    tmp = res_dir / f".{revision_id}.{secrets.token_hex(4)}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    os.replace(tmp, dest)
    return dest


def read_revision_bytes(reservation_id: int, revision_id: str) -> bytes | None:
    """Read stored canonical bytes for a revision, or None if missing."""
    try:
        path = _revision_path(reservation_id, revision_id)
    except ValueError:
        return None
    if not path.is_file():
        return None
    return path.read_bytes()


def delete_revision_bytes(reservation_id: int, revision_id: str) -> None:
    try:
        path = _revision_path(reservation_id, revision_id)
    except ValueError:
        return
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning(
            "Failed to delete MvM revision file reservation=%s revision=%s",
            reservation_id,
            revision_id,
        )


def cleanup_reservation_mvm_missions(
    reservation_id: int, reservation_number: int | None = None
) -> None:
    """Delete all stored custom MvM files and clear in-memory state for a reservation."""
    if reservation_number is not None:
        _states.pop(reservation_number, None)
    try:
        res_dir = _reservation_dir(reservation_id)
    except ValueError:
        return
    if res_dir.exists():
        try:
            shutil.rmtree(res_dir)
        except OSError:
            logger.warning(
                "Failed to remove MvM mission directory for reservation=%s",
                reservation_id,
                exc_info=True,
            )


def get_mission_state(reservation_number: int) -> DesiredMissionState | None:
    return _states.get(reservation_number)


def clear_mission_state(reservation_number: int) -> None:
    _states.pop(reservation_number, None)


def get_or_create_state(reservation_number: int) -> DesiredMissionState:
    state = _states.get(reservation_number)
    if state is None:
        state = DesiredMissionState()
        _states[reservation_number] = state
    return state


def cooldown_remaining(reservation_number: int, now: float | None = None) -> float:
    state = _states.get(reservation_number)
    if state is None or state.last_action_at <= 0.0:
        return 0.0
    ts = time.monotonic() if now is None else now
    rem = ACTION_COOLDOWN_SECONDS - (ts - state.last_action_at)
    return max(0.0, rem)


def mission_key(revision: MvMMissionRevision) -> tuple[str, str]:
    """Identify a mission across its uploads: a new upload replaces the last one."""
    return revision.map_name, revision.display_label.casefold()


def revisions_in_use(
    reservation_number: int, revisions: Sequence[MvMMissionRevision]
) -> set[str]:
    """Return the revisions the server is playing or was told to load."""
    state = _states.get(reservation_number)
    if state is not None and state.mvm_custom_status == "stock":
        return set()
    if state is None or state.mvm_popfile is None:
        # Nothing reported since a restart, so go by what was last saved.
        used = {rev.revision_id for rev in revisions if rev.status in ("selected", "applied")}
    else:
        used = set(STAGED_POPFILE_RE.findall(state.mvm_popfile))
    if (
        state is not None
        and state.revision_id
        and state.action in ("load", "replace")
        and state.mvm_custom_status not in ("failed", "quarantined")
    ):
        used.add(state.revision_id)
    return used


def current_revisions(
    reservation_number: int, revisions: Sequence[MvMMissionRevision]
) -> list[MvMMissionRevision]:
    """Drop replaced uploads that the server no longer uses, newest first."""
    used = revisions_in_use(reservation_number, revisions)
    current = []
    seen = set()
    for revision in sorted(revisions, key=lambda rev: rev.id, reverse=True):
        key = mission_key(revision)
        if key not in seen or revision.revision_id in used:
            current.append(revision)
        seen.add(key)
    return current


async def set_desired_action(
    db: AsyncSession,
    reservation: Reservation,
    *,
    action: str,
    map_name: str,
    revision_id: str | None = None,
    name: str | None = None,
    sha256: str | None = None,
    size_bytes: int = 0,
    now: float | None = None,
) -> DesiredMissionState:
    """Commit a new command number and any revision changes before publishing it."""
    state = get_or_create_state(reservation.reservation_number)
    seq = await db.scalar(
        update(Reservation)
        .where(Reservation.id == reservation.id)
        .values(mvm_mission_seq=func.max(Reservation.mvm_mission_seq, state.mvm_ack_seq) + 1)
        .returning(Reservation.mvm_mission_seq)
    )
    await db.commit()
    state.seq = seq
    state.action = action
    state.map_name = map_name
    state.revision_id = revision_id if action in ("load", "replace") else None
    state.name = name if action in ("load", "replace") else None
    state.sha256 = sha256 if action in ("load", "replace") else None
    state.size_bytes = size_bytes if action in ("load", "replace") else 0
    state.last_action_at = time.monotonic() if now is None else now
    return state


def build_plugin_directive(reservation_number: int) -> dict | None:
    state = _states.get(reservation_number)
    if state is None or not state.action or state.seq <= 0:
        return None
    if state.seq <= state.mvm_ack_seq:
        return None
    return {
        "seq": state.seq,
        "action": state.action,
        "revision_id": state.revision_id or "",
        "map": state.map_name or "",
        "name": state.name or "",
        "sha256": state.sha256 or "",
        "size_bytes": state.size_bytes,
    }


def record_plugin_mvm_status(
    reservation_number: int,
    *,
    last_issued_seq: int,
    revision_status: str | None,
    reported_map: str | None,
    mvm_mode: bool | None,
    mvm_popfile: str | None,
    mvm_wave: int | None,
    mvm_max_waves: int | None,
    mvm_between_waves: bool | None,
    mvm_custom_revision: str | None,
    mvm_custom_status: str | None,
    mvm_custom_error: str | None,
    mvm_ack_seq: int | None,
) -> DesiredMissionState | None:
    has_any = any(
        val is not None
        for val in (
            mvm_mode,
            mvm_popfile,
            mvm_wave,
            mvm_max_waves,
            mvm_between_waves,
            mvm_custom_revision,
            mvm_custom_status,
            mvm_custom_error,
            mvm_ack_seq,
        )
    )
    if not has_any:
        return None

    state = get_or_create_state(reservation_number)
    # The plugin can have several reports in flight. A report predating the
    # current action can request its directive but must not confirm or undo it.
    status = (mvm_custom_status or "").strip().lower()
    ack = mvm_ack_seq or 0
    if ack < max(state.seq, state.mvm_ack_seq):
        return None
    # A quarantine may still need a restore directive after a restart.
    if ack < last_issued_seq and status != "quarantined":
        return None
    # In-game switches do not advance the command counter. Consult the saved
    # revision too, so a delayed active report cannot revive it after restart.
    if status in ("selected", "active") and revision_status not in ("selected", "applied"):
        return None
    if status in ("selected", "active", "quarantined"):
        if state.action == "restore":
            return None
        if state.revision_id and mvm_custom_revision != state.revision_id:
            # A server that could not load a mission still plays the one before it.
            if state.mvm_custom_status != "failed" or not mvm_custom_revision:
                return None
            state.revision_id = mvm_custom_revision
        if ack == state.mvm_ack_seq:
            if state.mvm_custom_status in ("stock", "quarantined"):
                return None
            if state.mvm_custom_status == "active" and status == "selected":
                return None
    if reported_map:
        state.reported_map = reported_map[:64]
    if mvm_mode is not None:
        state.mvm_mode = bool(mvm_mode)
    if mvm_popfile is not None:
        state.mvm_popfile = mvm_popfile[:128]
    if mvm_wave is not None:
        state.mvm_wave = int(mvm_wave)
    if mvm_max_waves is not None:
        state.mvm_max_waves = int(mvm_max_waves)
    if mvm_between_waves is not None:
        state.mvm_between_waves = bool(mvm_between_waves)
    if status in ("stock", "selected", "active", "failed", "quarantined"):
        rev = (mvm_custom_revision or "").strip()
        state.mvm_custom_revision = rev if status != "stock" and is_valid_revision_id(rev) else None
        state.mvm_custom_status = status
        state.mvm_custom_error = (mvm_custom_error or "")[:256] or None
    if mvm_ack_seq is not None and mvm_ack_seq >= 0:
        state.mvm_ack_seq = max(state.mvm_ack_seq, int(mvm_ack_seq))
    state.updated_at = datetime.now(timezone.utc).isoformat()
    return state
