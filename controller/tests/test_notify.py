"""Notifications (em_notify): who sees one, how a source's list is kept in step,
the yellow ring, the voice tool that reads and dismisses them, the routes, and
the Claude bridge's sync (em_claude_bridge.sync_notifications).

What must hold: a notification for one Echo shows on every Echo that shares
with it (speaker group, Sendspin group, Pipecat shared conversation) and on no
other; asking on any of them dismisses it for all and tells its source, again
on the next sync until the source has it; a dismissed notification never comes
back from a sync; the ring pulse is a whole number of cycles per refresh.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from aiohttp.test_utils import TestClient, TestServer

import _sources
import em_api as api
import em_claude_bridge as cb
import em_ingressauth
import em_notify as N
import em_schedule_auth as keys
import em_state
import test_schedule_auth as auth_fixtures

database = auth_fixtures.database


def dev(device_id, sendspin=None, conversation=""):
    return SimpleNamespace(device_id=device_id, sendspin=sendspin,
                           workflow=SimpleNamespace(active=True, config={"mode": "pipecat", "conversation": conversation}))


def group(*ids):
    return {"name": "g", "members": [{"device_id": i} for i in ids]}


@pytest.fixture
def world(monkeypatch):
    saved = {}
    monkeypatch.setattr(N.db, "get_config", lambda key, default=None: saved.get(key, default))
    monkeypatch.setattr(N.db, "set_config", lambda key, value: saved.__setitem__(key, value))
    monkeypatch.setattr(N, "_items", [])
    monkeypatch.setattr(N, "_dismissed", {})
    monkeypatch.setattr(N, "_hooks", {})
    monkeypatch.setattr(N, "_staged", {})
    monkeypatch.setattr(N, "_lock", None)
    monkeypatch.setattr(N, "_wake", None)
    monkeypatch.setattr(N, "_shown", set())
    monkeypatch.setattr(N, "_groups_source", lambda: [])
    devices = {}
    monkeypatch.setattr(em_state, "devices", devices)
    return SimpleNamespace(saved=saved, devices=devices)


def run(coro):
    return asyncio.run(coro)


# ── who sees one ────────────────────────────────────────────────────────────

def test_the_circle_is_the_speaker_group_the_sendspin_group_and_the_conversation():
    facts = {"a": (("srv", "lounge"), ""), "b": (("srv", "lounge"), ""), "c": (None, "house"),
             "d": (None, "house"), "e": (("srv", "kitchen"), "other"), "f": (None, "")}
    groups = [group("a", "f")]
    assert N.circle("a", facts, groups) == {"a", "b", "f"}
    assert N.circle("c", facts, groups) == {"c", "d"}
    assert N.circle("e", facts, groups) == {"e"}
    # Symmetric: X is in Y's circle exactly when Y is in X's.
    for x in facts:
        for y in facts:
            assert (y in N.circle(x, facts, groups)) == (x in N.circle(y, facts, groups))
    # A Sendspin group name alone is not a group: the server must match too.
    assert "e" not in N.circle("a", {**facts, "e": (("other-srv", "lounge"), "")}, groups)


def test_a_notification_shows_on_its_echo_and_those_sharing_with_it(world):
    world.devices.update(a=dev("a", conversation="House"), b=dev("b", conversation=" house "), c=dev("c"))
    run(N.add({"text": "Sam is waiting on your reply.", "title": "Sam", "device": "a"}))
    run(N.add({"text": "For everyone.", "device": ""}))
    assert [i["text"] for i in N.pending("b")] == ["Sam is waiting on your reply.", "For everyone."]
    assert [i["text"] for i in N.pending("c")] == ["For everyone."]
    assert N.anim_for("c") == N.NOTIFY_ANIM


def test_a_speaker_group_shares_them_even_with_a_member_that_does_not_duck(world):
    world.devices.update(a=dev("a"), b=dev("b"))
    N._groups_source = lambda: [{"name": "g", "members": [{"device_id": "a"}, {"device_id": "b", "duck": False}]}]
    run(N.add({"text": "x", "device": "b"}))
    assert N.pending("a")


def test_text_is_required_and_bounded_and_ids_never_carry_paths():
    with pytest.raises(ValueError):
        N.clean({"text": "  "}, "api")
    with pytest.raises(ValueError):
        N.clean({"text": "x" * (N.TEXT_MAX + 1)}, "api")
    with pytest.raises(ValueError):
        N.clean({"text": "x", "id": "../etc"}, "api")
    assert N.clean({"text": "x", "link": "javascript:alert(1)"}, "api")["link"] is None
    assert N.clean({"text": "  two   words "}, "api")["text"] == "two words"


# ── a source's own list ─────────────────────────────────────────────────────

def test_a_sync_adds_updates_and_closes_and_never_brings_back_a_dismissed_one(world):
    told = []

    async def hook(ids):
        told.append(list(ids))
    N.on_dismiss("claude", hook)

    async def main():
        await N.sync_source("claude", [{"id": "n1", "text": "one"}, {"id": "n2", "text": "two"}])
        await N.add({"text": "mine", "id": "x1"}, source="api")
        assert {i["id"] for i in N.all_items()} == {"n1", "n2", "x1"}
        await N.sync_source("claude", [{"id": "n1", "text": "one, reworded"}])     # n2 closed at the source
        assert {i["id"]: i["text"] for i in N.all_items()} == {"n1": "one, reworded", "x1": "mine"}
        gone = await N.dismiss(["n1"])
        await asyncio.sleep(0)                                                      # the hook runs as a task
        assert [g["id"] for g in gone] == ["n1"] and told == [["n1"]]
        assert not N.undelivered("claude")
        assert not await N.sync_source("claude", [{"id": "n1", "text": "one, reworded"}])   # stays dismissed
        assert {i["id"] for i in N.all_items()} == {"x1"}
    run(main())


def test_a_dismissal_the_source_missed_is_owed_until_it_stops_listing_it(world):
    async def down(ids):
        raise RuntimeError("bridge down")
    N.on_dismiss("claude", down)

    async def main():
        await N.sync_source("claude", [{"id": "n1", "text": "one"}])
        await N.dismiss(["n1"])
        await asyncio.sleep(0)
        assert N.undelivered("claude") == ["n1"]
        await N.sync_source("claude", [])                  # the source no longer lists it: it has heard
        assert N.undelivered("claude") == []
    run(main())


def test_the_store_survives_a_restart(world):
    run(N.add({"text": "kept", "device": "a", "id": "k1"}))
    run(N.dismiss([]))
    N._items.clear()
    run(N.load())
    assert [i["id"] for i in N.all_items()] == ["k1"]


# ── the ring ────────────────────────────────────────────────────────────────

def test_the_pulse_is_yellow_slow_and_refreshed_on_a_whole_cycle():
    assert N.NOTIFY_ANIM["pattern"] == "pulse" and N.NOTIFY_ANIM["colors"] == [[255, 190, 0]]
    assert (N.REFRESH_S * 1000) % N.NOTIFY_PERIOD_MS == 0       # the restart lands at the dim end
    assert N.NOTIFY_ANIM["ttlSec"] > N.REFRESH_S                # the dead-man outlives a refresh


def test_refresh_paints_those_waiting_and_hands_the_ring_back_after(world):
    world.devices.update(a=dev("a"), b=dev("b"))
    painted, cleared = [], []

    async def paint(d):
        painted.append(d.device_id)

    async def clear(d):
        cleared.append(d.device_id)
    N._paint, N._clear = paint, clear

    async def main():
        await N.add({"text": "x", "device": "a", "id": "n1"})
        await N.refresh_now()
        assert painted == ["a"] and cleared == []
        await N.dismiss(["n1"])
        await N.refresh_now()
        assert cleared == ["a"]
        await N.refresh_now()
        assert cleared == ["a"]                                  # once, not on every pass
    run(main())


def test_the_controller_puts_notifications_over_the_ha_light_and_does_not_double_refresh():
    src = _sources.def_source("paint_ring_light")
    assert src.index("em_notify.anim_for") < src.index("em_ringlight.to_anim")
    assert "em_notify.anim_for" in _sources.def_source("_ring_light_loop")
    assert "em_notify.anim_for" in _sources.def_source("apply_ring_light")


def test_the_spoken_age_reads_naturally():
    now = 1_800_000_000
    assert N.spoken_age(now - 30, now) == "just now"
    assert N.spoken_age(now - 600, now) == "10 minutes ago"
    assert N.spoken_age(now - 3600, now) == "1 hour ago"


# ── the voice tool and the routes ───────────────────────────────────────────

def test_asking_on_one_echo_reads_and_dismisses_for_its_circle(database, world):
    async def main():
        live = SimpleNamespace(device_id="A", capabilities=[], sendspin=None,
                               workflow=SimpleNamespace(active=True, config={"mode": "pipecat", "conversation": "home"}))
        other = SimpleNamespace(device_id="B", capabilities=[], sendspin=None,
                                workflow=SimpleNamespace(active=True, config={"mode": "pipecat", "conversation": "home"}))
        world.devices.update(A=live, B=other)
        await N.add({"text": "Acme wants an answer today.", "title": "Acme offer", "device": "B"})
        key = keys.issue("A", voice=True)
        with patch.object(em_ingressauth, "INGRESS_ONLY", True), patch.object(em_ingressauth, "INGRESS_GATEWAY_IP", "172.30.32.2"):
            async with TestClient(TestServer(await api.create_app())) as client:
                async def call(name, args):
                    r = await client.post("/api/devices/A/voice-workflow/mcp", headers={"Authorization": "Bearer " + key},
                                          json={"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                "params": {"name": name, "arguments": args}})
                    return (await r.json())["result"]
                bad = await call("EchoMuseNotifications", {"action": "shout"})
                assert bad["isError"]
                got = await call("EchoMuseNotifications", {})
                data = json.loads(got["content"][0]["text"])
                assert not got["isError"] and data["count"] == 1
                assert data["notifications"][0]["text"] == "Acme wants an answer today."
                assert N.pending("B")                                   # not said yet: still waiting
                assert N.commit_spoken("A", last_audio=N.time.monotonic())   # the reply played
                await asyncio.sleep(0)
                assert not N.pending("B")                               # gone on the other Echo too
                again = json.loads((await call("EchoMuseNotifications", {"action": "read"}))["content"][0]["text"])
                assert again["count"] == 0
    run(main())


def test_anyone_signed_in_may_list_and_only_an_admin_may_add_or_dismiss(world, monkeypatch):
    import em_routes_notify as R
    from unittest.mock import AsyncMock

    def as_role(role):
        monkeypatch.setattr(R.auth, "resolve_session", AsyncMock(return_value={"role": role} if role else None))

    class Req(dict):
        def __init__(self, body, query):
            super().__init__()
            self.json, self.query = AsyncMock(return_value=body), query

    def req(body=None, query=None):
        return Req(body or {}, query or {})

    async def go():
        as_role(None)
        assert (await R._list(req())).status == 401
        as_role("readonly")
        assert (await R._list(req())).status == 200
        assert (await R._add(req({"text": "x"}))).status == 403
        assert (await R._dismiss(req({"ids": "all"}))).status == 403
        r = await R._add.__wrapped__(req({"text": "Bins out tonight.", "title": "Bins", "source": "spoofed"}))
        item = json.loads(r.text)
        assert r.status == 200 and item["source"] == "api" and item["device"] == ""
        assert (await R._add.__wrapped__(req({"text": ""}))).status == 400
        r = await R._list.__wrapped__(req())
        assert [i["title"] for i in json.loads(r.text)["items"]] == ["Bins"]
        assert (await R._dismiss.__wrapped__(req({"ids": "x"}))).status == 400
        r = await R._dismiss.__wrapped__(req({"ids": "all"}))
        assert json.loads(r.text)["dismissed"] == [item["id"]] and not N.all_items()
    run(go())


def test_nothing_on_the_voice_wake_or_audio_path_imports_it():
    allowed = {"em_controller", "em_notify", "em_routes_notify", "em_api", "em_workflow_tools", "em_claude_bridge"}
    for path in _sources.MODULES:
        if path.stem in allowed:
            continue
        assert "em_notify" not in _sources.code_only(_sources.source(path)), f"{path.stem} uses em_notify"


# ── the Claude bridge's notifications ───────────────────────────────────────

def test_the_bridge_sync_takes_its_list_and_repeats_an_owed_dismissal(world, monkeypatch):
    calls = []
    listed = [{"id": "c1", "title": "Sam", "text": "Sam is waiting.", "device": "G090", "created": 1.0}]

    async def fake(method, path, body=None, **_):
        calls.append((method, path, body))
        if path == "/notifications":
            return {"rev": 3, "items": listed}
        return {"heard": body["ids"]}
    monkeypatch.setattr(cb, "_call", fake)

    async def main():
        await cb.sync_notifications()
        assert [i["id"] for i in N.all_items()] == ["c1"] and N.all_items()[0]["source"] == "claude"
        N._dismissed["c1"] = {"source": "claude", "at": 1, "told": False}
        N._items.clear()
        await cb.sync_notifications()
        assert ("POST", "/notifications/heard", {"ids": ["c1"]}) in calls
        assert not N.undelivered("claude") and not N.all_items()
    run(main())


def test_a_notify_event_is_a_nudge_and_never_spoken():
    assert cb.spoken_instruction({"type": "notify", "device": "G090"}) is None
    src = _sources.def_source("em_claude_bridge.poll_loop")
    assert 'event.get("type") != "notify"' in src and "notify_rev" in src


# ── read means said: dismissed once the reply plays (2026-12-04) ────────────

def test_a_read_is_dismissed_only_once_a_reply_played_after_it(world):
    told = []

    async def hook(ids, spoken=True):
        told.append((list(ids), spoken))
    N.on_dismiss("claude", hook)

    async def main():
        await N.sync_source("claude", [{"id": "n1", "text": "one"}])
        before = N.time.monotonic() - 1
        assert [i["id"] for i in N.stage("A")] == ["n1"]
        assert N.commit_spoken("A", last_audio=before) == []        # audio from before the read
        assert N.staged("A") == ["n1"]
        N.drop_staged("A")                                          # the session ended unsaid
        await asyncio.sleep(0)
        assert [i["id"] for i in N.all_items()] == ["n1"] and told == []
        N.stage("A")
        assert N.commit_spoken("A", last_audio=N.time.monotonic()) == ["n1"]
        N.drop_staged("A")                                          # the session end right after keeps it said
        await asyncio.sleep(0.1)                                    # the dismissal saves in a thread
        assert not N.all_items() and told == [(["n1"], True)]
    run(main())


def test_a_clear_stops_the_ring_and_tells_the_source_nothing_was_said(world):
    told = []

    async def hook(ids, spoken=True):
        told.append((list(ids), spoken))
    N.on_dismiss("claude", hook)

    async def main():
        await N.sync_source("claude", [{"id": "n1", "text": "one"}])
        await N.take("A", spoken=False)
        await asyncio.sleep(0.1)
        assert not N.all_items() and told == [(["n1"], False)]
    run(main())


def test_an_owed_clear_is_repeated_as_unspoken(world, monkeypatch):
    calls = []

    async def fake(method, path, body=None, **_):
        calls.append((method, path, body))
        listed = [{"id": "c1", "text": "one"}, {"id": "c2", "text": "two"}]      # still listed: still owed
        return {"rev": 1, "items": listed} if path == "/notifications" else {}
    monkeypatch.setattr(cb, "_call", fake)
    N._dismissed["c1"] = {"source": "claude", "at": 1, "told": False, "spoken": False}
    N._dismissed["c2"] = {"source": "claude", "at": 1, "told": False}
    run(cb.sync_notifications())
    assert ("POST", "/notifications/heard", {"ids": ["c2"]}) in calls
    assert ("POST", "/notifications/heard", {"ids": ["c1"], "spoken": False}) in calls


def test_the_workflow_says_when_a_reply_is_done_without_importing_notify():
    src = _sources.def_source("em_workflow.on_event")
    assert "reply_done_hooks" in src
    assert "session_end_hooks" in _sources.def_source("em_workflow._end_session")
    ctl = _sources.code_only(_sources.source(next(p for p in _sources.MODULES if p.stem == "em_controller")))
    assert "em_workflow.reply_done_hooks.append(em_notify.commit_spoken)" in ctl
    assert "em_workflow.session_end_hooks.append(em_notify.drop_staged)" in ctl
