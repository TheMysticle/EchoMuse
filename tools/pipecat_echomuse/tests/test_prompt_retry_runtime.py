"""A controller prompt whose Gemini session is lost before it is answered is sent again.

Field 2026-11-15, 21:04:17: Gemini Live refused the first PC-task question with
"1007 Precondition check failed" and closed the session; the add-on had already
taken the prompt, so the Echo span for 30 s and the question was never heard.
"""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import echomuse


def service():
    session = SimpleNamespace(send_realtime_input=AsyncMock())
    s = SimpleNamespace(_session=session, _ready_for_realtime_input=True, _disconnecting=False,
                        _needs_initial_turn_complete_message=False, _user_is_speaking=False,
                        _bot_is_responding=False, _em_response_task=None)
    return s, session


def texts(session):
    return [c.kwargs["text"] for c in session.send_realtime_input.await_args_list if "text" in c.kwargs]


def test_a_prompt_lost_with_its_session_goes_again_on_the_next_one():
    async def main():
        s, first = service()
        await echomuse.take_prompt(s, SimpleNamespace(text="How wide is the capsule?"))
        assert len(texts(first)) == 1
        assert echomuse.prompt_lost(s)                      # 1007: the session closes
        s._session = None
        assert not await echomuse.flush_prompt(s)          # nothing to send it to yet
        _, second = service()
        s._session = second
        assert await echomuse.flush_prompt(s)              # the resumed session is ready
        assert texts(second) == [echomuse.PROMPT_AGAIN + texts(first)[0]]
    asyncio.run(main())


def test_an_answered_prompt_is_not_sent_again():
    async def main():
        s, session = service()
        await echomuse.take_prompt(s, SimpleNamespace(text="Done."))
        echomuse.prompt_answered(s)                         # turn_complete
        assert not echomuse.prompt_lost(s)
        assert not await echomuse.flush_prompt(s)
        assert len(texts(session)) == 1
    asyncio.run(main())


def test_it_is_sent_again_once_only():
    async def main():
        s, session = service()
        await echomuse.take_prompt(s, SimpleNamespace(text="Which material?"))
        assert echomuse.prompt_lost(s)
        assert await echomuse.flush_prompt(s)
        assert not echomuse.prompt_lost(s)                  # lost twice: given up
        assert not await echomuse.flush_prompt(s)
        assert len(texts(session)) == 2
    asyncio.run(main())


def test_a_stale_prompt_is_not_sent_again():
    async def main():
        s, session = service()
        await echomuse.take_prompt(s, SimpleNamespace(text="Ready."))
        assert echomuse.prompt_lost(s)
        at = s._em_prompt[0]
        assert not await echomuse.flush_prompt(s, now=at + echomuse.PROMPT_WAIT_S + 1)
        assert len(texts(session)) == 1
    asyncio.run(main())


def test_a_newer_prompt_is_not_replaced_by_the_lost_one():
    async def main():
        s, session = service()
        await echomuse.take_prompt(s, SimpleNamespace(text="old"))
        s._em_prompt = (s._em_prompt_sent[0], "new")        # arrived while it was in flight
        assert not echomuse.prompt_lost(s)
        assert s._em_prompt[1] == "new"
    asyncio.run(main())


def test_a_prompt_never_goes_into_an_open_interrupt_window_it_reconnects_instead():
    # Field 2026-11-23: activity_end then the prompt was refused with 1007
    # every time; a clean (resumed) session takes it from _handle_session_ready.
    async def main():
        s, session = service()
        s._em_interrupt_activity = True
        s._reconnect = AsyncMock()
        await echomuse.take_prompt(s, SimpleNamespace(text="The draft is ready."))
        await asyncio.sleep(0)
        assert session.send_realtime_input.await_count == 0
        s._reconnect.assert_awaited_once()
        assert s._em_prompt is not None                     # kept for the new session
        await echomuse.flush_prompt(s)                      # still open: one reconnect only
        await asyncio.sleep(0)
        s._reconnect.assert_awaited_once()
        s._em_interrupt_activity = False                    # what _disconnect does
        assert await echomuse.flush_prompt(s)
        assert texts(session) == [echomuse.PROMPT_NOTE.format(text="The draft is ready.")]
    asyncio.run(main())
