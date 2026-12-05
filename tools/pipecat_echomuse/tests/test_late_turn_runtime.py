"""A request that starts while Gemini Live is reconnecting is opened late, not lost.

2026-11-15, 20:42:45 and 21:00:02: the wake landed in the ~0.6 s Gemini spends
reconnecting after closing an idle session; the turn started with ready=False,
no activity_start was ever sent, and Gemini discarded the whole request.
"""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import echomuse


def frame(n=3200, byte=1):
    return SimpleNamespace(audio=bytes([byte]) * n, sample_rate=16000, num_channels=1)


def service():
    session = SimpleNamespace(send_realtime_input=AsyncMock())
    s = SimpleNamespace(_vad_disabled=True, _user_is_speaking=True, _session=None,
                        _ready_for_realtime_input=False, _disconnecting=False,
                        _flush_user_audio_preroll=AsyncMock(), _handle_send_error=AsyncMock())
    return s, session


def test_audio_is_held_while_reconnecting_and_the_turn_opened_when_ready():
    async def main():
        s, session = service()
        sent = AsyncMock()
        await echomuse.send_user_audio(s, frame(byte=1), sent)
        await echomuse.send_user_audio(s, frame(byte=2), sent)
        sent.assert_not_awaited()                                  # nothing to send it to yet
        s._session, s._ready_for_realtime_input = session, True
        await echomuse.send_user_audio(s, frame(byte=3), sent)
        calls = session.send_realtime_input.await_args_list
        assert 'activity_start' in calls[0].kwargs                 # the window opens first
        assert calls[1].kwargs['audio'].data == bytes([1]) * 3200 + bytes([2]) * 3200
        sent.assert_awaited_once()                                 # then the live audio, as usual
        s._flush_user_audio_preroll.assert_awaited_once()
        await echomuse.send_user_audio(s, frame(byte=4), sent)
        assert session.send_realtime_input.await_count == 2       # opened once only
    asyncio.run(main())


def test_a_turn_opened_normally_is_left_alone():
    async def main():
        s, session = service()
        s._session, s._ready_for_realtime_input = session, True
        await echomuse.start_live_activity(s, frame(), AsyncMock())
        sent = AsyncMock()
        await echomuse.send_user_audio(s, frame(), sent)
        session.send_realtime_input.assert_not_awaited()
        sent.assert_awaited_once()
    asyncio.run(main())


def test_the_hold_is_bounded_and_ends_with_the_turn():
    async def main():
        s, _ = service()
        for _ in range(100):                                       # 10 s of audio
            await echomuse.send_user_audio(s, frame(), AsyncMock())
        assert len(s._em_held_audio) == int(16000 * 2 * echomuse.LATE_START_MAX_S)
        echomuse.end_live_activity(s)
        assert s._em_held_audio is None and not s._em_activity_open
    asyncio.run(main())


def test_audio_between_turns_is_not_held():
    async def main():
        s, _ = service()
        s._user_is_speaking = False
        sent = AsyncMock()
        await echomuse.send_user_audio(s, frame(), sent)
        sent.assert_awaited_once()                                 # Pipecat's own pre-roll path
        assert getattr(s, '_em_held_audio', None) is None
    asyncio.run(main())
