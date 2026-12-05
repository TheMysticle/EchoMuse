"""Per-authenticated-session EchoMuse options; no global Pipecat config edits."""
import asyncio
import base64
import binascii
import functools
import json
import re
from urllib.parse import urlsplit

try:
    from app import transcription_languages
except ImportError:
    # From the source tree: the add-on's own tests run beside this file, and
    # the controller's suite loads it by path, where only this file's own
    # directory can supply its sibling.
    import os
    import sys
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import transcription_languages

PROFILES = {
    # Alarm-stop failure 2026-10-22: every frame stayed below 0.7 (peaks
    # 0.59/0.69), so the live service never received a user-speech start.
    # Use Silero's default confidence for the sensitive profile; retain the
    # duration and volume gates so an isolated peak is still not speech.
    "responsive": {"confidence": 0.5, "start_secs": 0.12, "min_volume": 0.02},
    "balanced": {"confidence": 0.8, "start_secs": 0.30, "min_volume": 0.04},
    "low": {"confidence": 0.85, "start_secs": 0.45, "min_volume": 0.06},
}


def composed_instructions(settings, language):
    """Compact session policy; keep the realtime provider's existing prompt."""
    rules = [
        "EchoMuse voice rules: Confirm completed actions in a few words, then stop; no offers or optional follow-up questions. "
        "After confirming or answering, stop immediately. Never offer extra help, never explain how the system works "
        "(Claude, tasks, printing, this speaker), and never tack on a closing question unless you genuinely need a "
        "missing detail to proceed. Home device confirmations stay ultra-short; Claude replies may sound conversational. "
        "Only for a required missing detail, call EchoMuseRequestContinuation before asking one short question; "
        "never in the same turn as an action. A clock time with no day is its next occurrence "
        "(today if still ahead, otherwise tomorrow); never ask which day.",
        (transcription_languages.reply_rule(language) or "").strip() or
        f"Reply in {language or 'en'} unless the user clearly speaks another language. "
        "Do not switch for accents, short speech, foreign names/titles or tool results.",
        (f"Speaker area: {settings['area']}." if settings.get('area') else
         "Use the speaker's current HA area.") + " Explicit room/device targets take precedence.",
    ]
    scheduler = settings.get('scheduler') or {}
    if scheduler:
        rules.append(
            "Bare stop/pause: call EchoMuseStop once. It stops one item: a ringing alert, else this speaker's music, else a running timer. "
            "Report only stopped and errors; never change left_running. A second user stop handles the next item. "
            "If stopped is empty and the result has area_pause, HA was already asked to pause this speaker's room: report its answer "
            "and touch no other room. Only if stopped is empty with no errors and no area_pause, inspect HA context and pause playing players in this speaker's area "
            "and cancel only an active HA timer there. Never cancel future alarms/reminders.")
        rules.append(
            "Untargeted volume: use EchoMuseVolume for this speaker only. Use HA volume tools only for an explicit other device/room.")
    else:
        rules.append(
            "Bare stop/pause: inspect HA context; pause only playing players in this speaker's area and cancel only an active HA timer there. "
            "Never cancel future alarms/reminders. Untargeted volume changes only this speaker's player, never all room players.")
    if scheduler.get('schedules'):
        rules.append(
            "Use EchoMuse scheduler tools for timers/alarms/reminders; confirm saves only after device acknowledgment. "
            "Bare snooze: inspect EchoMuseList; snooze only the ringing alert.")
    rules.extend([
        timezone_rule(settings),
        "Bare play/resume/continue without a title: unpause this speaker's own player; never search for generic music or call play_media. "
        "For specific music, call play_media directly with plain title/artist. Success means playback started: no search first, "
        "verification or repeat call. Never invent Spotify URIs/playlist IDs; reuse only search-returned IDs.",
        "Use exact HA area and device names as GetLiveContext lists them, never underscore substitutions and never "
        "translated into the user's language: 'lampa podłogowa' means the device listed as Floor Lamp. On an unknown-area "
        "or no-entity-matched error, inspect GetLiveContext and retry "
        "with the real name instead of asking the user. Maximum two GetLiveContext calls per turn; then answer from results or explain failure.",
        "Volume numbers are percentages: volume 10 means volume_level 10, never multiply by ten.",
    ])
    return "\n" + "\n".join(rules)


def timezone_rule(settings):
    """The household's zone by NAME, never a time or an offset.

    A Gemini Live session resumes for hours, so a time written into its
    instructions goes stale, across a clock change included. A zone name does
    not, and with it known the controller applies the offset itself.
    """
    zone = settings.get("timezone")
    if not zone:
        return "Ask if the timezone for a calendar alarm/reminder is unknown. " + clock_rule(None)
    return (f"Household time zone: {zone}. Give alarm/reminder times as the local clock time, without an offset. "
            + clock_rule(zone))


def clock_rule(zone, now=None):
    """Every time question is answered from GetDateTime.

    Gemini Live has a clock, and it runs on UTC: asked the time in Warsaw at
    21:47 CET it answered exactly an hour behind (2026-11-03). Telling it the
    offset (999f4f9) made it convert correctly 22 times in 23, and the miss
    was still an hour out, so the user chose to fetch the time on every
    question: GetDateTime answers from HA in about 25 ms, and the whole turn
    costs about 0.5 s more than one with no tool call, because Gemini then
    replies in two steps. Its own clock is named so it does not trust it,
    and no time is written here, so nothing goes stale in a long session.
    """
    return ("For any question about the current time, date or weekday, call GetDateTime every time it is "
            "asked and answer only from its result, said plainly. Never answer from your own clock, which runs "
            "on UTC and is not the household's time, nor from an earlier answer in the conversation.")


TOOL_HINTS_MAX = 12 * 1024          # = em_claude_bridge.HINTS_HEADER_MAX
_TOOL_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,63}")
_HINT_WORDS = re.compile(r"[a-z0-9 ]{0,4000}")
_HINT_FLAGS = ("read_only", "prompt_answer", "follow_up", "name_ok")


def tool_hints(value):
    """An external bridge's tools and heard-check hints (X-EchoMuse-Tool-Hints, base64url JSON
    from the controller's em_claude_bridge), or None when absent or malformed. A malformed
    header is dropped whole: its tools are then not admitted, and nothing else changes."""
    if not value or len(value) > TOOL_HINTS_MAX:
        return None
    try:
        data = json.loads(base64.urlsafe_b64decode(value.encode("ascii")))
    except (ValueError, binascii.Error, UnicodeError):
        return None
    if not isinstance(data, dict):
        return None
    tools, families, stems = data.get("tools"), data.get("families") or {}, data.get("stems") or {}
    if (not isinstance(tools, dict) or len(tools) > 64 or not isinstance(families, dict)
            or not isinstance(stems, dict) or len(stems) > 64):
        return None
    if not all(isinstance(k, str) and _TOOL_NAME.fullmatch(k) and isinstance(v, str) and _HINT_WORDS.fullmatch(v)
               for k, v in families.items()):
        return None
    if not all(isinstance(k, str) and k.strip() and _HINT_WORDS.fullmatch(k) and isinstance(v, str)
               and _HINT_WORDS.fullmatch(v) for k, v in stems.items()):
        return None
    out = {}
    for name, hint in tools.items():
        # Never one of the controller's own tools or Home Assistant's.
        if (not isinstance(name, str) or not _TOOL_NAME.fullmatch(name)
                or name.startswith(("EchoMuse", "Hass", "GetLiveContext", "GetDateTime")) or not isinstance(hint, dict)):
            return None
        clean = {k: hint[k] for k in _HINT_FLAGS if hint.get(k) is True}
        if isinstance(hint.get("family"), str) and hint["family"] in families:
            clean["family"] = hint["family"]
        when = hint.get("read_only_when")
        if isinstance(when, dict):
            clean["read_only_when"] = {k: [x for x in v if isinstance(x, str)][:16] for k, v in list(when.items())[:4]
                                       if isinstance(k, str) and isinstance(v, list)}
        words = hint.get("consent_words")
        if isinstance(words, list):
            clean["consent_words"] = [w for w in words if isinstance(w, str) and _HINT_WORDS.fullmatch(w)][:100]
        out[name] = clean
    return {"tools": out, "families": families, "stems": stems}


def options(headers, authenticated):
    # A public/no-secret satellite endpoint must not accept MCP credentials or
    # server URLs from arbitrary clients. Existing public clients still work.
    if not authenticated or not (headers.get("x-echomuse-barge-in") or headers.get("x-echomuse-scheduler-url")):
        return {}
    profile = headers.get("x-echomuse-barge-in", "balanced")
    result = {"barge_in": profile if profile in PROFILES else "balanced"}
    result["interrupt_by"] = headers.get("x-echomuse-interrupt-by", "voice")
    satellite_mac = headers.get("x-echomuse-satellite-mac", "").strip()
    if satellite_mac:
        result["satellite_mac"] = satellite_mac
    timezone = headers.get("x-echomuse-timezone", "").strip()
    if timezone:
        result["timezone"] = timezone
    url = headers.get("x-echomuse-scheduler-url", "")
    token = headers.get("x-echomuse-scheduler-token", "")
    if url and token:
        parts = urlsplit(url)
        if (parts.scheme not in {"http", "https"} or not parts.hostname
                or parts.username or parts.password or parts.query or parts.fragment
                or not parts.path.endswith("/voice-workflow/mcp")
                or not token.startswith("emvoice.")):
            raise ValueError("Invalid EchoMuse scheduler configuration")
        result["scheduler"] = {
            "id": "echomuse", "name": "EchoMuse controls for this speaker",
            "url": url, "token": token, "prefer_unprefixed": True,
            "schedules": headers.get("x-echomuse-local-schedules", "false").lower() == "true",
        }
        # An external bridge's tools, listed by the same endpoint (em_claude_bridge).
        if hints := tool_hints(headers.get("x-echomuse-tool-hints", "")):
            result["scheduler"]["hints"] = hints
    area = headers.get("x-echomuse-area", "").strip()
    if area:
        result["area"] = area[:160]
    return result


def vad_analyzer(settings, fallback):
    profile = settings.get("barge_in")
    if profile not in PROFILES:
        return fallback()
    from pipecat.audio.vad.silero import SileroVADAnalyzer
    from pipecat.audio.vad.vad_analyzer import VADParams
    return _logging_vad(SileroVADAnalyzer)(params=VADParams(**PROFILES[profile], stop_secs=0.3))


def _logging_vad(base):
    """Silero VAD that says what it heard, for a turn that logs no user start.

    Field log 2026-10-19: an alarm wake produced eight seconds of ingress
    windows and not one `User started speaking`, so nothing could tell a
    detector that heard no speech from one that heard it under its bar, or one
    that began the session already "speaking". This logs the state on every
    change and a one-line summary about once a second of audio: peak
    confidence, frames at or over the bar, peak volume. It costs two compares
    per VAD frame in the executor thread that already computes them, and a
    log call per second and per state change, so the audio path is unchanged.
    """
    try:
        from loguru import logger
    except ImportError:  # a test environment without Pipecat's own dependencies
        return base

    class LoggingVAD(base):
        _frames = 0
        _peak_conf = 0.0
        _peak_vol = 0.0
        _over = 0
        _run_over = 0
        _longest_run = 0
        _seen_state = None

        def voice_confidence(self, buffer):
            confidence = super().voice_confidence(buffer)
            # Silero returns a numpy array; track a float and hand back the original.
            seen = float(getattr(confidence, "item", lambda: confidence)())
            self._frames += 1
            self._peak_conf = max(self._peak_conf, seen)
            if seen >= self._params.confidence:
                self._over += 1
                self._run_over += 1
                self._longest_run = max(self._longest_run, self._run_over)
            else:
                self._run_over = 0
            return confidence

        def _run_analyzer(self, buffer):
            before = self._frames
            state = super()._run_analyzer(buffer)
            if before != self._frames:
                self._peak_vol = max(self._peak_vol, self._prev_volume)
            if state != self._seen_state:
                logger.debug("VAD state {} -> {} (starting={} stopping={})", getattr(self._seen_state, "name", None), state.name,
                             self._vad_starting_count, self._vad_stopping_count)
                self._seen_state = state
            if self._frames >= 31:
                logger.debug("VAD window: state={} peak_confidence={:.2f} frames_over_bar={}/{} bar={} peak_volume={:.3f} min_volume={} longest_confidence_run_ms={:.0f} start_ms={:.0f}",
                             state.name, self._peak_conf, self._over, self._frames, self._params.confidence,
                             self._peak_vol, self._params.min_volume,
                             self._longest_run * self.num_frames_required() / self.sample_rate * 1000,
                             self._params.start_secs * 1000)
                self._frames = self._over = 0
                self._peak_conf = self._peak_vol = 0.0
                self._longest_run = self._run_over
            return state

    return LoggingVAD


def composed_turn_start_strategies(settings):
    """VAD delimits speech; explicit wake/interrupt messages own wake barge-in."""
    from pipecat.turns.user_start.vad_user_turn_start_strategy import VADUserTurnStartStrategy

    voice_interruptions = settings.get("interrupt_by") != "wake"
    # The controller already enters listening on wake. A VAD-generated user
    # start would also serialize a listening phase and reopen its closed mic.
    return [VADUserTurnStartStrategy(
        enable_interruptions=voice_interruptions,
        enable_user_speaking_frames=voice_interruptions,
    )]


# A session starts 260 ms before the wake word's crossing (docs/listening.md,
# "The first audio of a session"), so its first speech is the end of the wake
# word. Said with a pause before the command, that tail is a speech segment of
# its own, and with stop_secs 0.3 and a 0.2 s turn timeout the turn ended
# before the command was said: Gemini got "...xa" and answered a sentence it
# invented ("I'm going to go to the store.", 2026-11-12 14:16:48 and 14:16:53,
# both segments under 50 ms of wall time because the held pre-roll arrives as
# one burst). Lengths are therefore counted in AUDIO received, never wall time.
SESSION_GAP_S = 1.0      # no audio this long: the next audio is a new session
WAKE_TAIL_WINDOW_S = 0.8  # a segment starting this early is the wake word's
WAKE_TAIL_MAX_S = 0.5    # at most this much speech is a tail, not a command
WAKE_PAUSE_S = 1.5       # how long to wait for the command after the tail
# The pause that ends a Gemini Live turn, after the VAD's own stop_secs (0.3 s):
# 1.0 s of quiet in all. The Echo's own endpoint ends a turn too (device_endpoint),
# so its vadSilenceMs must be 1000 for this to hold.
# It was 0.2 (0.5 s in all) and a thinking pause ended a request mid-sentence:
# "Ask Claude to respond to the <brand> uh email." was all Gemini got at
# 2026-11-18 01:11:30, while the Echo heard eight more seconds of speech.
# It was 0.6 (0.9 s) until 2026-11-22: a 10.7 s request to Claude ("...research ... for
# these dates.") ended at 16:03:19 after about 0.8 s of quiet, and the rest of the sentence
# (the budget and the city) came as its own turn. Pauses the user spoke through that day
# reached 0.8 s. The user chose 1.0 s for every turn (about
# 0.1 s more before each reply) over a longer pause for long requests only.
TURN_PAUSE_S = 0.7


def wake_tail_stop_strategy(base):
    """A turn stop strategy that waits out the pause after the wake word.

    Only the first speech segment of a session, starting in its first
    WAKE_TAIL_WINDOW_S of audio and shorter than WAKE_TAIL_MAX_S, gets
    WAKE_PAUSE_S instead of the usual timeout; speech resuming in that window
    cancels it as any resumed speech does. A command run on from the wake word
    is longer, so it ends exactly as before. If nothing follows, the turn ends
    after WAKE_PAUSE_S, as it did before after 0.2 s.
    """
    import time

    from pipecat.frames.frames import InputAudioRawFrame

    class WakeTailStop(base):
        _em_audio_s = 0.0
        _em_last_audio = None
        _em_first_segment = True
        _em_segment_start = None

        async def process_frame(self, frame):
            if isinstance(frame, InputAudioRawFrame):
                now = time.monotonic()
                if self._em_last_audio is None or now - self._em_last_audio > SESSION_GAP_S:
                    # The Echo streams nothing between sessions (private listening).
                    self._em_audio_s = 0.0
                    self._em_first_segment = True
                    self._em_segment_start = None
                self._em_last_audio = now
                width = 2 * max(1, frame.num_channels)
                self._em_audio_s += len(frame.audio) / width / frame.sample_rate
            return await super().process_frame(frame)

        async def _handle_vad_user_started_speaking(self, frame):
            # The VAD reports a start once start_secs of speech is behind it.
            self._em_segment_start = max(0.0, self._em_audio_s - frame.start_secs)
            await super()._handle_vad_user_started_speaking(frame)

        def em_is_wake_tail(self, stop_secs):
            start = self._em_segment_start
            if not self._em_first_segment or start is None:
                return False
            speech = self._em_audio_s - stop_secs - start
            return start < WAKE_TAIL_WINDOW_S and speech < WAKE_TAIL_MAX_S

        async def _handle_vad_user_stopped_speaking(self, frame):
            tail = self.em_is_wake_tail(frame.stop_secs)
            self._em_first_segment = False
            if not tail:
                await super()._handle_vad_user_stopped_speaking(frame)
                return
            usual, self._user_speech_timeout = self._user_speech_timeout, WAKE_PAUSE_S
            try:
                await super()._handle_vad_user_stopped_speaking(frame)
            finally:
                self._user_speech_timeout = usual
            try:
                from loguru import logger
                logger.debug("Wake word tail heard on its own; waiting {:.1f}s for the command", WAKE_PAUSE_S)
            except ImportError:
                pass

    return WakeTailStop


# Cartesia closes a streaming socket after five minutes without a message and
# has no keepalive. Pipecat reconnects when it notices, but text sent in the
# same moment goes to a socket that is closing and is lost: the reply was
# generated, the speech never arrived, and the error that followed made the
# controller drop the connection (2026-10-19, "what's the indoor temperature").
CARTESIA_IDLE_REFRESH_S = 240.0


def cartesia_idle_refresh(base):
    """A Cartesia TTS service that renews its own socket before Cartesia ends it.

    After CARTESIA_IDLE_REFRESH_S without a request the socket is closed from
    our side, when nothing can be in flight, and Pipecat's own receive loop
    reconnects as it already does for the server's close. A request arriving
    in the few hundred milliseconds of that reconnect is handled by Pipecat's
    existing "socket closed, connect first" check in run_tts. Nothing is added
    to a request that finds a live socket, so it costs no latency.
    """
    import asyncio
    from loguru import logger

    class IdleRefreshCartesia(base):
        idle_refresh_s = CARTESIA_IDLE_REFRESH_S
        _em_active = 0.0
        _em_refresher = None

        def _em_touch(self):
            self._em_active = asyncio.get_running_loop().time()

        async def _connect_websocket(self):
            await super()._connect_websocket()
            self._em_touch()
            if self._em_refresher is None or self._em_refresher.done():
                self._em_refresher = self.create_task(self._em_refresh_idle(), "echomuse_cartesia_refresh")

        async def run_tts(self, text, context_id):
            self._em_touch()
            async for frame in super().run_tts(text, context_id):
                yield frame

        async def _em_refresh_idle(self):
            loop = asyncio.get_running_loop()
            while True:
                await asyncio.sleep(max(min(1.0, self.idle_refresh_s / 2),
                                        self.idle_refresh_s - (loop.time() - self._em_active)))
                if loop.time() - self._em_active < self.idle_refresh_s:
                    continue
                socket = getattr(self, "_websocket", None)
                if socket is not None and getattr(getattr(socket, "state", None), "name", "") == "OPEN":
                    logger.debug("Cartesia socket idle for {:.0f}s; renewing it before Cartesia ends it",
                                 self.idle_refresh_s)
                    self._em_touch()           # the reconnect restarts the clock
                    await socket.close()

    return IdleRefreshCartesia


_PREAMBLE_ROLES = ("system", "developer")


def trim_messages(messages, max_messages):
    """The conversation cut to its newest `max_messages`, starting at something a model accepts.

    A tool call and its result are separate messages and must stay together:
    a result with no call before it is refused by OpenAI-style providers, and
    a plain "last N" cut can start exactly there. So the cut moves forward to
    the next user message, which means "up to" N, never more. System and
    developer messages are kept wherever they are. Entries that are not dicts
    (Gemini's thought signatures ride beside the messages they belong to) are
    not counted and stay with what follows them. 0 keeps everything.
    """
    items = list(messages)
    if max_messages <= 0:
        return items
    body = [i for i, m in enumerate(items)
            if isinstance(m, dict) and m.get("role") not in _PREAMBLE_ROLES]
    if len(body) <= max_messages:
        return items
    start = body[-max_messages]
    users = [i for i in body if items[i].get("role") == "user"]
    later = [i for i in users if i >= start]
    if later:
        start = later[0]
    elif users:
        start = users[-1]           # the newest user message, whole turn after it
    else:
        start = body[-1]
    return [m for i, m in enumerate(items)
            if i >= start or (isinstance(m, dict) and m.get("role") in _PREAMBLE_ROLES)]


def mcp_options(settings, servers, allowlist):
    result = list(servers)
    allowed = list(allowlist)
    if scheduler := settings.get("scheduler"):
        result.append(scheduler)
        if allowed:
            allowed.extend(["EchoMuseStop", "EchoMuseVolume", "EchoMuseNotifications"])
            if scheduler.get("schedules"):
                allowed.extend(["EchoMuseCreate", "EchoMuseList", "EchoMuseAction"])
            # An external bridge's tools, by the names the controller sent with the session
            # (tool_hints); listed by the controller's own endpoint, so naming them admits nothing else.
            allowed.extend(sorted((scheduler.get("hints") or {}).get("tools", {})))
    return result, allowed


CONTINUATION_RESULT = (
    "The user's microphone will reopen briefly after your response. Ask only "
    "the required clarification, then finish that turn without another question."
)


async def answer_continuation(protocol, params, run_llm_off):
    """Record the request and hand the model its result without waiting for the bot to stop.

    Gemini 3 Live speaks and calls a tool in the same turn, and its tools block:
    the turn waits for the result. Pipecat holds a result back while the bot is
    speaking and pushes it when the bot stops, so a call made mid-reply stalled
    the audio for the length of the rest of the reply (3.0s of silence in the
    field) and the late result found a turn that had already ended, leaving it
    open until the next wake. The result is therefore sent to the model at once,
    and the aggregator is told not to send it a second time.

    `llm._tool_result` and `llm._completed_tool_calls` are private to Pipecat's
    Gemini Live service; a service without them (another provider) keeps the
    normal path, which is correct there because it does not block on the result.
    """
    protocol.continuation_requested = True
    llm = params.llm
    send = getattr(llm, "_tool_result", None)
    completed = getattr(llm, "_completed_tool_calls", None)
    if callable(send) and isinstance(completed, set):
        await send(params.tool_call_id, params.function_name, {"value": CONTINUATION_RESULT})
        completed.add(params.tool_call_id)
        await params.result_callback(CONTINUATION_RESULT, properties=run_llm_off())
        return
    await params.result_callback(CONTINUATION_RESULT)


def continuation_schema(protocol):
    """Build a per-satellite tool that explicitly opens one clarification turn."""
    from pipecat.adapters.schemas.function_schema import FunctionSchema
    from pipecat.frames.frames import FunctionCallResultProperties

    async def handler(params):
        await answer_continuation(protocol, params, lambda: FunctionCallResultProperties(run_llm=False))

    return FunctionSchema(
        name="EchoMuseRequestContinuation",
        description=(
            "Request one short user reply when you cannot complete the current request "
            "without a required missing detail. Call this before asking the clarification. "
            "Do not call it for optional follow-up, offers, or conversational questions."
        ),
        properties={},
        required=[],
        handler=handler,
    )


def mark_context_results_sent(service):
    """Stop Pipecat re-sending every old tool result after a reconnect.

    Field log 2026-10-22: Gemini ends the session every ~2.5 minutes and
    Pipecat's `_disconnect` empties `_completed_tool_calls`, but the context
    still holds every tool result of the conversation, and a new session is
    restored or seeded with them as history. After "Stop", the next result
    re-sent 13 historical results as live tool responses alongside the stop
    result. This was followed by 68 unrequested calls (including timer
    creation and vacuum scripts) in the supplied log. Historical results
    must not trigger fresh inference. Mark them sent before the connection
    starts receiving messages; leave IN_PROGRESS calls eligible to deliver
    their result when they actually complete.
    """
    completed = getattr(service, "_completed_tool_calls", None)
    context = getattr(service, "_context", None)
    if not isinstance(completed, set) or context is None:
        return
    for message in context.get_messages():
        if not isinstance(message, dict) or message.get("role") != "tool":
            continue
        if message.get("content") == "IN_PROGRESS":
            continue
        if message.get("tool_call_id"):
            completed.add(message["tool_call_id"])


async def keep_connection(service, run, config):
    """Run Pipecat's Gemini Live connection task, and start over if it dies at connect.

    Field log 2026-10-18: every ~2.5 minutes Gemini ends the session and Pipecat
    reconnects with the saved resumption handle. At 06:48:40 the handle was
    refused ("1008 BidiGenerateContent session expired", 0.8s after connecting)
    and the satellite went deaf for five hours: an alarm rang, "stop" got no
    answer, and the Echo had to be pressed. The refusal comes from the
    `async with connect(...)` line of the connection task, outside the receive
    loop's try, so it never reaches `_handle_connection_error`: the task dies,
    `_session` stays empty, and every later audio frame is dropped without a
    word. Here the failure is counted, the dead handle is dropped (it will be
    refused again; without one Pipecat opens a fresh session and re-seeds the
    conversation from its context) and a reconnect is started from a new task,
    so a task is not cancelling itself. After three failures in a row Pipecat's
    own limit pushes the fatal error, which the controller answers by
    rebuilding the connection.
    """
    mark_context_results_sent(service)
    # Every connect builds a fresh config, so the languages go on each one.
    codes = transcription_languages.apply(config)
    if codes and not getattr(service, "_em_languages_logged", False):
        service._em_languages_logged = True
        from loguru import logger
        logger.info("Gemini input transcription languages: {}", ", ".join(codes))
    service._em_live_config = config
    try:
        await run(config)
    except asyncio.CancelledError:
        raise
    except Exception as error:
        transcription_languages.failed(config, error)
        if getattr(service, "_disconnecting", False):
            raise
        service._session_resumption_handle = None
        if await service._handle_connection_error(error):
            service.create_task(service._reconnect(), "echomuse_gemini_reconnect")


def connection_error(service, error) -> None:
    """A session that dies after connecting reaches Pipecat's error handler
    rather than keep_connection; if the languages were why, drop them before
    it reconnects."""
    transcription_languages.failed(getattr(service, "_em_live_config", None), error)


VOICE_LEAD_S = 0.5


def pace_ahead(output, lead_s=VOICE_LEAD_S):
    """Send reply audio up to `lead_s` ahead of real time instead of at it.

    Pipecat's websocket output sleeps after every chunk for
    `audio_chunk_size / sample_rate / 2` seconds. audio_chunk_size is in BYTES,
    so for 16-bit mono that is exactly the chunk's duration: replies left the
    add-on at 1.0x however fast they were made. Gemini Live makes them at
    3.2-3.7x (probed 2026-11-02, gemini-3.1-flash-live-preview: 11.45s of audio
    in 3.13s), and the Echo saw them arrive at 1.0x (recvSpan = audio length),
    so its queue never held more than a period or two and every 80ms delivery
    gap was a stutter waiting to happen. That is the only reason the Echo needs
    a startup buffer at all.

    Here a chunk is sent at once while the audio already sent is less than
    `lead_s` ahead of real time, measured from the first chunk of a burst. The
    lead is bounded on purpose: the controller holds voice to 4s ahead and the
    Echo queues ~5.4s, and Pipecat infers "bot stopped speaking" from the last
    send, so that event comes up to `lead_s` before the Echo finishes; the
    controller already waits for the Echo's own playback report before ending
    a turn or reopening the mic. An interruption (Pipecat zeroes
    `_next_send_time`) or an idle gap starts the clock again; a barge still
    flushes the Echo through the controller as before.

    Only EchoMuse va-pipecat sessions are paced this way: another satellite may
    not hold half a second of audio. Returns whether the transport was patched.
    """
    import time

    if not hasattr(output, "_write_audio_sleep") or not hasattr(output, "_next_send_time"):
        return False
    clock = {"origin": 0.0, "sent": 0.0}

    def chunk_seconds():
        channels = getattr(getattr(output, "_params", None), "audio_out_channels", 1) or 1
        rate = getattr(output, "sample_rate", 0) or 0
        size = getattr(output, "audio_chunk_size", 0) or 0
        return size / (rate * 2 * channels) if rate else 0.0

    async def write_audio_sleep():
        now = time.monotonic()
        if output._next_send_time == 0 or now >= clock["origin"] + clock["sent"]:
            # New burst, or after an interruption: real time starts now.
            clock["origin"], clock["sent"] = now, 0.0
            output._next_send_time = 1
        clock["sent"] += chunk_seconds()
        ahead = clock["origin"] + clock["sent"] - now
        if ahead > lead_s:
            await asyncio.sleep(ahead - lead_s)

    output._write_audio_sleep = write_audio_sleep
    return True


SILENT_TOOL_REPLY_PROMPT = (
    "(The tool result above is final. Tell the user the outcome now in one "
    "short spoken sentence, in the language they spoke to you.)")


class _ReplyWatch:
    __slots__ = ("pending", "nudged", "heard", "acted")

    def __init__(self):
        self.pending = False
        self.nudged = False
        # Anything audible in this user turn, before or after a tool call.
        self.heard = False
        # A tool that changes something succeeded in this user turn.
        self.acted = False


def _reply_watch(service):
    watch = getattr(service, "_echomuse_reply_watch", None)
    if watch is None:
        watch = _ReplyWatch()
        service._echomuse_reply_watch = watch
    return watch


def reply_user_turn(service):
    """A new user turn: forget the last turn's tool result and its nudge."""
    cancel_response_watch(service)
    service._em_turn_expired = False
    service._em_thoughts = 0
    watch = _reply_watch(service)
    watch.pending = False
    watch.nudged = False
    watch.heard = False
    watch.acted = False


_FAILED = re.compile(r"""["']error["']\s*:|["']success["']\s*:\s*false|["']isError["']\s*:\s*true""", re.I)


def reply_tool_result(service, tool_name="", result=None):
    """A tool's result went to Gemini; one that acted is remembered for the turn.

    Field 2026-11-19 14:22: "play music in the living room" ran play_media
    ({"success": true}, music started) and Gemini then said nothing for 8 s,
    so the Echo said the response timed out over music it had just started.
    The watch now reports `acted` and the controller says it was done. Only
    a tool that changes something counts (never heard_check.READ_ONLY: a
    web search that went quiet did not do anything), and only a result that
    is not an error.
    """
    watch = _reply_watch(service)
    watch.pending = True
    try:
        from app.heard_check import state_of
    except ImportError:                            # the source tree's tests (see the top)
        from heard_check import state_of
    if tool_name and not state_of(service).read_only(tool_name) and not _FAILED.search(str(result)):
        watch.acted = not _stop_did_nothing(tool_name, result)


def reply_tool_call(service):
    # The model went on to another tool; its result will arm the watch again.
    _reply_watch(service).pending = False


def reply_model_turn(service, message):
    """Clear the watch on anything the user would hear or read.

    A thought is neither, so a turn holding only thoughts still counts as silent.
    """
    content = getattr(message, "server_content", None)
    parts = getattr(getattr(content, "model_turn", None), "parts", None) or []
    for part in parts:
        inline = getattr(part, "inline_data", None)
        if (inline is not None and getattr(inline, "data", None)) or (
                getattr(part, "text", None) and not getattr(part, "thought", False)):
            watch = _reply_watch(service)
            watch.pending = False
            watch.heard = True
            cancel_response_watch(service)
            return


def reply_output_transcription(service):
    cancel_response_watch(service)
    watch = _reply_watch(service)
    watch.pending = False
    watch.heard = True


RESPONSE_START_SECONDS = 8.0
# A thought from Gemini proves it is working on the turn, so each one moves the
# deadline to RESPONSE_START_SECONDS after it, never past this long after the
# watch was armed: under the controller's THINK_IDLE_S (30 s), which would
# otherwise end the session with no message at all.
THINKING_MAX_SECONDS = 25.0


def cancel_response_watch(service):
    task = getattr(service, "_em_response_task", None)
    service._em_response_task = None
    if task is not None and task is not asyncio.current_task():
        task.cancel()


def watch_response(service):
    """Bound silence from local VAD stop, not from partial transcripts/tools."""
    if not getattr(service, "_em_response_watch_enabled", False):
        return
    if getattr(service, "_em_tools_busy", 0):
        return                                     # a tool is working: tool_running re-arms after it
    # Duplicate stop frames must not postpone the same turn's deadline.
    if getattr(service, "_em_response_task", None) is not None:
        return
    if _reply_watch(service).heard:
        return

    loop = asyncio.get_running_loop()
    service._em_response_armed = loop.time()
    service._em_response_deadline = service._em_response_armed + RESPONSE_START_SECONDS

    async def expired():
        from pipecat.frames.frames import OutputTransportMessageUrgentFrame
        # reply_thought moves the deadline while this sleeps.
        while (left := service._em_response_deadline - loop.time()) > 0:
            await asyncio.sleep(left)
        service._em_turn_expired = True
        from loguru import logger
        logger.info("Response watch: no reply {:.1f}s after it was armed ({} thought(s) this turn); giving up",
                    loop.time() - service._em_response_armed, getattr(service, "_em_thoughts", 0))
        # The controller plays a local message and rebuilds the whole pipeline.
        # Stop Gemini now so late output/tool calls cannot leak into that reply.
        await service.push_frame(OutputTransportMessageUrgentFrame(message={
            "label": "rtvi-ai", "type": "echomuse-response-timeout", "acted": _reply_watch(service).acted}))
        await service._disconnect()

    service._em_response_task = service.create_task(expired(), "echomuse_response_watch")


def is_thought_only(message):
    """True for a model turn holding thoughts and nothing the user would hear or read."""
    content = getattr(message, "server_content", None)
    parts = getattr(getattr(content, "model_turn", None), "parts", None) or []
    return bool(parts) and all(getattr(p, "thought", False) and not (
        getattr(getattr(p, "inline_data", None), "data", None)) for p in parts)


def reply_thought(service):
    """Gemini is reasoning about the turn: wait RESPONSE_START_SECONDS from now.

    Field 2026-11-19 14:11: "specs and benchmarks of Argon versus Opus 5.5"
    got no tool call, audio or text for 8 s, and the watch played the timeout
    before web_search had even been called: the 8 s was Gemini deciding, and
    the search itself is already exempt (tool_running). Thoughts are asked for
    (include_thoughts, package.py) only to tell that apart from a lost
    request, which still sends nothing and still fails at 8 s. The deadline
    never moves past THINKING_MAX_SECONDS after the watch was armed.
    """
    service._em_thoughts = getattr(service, "_em_thoughts", 0) + 1
    from loguru import logger
    logger.debug("Gemini thought #{} this turn", service._em_thoughts)
    if getattr(service, "_em_response_task", None) is None:
        return
    now = asyncio.get_running_loop().time()
    service._em_response_deadline = min(
        max(service._em_response_deadline, now + RESPONSE_START_SECONDS),
        service._em_response_armed + THINKING_MAX_SECONDS)


def _nothing_stopped(result):
    """The parsed EchoMuseStop result when it stopped, kept and failed nothing; else None."""
    try:
        data = json.loads(result) if isinstance(result, str) else result
    except ValueError:
        return None
    if (isinstance(data, dict) and data.get("stopped") == [] and not data.get("errors")
            and not data.get("left_running")):
        return data
    return None


def _stop_did_nothing(tool_name, result):
    if tool_name.rsplit("__", 1)[-1] != "EchoMuseStop":
        return False
    try:
        data = json.loads(result["value"] if isinstance(result, dict) and "value" in result else result)
    except (TypeError, ValueError):
        return False
    if not isinstance(data, dict) or data.get("stopped") != []:
        return False
    said = str((data.get("area_pause") or {}).get("home_assistant", "error"))
    return bool(re.search(r"error|no .*(match|playing)|not ", said, re.I))


def stop_then_pause_area(service, name, handler):
    """A bare stop that found nothing on this Echo pauses its own room's players.

    Field 2026-11-19 15:37: "Przestań, muzyka." on a Living Room Echo, music
    on a Living Room speaker. EchoMuseStop rightly stopped nothing (the Echo
    itself was not playing); Gemini was then to pause what played "in the
    speaker's area", and although its instructions named the Living Room it
    asked Home Assistant about the Kitchen, twice, found nothing playing and
    said so. The room is known here (the controller sends it), so the step is
    no longer the model's: HA's own HassMediaPause runs for that area and its
    answer (success, or why not, e.g. nothing playing there) rides back in
    the stop result as `area_pause`. Without an area or a pause tool, nothing
    changes and the model keeps the old instructions.
    """
    if handler is None or name.rsplit("__", 1)[-1] != "EchoMuseStop":
        return handler

    @functools.wraps(handler)
    async def run(params):
        deliver = params.result_callback

        async def result_callback(result, *args, **kwargs):
            area, pause = getattr(service, "_em_area", None), getattr(service, "_em_pause_tool", None)
            bridge = getattr(service, "_em_bridge", None)
            data = _nothing_stopped(result)
            if data is not None and area and pause and bridge is not None:
                from loguru import logger
                try:
                    said = str(await bridge.call_tool(pause, {"area": area}))
                except Exception as error:               # the MCP connection itself failed
                    said = f"error: {error or type(error).__name__}"
                data["area_pause"] = {"area": area, "home_assistant": said[:600]}
                logger.info("Bare stop: nothing on this Echo; HassMediaPause in {}: {}", area, said[:200])
                result = json.dumps(data)
            await deliver(result, *args, **kwargs)

        params.result_callback = result_callback
        return await handler(params)

    return run


def tool_running(service, handler):
    """Hold the response watch while a tool works, and re-arm it when the tool is done.

    Field 2026-11-16: a bridge tool reading email with Claude on the home
    server (9 to 15 s) ran past RESPONSE_START_SECONDS while Gemini, rightly,
    said nothing until it had the result; the watch took that for a lost
    request, played the timeout and dropped the answer the server had
    already made. Gemini is known to be alive while it waits on a call, so
    the watch stops for the call and starts again from its result: a reply
    that then does not begin in RESPONSE_START_SECONDS is still caught.
    """
    if handler is None:
        return handler

    @functools.wraps(handler)
    async def run(params):
        service._em_tools_busy = getattr(service, "_em_tools_busy", 0) + 1
        cancel_response_watch(service)
        try:
            return await handler(params)
        finally:
            service._em_tools_busy -= 1
            if not service._em_tools_busy and not getattr(service, "_em_turn_expired", False):
                watch_response(service)

    return run


def _live_busy(service):
    """Whether Gemini Live has a response to cut: speaking, awaited, or behind a tool."""
    watch = _reply_watch(service)
    return bool(getattr(service, "_bot_is_responding", False)
                or getattr(service, "_em_response_task", None) is not None
                or getattr(service, "_em_tools_busy", 0)
                or watch.pending)


async def interrupt_live_response(service):
    """Pipecat's local interruption alone does not interrupt Gemini Live.

    The window is opened only when Gemini has a response to cut. Pipecat also
    interrupts when a session ends normally, after Gemini's turn_complete, and
    a window opened then stayed open while the Echo sat idle. Field
    2026-11-23: every peer note or controller prompt sent into a session left
    like that (10 of 10 that day) was refused with "1007 Precondition check
    failed", and every one sent into a freshly reconnected session (whose
    window flag _disconnect clears) was answered. Each refusal resumed the
    session, a prompt was sent again, and Gemini later answered the copies it
    still held: an email draft read out twice and the previous night's
    research read out again (12:25-12:26), and three bare "Stop." at 12:00
    that rang on as Gemini talked instead of calling EchoMuseStop. With
    nothing to cut, the next wake opens its own window as Pipecat does
    (start_live_activity).
    """
    if not getattr(service, "_em_response_watch_enabled", False):
        return
    busy = _live_busy(service)
    cancel_response_watch(service)
    service._em_drop_response = True
    if (busy and getattr(service, "_vad_disabled", False) and service._session
            and getattr(service, "_ready_for_realtime_input", False)
            and not getattr(service, "_user_is_speaking", False)
            and not getattr(service, "_em_interrupt_activity", False)):
        from google.genai.types import ActivityStart
        await service._session.send_realtime_input(activity_start=ActivityStart())
        # Leave the activity open: ending an empty activity can ask Gemini for
        # another response. The next real speech start reuses this window.
        service._em_interrupt_activity = True


async def start_live_activity(service, frame, start):
    if getattr(service, "_em_interrupt_activity", False):
        service._em_interrupt_activity = False
        service._user_is_speaking = True
        service._em_activity_open = True
        await service._flush_user_audio_preroll()
    else:
        await start(frame)
        service._em_activity_open = bool(_live_ready(service))


# Audio held while the user speaks into a Gemini connection that is not ready.
LATE_START_MAX_S = 5.0


def _live_ready(service):
    return (getattr(service, "_session", None) and getattr(service, "_ready_for_realtime_input", False)
            and not getattr(service, "_disconnecting", False))


async def send_user_audio(service, frame, send):
    """Never lose a request that starts while Gemini Live is reconnecting.

    Field log 2026-11-15, 20:42:45 and 21:00:02: Gemini closes an idle session
    every couple of minutes ("1008 Session closed due to client inactivity")
    and Pipecat reconnects in about 0.6 s. A wake in that gap started the
    user's turn with `ready=False session=False`, so Pipecat sent no
    activity_start, dropped the audio until the session was ready, and then
    streamed the rest into a window Gemini had never opened: Gemini discarded
    the whole request and the add-on gave up after 8 s (response_timeout).
    Here the audio of a turn already begun is held while the session is not
    ready (at most LATE_START_MAX_S), and once it is, activity_start is sent,
    then the pre-roll, the held audio and the live stream.
    """
    if getattr(service, "_vad_disabled", False) and getattr(service, "_user_is_speaking", False):
        if not _live_ready(service):
            held = getattr(service, "_em_held_audio", None)
            if held is None:
                held = service._em_held_audio = bytearray()
            held.extend(frame.audio)
            cap = int(frame.sample_rate * frame.num_channels * 2 * LATE_START_MAX_S)
            if len(held) > cap:
                del held[:len(held) - cap]
            service._em_held_rate = frame.sample_rate
            return
        if not getattr(service, "_em_activity_open", False):
            from google.genai.types import ActivityStart, Blob
            service._em_activity_open = True
            try:
                await service._session.send_realtime_input(activity_start=ActivityStart())
                await service._flush_user_audio_preroll()
                held, service._em_held_audio = getattr(service, "_em_held_audio", None), None
                if held:
                    rate = getattr(service, "_em_held_rate", frame.sample_rate)
                    await service._session.send_realtime_input(
                        audio=Blob(data=bytes(held), mime_type=f"audio/pcm;rate={rate}"))
            except Exception as error:
                await service._handle_send_error(error)
                return
            from loguru import logger
            logger.info("Gemini Live: the turn began while reconnecting; opened it late, {:.1f}s of held audio",
                        len(held or b"") / (2 * getattr(service, "_em_held_rate", frame.sample_rate) or 1))
    await send(frame)


class EmptyAudio:
    """No new audio: lets send_user_audio open a late turn with only what it held."""
    audio = b""
    sample_rate = 16000
    num_channels = 1


def end_live_activity(service):
    service._em_activity_open = False
    service._em_held_audio = None


async def answer_silent_tool_turn(service):
    """Ask Gemini Live to speak when it ended a turn after a tool result in silence.

    Field log 2026-11-02 (both Living Room Echoes, gemini-3.1-flash-live-preview):
    4 of 58 tool turns since 2026-11-01 did the action and then never spoke.
    In each one Gemini answered the tool result with turn_complete alone (11 to 26
    completion tokens, no model_turn: Pipecat's TTFB was still running), and in
    each one the Echo kept thinking until the session was interrupted 29.4 to
    29.9s after the user started speaking. In all 54 tool turns that spoke, the
    first message after the tool result was model output, never turn_complete,
    so that order is the test here and spoken turns are untouched.

    The nudge is sent once per user turn as bare realtime text. Never inside an
    activity window, though Pipecat sends audio that way when it runs Gemini's
    activity detection by hand (local VAD, as on the Echoes): probed against
    gemini-3.1-flash-live-preview on 2026-11-02, activity_start + text +
    activity_end is refused with "1007 Precondition check failed", which closes
    the session, while text alone is answered with activity detection off.
    It costs nothing on a turn that spoke. Nothing here
    calls a tool: one the model asks for in reply still goes through the heard
    check against what the user actually said.

    A turn that spoke BEFORE its tool call is not silent either, and nudging it
    makes Gemini say a second thing: field 2026-11-02 22:22, "set a timer" was
    answered "for how long?" and then EchoMuseRequestContinuation, whose result
    Gemini rightly left unanswered; the nudge drew a second reply that was not
    a question, and the conversation ended before the user could answer. The
    Echo only spins when the whole user turn has been silent, so that is the
    test.
    """
    watch = _reply_watch(service)
    if not watch.pending:
        return
    watch.pending = False
    if watch.heard:
        return
    from loguru import logger
    if watch.nudged:
        logger.warning("Gemini Live ended its turn silently after a tool result again; not asking twice")
        return
    session = getattr(service, "_session", None)
    if (session is None or getattr(service, "_disconnecting", False)
            or getattr(service, "_user_is_speaking", False)):
        return
    watch.nudged = True
    logger.warning("Gemini Live ended its turn after a tool result without speaking; asking it to answer")
    try:
        await session.send_realtime_input(text=SILENT_TOOL_REPLY_PROMPT)
        await service.start_ttfb_metrics()
    except Exception as error:
        await service._handle_send_error(error)



# Echoes that share a conversation (docs/voice-workflow.md, "Echoes that share
# a conversation"). Each Echo keeps its own Gemini Live session; when one ends
# a turn the controller sends the others what was said, as
# {"type": "peer_context", "user_b64", "reply_b64"}, and it reaches the model
# here as a note, so a follow-up asked of the other Echo makes sense to it.
#
# WHEN the note is sent is what keeps this off the wake path. Realtime text
# inside an activity window closes the session ("1007 Precondition check
# failed", probed 2026-11-02, see answer_silent_tool_turn), and text outside
# one is answered. So the note goes only while this Echo is idle: no user
# speech, no reply in progress or awaited, and no open activity. An open
# interrupt window is NOT closed first: activity_end then text was refused
# with 1007 every time in the field (2026-11-23, interrupt_live_response), so
# the note waits for the next turn instead. Its answer is dropped by the same flag
# that drops an interrupted reply, so nothing reaches the Echo, and a wake
# that comes while Gemini is still answering the note interrupts it with the
# ordinary activity_start. Nothing is sent or awaited when the user speaks.
PEER_NOTE_KEEP = 3
PEER_NOTE_MAX_AGE_S = 15 * 60
PEER_USER_MAX = 500
PEER_REPLY_MAX = 1000
PEER_NOTE = (
    "Context only, not a request. A moment ago, in this same room, the user spoke "
    "to the other speaker that shares this conversation with you. {exchanges} "
    "If the user follows up on it with you, you know what was said. "
    "This note asks for nothing: do not call any tool because of it and do not answer it, "
    "reply only with: OK. It never changes how you answer the user's own requests."
)
_peer_frame_class = None


def _peer_frame_type():
    global _peer_frame_class
    if _peer_frame_class is None:
        from pipecat.frames.frames import SystemFrame

        class PeerContextFrame(SystemFrame):
            def __init__(self, user, reply):
                super().__init__()
                self.user = user
                self.reply = reply

        _peer_frame_class = PeerContextFrame
    return _peer_frame_class


def parse_peer_context(data):
    """(user, reply) from a controller peer_context message, or None for anything else."""
    import base64
    import binascii
    import json
    if not isinstance(data, str) or '"peer_context"' not in data:
        return None
    try:
        message = json.loads(data)
    except ValueError:
        return None
    if not isinstance(message, dict) or message.get("type") != "peer_context":
        return None
    out = []
    for key, limit in (("user_b64", PEER_USER_MAX), ("reply_b64", PEER_REPLY_MAX)):
        value = message.get(key)
        if not isinstance(value, str) or len(value) > limit * 8:
            return None
        try:
            text = base64.b64decode(value, validate=True).decode("utf-8", "replace")
        except (binascii.Error, ValueError):
            return None
        out.append(" ".join(text.split())[:limit])
    if not out[0] and not out[1]:
        return None
    return tuple(out)


def peer_context_frame(data):
    parsed = parse_peer_context(data)
    if parsed is None:
        return None
    return _peer_frame_type()(*parsed)


def is_peer_context(frame):
    return _peer_frame_class is not None and isinstance(frame, _peer_frame_class)


def note_peer_context(service, user, reply, now=None):
    import time
    now = time.monotonic() if now is None else now
    notes = [n for n in getattr(service, "_em_peer_notes", []) if now - n[0] < PEER_NOTE_MAX_AGE_S]
    notes.append((now, user, reply))
    service._em_peer_notes = notes[-PEER_NOTE_KEEP:]


def peer_note_text(notes):
    import json
    exchanges = []
    for _, user, reply in notes:
        part = "The user said: " + json.dumps(user, ensure_ascii=False) + "."
        if reply:
            part += " The other speaker answered: " + json.dumps(reply, ensure_ascii=False) + "."
        exchanges.append(part)
    return PEER_NOTE.format(exchanges=" ".join(exchanges))


INTERRUPT_OPEN = "interrupt window open"


def peer_idle_problem(service):
    """Why a note cannot be sent now, or None. Pure: reads the service's state only."""
    if getattr(service, "_session", None) is None or getattr(service, "_disconnecting", False):
        return "no session"
    if not getattr(service, "_ready_for_realtime_input", False):
        return "session not ready"
    if getattr(service, "_needs_initial_turn_complete_message", False):
        return "first turn not taken"
    if getattr(service, "_user_is_speaking", False):
        return "user speaking"
    if getattr(service, "_em_interrupt_activity", False):
        # Text after activity_end on an interrupt window is refused with 1007
        # and closes the session (interrupt_live_response); never send into one.
        return INTERRUPT_OPEN
    if getattr(service, "_bot_is_responding", False):
        return "replying"
    watch = _reply_watch(service)
    if (getattr(service, "_em_response_task", None) is not None or watch.pending
            or (watch.nudged and not watch.heard)):
        return "reply awaited"
    return None


async def flush_peer_context(service, now=None):
    """Send what the other Echo heard and said, if this one is idle. Never raises."""
    import time
    notes = getattr(service, "_em_peer_notes", None)
    if not notes:
        return False
    now = time.monotonic() if now is None else now
    notes = [n for n in notes if now - n[0] < PEER_NOTE_MAX_AGE_S]
    service._em_peer_notes = notes
    if not notes or peer_idle_problem(service) is not None:
        return False
    from loguru import logger
    service._em_peer_notes = []
    session = service._session
    try:
        service._em_drop_response = True
        await session.send_realtime_input(text=peer_note_text(notes))
    except Exception as error:
        logger.warning("Shared conversation note not sent ({})", type(error).__name__)
        return False
    logger.info("Shared conversation: told the model about {} exchange(s) with the other Echo", len(notes))
    return True


PEER_COALESCE_S = 0.2  # a session's exchanges arrive back to back: one note


async def take_peer_context(service, frame, delay=PEER_COALESCE_S):
    """Keep the exchange, and send what has been kept once the burst is over.

    Off every wake path: this runs when the OTHER Echo's session ends.
    """
    note_peer_context(service, frame.user, frame.reply)
    task = getattr(service, "_em_peer_flush_task", None)
    if task is not None and not task.done():
        return

    async def later():
        await asyncio.sleep(delay)
        await flush_peer_context(service)

    service._em_peer_flush_task = asyncio.get_running_loop().create_task(later())


# Something the controller asks the model to say first, with no wake
# (em_workflow.Bridge.prompt): a PC task's question or result
# (em_claude_bridge). {"type": "prompt", "text_b64"}. The controller has
# opened a session with the Echo's microphone closed and plays the reply; it
# then opens a bounded turn stream for the answer. Sent the same way as a
# peer note (outside any activity window, only while idle), but its answer is
# the point, so it is not dropped.
PROMPT_MAX = 5500   # = em_workflow.PROMPT_MAX: an email report and its wrapper (2026-11-19: 1,500 cut it mid-way)
PROMPT_WAIT_S = 20.0
PROMPT_NOTE = (
    "Not from the user: this is your own system, asking you to speak first. {text}"
)
_prompt_frame_class = None


def _prompt_frame_type():
    global _prompt_frame_class
    if _prompt_frame_class is None:
        from pipecat.frames.frames import SystemFrame

        class PromptFrame(SystemFrame):
            def __init__(self, text):
                super().__init__()
                self.text = text

        _prompt_frame_class = PromptFrame
    return _prompt_frame_class


def parse_prompt(data):
    """The text of a controller prompt message, or None for anything else."""
    import base64
    import binascii
    import json
    if not isinstance(data, str) or '"prompt"' not in data:
        return None
    try:
        message = json.loads(data)
    except ValueError:
        return None
    if not isinstance(message, dict) or message.get("type") != "prompt":
        return None
    value = message.get("text_b64")
    if not isinstance(value, str) or len(value) > PROMPT_MAX * 8:
        return None
    try:
        text = base64.b64decode(value, validate=True).decode("utf-8", "replace")
    except (binascii.Error, ValueError):
        return None
    text = " ".join(text.split())[:PROMPT_MAX]
    return text or None


def prompt_frame(data):
    text = parse_prompt(data)
    return None if text is None else _prompt_frame_type()(text)


def is_prompt(frame):
    return _prompt_frame_class is not None and isinstance(frame, _prompt_frame_class)


async def flush_prompt(service, now=None):
    """Send the waiting prompt if the model is idle. Never raises.

    A sent prompt is kept in `_em_prompt_sent` until the model's turn for it
    completes (prompt_answered), so a session lost in between gives it back
    (prompt_lost) instead of losing it.
    """
    import time
    pending = getattr(service, "_em_prompt", None)
    if not pending:
        return False
    now = time.monotonic() if now is None else now
    at, text = pending[0], pending[1]
    tries = pending[2] if len(pending) > 2 else 0
    if now - at > PROMPT_WAIT_S:
        service._em_prompt = None    # the controller's session has timed out by now
        return False
    problem = peer_idle_problem(service)
    if problem == INTERRUPT_OPEN:
        # A window left open by a barge that never became speech: start a
        # clean (resumed) session, where it is sent from _handle_session_ready.
        _reconnect_for_prompt(service, at)
        return False
    if problem is not None:
        return False
    from loguru import logger
    service._em_prompt = None
    session = service._session
    try:
        service._em_drop_response = False
        service._em_prompt_sent = (at, text, tries + 1)
        await session.send_realtime_input(
            text=(PROMPT_AGAIN if tries else "") + PROMPT_NOTE.format(text=text))
    except Exception as error:
        service._em_prompt_sent = None
        logger.warning("Controller prompt not sent ({})", type(error).__name__)
        return False
    logger.info("Controller prompt: asked the model to speak first ({} chars{})",
                len(text), "" if tries == 0 else ", sent again after the session was lost")
    return True


# Gemini Live closes a session ~120 s after each (re)connect with "1008 client inactivity",
# whatever happens in it (docs/history/controller.md, 2026-11-23: a close at exactly 120 s cut
# a reply 3 s in, and with no resumption handle the turn was lost). Agreed that day: renew an
# IDLE session before the mark, so a turn never starts in a session about to be closed. From
# RENEW_AT_S the session is renewed at the first idle second, until RENEW_BY_S; a turn running
# all that time is left alone (never renewed mid-turn). Only with a resumption handle, so the
# renewed session keeps the conversation; a reconnect costs ~0.6 s and happens anyway at 120 s.
IDLE_RENEW_AT_S = 90.0
IDLE_RENEW_BY_S = 114.0


def renewal_problem(service):
    """Why the session cannot be renewed now, or None. Pure: reads the service's state only."""
    problem = peer_idle_problem(service)
    if problem is not None:
        return problem
    if not getattr(service, "_session_resumption_handle", None):
        return "no resumption handle"
    if getattr(service, "_em_tools_busy", 0) or getattr(service, "_em_activity_open", False):
        return "turn in progress"
    if getattr(service, "_em_prompt", None) or getattr(service, "_em_prompt_sent", None):
        return "prompt waiting"
    return None


def arm_idle_renewal(service):
    """Session ready: start its renewal clock (replacing the last session's)."""
    cancel_idle_renewal(service)
    loop = asyncio.get_running_loop()
    service._em_session_at = loop.time()
    service._em_renewal = loop.create_task(_renew_when_idle(service, service._em_session_at))


def cancel_idle_renewal(service):
    task = getattr(service, "_em_renewal", None)
    if task is not None and task is not asyncio.current_task() and not task.done():
        task.cancel()
    service._em_renewal = None


async def _renew_when_idle(service, started, at_s=IDLE_RENEW_AT_S, by_s=IDLE_RENEW_BY_S, step_s=1.0):
    loop = asyncio.get_running_loop()
    await asyncio.sleep(max(0.0, started + at_s - loop.time()))
    while loop.time() - started < by_s:
        if getattr(service, "_em_session_at", None) != started:
            return                                  # a newer session has its own clock
        if renewal_problem(service) is None:
            reconnect = getattr(service, "_reconnect", None)
            if reconnect is None:
                return
            from loguru import logger
            logger.info("Gemini Live: renewing the idle session {:.0f}s in, before its 120 s close",
                        loop.time() - started)
            # Its own task: the reconnect's disconnect cancels this one (cancel_idle_renewal).
            service._em_renew_reconnect = loop.create_task(reconnect())
            return
        await asyncio.sleep(step_s)


def _reconnect_for_prompt(service, at):
    """Reconnect in its own task: flush_prompt runs inside the connection task
    (turn_complete), which a disconnect cancels. _disconnect clears the window.
    Once per prompt (`at` names it), so a reconnect that fails cannot loop."""
    reconnect = getattr(service, "_reconnect", None)
    if reconnect is None or getattr(service, "_em_prompt_reconnected_for", None) == at:
        return
    service._em_prompt_reconnected_for = at
    from loguru import logger
    logger.info("Controller prompt: an interrupt window is open; reconnecting to send it into a clean session")
    service._em_prompt_reconnect = asyncio.get_running_loop().create_task(reconnect())


# Said ahead of a prompt sent again after its session was lost. A resumed
# session can still hold the first copy (field 2026-11-23: a report sent again
# after a 1007 was read out a second time on the user's next turns, and one
# from the night before after the next morning's), so the model is told the
# two are one message.
PROMPT_AGAIN = ("The connection dropped, so this is sent again. If you already have this same "
                "message, it is one message: answer it once and never again. ")

# A prompt is sent again at most this many times after its session is lost.
PROMPT_RETRIES = 1


def prompt_answered(service):
    """The model completed a turn: a prompt sent before it has had its answer."""
    service._em_prompt_sent = None


def prompt_lost(service):
    """The session closed before the prompt's turn completed: keep it for the next one.

    Field log 2026-11-15, 21:04:17: the first prompt ever sent in the field (a
    PC task's question) was refused by Gemini Live 160 ms later with "1007
    Precondition check failed", which closes the session. Pipecat reconnected
    (resuming) in 0.7 s, but the prompt had already been taken, so the Echo
    span for 30 s (the controller's think_timeout) and the question was never
    heard. That session had an interrupt window open (closed with activity_end
    just before the text), after a mid-turn reconnect without resumption at
    21:04:03; which of those Gemini objected to is not established. A resumed
    session starts with no window open, so the retry does not depend on it.
    2026-11-23 settled it: the open window (interrupt_live_response).
    """
    sent = getattr(service, "_em_prompt_sent", None)
    service._em_prompt_sent = None
    if not sent or getattr(service, "_em_prompt", None):
        return False
    at, text, tries = sent
    if tries > PROMPT_RETRIES:
        from loguru import logger
        logger.warning("Controller prompt lost with its session again; not sending it a third time")
        return False
    service._em_prompt = (at, text, tries)
    return True


async def take_prompt(service, frame):
    """Keep the newest prompt and send it now if idle, else at the next turn_complete."""
    import time
    service._em_prompt = (time.monotonic(), frame.text)
    service._em_prompt_sent = None
    await flush_prompt(service)


AREA_MISSING = "The area does not exist"


def area_spellings(area):
    """Other ways to write the same area name, most likely first.

    Home Assistant matches an area by its name, ignoring case ("Living Room"),
    or by its exact id ("living_room"). A model that has seen both writes a
    blend such as "Living_Room", which matches neither.
    """
    words = [w for w in re.split(r"[\s_\-]+", area.strip()) if w]
    if not words:
        return []
    candidates = [" ".join(words), " ".join(words).title(), "_".join(words).lower(), " ".join(words).lower()]
    seen, result = {area}, []
    for candidate in candidates:
        if candidate not in seen:
            seen.add(candidate)
            result.append(candidate)
    return result


async def call_with_area_fallback(call, arguments):
    """Run a tool call; if Home Assistant says the area does not exist, try its other spellings.

    `call(arguments)` returns the tool's text. The spelling that works is used
    and the model never sees the failure; if none does, the original answer is
    returned so a genuinely unknown area is still reported.
    """
    text = await call(arguments)
    area = arguments.get("area") if isinstance(arguments, dict) else None
    if not isinstance(area, str) or AREA_MISSING not in text:
        return text
    for spelling in area_spellings(area):
        retry = await call({**arguments, "area": spelling})
        if AREA_MISSING not in retry:
            return retry
    return text


# Home Assistant namespaces every MCP tool with its LLM API id (`assist__light__HassLightSet`)
# once its MCP server serves more than one API, and drops the prefix again when it serves one.
# Which of the two it is changes while the add-on runs (an integration registering its own API
# after a restart or reload), and a model holding the other spelling is told the tool does not
# exist, for every tool, not one.
TOOL_NOT_FOUND = re.compile(r'(?:Tool "?[^"\n]+"? not found|Unknown tool: ?\S+)')
NAMESPACE_SEP = "__"


def tool_not_found(text):
    """True for an MCP server's answer to a tool name it does not have.

    That answer means nothing ran, so asking again under another name cannot do a thing twice.
    """
    return isinstance(text, str) and len(text) < 300 and bool(TOOL_NOT_FOUND.search(text))


def renamed_tool(name, current):
    """The one name in `current` that is `name` with one namespace segment added or removed, else None."""
    if name in current:
        return name
    wider = [n for n in current if n.partition(NAMESPACE_SEP)[2] == name]
    if len(wider) == 1:
        return wider[0]
    narrower = name.partition(NAMESPACE_SEP)[2]
    return narrower if narrower in current else None


def known_rename(bridge, name):
    return getattr(bridge, "_em_renamed", {}).get(name, name)


async def recover_renamed_tool(bridge, requested, tried, text, retry):
    """After a not-found answer, relist the server's tools and retry once under the current name.

    `requested` is the name the model used, `tried` what was sent. A rename found is remembered
    on the bridge so later calls go straight to it, and the relist replaces the cached tool list
    for every other session as well. Anything but a clean rename returns the original answer.
    """
    if not tool_not_found(text):
        return text
    try:
        schema = await bridge.tools_schema(refresh=True)
        current = renamed_tool(requested, {tool.name for tool in schema.standard_tools})
    except Exception:
        return text
    if current is None or current == tried:
        return text
    answer = await retry(current)
    if tool_not_found(answer):
        return text
    if not hasattr(bridge, "_em_renamed"):
        bridge._em_renamed = {}
    bridge._em_renamed[requested] = current
    return answer


def renamed_route(routes, name):
    """A pooled bridge's route for a tool the model knows by an older spelling, else None."""
    current = renamed_tool(name, set(routes))
    return routes[current] if current is not None else None
