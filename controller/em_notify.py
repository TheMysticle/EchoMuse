"""
em_notify.py — notifications waiting for the user on the Echoes (2026-11-17)
=============================================================================

Something that should reach the user but must not interrupt them: the Claude
bridge's early email report flags an offer that needs an answer today, and
nothing is said. The Echoes show it instead: while a notification is waiting,
the ring pulses yellow (NOTIFY_ANIM, a slow 3 s throb, unlike the timer's fast
amber 500 ms one), and the user asks for it ("what are my notifications?"), at
which point the Pipecat tool `EchoMuseNotifications` (em_workflow_tools) reads
them out and they are dismissed.

- **Who sees one.** A notification names the Echo it is for (`device`), or
  none, for every Echo. It is shown on that Echo and on every Echo that shares
  with it (`circle`): its speaker group (em_groups, handed in by em_controller; every
  member, not only the ones that duck), its Sendspin group (same server and group,
  em_duckpeers.sendspin_group) and its Pipecat shared conversation
  (em_workflow.conversation_key). Asking on any of them dismisses it for all.
- **Where they come from.** A SOURCE owns its notifications. `add` is for one
  that is fire-and-forget (the dashboard's API). A source that keeps its own
  list (an external bridge, `em_claude_bridge.sync_notifications`) hands the
  whole list to `sync_source`, which adds what is new, updates what changed
  and removes what the source closed. What the user dismissed is remembered
  (`_dismissed`) so a sync does not bring it back, and the source is told
  through the hook it registered (`on_dismiss`), until it stops listing it.
- **The ring.** The yellow pulse is a BACKGROUND layer like the HA ring light
  (em_ringlight) and wins over it: it paints only while the ring is idle (no
  turn, reply or ringing timer), from `paint` injected by em_controller. The
  firmware restarts a pulse's phase on every new spec, so the refresh is a
  whole number of cycles (REFRESH_S = 2 x 3 s) and the restart lands at the
  dim end of the throb, where it cannot be seen.

Kept in `system_config` (`notifications`), written off the loop
(asyncio.to_thread, as em_groups). Nothing here is on the voice, wake or audio
path; a fleet with no notifications runs no task.
"""
from __future__ import annotations

import asyncio
import json
import logging
import secrets
import time

import em_db as db
import em_tasks

log = logging.getLogger("echomuse.notify")

CONFIG_KEY = "notifications"
MAX_ITEMS = 50
DISMISSED_KEEP = 300
TITLE_MAX = 80
TEXT_MAX = 400
ID_MAX = 64

# Yellow: no other ring uses it (green listening, red mute, orange link, cyan
# volume, amber timer at a fast throb). Slow, so it reads as "waiting".
NOTIFY_COLOR = (255, 190, 0)
NOTIFY_PERIOD_MS = 3000
REFRESH_S = 6.0                 # two whole cycles: see the module docstring
NOTIFY_ANIM = {"pattern": "pulse", "colors": [list(NOTIFY_COLOR)], "periodMs": NOTIFY_PERIOD_MS, "ttlSec": 10}

_items: list[dict] = []
_dismissed: dict[str, dict] = {}      # id -> {"source", "at", "told", "spoken"}
_hooks: dict = {}                     # source -> async callable(ids[, spoken=False])
# Read on an Echo but not yet said: device -> (ids, monotonic time staged).
# Dismissed only once the reply that says them has played (commit_spoken), so
# a reply cut off before a word leaves them waiting (2026-12-04: notifications
# were marked heard when the tool returned, before Gemini spoke).
_staged: dict[str, tuple[list[str], float]] = {}
STAGE_KEEP_S = 120.0
_lock: asyncio.Lock | None = None
_wake: asyncio.Event | None = None
_task: asyncio.Task | None = None
_paint = None                         # async (device) -> None: paint the ring now if idle
_clear = None                         # async (device) -> None: give the ring back to the layer under it
_shown: set[str] = set()              # devices whose ring was last painted for a notification
_groups_source = None                 # () -> the speaker groups (em_groups.groups)


# ─── pure ────────────────────────────────────────────────────────────────────

def clean(raw, source: str, now: float | None = None) -> dict:
    """One notification as kept, or ValueError with a sentence."""
    if not isinstance(raw, dict):
        raise ValueError("A notification is an object")
    text = " ".join(str(raw.get("text") or "").split())
    if not text:
        raise ValueError("A notification needs its text")
    if len(text) > TEXT_MAX:
        raise ValueError(f"A notification's text is at most {TEXT_MAX} characters")
    title = " ".join(str(raw.get("title") or "").split())[:TITLE_MAX]
    nid = str(raw.get("id") or "").strip() or secrets.token_hex(6)
    if len(nid) > ID_MAX or not all(c.isalnum() or c in "-_." for c in nid):
        raise ValueError("A notification id is letters, digits, - _ or .")
    device = raw.get("device") or ""
    if not isinstance(device, str) or len(device) > 128:
        raise ValueError("device is an Echo's id")
    created = raw.get("created")
    created = float(created) if isinstance(created, (int, float)) and created > 0 else (now or time.time())
    link = raw.get("link")
    link = link if isinstance(link, str) and link.startswith("https://") and len(link) <= 500 else None
    return {"id": nid, "source": source, "title": title, "text": text, "device": device,
            "created": created, "link": link}


def circle(device_id: str, facts: dict, groups: list) -> set:
    """The Echoes that share notifications with `device_id`, itself included.

    `facts` maps each known Echo to (sendspin_group, conversation_key), either
    None/"" when it is in none. Symmetric, so "is X in Y's circle" is the same
    question both ways."""
    out = {device_id}
    for g in groups or ():
        members = {m.get("device_id") for m in g.get("members", ()) if isinstance(m, dict)}
        if device_id in members:
            out |= {m for m in members if isinstance(m, str) and m}
    sendspin, conversation = facts.get(device_id, (None, ""))
    for other, (s, c) in facts.items():
        if (sendspin and s == sendspin) or (conversation and c == conversation):
            out.add(other)
    return out


def visible(item: dict, members: set) -> bool:
    return not item.get("device") or item["device"] in members


def plan_sync(current: list, incoming: list, dismissed: set) -> tuple[list, list, list]:
    """(to add, to update, ids to remove) for one source's whole list."""
    have = {i["id"]: i for i in current}
    wanted = {i["id"]: i for i in incoming}
    add = [i for k, i in wanted.items() if k not in have and k not in dismissed]
    update = [i for k, i in wanted.items() if k in have
              and any(have[k].get(f) != i.get(f) for f in ("title", "text", "device", "link"))]
    remove = [k for k in have if k not in wanted]
    return add, update, remove


def spoken_age(created: float, now: float) -> str:
    minutes = max(0, int((now - created) // 60))
    if minutes < 2:
        return "just now"
    if minutes < 60:
        return f"{minutes} minutes ago"
    hours = minutes // 60
    return f"{hours} hour{'s' if hours != 1 else ''} ago" if hours < 24 else time.strftime("on %A", time.localtime(created))


# ─── the live set ────────────────────────────────────────────────────────────

def _facts() -> dict:
    import em_duckpeers
    import em_state
    import em_workflow
    out = {}
    for d in list(em_state.devices.values()):
        workflow = getattr(d, "workflow", None)
        out[d.device_id] = (em_duckpeers.sendspin_group(getattr(d, "sendspin", None)),
                            em_workflow.conversation_key(getattr(workflow, "config", None)))
    return out


def _groups() -> list:
    # em_groups is handed in by em_controller (start): nothing outside the
    # controller and its routes imports it (tests/test_groups.py).
    return _groups_source() if _groups_source is not None else []


def members_of(device_id: str) -> set:
    return circle(device_id, _facts(), _groups())


def pending(device_id: str) -> list[dict]:
    """The notifications this Echo shows, oldest first."""
    if not _items:
        return []
    members = members_of(device_id)
    return [dict(i) for i in _items if visible(i, members)]


def all_items() -> list[dict]:
    return [dict(i) for i in _items]


def anim_for(device_id: str) -> dict | None:
    """The ring's background while something waits for this Echo, else None."""
    return dict(NOTIFY_ANIM) if pending(device_id) else None


def on_dismiss(source: str, hook) -> None:
    """`hook(ids)` (async) is told which of `source`'s notifications the user dismissed."""
    _hooks[source] = hook


def undelivered(source: str, spoken: bool | None = None) -> list[str]:
    """Dismissed ids of `source` not yet acknowledged by it (only those said, or only
    those cleared unheard, when `spoken` is given)."""
    return [k for k, v in _dismissed.items() if v.get("source") == source and not v.get("told")
            and (spoken is None or bool(v.get("spoken", True)) == spoken)]


def acknowledged(source: str, ids) -> None:
    for k in ids:
        if k in _dismissed and _dismissed[k].get("source") == source:
            _dismissed[k]["told"] = True


# ─── changes ─────────────────────────────────────────────────────────────────

async def load(db_path: str | None = None) -> None:
    global _items, _dismissed, _lock, _wake
    _lock = asyncio.Lock()
    _wake = asyncio.Event()
    raw = await asyncio.to_thread(db.get_config, CONFIG_KEY)
    try:
        data = json.loads(raw) if raw else {}
        _items = [clean(i, str(i.get("source") or "api")) for i in data.get("items") or []][-MAX_ITEMS:]
        _dismissed = {str(k): dict(v) for k, v in (data.get("dismissed") or {}).items() if isinstance(v, dict)}
    except (ValueError, TypeError, AttributeError):
        log.warning("saved notifications are unreadable; starting with none")
        _items, _dismissed = [], {}
    if _items:
        _poke()


async def _save() -> None:
    global _dismissed
    if len(_dismissed) > DISMISSED_KEEP:
        _dismissed = dict(sorted(_dismissed.items(), key=lambda kv: kv[1].get("at", 0))[-DISMISSED_KEEP:])
    text = json.dumps({"items": _items, "dismissed": _dismissed})
    await asyncio.to_thread(db.set_config, CONFIG_KEY, text)


def _guard() -> asyncio.Lock:
    global _lock, _wake
    if _lock is None:
        _lock, _wake = asyncio.Lock(), asyncio.Event()
    return _lock


async def add(raw, source: str = "api") -> dict:
    """Add (or replace, by id) one notification; returns it as kept."""
    item = clean(raw, source)
    async with _guard():
        _items[:] = [i for i in _items if i["id"] != item["id"]][-(MAX_ITEMS - 1):] + [item]
        _dismissed.pop(item["id"], None)
        await _save()
    log.info("notification from %s for %s: %s", source, item["device"] or "every Echo", item["title"] or item["text"][:40])
    _poke()
    return item


async def sync_source(source: str, raw_items) -> bool:
    """Make `source`'s notifications exactly `raw_items` (less what the user dismissed). True if anything changed."""
    incoming = []
    for raw in raw_items or ():
        try:
            incoming.append(clean(raw, source))
        except ValueError as error:
            log.debug("notification from %s skipped: %s", source, error)
    async with _guard():
        mine = [i for i in _items if i["source"] == source]
        new, changed, gone = plan_sync(mine, incoming, set(_dismissed))
        # Dismissed and no longer listed: the source has heard; nothing to keep telling it.
        listed = {i["id"] for i in incoming}
        for k in [k for k, v in _dismissed.items() if v.get("source") == source and k not in listed]:
            _dismissed[k]["told"] = True
        if not (new or changed or gone):
            return False
        by_id = {i["id"]: i for i in changed}
        _items[:] = [by_id.get(i["id"], i) for i in _items if not (i["source"] == source and i["id"] in gone)] + new
        del _items[:-MAX_ITEMS]
        await _save()
    log.info("notifications from %s: %d new, %d changed, %d closed", source, len(new), len(changed), len(gone))
    _poke()
    return True


async def dismiss(ids, by: str = "", spoken: bool = True) -> list[dict]:
    """Dismiss these notifications everywhere; tell their sources. Returns those dismissed.

    `spoken` False: cleared without being said ("clear my notifications"), so a
    source keeps them for its next briefing."""
    ids = set(ids)
    async with _guard():
        gone = [i for i in _items if i["id"] in ids]
        if not gone:
            return []
        _items[:] = [i for i in _items if i["id"] not in ids]
        now = time.time()
        for i in gone:
            _dismissed[i["id"]] = {"source": i["source"], "at": now, "told": i["source"] not in _hooks,
                                   "spoken": bool(spoken)}
        await _save()
    log.info("%d notification(s) dismissed%s", len(gone), f" on {by}" if by else "")
    _poke()
    for source in {i["source"] for i in gone}:
        hook = _hooks.get(source)
        if hook is not None:
            em_tasks.spawn(_tell(source, hook, [i["id"] for i in gone if i["source"] == source], spoken))
    return gone


async def _tell(source, hook, ids, spoken: bool = True) -> None:
    try:
        await (hook(ids) if spoken else hook(ids, spoken=False))
        acknowledged(source, ids)
    except Exception as error:   # the next sync retries (undelivered)
        log.debug("could not tell %s about dismissed notifications: %s", source, error)


async def take(device_id: str, spoken: bool = True) -> list[dict]:
    """What this Echo shows, dismissed: the user asked for their notifications.

    `spoken` False is a clear: dismissed now (the ring stops) and the source is
    told nothing was said. A read (`stage`) is dismissed only once said."""
    shown = pending(device_id)
    _staged.pop(device_id, None)
    await dismiss([i["id"] for i in shown], by=device_id, spoken=spoken)
    return shown


def stage(device_id: str) -> list[dict]:
    """What this Echo shows, held for the reply that will say it (commit_spoken)."""
    shown = pending(device_id)
    if shown:
        _staged[device_id] = ([i["id"] for i in shown], time.monotonic())
    else:
        _staged.pop(device_id, None)
    return shown


def staged(device_id: str) -> list[str]:
    ids, at = _staged.get(device_id, ([], 0.0))
    return list(ids) if time.monotonic() - at < STAGE_KEEP_S else []


def commit_spoken(device_id: str, last_audio: float) -> list[str]:
    """The reply on this Echo finished; if it played audio after the read was
    staged (`last_audio`, loop/monotonic time), the staged notifications were
    said: dismiss them. Decided here and now (a session end right after must
    not undo it, drop_staged); the dismissal runs as a task. Returns the ids."""
    entry = _staged.get(device_id)
    if entry is None:
        return []
    ids, at = entry
    if time.monotonic() - at >= STAGE_KEEP_S:
        _staged.pop(device_id, None)
        return []
    if last_audio < at:
        return []                      # nothing said since the read: keep waiting
    _staged.pop(device_id, None)
    em_tasks.spawn(_dismiss_said(device_id, ids))
    return ids


async def _dismiss_said(device_id: str, ids: list[str]) -> None:
    try:
        await dismiss(ids, by=device_id)
    except Exception:                  # the ring keeps pulsing; the next read says them again
        log.warning("could not dismiss the notifications said on %s", device_id, exc_info=True)


def drop_staged(device_id: str) -> None:
    """The session ended before the read was said: they stay waiting."""
    if _staged.pop(device_id, None) is not None:
        log.info("notifications read on %s were never said; left waiting", device_id)


# ─── the ring ────────────────────────────────────────────────────────────────

def _poke() -> None:
    if _wake is not None:
        _wake.set()



def start(paint, clear, groups=None) -> None:
    """Run the ring refresher; `paint`/`clear` are em_controller's (each takes a Device),
    `groups` gives the speaker groups."""
    global _task, _paint, _clear, _groups_source
    _paint, _clear, _groups_source = paint, clear, groups
    _guard()
    if _task is None or _task.done():
        _task = em_tasks.spawn(_run(), name="notifications")


async def refresh_now() -> None:
    """Paint every connected Echo's ring for what it shows now. Never raises."""
    import em_state
    for device in list(em_state.devices.values()):
        try:
            if pending(device.device_id):
                _shown.add(device.device_id)
                if _paint is not None:
                    await _paint(device)
            elif device.device_id in _shown:
                _shown.discard(device.device_id)
                if _clear is not None:
                    await _clear(device)
        except Exception as error:  # a ring colour must never stop the loop
            log.debug("[%s] notification ring failed: %s", device.device_id, error)


async def _run() -> None:
    while True:
        await refresh_now()
        _wake.clear()
        timeout = REFRESH_S if (_items or _shown) else None
        try:
            if timeout is None:
                await _wake.wait()
            else:
                await asyncio.wait_for(_wake.wait(), timeout)
        except asyncio.TimeoutError:
            pass
