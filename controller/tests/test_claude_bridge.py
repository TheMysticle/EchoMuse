"""The external bridge adapter (em_claude_bridge, docs/external-bridge.md).

A Pipecat Echo gets the tools a bridge declares (GET /bridge/tools) on its own
satellite MCP endpoint; the controller checks the arguments against the declared
schema and forwards the call (POST /bridge/tool) with that Echo's id. The bridge's
updates come back as events with their own `say`, said through a session the
controller opens on that Echo (Bridge.prompt): the model speaks first, and only
then is the Echo's microphone opened, as the bounded turn stream a follow-up uses.

Every bridge here is a stand-in: EchoMuse knows no bridge's tools.
"""
import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiohttp
import pytest

import em_claude_bridge as CB
import em_player
import em_workflow as W
import em_workflow_tools
from test_voice_workflow import device
import test_voice_workflow as workflow_fixtures

fresh_db = workflow_fixtures.fresh_db


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    device()
    import em_controller as C
    monkeypatch.setattr(C, '_push_device_state', AsyncMock())
    monkeypatch.setattr(em_player, '_sessions', {})


def bridge(prompt=True):
    d = device()
    d.workflow.config = {'mode': W.PIPECAT, 'endpoint': 'ws://unused/api/assist/esphome'}
    d.workflow.status = 'connected'
    d.workflow.ws = SimpleNamespace(send=AsyncMock(), close=AsyncMock(), echomuse_prompt=prompt,
                                    echomuse_turn_events=True)
    d.data_ws.send.side_effect = None
    d.mic_start_turn = AsyncMock()
    d.mic_start = AsyncMock()
    d.mic_stop = AsyncMock()
    return d


def sent_prompt(d):
    for call in d.workflow.ws.send.await_args_list:
        message = json.loads(call.args[0])
        if message.get('type') == 'prompt':
            import base64
            return base64.b64decode(message['text_b64']).decode()
    return None


def test_a_prompt_opens_a_session_with_the_microphone_closed(fresh_db):
    async def main():
        d = bridge()
        try:
            assert await d.workflow.prompt('Ask: English or Polish?') is None
            assert sent_prompt(d) == 'Ask: English or Polish?'
            assert d.workflow.awake and d.workflow.prompting
            assert d.workflow.uplink_closed and not d.workflow.accept_audio
            assert not d.workflow.awaiting_user_turn          # the reply is the first thing said
            d.mic_start_turn.assert_not_awaited()
            d.mic_start.assert_not_awaited()
            assert not d.workflow.capturing                   # no wake on another Echo gives way to it
            assert await d.workflow.prompt('again') == 'busy'
        finally:
            await d.workflow.stop()
    asyncio.run(main())


def test_after_the_reply_the_turn_stream_opens_for_the_answer(fresh_db):
    async def main():
        d = bridge()
        try:
            await d.workflow.prompt('Ask something')
            await d.workflow.on_event({'type': 'phase', 'phase': 'listening', 'follow_up': True})
            assert d.workflow.awake and not d.workflow.prompting
            d.mic_start_turn.assert_awaited_once()
            # The answer's reply ends the session as an ordinary reply does.
            await d.workflow.on_event({'type': 'phase', 'phase': 'listening', 'follow_up': True})
            assert not d.workflow.awake
        finally:
            await d.workflow.stop()
    asyncio.run(main())


@pytest.mark.parametrize('setup, why', [
    (lambda d: setattr(d.workflow.ws, 'echomuse_prompt', False), 'adapter_required'),
    (lambda d: setattr(d, 'muted', True), 'busy'),
    (lambda d: setattr(d, 'wake_word_enabled', False), 'busy'),
    (lambda d: setattr(d.workflow, 'status', 'reconnecting'), 'unavailable'),
    (lambda d: setattr(d.workflow, 'config', {'mode': W.NATIVE}), 'unavailable'),
])
def test_a_prompt_is_refused_where_it_could_not_be_said_or_must_not_listen(fresh_db, setup, why):
    async def main():
        d = bridge()
        setup(d)
        try:
            assert await d.workflow.prompt('hello') == why
            assert not d.workflow.awake and sent_prompt(d) is None
        finally:
            await d.workflow.stop()
    asyncio.run(main())


def test_a_wake_during_a_prompt_takes_the_session_over(fresh_db):
    async def main():
        d = bridge()
        try:
            await d.workflow.prompt('Ask something')
            assert await d.workflow.wake(7)
            assert d.workflow.session == 7 and not d.workflow.prompting and not d.workflow.uplink_closed
        finally:
            await d.workflow.stop()
    asyncio.run(main())


# ----- tools ---------------------------------------------------------------

class Request(dict):
    def __init__(self, device_id, payload):
        super().__init__(schedule_satellite=device_id)
        self.match_info = {'id': device_id}
        self._payload = payload

    async def json(self):
        return self._payload


def rpc(method, params=None):
    return {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params or {}}


def names(response):
    return [t['name'] for t in json.loads(response.text)['result']['tools']]


def string(n, **kw):
    return {'type': 'string', 'maxLength': n, **kw}


def schema(properties, required=()):
    return {'type': 'object', 'properties': properties, 'required': list(required), 'additionalProperties': False}


LISTING = {
    'rev': 'r1',
    'families': {'task': 'helper task make build write'},
    'stems': {'pomoc': 'helper'},
    'tools': [
        {'name': 'HelperStart', 'description': 'Start a task.', 'timeout_s': 15,
         'inputSchema': schema({'request': string(4000), 'title': string(80)}, ('request', 'title')),
         'heard': {'family': 'task', 'prompt_answer': True, 'follow_up': True, 'name_ok': True}},
        {'name': 'HelperStatus', 'description': 'How tasks are going.', 'timeout_s': 15,
         'inputSchema': schema({'task_id': string(64)}), 'heard': {'read_only': True}},
        {'name': 'HelperList', 'description': 'A list.', 'timeout_s': 60,
         'inputSchema': schema({'action': string(4, enum=['list', 'add']), 'item': string(120)}, ('action',)),
         'heard': {'family': 'task', 'read_only_when': {'action': ['list']}, 'consent_words': ['yes', 'add']}},
    ],
}


@pytest.fixture
def listed(monkeypatch):
    monkeypatch.setenv('CLAUDE_BRIDGE_URL', 'http://bridge.lan:8790/')
    monkeypatch.setenv('CLAUDE_BRIDGE_TOKEN', 'secret')
    monkeypatch.setattr(CB, '_listing', CB.parse_listing(json.loads(json.dumps(LISTING))))
    calls = []

    async def fake_call(method, path, body=None, **kw):
        calls.append((method, path, body, kw.get('timeout')))
        return {'ok': True}
    monkeypatch.setattr(CB, '_call', fake_call)
    return calls


def test_the_tools_are_listed_only_when_the_bridge_is_configured_and_has_declared_them(monkeypatch, fresh_db):
    async def main():
        d = bridge()
        monkeypatch.delenv('CLAUDE_BRIDGE_URL', raising=False)
        monkeypatch.delenv('CLAUDE_BRIDGE_TOKEN', raising=False)
        monkeypatch.setattr(CB, '_listing', CB.parse_listing(LISTING))
        listed = names(await em_workflow_tools.handle(Request('satellite', rpc('tools/list')), {'satellite': d}))
        assert not {'HelperStart', 'HelperStatus'} & set(listed)
        monkeypatch.setenv('CLAUDE_BRIDGE_URL', 'http://bridge.lan:8790/')
        monkeypatch.setenv('CLAUDE_BRIDGE_TOKEN', 'secret')
        listed = names(await em_workflow_tools.handle(Request('satellite', rpc('tools/list')), {'satellite': d}))
        assert {'HelperStart', 'HelperStatus', 'HelperList'} <= set(listed) and 'EchoMuseStop' in listed
    asyncio.run(main())


def test_an_offline_bridge_lists_nothing_and_a_first_session_fetches_once(monkeypatch, fresh_db):
    async def main():
        d = bridge()
        monkeypatch.setenv('CLAUDE_BRIDGE_URL', 'http://bridge.lan:8790')
        monkeypatch.setenv('CLAUDE_BRIDGE_TOKEN', 'secret')
        monkeypatch.setattr(CB, '_listing', {'tools': [], 'rev': None, 'hints': None})
        asked = []

        async def offline(method, path, body=None, **kw):
            asked.append((path, kw.get('timeout')))
            raise aiohttp.ClientConnectionError()
        monkeypatch.setattr(CB, '_call', offline)
        listed = names(await em_workflow_tools.handle(Request('satellite', rpc('tools/list')), {'satellite': d}))
        assert listed and not any(n.startswith('Helper') for n in listed)
        assert asked == [('/bridge/tools', 3)]                          # short: a session is waiting

        async def online(method, path, body=None, **kw):
            return json.loads(json.dumps(LISTING))
        monkeypatch.setattr(CB, '_call', online)
        listed = names(await em_workflow_tools.handle(Request('satellite', rpc('tools/list')), {'satellite': d}))
        assert 'HelperStart' in listed
    asyncio.run(main())


def test_a_tool_call_carries_the_satellite_of_the_key_never_an_argument(listed, fresh_db):
    async def main():
        d = bridge()
        d.workflow.config = {'mode': W.PIPECAT, 'endpoint': 'ws://unused'}
        args = {'request': 'A bracket for the shelf', 'title': 'Shelf bracket'}
        response = await em_workflow_tools.handle(
            Request('satellite', rpc('tools/call', {'name': 'HelperStart', 'arguments': args})), {'satellite': d})
        result = json.loads(response.text)['result']
        assert not result['isError']
        assert listed == [('POST', '/bridge/tool', {'name': 'HelperStart', 'arguments': args, 'device': 'satellite'}, 15.0)]
        bad = await CB.tool('HelperStart', {**args, 'device': 'kitchen'}, 'satellite')
        assert bad['isError'] and len(listed) == 1
    asyncio.run(main())


def test_each_tool_waits_as_long_as_the_bridge_declared(listed):
    async def main():
        assert not (await CB.tool('HelperList', {'action': 'list'}, 'kitchen'))['isError']
        assert listed[-1][3] == 60.0
    asyncio.run(main())


@pytest.mark.parametrize('name, args', [
    ('HelperStart', {'request': '', 'title': 'x'}),
    ('HelperStart', {'request': 'x' * 4001, 'title': 'x'}),
    ('HelperStart', {'request': 'x'}),
    ('HelperStatus', {'task_id': 5}),
    ('HelperList', {'action': 'delete'}),
    ('HelperList', {'action': 'list', 'extra': 'x'}),
    ('Nope', {}),
])
def test_arguments_outside_the_declared_schema_are_refused(listed, name, args):
    with pytest.raises(ValueError):
        CB.check_args(name, args)
    result = asyncio.run(CB.tool(name, args, 'kitchen'))
    assert result['isError'] and listed == []


def test_a_bridge_cannot_take_the_controllers_own_tools_or_send_an_odd_schema():
    def broken(**change):
        tool = {**LISTING['tools'][0], **change}
        return {**LISTING, 'tools': [tool]}
    for bad in (broken(name='EchoMuseStop'), broken(name='HassTurnOn'), broken(name='GetLiveContext'),
                broken(name='bad name'), broken(timeout_s=900),
                broken(inputSchema=schema({'n': {'type': 'integer'}})),
                broken(inputSchema=schema({'n': string(10)}, ('m',))),
                broken(heard={'family': 'unknown'}), broken(heard={'shell': True}),
                broken(heard={'consent_words': ['Yes!']}),
                {**LISTING, 'tools': LISTING['tools'] * 2},
                {**LISTING, 'families': {'task': 'UPPER'}}, {'tools': 'x'}, []):
        with pytest.raises(ValueError):
            CB.parse_listing(bad)


def test_a_refused_listing_keeps_the_last_good_one(listed, monkeypatch):
    async def main():
        async def bad(method, path, body=None, **kw):
            return {'tools': [{'name': 'EchoMuseStop'}]}
        monkeypatch.setattr(CB, '_call', bad)
        with pytest.raises(ValueError):
            await CB.refresh_tools()
        assert CB.owns('HelperStart') and CB._listing['rev'] == 'r1'
    asyncio.run(main())


def test_the_add_on_is_handed_the_names_and_the_heard_hints(listed):
    import base64
    hints = json.loads(base64.urlsafe_b64decode(CB.addon_hints_header()))
    assert set(hints['tools']) == {'HelperStart', 'HelperStatus', 'HelperList'}
    assert hints['tools']['HelperStatus'] == {'read_only': True}
    assert hints['families'] == {'task': 'helper task make build write'} and hints['stems'] == {'pomoc': 'helper'}


def test_the_session_carries_the_hints_header(listed, fresh_db, monkeypatch):
    import inspect
    src = inspect.getsource(W)
    assert 'em_claude_bridge.add_session_headers(headers)' in src
    headers = {}
    CB.add_session_headers(headers)
    assert headers['X-EchoMuse-Tool-Hints'] == CB.addon_hints_header()


def test_what_is_said_is_the_bridges_own_say():
    assert CB.spoken_instruction({'type': 'ask', 'say': '  Ask them:\n which colour? '}) == 'Ask them: which colour?'
    assert CB.spoken_instruction({'type': 'ask', 'text': 'Which colour?'}) is None    # never composed here
    assert CB.spoken_instruction({'type': 'clear', 'say': ''}) is None
    assert len(CB.spoken_instruction({'say': 'x ' * 10_000})) <= W.PROMPT_MAX
    assert CB.listens({'say': 'x'}) and not CB.listens({'say': 'x', 'listen': False})


def test_the_say_limit_is_the_prompt_limit_on_both_sides():
    """2026-11-19: a ~3,000-character report was cut at 1,500 three times over."""
    import re
    from pathlib import Path
    assert CB.SAY_MAX == W.PROMPT_MAX
    pipecat = (Path(__file__).resolve().parents[2] / 'tools/pipecat_echomuse/echomuse.py').read_text()
    assert int(re.search(r'^PROMPT_MAX = (\d+)', pipecat, re.M).group(1)) == W.PROMPT_MAX


def test_a_busy_echo_is_retried_and_a_missing_adapter_is_not():
    async def main():
        answers = ['busy', 'busy', None]
        workflow = SimpleNamespace(prompt=AsyncMock(side_effect=lambda text, listen=True: answers.pop(0)))
        devices = {'kitchen': SimpleNamespace(workflow=workflow)}
        event = {'type': 'ask', 'task_id': 't-1', 'device': 'kitchen', 'say': 'Which colour?'}
        assert await CB.deliver(event, devices, retry_s=0, give_up_s=5)
        assert workflow.prompt.await_count == 3
        workflow.prompt = AsyncMock(return_value='adapter_required')
        assert not await CB.deliver(event, devices, retry_s=0, give_up_s=5)
        assert workflow.prompt.await_count == 1
        workflow.prompt = AsyncMock(return_value='busy')
        assert not await CB.deliver(event, devices, retry_s=0.01, give_up_s=0.03)
        workflow.prompt = AsyncMock(return_value=None)
        assert await CB.deliver({**event, 'listen': False}, devices, retry_s=0, give_up_s=5)
        assert workflow.prompt.await_args.kwargs == {'listen': False}
    asyncio.run(main())


def test_a_newer_event_replaces_the_delivery_still_waiting(monkeypatch):
    async def main():
        started = []

        async def slow(event, devices):
            started.append(event['type'])
            await asyncio.sleep(10)
        monkeypatch.setattr(CB, 'deliver', slow)
        CB._schedule({'type': 'ask', 'task_id': 't-1'}, {})
        await asyncio.sleep(0)
        first = CB._deliveries['t-1']
        CB._schedule({'type': 'clear', 'task_id': 't-1'}, {})
        await asyncio.sleep(0)
        assert first.cancelled() or first.cancelling()
        CB._deliveries.pop('t-1').cancel()
    asyncio.run(main())


def test_the_poll_loop_fetches_tools_at_start_and_when_the_revision_moves(monkeypatch):
    async def main():
        monkeypatch.setenv('CLAUDE_BRIDGE_URL', 'http://bridge.lan:8790')
        monkeypatch.setenv('CLAUDE_BRIDGE_TOKEN', 'secret')
        monkeypatch.setattr(CB, '_listing', {'tools': [], 'rev': None, 'hints': None})
        asked, polls = [], [{'events': [], 'tools_rev': 'r1'}, {'events': [], 'tools_rev': 'r2'},
                            {'events': [], 'tools_rev': 'r2'}]

        async def fake_call(method, path, body=None, **kw):
            asked.append(path.split('?')[0])
            if path == '/bridge/tools':
                return {**json.loads(json.dumps(LISTING)), 'rev': 'r%d' % asked.count('/bridge/tools')}
            if not polls:
                raise asyncio.CancelledError()
            return polls.pop(0)
        monkeypatch.setattr(CB, '_call', fake_call)
        with pytest.raises(asyncio.CancelledError):
            await CB.poll_loop({})
        assert asked == ['/bridge/tools', '/events', '/events', '/bridge/tools', '/events', '/events']
    asyncio.run(main())


def test_a_report_session_ends_after_it_is_said(fresh_db):
    async def main():
        d = bridge()
        try:
            assert await d.workflow.prompt('The print finished.', listen=False) is None
            await d.workflow.on_event({'type': 'phase', 'phase': 'listening', 'follow_up': True})
            d.mic_start_turn.assert_not_awaited()
            assert not d.workflow.awake
        finally:
            await d.workflow.stop()
    asyncio.run(main())


# ----- a long spoken request (2026-11-15: cut off at 8.2s) -------------------

def test_speech_keeps_the_listen_window_open_and_silence_does_not(fresh_db, monkeypatch):
    import numpy as np

    async def main():
        d = bridge()
        try:
            assert await d.workflow.wake(3)
            loop = asyncio.get_running_loop()
            speech = (np.sin(np.arange(1280) / 3) * 3000).astype('<i2').tobytes()
            silence = bytes(2560)
            first = d.workflow.session_deadline
            clock = [loop.time()]
            monkeypatch.setattr(type(loop), 'time', lambda self: clock[0])
            clock[0] += 6
            d.workflow.feed(silence, 3)
            assert d.workflow.session_deadline == first          # quiet room: no renewal
            d.workflow.feed(speech, 3)
            assert d.workflow.session_deadline == clock[0] + W.LISTEN_IDLE_S
            clock[0] += W.LISTEN_SPEECH_MAX_S
            held = d.workflow.session_deadline
            d.workflow.feed(speech, 3)
            assert d.workflow.session_deadline == held           # capped per listening turn
        finally:
            monkeypatch.undo()
            await d.workflow.stop()
    asyncio.run(main())
