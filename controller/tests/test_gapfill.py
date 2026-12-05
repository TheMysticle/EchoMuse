"""em_gapfill: silence in the gaps of an answer's gated turn stream, and only there."""
import asyncio
import random

import em_gapfill

FRAME = bytes(160)          # stands for one GAP_S frame


def _get(queue, gated=lambda: True, epoch=lambda: 7):
    return em_gapfill.next_frame(queue, gated, epoch, FRAME)


def test_a_stream_the_echo_stopped_is_filled_with_silence_at_its_own_cadence():
    async def main():
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        t0 = loop.time()
        out = [await _get(queue) for _ in range(10)]
        took = loop.time() - t0
        assert out == [(7, FRAME)] * 10
        # HOLD_S before the first, then one frame per GAP_S: never faster than real time.
        assert took >= em_gapfill.HOLD_S + 9 * em_gapfill.GAP_S - 0.02
        assert took < em_gapfill.HOLD_S + 10 * em_gapfill.GAP_S + 0.15
    asyncio.run(main())


def test_jittery_speech_gets_no_silence_spliced_into_it():
    """2026-11-18 03:21: frames up to ~2 frames late had silence put between the words
    (46-62% of the samples real); late frames and the burst after them must add nothing."""
    async def main():
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        rng = random.Random(4)
        n = 40
        start = loop.time()
        for k in range(n):        # on time on average, each up to 2.5 frames late
            loop.call_at(start + k * em_gapfill.GAP_S + rng.uniform(0, 2.5 * em_gapfill.GAP_S),
                         queue.put_nowait, (7, b'\1' * len(FRAME)))
        out = [await _get(queue) for _ in range(n)]
        assert all(pcm != FRAME for _, pcm in out), "silence was spliced into speech"
    asyncio.run(main())


def test_a_pause_after_speech_is_filled_and_speech_resuming_is_not():
    async def main():
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        speech = (7, b'\1' * len(FRAME))
        for _ in range(5):                    # 0.4 s of answer, all at once (the prebuffer)
            queue.put_nowait(speech)
        got = [await _get(queue) for _ in range(5)]
        assert got == [speech] * 5
        t0 = loop.time()
        pause = [await _get(queue) for _ in range(8)]   # the Echo gated: nothing comes
        assert pause == [(7, FRAME)] * 8 and loop.time() - t0 >= 0.4 + em_gapfill.HOLD_S + 7 * em_gapfill.GAP_S - 0.05
        # The talker resumes at real-time cadence: every frame is theirs.
        base = loop.time()
        for k in range(10):
            loop.call_at(base + k * em_gapfill.GAP_S, queue.put_nowait, speech)
        assert [await _get(queue) for _ in range(10)] == [speech] * 10
    asyncio.run(main())


def test_not_gated_waits_for_real_audio_and_gating_again_starts_afresh():
    async def main():
        queue = asyncio.Queue()
        gated = [False]
        waiting = asyncio.ensure_future(_get(queue, lambda: gated[0]))
        await asyncio.sleep(em_gapfill.HOLD_S * 2)
        assert not waiting.done()                                 # not gated: waits for real audio
        queue.put_nowait((8, b'later'))
        assert await waiting == (8, b'later')
        gated[0] = True                                           # a new answer stream: no debt carried over
        queue.put_nowait((7, FRAME))
        assert await _get(queue, lambda: gated[0]) == (7, FRAME)
    asyncio.run(main())


def test_a_frame_that_arrives_during_the_wait_is_never_lost():
    async def main():
        loop = asyncio.get_running_loop()
        queue = asyncio.Queue()
        out = []
        for n in range(20):
            if n % 3 == 0:
                loop.call_later(em_gapfill.HOLD_S * .99, queue.put_nowait, (1, b'%d' % n))
            out.append(await _get(queue, epoch=lambda: 1))
        await asyncio.sleep(em_gapfill.HOLD_S)          # the last one scheduled lands
        while not queue.empty():
            out.append(queue.get_nowait())
        assert [f for _, f in out if f != FRAME] == [b'%d' % n for n in range(0, 20, 3)]
    asyncio.run(main())
