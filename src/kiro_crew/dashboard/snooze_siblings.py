"""Live tabs on one transcript share one snooze.

Two live tabs can hold the same transcript (a result tab minted next to an origin
tab that is still open). The snooze is stored once, on the transcript's metadata
line, so a change made through one tab has to reach the other live tabs, or a
tab still holding the old due time acts on it. The snooze route and the wake both
call :func:`sync_snooze_siblings` once their write has committed.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from kiro_crew.dashboard import snooze_values
from kiro_crew.dashboard.chat_utils import slot_history_key

if TYPE_CHECKING:
    from kiro_crew.dashboard.state import DashboardState, _ChatSlot

logger = logging.getLogger(__name__)

#: The slot-patch fields that carry the snooze pair.
PAIR_FIELDS = ("snoozed_until", "snooze_woke_at")


async def hydrate_snooze(state: DashboardState, slot: _ChatSlot, history_key: str) -> bool | None:
    """Give *slot* the snooze pair that the line of *history_key* holds, and stamp it.

    The caller holds ``_slot_meta_txn_lock``, so no route or wake commit lands
    between this read and the caller's next step. A live tab's copy of the pair
    is trusted only while ``slot._snooze_key`` equals the slot's current
    transcript, and only this read, a route commit, a wake commit and
    :func:`sync_snooze_siblings` set it. Any binder or seeder can leave a copy that
    differs from the line, so a consumer calls this first and decides from the
    result.

    *history_key* is the transcript the caller captured before this read. The
    answer is ``None`` when the slot was replaced or rebound during the read: the
    caller then does nothing, and the next tick judges the slot against its new
    binding. Otherwise it says whether the pair changed. A line that cannot be
    read leaves the slot unstamped (``False``); a transcript with no line yet has
    no snooze, so the slot takes the unset pair and is stamped. A patch goes out
    only when the pair changed.
    """
    log = state.conversation_log
    if log is None:
        return False
    try:
        meta, readable = await asyncio.to_thread(log.get_metadata_status, history_key)
    except Exception:
        logger.warning("snooze read of slot=%s could not read its line", slot.key, exc_info=True)
        meta, readable = None, False
    # No await between this recheck and the caller's next step.
    if state._slots.get(slot.key) is not slot or slot_history_key(slot) != history_key:
        logger.info("snooze read of slot=%s skipped; it was rebound during the read", slot.key)
        return None
    if not readable:
        return False
    stored = (
        snooze_values.snooze_epoch((meta or {}).get("snoozed_until")),
        snooze_values.snooze_epoch((meta or {}).get("snooze_woke_at")),
    )
    changed = (slot.snoozed_until, slot.snooze_woke_at) != stored
    slot.snoozed_until, slot.snooze_woke_at = stored
    slot._snooze_key = history_key
    if changed:
        state.push_slot_patch(slot.key, PAIR_FIELDS)
        logger.info("snooze read of slot=%s replaced its copy with its line's pair", slot.key)
    return changed


def sync_snooze_siblings(state: DashboardState, slot: _ChatSlot, history_key: str) -> list[str]:
    """Copy *slot*'s snooze pair onto every other live slot on transcript *history_key*.

    *history_key* is the key the caller captured before its save, the one the
    save wrote to. A rebind of *slot* after the commit then cannot move tabs on
    another transcript: only tabs that map to *history_key* change. Returns the
    keys of the slots that changed, so the caller publishes a slot patch for each.
    Only live memory changes: the line already holds the pair, and a sibling gets
    no notification. Every sibling is stamped with *history_key*, whether its pair
    changed or not. Call it on the event loop under ``_slot_meta_txn_lock``, after
    the save that committed the pair.
    """
    pair = (slot.snoozed_until, slot.snooze_woke_at)
    moved: list[str] = []
    for other in list(state._slots.values()):
        if other is slot or slot_history_key(other) != history_key:
            continue
        same = (other.snoozed_until, other.snooze_woke_at) == pair
        other.snoozed_until, other.snooze_woke_at = pair
        other._snooze_key = history_key
        if not same:
            moved.append(other.key)
    return moved
