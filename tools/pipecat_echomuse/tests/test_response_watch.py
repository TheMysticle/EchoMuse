"""Silence deadline and Gemini cancellation, without model/network calls."""
import asyncio
import importlib.util
import json
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import echomuse
import package


def service():
    return SimpleNamespace(
        _em_response_watch_enabled=True,
        _session=SimpleNamespace(send_realtime_input=AsyncMock()),
        _vad_disabled=True, _ready_for_realtime_input=True,
        _user_is_speaking=False, _flush_user_audio_preroll=AsyncMock(),
        push_frame=AsyncMock(), _disconnect=AsyncMock(),
        create_task=lambda coro, name: asyncio.create_task(coro, name=name))


def test_silence_deadline_is_not_extended_by_tools_or_duplicate_stop(monkeypatch):
    async def run():
        monkeypatch.setattr(echomuse, 'RESPONSE_START_SECONDS', .01)
        live = service()
        echomuse.reply_user_turn(live)
        echomuse.watch_response(live)
        task = live._em_response_task
        echomuse.reply_tool_call(live)
        echomuse.reply_tool_result(live)
        echomuse.watch_response(live)
        assert live._em_response_task is task
        await task
        assert live._em_turn_expired
        assert live.push_frame.call_args.args[0].message['type'] == 'echomuse-response-timeout'
        live._disconnect.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize('event', ['reply', 'new_speech', 'interrupt', 'disconnect'])
def test_progress_or_cancellation_disarms_the_old_deadline(monkeypatch, event):
    async def run():
        monkeypatch.setattr(echomuse, 'RESPONSE_START_SECONDS', .01)
        live = service()
        echomuse.reply_user_turn(live)
        echomuse.watch_response(live)
        task = live._em_response_task
        if event == 'reply':
            echomuse.reply_output_transcription(live)
        elif event == 'new_speech':
            echomuse.reply_user_turn(live)
        elif event == 'interrupt':
            await echomuse.interrupt_live_response(live)
        else:
            echomuse.cancel_response_watch(live)
        await asyncio.gather(task, return_exceptions=True)
        live.push_frame.assert_not_awaited()
        live._disconnect.assert_not_awaited()
    asyncio.run(run())


def test_interrupt_reaches_gemini_and_next_speech_reuses_activity_window():
    async def run():
        live = service()
        live._bot_is_responding = True
        await echomuse.interrupt_live_response(live)
        await echomuse.interrupt_live_response(live)
        live._session.send_realtime_input.assert_awaited_once()
        assert 'activity_start' in live._session.send_realtime_input.call_args.kwargs
        assert live._em_drop_response
        start = AsyncMock()
        await echomuse.start_live_activity(live, object(), start)
        start.assert_not_awaited()
        live._flush_user_audio_preroll.assert_awaited_once()
        assert live._user_is_speaking and not live._em_interrupt_activity
        await echomuse.start_live_activity(live, object(), start)
        start.assert_awaited_once()
    asyncio.run(run())


def test_an_interrupt_with_nothing_to_cut_opens_no_window():
    # Pipecat interrupts when a session ends normally too; a window opened then
    # stayed open and the next peer note or prompt was refused with 1007
    # (field 2026-11-23). The next wake opens its own window.
    async def run():
        live = service()
        live._bot_is_responding = False
        await echomuse.interrupt_live_response(live)
        live._session.send_realtime_input.assert_not_awaited()
        assert not getattr(live, '_em_interrupt_activity', False)
        start = AsyncMock()
        await echomuse.start_live_activity(live, object(), start)
        start.assert_awaited_once()
    asyncio.run(run())


@pytest.mark.parametrize('busy', ['responding', 'awaited', 'tool'])
def test_an_interrupt_while_gemini_is_busy_opens_the_window(busy):
    async def run():
        live = service()
        live._bot_is_responding = busy == 'responding'
        if busy == 'awaited':
            echomuse.reply_tool_result(live)
        live._em_tools_busy = 1 if busy == 'tool' else 0
        await echomuse.interrupt_live_response(live)
        assert 'activity_start' in live._session.send_realtime_input.call_args.kwargs
        assert live._em_interrupt_activity
    asyncio.run(run())


def test_interrupt_during_speech_does_not_start_a_second_activity():
    async def run():
        live = service()
        live._user_is_speaking = True
        await echomuse.interrupt_live_response(live)
        live._session.send_realtime_input.assert_not_awaited()
    asyncio.run(run())


UPSTREAM = Path.home() / 'pipecat-upstream/addons/pipecat_assist/app'


@pytest.mark.skipif(not UPSTREAM.exists(), reason='pinned upstream checkout not present')
def test_packaged_protocol_emits_turn_markers_and_fatal_timeout(tmp_path):
    path = tmp_path / 'protocol.py'
    path.write_text(package.adapt_protocol((UPSTREAM / 'va_pipecat_protocol.py').read_text()))
    spec = importlib.util.spec_from_file_location('response_watch_protocol', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    protocol = module.VaPipecatProtocol(lambda *a: False)
    def event(kind):
        return json.loads(protocol.on_rtvi_message({'label': 'rtvi-ai', 'type': kind}))
    assert event('user-started-speaking')['user_started']
    assert event('user-stopped-speaking')['user_stopped']
    assert event('echomuse-response-timeout')['recoverable'] is False
    source = package.adapt((UPSTREAM / 'main.py').read_text())
    compile(source, '<adapted>', 'exec')
    for hook in ('watch_response(self)', 'interrupt_live_response(self)', 'cancel_response_watch(self)'):
        assert 'echomuse.' + hook in source


@pytest.mark.skipif(not UPSTREAM.exists(), reason='pinned upstream checkout not present')
def test_generated_service_interrupt_and_next_turn_use_real_gemini_activity_methods():
    import ast
    from loguru import logger
    from pipecat.services.google.gemini_live.llm import GeminiLiveLLMService
    import heard_check

    class Base:
        _handle_user_started_speaking = GeminiLiveLLMService._handle_user_started_speaking
        _handle_user_stopped_speaking = GeminiLiveLLMService._handle_user_stopped_speaking
        _handle_interruption = GeminiLiveLLMService._handle_interruption
        async def _handle_msg_model_turn(self, message):
            self.delivered += 1
        async def _handle_msg_tool_call(self, message):
            self.called += 1

    source = package.adapt((UPSTREAM / 'main.py').read_text())
    cls = next(n for n in ast.walk(ast.parse(source))
               if isinstance(n, ast.ClassDef) and n.name == 'ResilientGeminiLiveLLMService')
    namespace = {'GeminiLiveLLMService': Base, 'echomuse': echomuse,
                 'heard_check': heard_check, 'logger': logger}
    exec(compile(ast.Module(body=[cls], type_ignores=[]), '<packaged service>', 'exec'), namespace)

    async def run():
        live = namespace[cls.name]()
        live.__dict__.update(service().__dict__)
        live._bot_is_responding = False
        live._needs_initial_turn_complete_message = False
        live.start_ttfb_metrics = AsyncMock()
        live.delivered = live.called = 0
        message = SimpleNamespace(server_content=SimpleNamespace(model_turn=SimpleNamespace(
            parts=[SimpleNamespace(text='Done.', thought=False, inline_data=None)])))
        await live._handle_interruption()
        await live._handle_msg_model_turn(message)  # old reply still in flight
        await live._handle_msg_tool_call(None)
        assert live.delivered == live.called == 0
        await live._handle_user_started_speaking(None)
        await live._handle_user_stopped_speaking(None)
        assert [list(c.kwargs) for c in live._session.send_realtime_input.call_args_list] == [
            ['activity_start'], ['activity_end']]
        task = live._em_response_task
        await live._handle_msg_model_turn(message)
        assert live.delivered == 1
        await asyncio.gather(task, return_exceptions=True)
        live._em_turn_expired = True
        await live._handle_msg_tool_call(None)
        assert live.called == 0
    asyncio.run(run())


def test_a_slow_tool_holds_the_deadline_and_the_reply_after_it_is_still_watched(monkeypatch):
    """Field 2026-11-16: a bridge tool reading email took 9-15 s; the 8 s watch fired mid-call."""
    async def run():
        monkeypatch.setattr(echomuse, 'RESPONSE_START_SECONDS', .02)
        live = service()
        echomuse.reply_user_turn(live)
        echomuse.watch_response(live)                       # the user stopped speaking
        seen = {}

        async def slow(params):
            await asyncio.sleep(.08)                        # four deadlines long
            seen['expired_during'] = getattr(live, '_em_turn_expired', False)
            echomuse.watch_response(live)                   # a stray stop frame mid-call arms nothing
            seen['armed_during'] = live._em_response_task is not None
            return 'answer'
        assert await echomuse.tool_running(live, slow)(SimpleNamespace(function_name='HelperMail')) == 'answer'
        assert seen == {'expired_during': False, 'armed_during': False}
        task = live._em_response_task                       # re-armed from the result
        assert task is not None
        await task                                          # Gemini then says nothing: still caught
        assert live._em_turn_expired
    asyncio.run(run())


def test_a_reply_after_a_slow_tool_disarms_the_deadline(monkeypatch):
    async def run():
        monkeypatch.setattr(echomuse, 'RESPONSE_START_SECONDS', .02)
        live = service()
        echomuse.reply_user_turn(live)
        echomuse.watch_response(live)

        async def slow(params):
            await asyncio.sleep(.05)
        await echomuse.tool_running(live, slow)(SimpleNamespace())
        echomuse.reply_output_transcription(live)           # Gemini starts the answer
        await asyncio.sleep(.05)
        assert not getattr(live, '_em_turn_expired', False)
        live.push_frame.assert_not_awaited()
    asyncio.run(run())


def thought(text='Looking up both models.'):
    return SimpleNamespace(server_content=SimpleNamespace(model_turn=SimpleNamespace(
        parts=[SimpleNamespace(text=text, thought=True, inline_data=None)])))


def test_thoughts_hold_the_deadline_while_gemini_decides(monkeypatch):
    """Field 2026-11-19 14:11: no tool call for 8 s on a comparison question; the watch fired first."""
    async def run():
        monkeypatch.setattr(echomuse, 'RESPONSE_START_SECONDS', .03)
        monkeypatch.setattr(echomuse, 'THINKING_MAX_SECONDS', 1.0)
        live = service()
        echomuse.reply_user_turn(live)
        echomuse.watch_response(live)
        for _ in range(4):                                  # 0.08 s in all, well past one deadline
            await asyncio.sleep(.02)
            echomuse.reply_thought(live)
        assert not getattr(live, '_em_turn_expired', False)
        echomuse.reply_output_transcription(live)           # then it answers
        await asyncio.sleep(.06)
        live.push_frame.assert_not_awaited()
    asyncio.run(run())


def test_thoughts_alone_never_hold_past_the_cap_and_silence_still_fails(monkeypatch):
    async def run():
        monkeypatch.setattr(echomuse, 'RESPONSE_START_SECONDS', .03)
        monkeypatch.setattr(echomuse, 'THINKING_MAX_SECONDS', .06)
        live = service()
        echomuse.reply_user_turn(live)
        echomuse.watch_response(live)
        task, start = live._em_response_task, asyncio.get_running_loop().time()

        async def think():
            while not task.done():
                echomuse.reply_thought(live)
                await asyncio.sleep(.01)
        await asyncio.gather(task, think())
        assert live._em_turn_expired
        assert .055 <= asyncio.get_running_loop().time() - start < .1

        echomuse.reply_user_turn(live)                      # a lost request sends no thoughts
        live.push_frame.reset_mock()
        echomuse.watch_response(live)
        start = asyncio.get_running_loop().time()
        await live._em_response_task
        assert asyncio.get_running_loop().time() - start < .05
        live.push_frame.assert_awaited_once()
    asyncio.run(run())


def test_only_a_turn_of_nothing_but_thoughts_counts_as_thought_only():
    audio = SimpleNamespace(text=None, thought=False, inline_data=SimpleNamespace(data=b'\0\0'))
    assert echomuse.is_thought_only(thought())
    assert not echomuse.is_thought_only(SimpleNamespace(server_content=SimpleNamespace(
        model_turn=SimpleNamespace(parts=[thought().server_content.model_turn.parts[0], audio]))))
    assert not echomuse.is_thought_only(SimpleNamespace(server_content=SimpleNamespace(
        model_turn=SimpleNamespace(parts=[]))))
    assert not echomuse.is_thought_only(SimpleNamespace(server_content=None))


@pytest.mark.skipif(not UPSTREAM.exists(), reason='pinned upstream checkout not present')
def test_packaged_gemini_asks_for_thoughts_and_never_passes_them_on():
    import ast
    from loguru import logger
    import heard_check

    source = package.adapt((UPSTREAM / 'main.py').read_text())
    assert 'settings_kwargs["thinking"] = ThinkingConfig(include_thoughts=True)' in source

    class Base:
        async def _handle_msg_model_turn(self, message):
            self.delivered += 1
    cls = next(n for n in ast.walk(ast.parse(source))
               if isinstance(n, ast.ClassDef) and n.name == 'ResilientGeminiLiveLLMService')
    namespace = {'GeminiLiveLLMService': Base, 'echomuse': echomuse,
                 'heard_check': heard_check, 'logger': logger}
    exec(compile(ast.Module(body=[cls], type_ignores=[]), '<packaged service>', 'exec'), namespace)

    async def run():
        live = namespace[cls.name]()
        live.__dict__.update(service().__dict__)
        live.delivered = 0
        echomuse.reply_user_turn(live)
        await live._handle_msg_model_turn(thought())
        assert live.delivered == 0 and live._em_thoughts == 1
        await live._handle_msg_model_turn(SimpleNamespace(server_content=SimpleNamespace(model_turn=SimpleNamespace(
            parts=[SimpleNamespace(text='Here it is.', thought=False, inline_data=None)]))))
        assert live.delivered == 1
    asyncio.run(run())


@pytest.mark.parametrize('tool, result, acted', [
    ('media_player__play_media', {'value': '{"success": true}'}, True),     # field 2026-11-19 14:22
    ('media_player__play_media', {'error': 'No player in Kitchen'}, False),
    ('light__HassTurnOn', {'value': '{"success": false}'}, False),
    ('web_search', 'Argon is ...', False),                                  # read-only: did nothing
    ('homeassistant__GetLiveContext', {'value': 'on'}, False),
])
def test_the_timeout_says_whether_a_tool_already_acted(monkeypatch, tool, result, acted):
    async def run():
        monkeypatch.setattr(echomuse, 'RESPONSE_START_SECONDS', .01)
        live = service()
        echomuse.reply_user_turn(live)
        echomuse.reply_tool_result(live, tool, result)
        echomuse.watch_response(live)
        await live._em_response_task
        assert live.push_frame.call_args.args[0].message['acted'] is acted
        echomuse.reply_user_turn(live)                      # the next turn starts clean
        assert _acted(live) is False
    asyncio.run(run())


def _acted(live):
    return echomuse._reply_watch(live).acted


@pytest.mark.skipif(not UPSTREAM.exists(), reason='pinned upstream checkout not present')
def test_packaged_protocol_tells_an_acted_timeout_apart(tmp_path):
    path = tmp_path / 'protocol_acted.py'
    path.write_text(package.adapt_protocol((UPSTREAM / 'va_pipecat_protocol.py').read_text()))
    spec = importlib.util.spec_from_file_location('response_watch_protocol_acted', path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    protocol = module.VaPipecatProtocol(lambda *a: False)
    def code(**extra):
        return json.loads(protocol.on_rtvi_message({'label': 'rtvi-ai', 'type': 'echomuse-response-timeout', **extra}))['code']
    assert code() == 'response_timeout'
    assert code(acted=False) == 'response_timeout'
    assert code(acted=True) == 'response_timeout_acted'
