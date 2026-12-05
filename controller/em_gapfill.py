"""Silence for the gaps in an answer's turn stream (em_workflow, follow_up_stream).

The bounded turn stream that hears the answer to a question (reopen_uplink)
is gated on speech by the Echo: after vadSilenceMs (900 ms) of quiet it sends
end of speech and STOPS sending audio until the talker resumes. A wake
session's audio never stops like that. Pipecat's VAD controller, given no
audio at all while the user is speaking, forces the end of the user's turn
("no audio received while speaking, forcing speech stop"), so a pause in the
middle of an answer ended it: "you can delete the old draft ..." was cut
after 2.5 s on 2026-11-17. The controller ignores the Echo's end of speech on
an answer (device_endpoint) and the server decides; it can only decide by
HEARING the quiet, so while the stream is gated the gaps are filled with
digital silence, exactly what a wake session would have carried. Silence,
never audio: nothing the microphone hears is added.

Only time the Echo did NOT cover is filled. The first version filled every
wait over one frame (80 ms), and the Echo's frames arrive with more jitter
than that, so silence was spliced BETWEEN the words of an answer: on
2026-11-18 03:21-03:22 only 46-62% of the samples Pipecat received while the
user spoke were real, audio arrived 1.6x faster than real time, Gemini heard
"screen shop" for "screenshot" and the VAD ended answers in the made-up
quiet. Now the audio received since the stream was gated is counted against
the wall clock, and silence goes in only once the stream is HOLD_S behind:
a late frame, and the burst that follows it, add nothing.
"""
import asyncio
import time
import weakref

GAP_S = 0.08                # one frame of the Echo's own cadence (FRAME_BYTES, 80 ms)
HOLD_S = 0.3                # this far behind the wall clock, the Echo has stopped sending

_streams = weakref.WeakKeyDictionary()      # queue -> what this gated stream has carried


async def next_frame(queue, gated, epoch, silence, clock=time.monotonic):
    """The next (epoch, pcm) from `queue`; while `gated()` and the audio received since
    gating fell HOLD_S behind the wall clock, `(epoch(), silence)` instead, one GAP_S
    frame of it at a time. Cancelling a queue.get() never loses an item."""
    stream = _streams.setdefault(queue, {"on": False, "start": 0.0, "audio_s": 0.0})
    if not gated():
        stream["on"] = False
        return await queue.get()
    if not stream["on"]:
        stream.update(on=True, start=clock(), audio_s=0.0)
    wait = stream["start"] + stream["audio_s"] + HOLD_S - clock()
    try:
        if wait <= 0:
            item = queue.get_nowait()
        else:
            item = await asyncio.wait_for(queue.get(), wait)
    except (asyncio.TimeoutError, asyncio.QueueEmpty):
        stream["audio_s"] += GAP_S
        return epoch(), silence
    stream["audio_s"] += GAP_S * len(item[1]) / len(silence) if silence else GAP_S
    return item
