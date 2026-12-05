"""Gemini Live's 120 s close (2026-11-23): an idle session is renewed before it, never a busy one."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import echomuse  # noqa: E402


def idle(**extra):
    reconnects = []

    async def reconnect():
        reconnects.append(True)
    return SimpleNamespace(_session=object(), _disconnecting=False, _ready_for_realtime_input=True,
                           _needs_initial_turn_complete_message=False, _user_is_speaking=False,
                           _bot_is_responding=False, _em_response_task=None, _session_resumption_handle="h1",
                           _reconnect=reconnect, **extra), reconnects


def test_an_idle_session_is_renewed_and_a_busy_one_is_not():
    async def run(service, busy_for=0.0):
        loop = asyncio.get_running_loop()
        service._em_session_at = started = loop.time()
        if busy_for:
            loop.call_later(busy_for, lambda: setattr(service, "_user_is_speaking", False))
        await echomuse._renew_when_idle(service, started, at_s=0.01, by_s=0.3, step_s=0.01)
        await asyncio.sleep(0.01)

    service, reconnects = idle()
    asyncio.run(run(service))
    assert reconnects == [True]
    busy, reconnects = idle()
    busy._user_is_speaking = True
    asyncio.run(run(busy))
    assert reconnects == []                               # a turn through the whole window is left alone
    late, reconnects = idle()
    late._user_is_speaking = True
    asyncio.run(run(late, busy_for=0.1))
    assert reconnects == [True]                           # renewed at the first idle moment


def test_no_renewal_without_a_resumption_handle_or_with_a_prompt_or_tool_waiting():
    for extra, why in (({"_session_resumption_handle": None}, "no resumption handle"),
                       ({"_em_tools_busy": 1}, "turn in progress"),
                       ({"_em_prompt": (1.0, "x")}, "prompt waiting")):
        service, _ = idle()
        for k, v in extra.items():
            setattr(service, k, v)
        assert echomuse.renewal_problem(service) == why
