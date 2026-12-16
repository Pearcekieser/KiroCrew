"""The wake that ends a session snooze at its due time.

A person snoozes a session through ``PATCH /api/chat/slots/{slot}/snooze``
(``chat_folders.api_chat_slot_snooze``), which stores ``snoozed_until`` on the
slot and its metadata line. :func:`wake_due_sessions` ends each snooze that is
due. It has no task of its own: the dirty-slot flush tick
(``DashboardPersistenceCoordinator._flush_loop``, every 5 s) calls it after that
tick's flush, inside a guard that logs a failure and keeps the flush running,
and it stops with the flush at shutdown.

A slot's copy of the snooze pair decides a wake only while ``slot._snooze_key`` equals
its current transcript, which only a read or a write of that line under the route's
lock sets. A slot bound without such a read (a cron, workflow, channel or by-name
tab) is read first, ``SNOOZE_HYDRATE_PER_TICK`` slots per tick, so a due copy wakes in
the same tick and an unset copy over a due line is never missed.

A wake persists ``snoozed_until=None`` and ``snooze_woke_at=now`` first, then
publishes the two fields as a ``slot_patch``, then raises one dashboard
notification that opens the session. The save comes first so a failed save
leaves the slot snoozed, publishes nothing and notifies nothing, and the next
tick retries it; a notify first would repeat the bell entry on every tick while
the save fails. The due time is durable, so the first tick after a restart wakes
every session that came due while the gateway was down.

The time comes from ``snooze_values.clock``, the one function a test replaces.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING, Final
from urllib.parse import quote

from kiro_crew.dashboard import snooze_values
from kiro_crew.dashboard.chat_folders import _slot_meta_txn_lock, persist_user_setting
from kiro_crew.dashboard.chat_utils import slot_history_key
from kiro_crew.dashboard.snooze_siblings import (
    PAIR_FIELDS,
    hydrate_snooze,
    sync_snooze_siblings,
)
from kiro_crew.gateway_shutdown_budget import PERSISTENCE_DRAIN_GRACE_SECS

if TYPE_CHECKING:
    from kiro_crew.dashboard.state import DashboardState, _ChatSlot

logger = logging.getLogger(__name__)

#: The legacy notification kind of the wake note: the kind the gateway's other
#: system notes about sessions use, on the ``system.agent`` channel.
NOTIFY_KIND: Final = "agent"
#: The longest a cancelled wake waits for its in-flight save and notify: the grace a
#: cancelled service gets for its own in-flight durable writes.
WAKE_DRAIN_SECS: Final = float(PERSISTENCE_DRAIN_GRACE_SECS)
#: How many slots whose copy of the snooze pair is not stamped for their transcript one
#: tick reads from their line (``snooze_siblings.hydrate_snooze``). A boot with
#: ``MAX_LIVE_SLOTS`` (500) unstamped tabs stamps them all in 20 ticks, 100 s at the
#: 5 s flush tick; a tab whose copy is already due is read first.
SNOOZE_HYDRATE_PER_TICK: Final = 25
#: The wake note's body.
WAKE_BODY: Final = "Snooze ended. This session is back in the sidebar."


def session_url(key: str) -> str:
    """The dashboard path that opens session *key*, the form the SPA reads."""
    return f"/chat?sid={quote(key, safe='')}"


async def wake_due_sessions(state: DashboardState) -> list[str]:
    """Wake every live slot whose snooze is due; the keys woken, in slot order.

    Does nothing while ``restoring_open_slots`` is set, the flag the flush
    already reads, so a restore in progress never sees a wake. It does not wait
    for ``open_slots_restored``, which stays false for the whole process when
    ``open_slots.json`` cannot be read. A slot under construction is skipped,
    as the flush skips it. Each slot is woken on its own: one slot's failure is
    logged and the others still wake.
    """
    if getattr(state, "restoring_open_slots", False) or not state.conversation_log:
        return []
    now = snooze_values.clock()
    building = getattr(state, "_slots_under_construction", ())
    due_slots: list[_ChatSlot] = []
    unstamped: list[_ChatSlot] = []
    for slot in list(state._slots.values()):
        if slot.key in building:
            continue
        stamped = slot._snooze_key == slot_history_key(slot)
        if not stamped:
            unstamped.append(slot)
        elif slot.snoozed_until is not None and slot.snoozed_until <= now:
            due_slots.append(slot)
    woken: list[str] = []
    for slot in due_slots + _hydrate_batch(state, unstamped, now):
        try:
            if await _wake(state, slot, now):
                woken.append(slot.key)
        except Exception:
            logger.warning(
                "snooze wake of slot=%s failed; retrying next tick", slot.key, exc_info=True
            )
    return woken


def _hydrate_batch(
    state: DashboardState, unstamped: list[_ChatSlot], now: float
) -> list[_ChatSlot]:
    """The unstamped slots this tick reads, at most ``SNOOZE_HYDRATE_PER_TICK``.

    A slot whose copy is due comes first, so its wake does not wait behind the
    others. The rest follow in slot order, starting after the last one a
    previous tick took, so slots whose line cannot be read do not starve the
    ones behind them.
    """
    due_first = [s for s in unstamped if s.snoozed_until is not None and s.snoozed_until <= now]
    rest = [s for s in unstamped if s not in due_first]
    after = getattr(state, "_snooze_hydrate_after", None)
    keys = [s.key for s in rest]
    if after in keys:
        start = keys.index(after) + 1
        rest = rest[start:] + rest[:start]
    due_first = due_first[:SNOOZE_HYDRATE_PER_TICK]
    taken = rest[: SNOOZE_HYDRATE_PER_TICK - len(due_first)]
    if taken:
        setattr(state, "_snooze_hydrate_after", taken[-1].key)  # noqa: B010 (a cursor, not a field)
    return due_first + taken


async def _wake(state: DashboardState, slot: _ChatSlot, now: float) -> bool:
    """Persist, publish and announce the end of *slot*'s snooze; whether it woke.

    Shutdown cancels the flush task, and with it this coroutine, while the save's
    executor write is in flight. That write is shielded and still commits the clear,
    so a cancelled wake would lose the only notification the session gets: the
    next boot finds no due time. The wake therefore runs as its own task, and a
    cancel waits up to ``WAKE_DRAIN_SECS`` for it to reach its notify before the
    cancel goes on; ``close_all_ws`` waits as long for the cancelled flush task.
    A crash between the commit and the notify is not covered: the note is lost
    and only the saved ``snooze_woke_at`` records the wake.
    """
    wake = asyncio.ensure_future(_wake_once(state, slot, now))
    try:
        return await asyncio.shield(wake)
    except asyncio.CancelledError:
        await asyncio.wait({wake}, timeout=WAKE_DRAIN_SECS)
        raise


async def _wake_once(state: DashboardState, slot: _ChatSlot, now: float) -> bool:
    """The wake itself, see :func:`_wake`.

    The slot's own pair decides nothing until the line of its current transcript
    has been read under the lock (:func:`snooze_siblings.hydrate_snooze`): a tab
    bound without that read, or whose copy a sibling's route commit left behind,
    would otherwise clear a newer snooze or never wake. A line that cannot be read
    ends this attempt and the next tick tries again.
    """
    # The snooze route's lock, so a snooze or an early wake landing during this
    # one is serialized with it. The due check is repeated under the lock.
    async with _slot_meta_txn_lock(state):
        if state._slots.get(slot.key) is not slot:
            return False
        # Captured before the first await. The line read, the save and the sibling
        # sync all use this key; a rebind during the read ends the wake instead.
        history_key = slot_history_key(slot)
        trusted = slot._snooze_key == history_key
        if trusted and (slot.snoozed_until is None or slot.snoozed_until > now):
            return False
        if await hydrate_snooze(state, slot, history_key) is None:
            return False
        due = slot.snoozed_until
        if slot._snooze_key != history_key or due is None or due > now:
            return False

        def _apply() -> None:
            slot.snoozed_until = None
            slot.snooze_woke_at = now
            slot._snooze_key = history_key

        # The snooze route's save, so the wake adds no forced save site. The
        # staged pair reaches disk while the live slot still reads as snoozed;
        # the live fields change under the transcript lock once the write
        # commits. A raise, a refusal or a write that never committed leaves
        # the slot snoozed, so the next tick tries again.
        saved, committed = await persist_user_setting(
            state,
            slot,
            authorized_history_key=history_key,
            overrides={"snooze_override": (None, now)},
            apply=_apply,
        )
        if not (saved and committed):
            logger.info("snooze wake of slot=%s not persisted; retrying next tick", slot.key)
            return False
        # Other live tabs on this transcript end their snooze with this one, so
        # none of them wakes it again. They get no note.
        siblings = sync_snooze_siblings(state, slot, history_key)
    state.push_slot_patch(slot.key, PAIR_FIELDS)
    for sibling_key in siblings:
        state.push_slot_patch(sibling_key, PAIR_FIELDS)
    # No ``publisher_session``: the person asked for this reminder, so the
    # session's own mute does not silence it.
    state.notify(
        NOTIFY_KIND,
        slot.display_title,
        WAKE_BODY,
        meta={"session_key": slot.key, "slot": slot.key},
        url=session_url(slot.key),
    )
    return True
