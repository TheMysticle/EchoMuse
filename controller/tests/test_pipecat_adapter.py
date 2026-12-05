"""Pinned upstream adapter, authentication, isolation and continuation contract."""
import ast
import asyncio
import importlib.util
import json
from pathlib import Path
import sys

import pytest

ROOT=Path(__file__).resolve().parents[2]


def load(path, name):
    spec=importlib.util.spec_from_file_location(name,path)
    module=importlib.util.module_from_spec(spec)
    sys.modules[name]=module
    spec.loader.exec_module(module)
    return module


adapter=load(ROOT/'tools/pipecat_echomuse/echomuse.py','echo_pipecat_adapter_test')


@pytest.mark.parametrize('mode,expected', [('wake', False), ('voice', True), (None, True)])
def test_composed_vad_cannot_interrupt_wake_barge_in(monkeypatch, mode, expected):
    from types import SimpleNamespace
    # Exercise the configuration passed to Pipecat's public start-strategy API.
    module = 'pipecat.turns.user_start.vad_user_turn_start_strategy'
    monkeypatch.setitem(sys.modules, module, SimpleNamespace(VADUserTurnStartStrategy=SimpleNamespace))
    headers = {'x-echomuse-barge-in': 'responsive'}
    if mode is not None:
        headers['x-echomuse-interrupt-by'] = mode
    settings = adapter.options(headers, authenticated=True)
    strategies = adapter.composed_turn_start_strategies(settings)
    assert strategies[0].enable_interruptions is expected
    assert strategies[0].enable_user_speaking_frames is expected
    assert adapter.options(headers, authenticated=False) == {}


def test_composed_pipeline_uses_speech_classifier_and_explicit_start_strategy():
    # Check the packaging transform itself; generated dist is optional in CI.
    tree = ast.parse((ROOT/'tools/pipecat_echomuse/package.py').read_text(encoding='utf-8'))
    replacements = [node.args[1].value for node in ast.walk(tree)
                    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == 'replace' and len(node.args) == 2
                    and isinstance(node.args[1], ast.Constant) and isinstance(node.args[1].value, str)]
    factory = next(s for s in replacements if s.startswith('def _composed_vad_analyzer('))
    assert 'SileroVADAnalyzer' in factory
    assert 'EnergyVADAnalyzer' not in factory
    strategy = next(s for s in replacements if 'start=echomuse.composed_turn_start_strategies' in s)
    assert 'SpeechTimeoutUserTurnStopStrategy' in strategy
    assert 'getattr(stt, "extra_turn_silence_secs", 0.2)' in strategy


def test_live_vad_settings_are_independent_of_composed_interruption_mode(monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setitem(sys.modules, 'pipecat.audio.vad.silero',
                        SimpleNamespace(SileroVADAnalyzer=SimpleNamespace))
    monkeypatch.setitem(sys.modules, 'pipecat.audio.vad.vad_analyzer',
                        SimpleNamespace(VADParams=SimpleNamespace))
    for mode in ('wake', 'voice'):
        vad = adapter.vad_analyzer({'barge_in': 'responsive', 'interrupt_by': mode}, None)
        assert vars(vad.params) == {**adapter.PROFILES['responsive'], 'stop_secs': 0.3}


def test_profiles_require_sustained_speech_and_do_not_edit_fallback():
    assert adapter.PROFILES['balanced']=={'confidence':.8,'start_secs':.3,'min_volume':.04}
    assert adapter.PROFILES['low']['start_secs']==.45
    assert adapter.PROFILES['responsive']['start_secs']==.12
    marker=object()
    assert adapter.vad_analyzer({},lambda:marker) is marker


def test_credentials_are_session_scoped_and_require_satellite_authentication():
    headers={'x-echomuse-barge-in':'low','x-echomuse-scheduler-url':'http://controller:8768/api/devices/A/voice-workflow/mcp','x-echomuse-scheduler-token':'emvoice.A.test','x-echomuse-local-schedules':'true'}
    assert adapter.options(headers,False)=={}
    assert adapter.options({},True)=={}
    first=adapter.options(headers,True)
    second=adapter.options({'x-echomuse-barge-in':'balanced'},True)
    original=[{'id':'homeassistant','url':'http://ha/api/mcp'}]
    servers,allowlist=adapter.mcp_options(first,original,['HassTurnOn'])
    assert len(servers)==2 and len(original)==1
    assert {'EchoMuseStop','EchoMuseVolume','EchoMuseCreate'} <= set(allowlist)
    assert 'scheduler' not in second
    assert len(adapter.mcp_options(second,original,[])[0])==1
    controls=adapter.options({**headers,'x-echomuse-local-schedules':'false'},True)
    _,control_allowlist=adapter.mcp_options(controls,[],['HassTurnOn'])
    assert 'EchoMuseStop' in control_allowlist and 'EchoMuseVolume' in control_allowlist
    assert 'EchoMuseCreate' not in control_allowlist
    with pytest.raises(ValueError):
        adapter.options({**headers,'x-echomuse-scheduler-url':'http://user:secret@controller/api/devices/B/voice-workflow/mcp'},True)


@pytest.mark.parametrize('answer', ['Done?', 'Which room?', 'Your reminder is saved.'])
def test_continuation_requires_explicit_request_not_reply_punctuation(answer):
    path=ROOT/'dist/pipecat-assist-echomuse-dev/app/va_pipecat_protocol.py'
    if not path.exists():
        pytest.skip('Package pinned Pipecat source for protocol integration tests')
    protocol=load(path,'echo_pipecat_protocol_test')
    obj=protocol.VaPipecatProtocol(lambda *args:False)
    obj.on_rtvi_message({'label':'rtvi-ai','type':'bot-output','data':{'text':answer}})
    event=json.loads(obj.on_rtvi_message({'label':'rtvi-ai','type':'bot-stopped-speaking'}))
    assert event['follow_up'] and event['continuation_question'] is False


def test_explicit_continuation_is_emitted_once_and_reset_for_next_turn():
    path=ROOT/'dist/pipecat-assist-echomuse-dev/app/va_pipecat_protocol.py'
    if not path.exists():
        pytest.skip('Package pinned Pipecat source for protocol integration tests')
    protocol=load(path,'echo_pipecat_protocol_test')
    obj=protocol.VaPipecatProtocol(lambda *args:False)
    obj.continuation_requested=True
    event=json.loads(obj.on_rtvi_message({'label':'rtvi-ai','type':'bot-stopped-speaking'}))
    assert event['continuation_question'] is True
    obj.client_action('{"type":"wake"}')
    obj.on_rtvi_message({'label':'rtvi-ai','type':'bot-output','data':{'text':'All done?'}})
    event=json.loads(obj.on_rtvi_message({'label':'rtvi-ai','type':'bot-stopped-speaking'}))
    assert event['continuation_question'] is False


def test_generated_adapter_registers_per_connection_continuation_tool():
    path=ROOT/'dist/pipecat-assist-echomuse-dev/app/main.py'
    if not path.exists():
        pytest.skip('Package pinned Pipecat source for adapter integration tests')
    source=path.read_text(encoding='utf-8')
    ast.parse(source)
    assert 'continuation_schema(protocol)' in source
    assert 'EchoMuseRequestContinuation' in (ROOT/'tools/pipecat_echomuse/echomuse.py').read_text(encoding='utf-8')
    assert 'assistant_text.rstrip().endswith' not in (path.parent/'va_pipecat_protocol.py').read_text(encoding='utf-8')


def test_generated_adapter_tells_the_model_which_language_to_reply_in():
    # Gemini Live treats the configured language as a hint and follows the
    # speaker, so a household with other-language names got replies in them.
    path=ROOT/'dist/pipecat-assist-echomuse-dev/app/main.py'
    if not path.exists():
        pytest.skip('Package pinned Pipecat source for adapter integration tests')
    source=path.read_text(encoding='utf-8')
    assert 'lang_hint' in source and 'flow.language' in source
    assert source.count('+ area_hint + lang_hint')==1


def test_generated_adapter_forbids_closing_offers_and_names_them():
    # The model ended "Light off." with "Can I help with anything else?" on every
    # command. The old rule was an abstract clause at the start of a long
    # paragraph; the habit has to be named, and the clarification path kept.
    path=ROOT/'dist/pipecat-assist-echomuse-dev/app/main.py'
    if not path.exists():
        pytest.skip('Package pinned Pipecat source for adapter integration tests')
    source=path.read_text(encoding='utf-8')
    ast.parse(source)
    assert 'Never end a reply with an offer or a question' in source
    assert 'Can I help with anything else?' in source
    assert 'Do not close any reply by offering more help' in source
    # Asking is still allowed when something required is missing, via the tool.
    assert 'call EchoMuseRequestContinuation before asking' in source


@pytest.mark.parametrize('given,expected_first',[
    ('Living_Room','Living Room'),         # the blend seen in the field
    ('living-room','Living Room'),
    ('LIVING ROOM','Living Room'),
    ('Living  Room ','Living Room'),
])
def test_area_spellings_start_with_the_name_home_assistant_matches(given,expected_first):
    spellings=adapter.area_spellings(given)
    assert spellings[0].casefold()==expected_first.casefold() and ' ' in spellings[0]
    assert 'living_room' in spellings and given not in spellings


def test_area_spellings_of_nothing_are_nothing():
    assert adapter.area_spellings('')==[] and adapter.area_spellings(' _ ')==[]


def _run(coro):
    import asyncio
    return asyncio.run(coro)


def test_an_unknown_area_spelling_is_retried_and_the_model_sees_only_the_success():
    calls=[]
    async def call(arguments):
        calls.append(arguments.get('area'))
        # Home Assistant: the name ignoring case, or the exact id.
        if arguments.get('area') in ('Living Room','living room','Living room','living_room'):
            return '{"response_type": "action_done"}'
        return f"Error calling tool: The area does not exist (given area '{arguments['area']}', domains light)"
    result=_run(adapter.call_with_area_fallback(call,{'area':'Living_Room','domain':['light']}))
    assert 'action_done' in result
    assert calls==['Living_Room','Living Room']


def test_a_genuinely_unknown_area_is_still_reported():
    async def call(arguments):
        return f"Error calling tool: The area does not exist (given area '{arguments['area']}')"
    result=_run(adapter.call_with_area_fallback(call,{'area':'Garage'}))
    assert result.endswith("(given area 'Garage')")


def test_calls_without_an_area_or_with_other_errors_are_not_retried():
    calls=[]
    async def call(arguments):
        calls.append(arguments)
        return 'Error calling tool: No device named lamp'
    assert _run(adapter.call_with_area_fallback(call,{'name':'lamp'}))
    assert _run(adapter.call_with_area_fallback(call,{'area':'Kitchen','name':'lamp'}))
    assert len(calls)==2


def test_generated_adapter_retries_area_spellings_and_tells_the_model_not_to_ask():
    root=ROOT/'dist/pipecat-assist-echomuse-dev/app'
    if not (root/'mcp_bridge.py').exists():
        pytest.skip('Package pinned Pipecat source for adapter integration tests')
    bridge=(root/'mcp_bridge.py').read_text(encoding='utf-8')
    ast.parse(bridge)
    assert 'echomuse.call_with_area_fallback(_call, arguments)' in bridge
    main=(root/'main.py').read_text(encoding='utf-8')
    assert 'do not ask the user which area it is in' in main
    assert "never join its words with underscores" in main
    assert "A spoken volume number is a percentage" in main
    assert "call EchoMuseVolume with that percentage; it changes only this speaker" in main
    assert "stop or pause said of the music with no device or room named" in main


class _Params:
    def __init__(self, llm):
        self.llm=llm
        self.tool_call_id='fc_1'
        self.function_name='EchoMuseRequestContinuation'
        self.calls=[]

    async def result_callback(self, result, properties=None):
        self.calls.append((result, properties))


class _GeminiLive:
    """The two private members of Pipecat's Gemini Live service the handler uses."""
    def __init__(self):
        self.sent=[]
        self._completed_tool_calls=set()

    async def _tool_result(self, tool_call_id, name, message):
        self.sent.append((tool_call_id, name, message))


class _Protocol:
    continuation_requested=False


def test_continuation_result_reaches_a_blocking_model_before_the_bot_stops_speaking():
    # Gemini 3 Live calls the tool in the middle of its reply and blocks on the
    # result. Pipecat's aggregator holds a result until the bot stops speaking,
    # which stalled the reply's audio for 3s and left the turn open (2026-10-18).
    import asyncio
    llm=_GeminiLive()
    params=_Params(llm)
    protocol=_Protocol()
    marker=object()
    asyncio.run(adapter.answer_continuation(protocol, params, lambda: marker))
    assert protocol.continuation_requested is True
    assert llm.sent==[('fc_1','EchoMuseRequestContinuation',{'value':adapter.CONTINUATION_RESULT})]
    # Marked done so the aggregator's later context push does not send it twice,
    # and told not to run the model again.
    assert llm._completed_tool_calls=={'fc_1'}
    assert params.calls==[(adapter.CONTINUATION_RESULT, marker)]


def test_continuation_keeps_the_normal_path_on_a_service_without_the_private_hooks():
    import asyncio
    params=_Params(object())
    protocol=_Protocol()
    asyncio.run(adapter.answer_continuation(protocol, params, lambda: pytest.fail('no override expected')))
    assert protocol.continuation_requested is True
    assert params.calls==[(adapter.CONTINUATION_RESULT, None)]


class _Gemini:
    """Pipecat's Gemini Live service, as far as the connection guard touches it."""
    def __init__(self, keep_going=True):
        self._session_resumption_handle='8304d8df'
        self._disconnecting=False
        self.errors=[]
        self.reconnects=0
        self.keep_going=keep_going
        self.spawned=[]

    async def _handle_connection_error(self, error):
        self.errors.append(error)
        return self.keep_going

    async def _reconnect(self):
        self.reconnects+=1

    def create_task(self, coro, name):
        self.spawned.append(name)
        return asyncio.get_event_loop().create_task(coro)


def _drive(service, run):
    async def main():
        try:
            await adapter.keep_connection(service, run, object())
        finally:
            await asyncio.sleep(0)    # let the reconnect task run
    asyncio.run(main())


def test_a_refused_resumption_handle_restarts_the_connection_instead_of_leaving_it_dead():
    # 2026-10-18 06:48:41: "1008 BidiGenerateContent session expired" raised by
    # the connect itself, outside the receive loop, killed the task silently and
    # the satellite heard nothing for five hours.
    service=_Gemini()
    async def run(config):
        raise RuntimeError('1008 None. BidiGenerateContent session expired')
    _drive(service, run)
    assert len(service.errors)==1
    assert service._session_resumption_handle is None
    assert service.reconnects==1 and service.spawned==['echomuse_gemini_reconnect']


def test_the_failure_limit_still_stops_the_retries():
    service=_Gemini(keep_going=False)
    async def run(config):
        raise RuntimeError('1008')
    _drive(service, run)
    assert service.reconnects==0
    assert service._session_resumption_handle is None


def test_a_connection_that_ends_normally_or_is_cancelled_is_left_alone():
    service=_Gemini()
    async def finished(config):
        return None
    _drive(service, finished)
    assert service.errors==[] and service.reconnects==0 and service._session_resumption_handle=='8304d8df'
    async def cancelled(config):
        raise asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(adapter.keep_connection(service, cancelled, object()))
    assert service.errors==[] and service.reconnects==0


def test_an_error_during_an_intentional_disconnect_is_not_retried():
    service=_Gemini()
    service._disconnecting=True
    async def run(config):
        raise RuntimeError('closed')
    with pytest.raises(RuntimeError):
        asyncio.run(adapter.keep_connection(service, run, object()))
    assert service.errors==[] and service.reconnects==0


def test_generated_adapter_guards_the_gemini_connection_task():
    path=ROOT/'dist/pipecat-assist-echomuse-dev/app/main.py'
    if not path.exists():
        pytest.skip('Package pinned Pipecat source for adapter integration tests')
    source=path.read_text(encoding='utf-8')
    ast.parse(source)
    assert 'echomuse.keep_connection(self, super()._connection_task_handler, config)' in source


# ── how much conversation is kept ────────────────────────────────────────────


def _turn(n, tool=False):
    msgs = [{"role": "user", "content": f"q{n}"}]
    if tool:
        msgs += [{"role": "assistant", "tool_calls": [{"id": f"c{n}"}]},
                 {"role": "tool", "tool_call_id": f"c{n}", "content": f"r{n}"}]
    return msgs + [{"role": "assistant", "content": f"a{n}"}]


def _roles(messages):
    return [m["role"] for m in messages if isinstance(m, dict)]


def test_trim_keeps_everything_when_under_the_limit_or_unlimited():
    msgs = _turn(1) + _turn(2)
    assert adapter.trim_messages(msgs, 8) == msgs
    assert adapter.trim_messages(msgs, 0) == msgs
    assert adapter.trim_messages([], 5) == []


def test_trim_never_starts_on_a_tool_result_or_an_assistant_reply():
    msgs = _turn(1, tool=True) + _turn(2, tool=True) + _turn(3)       # 4 + 4 + 2
    for limit in range(1, 12):
        got = adapter.trim_messages(msgs, limit)
        assert got[0]["role"] == "user", (limit, _roles(got))
        assert len(got) <= max(limit, 2)                             # "up to", but the newest turn is always whole
        assert got[-2:] == msgs[-2:]
    assert [m["content"] for m in adapter.trim_messages(msgs, 5) if m["role"] == "user"] == ["q3"]


def test_trim_keeps_a_tool_call_with_its_result():
    msgs = _turn(1, tool=True) + _turn(2, tool=True)
    got = adapter.trim_messages(msgs, 5)                              # would have started at the tool result
    ids = [m.get("tool_call_id") for m in got if m["role"] == "tool"]
    calls = [c["id"] for m in got for c in m.get("tool_calls", [])]
    assert ids == ["c2"] and calls == ["c2"]


def test_trim_keeps_system_messages_wherever_they_are_and_counts_only_the_rest():
    system = {"role": "system", "content": "be brief"}
    msgs = [system] + _turn(1) + _turn(2) + _turn(3)
    got = adapter.trim_messages(msgs, 4)
    assert got[0] == system
    assert [m["content"] for m in got if m["role"] == "user"] == ["q2", "q3"]
    assert adapter.trim_messages([system] + _turn(1), 4) == [system] + _turn(1)


def test_trim_tolerates_entries_that_are_not_dicts_and_a_pending_user_turn():
    signature = object()                                              # Gemini's thought signature
    msgs = _turn(1) + [signature] + _turn(2) + [{"role": "user", "content": "pending"}]
    got = adapter.trim_messages(msgs, 3)
    assert got[0]["content"] == "q2" or got[0]["content"] == "pending"
    assert got[-1]["content"] == "pending"
    only_replies = [{"role": "assistant", "content": "x"}] * 10
    assert adapter.trim_messages(only_replies, 3) == only_replies[-1:]


# ── Cartesia idle socket ─────────────────────────────────────────────────────


def test_cartesia_is_renewed_when_idle_and_never_while_in_use():
    import asyncio

    class FakeSocket:
        def __init__(self):
            self.state = type("S", (), {"name": "OPEN"})()
            self.closed = 0

        async def close(self):
            self.closed += 1
            self.state = type("S", (), {"name": "CLOSED"})()

    class Base:
        def __init__(self):
            self._websocket = None
            self.tasks = []
            self.connects = 0

        def create_task(self, coro, name):
            task = asyncio.get_event_loop().create_task(coro)
            self.tasks.append(task)
            return task

        async def _connect_websocket(self):
            self.connects += 1
            self._websocket = FakeSocket()

        async def run_tts(self, text, context_id):
            yield text

    async def main():
        import sys
        import types
        sys.modules.setdefault("loguru", types.SimpleNamespace(logger=types.SimpleNamespace(debug=lambda *a, **k: None)))
        service = adapter.cartesia_idle_refresh(Base)()
        service.idle_refresh_s = 0.2
        await service._connect_websocket()
        first = service._websocket
        for _ in range(4):                                   # used every 0.1s: never idle for 0.2s
            await asyncio.sleep(0.1)
            assert [f async for f in service.run_tts("hello", "c")] == ["hello"]
        assert first.closed == 0
        await asyncio.sleep(0.5)                              # now idle past the limit
        assert first.closed == 1                              # renewed from our side, once
        await asyncio.sleep(0.5)
        assert first.closed == 1                              # and not again while the same dead socket stays
        for task in service.tasks:
            task.cancel()
    asyncio.run(main())


PREFIXED={'assist__llm__GetDateTime','assist__script__get_weather','assist__media_player__HassSetVolume','echomuse-local-schedules__EchoMuseList'}
PLAIN={'llm__GetDateTime','script__get_weather','media_player__HassSetVolume'}


@pytest.mark.parametrize('name,current,expected',[
    ('llm__GetDateTime',PREFIXED,'assist__llm__GetDateTime'),          # HA gained a second API
    ('assist__llm__GetDateTime',PLAIN,'llm__GetDateTime'),             # ... and lost it again
    ('assist__llm__GetDateTime',PREFIXED,'assist__llm__GetDateTime'),  # already current
    ('EchoMuseList',PREFIXED,'echomuse-local-schedules__EchoMuseList'),
    ('no_such_tool',PREFIXED,None),
    ('GetDateTime',PREFIXED,None),                                     # a different tool, not a shorter spelling
])
def test_a_tool_is_found_under_the_namespace_home_assistant_now_uses(name,current,expected):
    assert adapter.renamed_tool(name,current)==expected


def test_a_suffix_that_fits_two_tools_is_not_guessed():
    assert adapter.renamed_tool('x__run',{'a__x__run','b__x__run'}) is None


@pytest.mark.parametrize('text,expected',[
    ('Error calling tool: Tool "llm__GetDateTime" not found',True),
    ('Unknown tool: llm__GetDateTime',True),
    ('Error calling tool: The area does not exist (given area \'Garage\')',False),
    ('Error calling tool: No device named lamp',False),
    ('{"response_type": "action_done"}',False),
    ('x'*400+' Tool "a" not found',False),   # a tool's own long answer that merely mentions it
    (None,False),
])
def test_only_the_servers_unknown_tool_answer_counts(text,expected):
    assert adapter.tool_not_found(text)==expected


class _Bridge:
    def __init__(self,names):
        self.names=names; self.refreshed=0
    async def tools_schema(self,refresh=False,**kw):
        self.refreshed+=refresh
        from types import SimpleNamespace as N
        return N(standard_tools=[N(name=n) for n in self.names])


def test_a_renamed_tool_is_retried_once_and_remembered():
    bridge=_Bridge(PREFIXED); sent=[]
    async def retry(current):
        sent.append(current); return '{"date": "2026-10-20"}'
    stale='Error calling tool: Tool "llm__GetDateTime" not found'
    result=_run(adapter.recover_renamed_tool(bridge,'llm__GetDateTime','llm__GetDateTime',stale,retry))
    assert result=='{"date": "2026-10-20"}' and sent==['assist__llm__GetDateTime'] and bridge.refreshed==1
    assert adapter.known_rename(bridge,'llm__GetDateTime')=='assist__llm__GetDateTime'
    assert adapter.known_rename(bridge,'other')=='other'


def test_recovery_leaves_every_other_answer_and_failure_alone():
    async def retry(current):
        raise AssertionError('must not retry')
    for text in ('{"ok": true}','Error calling tool: No device named lamp'):
        bridge=_Bridge(PREFIXED)
        assert _run(adapter.recover_renamed_tool(bridge,'llm__GetDateTime','llm__GetDateTime',text,retry))==text
        assert bridge.refreshed==0                      # no relist for an ordinary answer
    unknown='Error calling tool: Tool "no_such_tool" not found'
    assert _run(adapter.recover_renamed_tool(_Bridge(PREFIXED),'no_such_tool','no_such_tool',unknown,retry))==unknown
    class Down(_Bridge):
        async def tools_schema(self,**kw): raise RuntimeError('MCP down')
    stale='Error calling tool: Tool "llm__GetDateTime" not found'
    assert _run(adapter.recover_renamed_tool(Down(PREFIXED),'llm__GetDateTime','llm__GetDateTime',stale,retry))==stale


def test_a_retry_that_is_also_not_found_returns_the_first_answer_and_remembers_nothing():
    bridge=_Bridge(PREFIXED)
    async def retry(current): return 'Error calling tool: Tool "assist__llm__GetDateTime" not found'
    stale='Error calling tool: Tool "llm__GetDateTime" not found'
    assert _run(adapter.recover_renamed_tool(bridge,'llm__GetDateTime','llm__GetDateTime',stale,retry))==stale
    assert not hasattr(bridge,'_em_renamed')


def test_a_pooled_bridge_routes_an_older_public_name():
    routes={'assist__llm__GetDateTime':('bridge','llm__GetDateTime'),'EchoMuseList':('ctl','EchoMuseList')}
    assert adapter.renamed_route(routes,'llm__GetDateTime')==('bridge','llm__GetDateTime')
    assert adapter.renamed_route(routes,'EchoMuseList')==('ctl','EchoMuseList')
    assert adapter.renamed_route(routes,'nothing')is None


def test_generated_bridge_recovers_renamed_tools_and_keeps_the_area_fallback():
    root=ROOT/'dist/pipecat-assist-echomuse-dev/app'
    if not (root/'mcp_bridge.py').exists():
        pytest.skip('Package pinned Pipecat source for adapter integration tests')
    bridge=(root/'mcp_bridge.py').read_text(encoding='utf-8')
    ast.parse(bridge)
    assert 'echomuse.call_with_area_fallback(_call, arguments)' in bridge
    assert 'echomuse.recover_renamed_tool(' in bridge and 'echomuse.known_rename(self, requested)' in bridge
    assert 'echomuse.renamed_route(self._tool_routes, name)' in bridge
    assert (root/'echomuse.py').read_text(encoding='utf-8')==(ROOT/'tools/pipecat_echomuse/echomuse.py').read_text(encoding='utf-8')
    # The packager applies the same edits, so the next generated add-on carries them.
    package=(ROOT/'tools/pipecat_echomuse/package.py').read_text(encoding='utf-8')
    assert 'echomuse.recover_renamed_tool(' in package and 'echomuse.renamed_route(self._tool_routes, name)' in package


def test_a_reconnect_does_not_resend_old_tool_results_as_live_responses():
    # 2026-10-22: Pipecat empties _completed_tool_calls on every reconnect while
    # the context keeps all results, so the next result re-sent 13 stale ones
    # and Gemini answered with a runaway chain of invented tool calls (timers,
    # vacuum scripts) after a plain "Stop.".
    import asyncio
    class _Context:
        def get_messages(self):
            return [
                {'role': 'user', 'content': 'hi'},
                {'role': 'tool', 'tool_call_id': 'fc_old', 'content': '{}'},
                {'role': 'tool', 'tool_call_id': 'fc_busy', 'content': 'IN_PROGRESS'},
            ]
    service=_GeminiLive()
    service._context=_Context()
    ran=[]
    async def run(config):
        ran.append(set(service._completed_tool_calls))
    asyncio.run(adapter.keep_connection(service, run, object()))
    assert ran==[{'fc_old'}]


def test_the_model_is_told_the_households_zone_and_never_a_time():
    # A session resumes for hours, so a time in its instructions goes stale
    # across a clock change; the zone's name does not.
    settings = adapter.options({'x-echomuse-barge-in': 'balanced', 'x-echomuse-timezone': 'Europe/Warsaw'}, authenticated=True)
    rule = adapter.timezone_rule(settings)
    assert 'Europe/Warsaw' in rule and 'without an offset' in rule
    assert not any(ch.isdigit() for ch in rule)
    assert rule in adapter.composed_instructions(settings, 'en')
    assert 'Ask' in adapter.timezone_rule({}) and 'Ask' in adapter.composed_instructions({}, 'en')
    package = (ROOT/'tools/pipecat_echomuse/package.py').read_text(encoding='utf-8')
    assert 'echomuse.timezone_rule(session_body["echomuse"])' in package


def test_the_controllers_tool_list_is_never_served_from_the_schema_cache():
    """A cached copy outlived a controller restart and hid the Claude tools (2026-11-15)."""
    spec = importlib.util.spec_from_file_location('em_pipecat_package', ROOT/'tools/pipecat_echomuse/package.py')
    package = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(package)
    upstream = ('class CombinedMCPBridge:\n    async def tools_schema(self):\n'
                '        for spec, bridge in self.bridges:\n'
                '            schema = await bridge.tools_schema(\n                cache_enabled=cache_enabled,\n'
                '                cache_ttl_seconds=cache_ttl_seconds,\n            )\n\n\nasync def check_mcp(\n    url):\n    pass\n')
    adapted = package.adapt_mcp_bridge_pool(upstream)
    assert 'cache_enabled=cache_enabled and spec.get("id") != "echomuse",' in adapted
    with pytest.raises(ValueError):
        package.adapt_mcp_bridge_pool(upstream.replace('cache_enabled=cache_enabled,', 'cache=True,'))
    built = ROOT/'dist/pipecat-assist-echomuse-dev/app/mcp_bridge.py'
    if built.exists():
        assert 'spec.get("id") != "echomuse"' in built.read_text(encoding='utf-8')


def test_the_dependencies_install_before_the_code_is_copied():
    """A code change must reuse the cached dependency layer (2026-11-15: builds stalled re-downloading it)."""
    spec = importlib.util.spec_from_file_location('em_pipecat_package', ROOT/'tools/pipecat_echomuse/package.py')
    package = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(package)
    assert package.requirements_of('[project]\ndependencies = ["a>=1", "b[x]<2"]\n') == 'a>=1\nb[x]<2\n'
    with pytest.raises(ValueError):
        package.adapt_dockerfile('FROM x\nRUN pip3 install /tmp/pipecat_assist\n')
    built = ROOT/'dist/pipecat-assist-echomuse-dev/Dockerfile'
    if not built.exists():
        pytest.skip('Package pinned Pipecat source for adapter integration tests')
    text = built.read_text(encoding='utf-8')
    assert text.index('-r /tmp/pipecat_deps/requirements.txt') < text.index('COPY app/')
    assert 'pip3 install --no-deps /tmp/pipecat_assist' in text and 'PIP_DEFAULT_TIMEOUT' in text


def test_a_controller_prompt_opens_a_turn_so_its_reply_is_not_terminal():
    # Field 2026-11-15, 21:25:43: a prompt session sends no audio, so no
    # "wake"; the previous conversation's "stop" left stop_requested set and
    # the prompt's reply was marked terminal, ending the session instead of
    # listening for the answer.
    import importlib.util
    root=ROOT/'dist/pipecat-assist-echomuse-dev/app'
    if not (root/'va_pipecat_protocol.py').exists():
        pytest.skip('add-on not built')
    assert "peer = echomuse.prompt_frame(data)\n        if peer is not None:\n            self.protocol.client_action('{\"type\": \"wake\"}')" \
        in (root/'va_pipecat.py').read_text(encoding='utf-8')
    spec=importlib.util.spec_from_file_location('va_protocol_probe', root/'va_pipecat_protocol.py')
    module=importlib.util.module_from_spec(spec)
    sys.modules['va_protocol_probe']=module                # a dataclass looks its module up
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop('va_protocol_probe',None)
    def reply_end(wake):
        protocol=module.VaPipecatProtocol(lambda *texts: False)
        protocol.client_action('{"type":"stop"}')          # the last conversation ended
        if wake:
            protocol.client_action('{"type": "wake"}')     # what the prompt now does
        return json.loads(protocol.on_rtvi_message({'label':'rtvi-ai','type':'bot-stopped-speaking'}))
    assert reply_end(wake=False).get('terminal')           # the fault, as it was
    end=reply_end(wake=True)
    assert end.get('follow_up') and not end.get('terminal')


@pytest.mark.parametrize('answer,listens', [('Want me to change the subject line?', True),
                                            ('I saved the draft.', False)])
def test_a_question_in_a_claude_conversation_opens_the_answer_without_the_tool(answer, listens):
    """Field 2026-11-16 19:05:44: after a PC task's update was said (a controller
    prompt), Gemini asked a follow-up without EchoMuseRequestContinuation and the
    session ended. Within a prompt's conversation, a closing "?" is enough."""
    path=ROOT/'dist/pipecat-assist-echomuse-dev/app/va_pipecat_protocol.py'
    if not path.exists():
        pytest.skip('Package pinned Pipecat source for protocol integration tests')
    protocol=load(path,'echo_pipecat_protocol_test')
    obj=protocol.VaPipecatProtocol(lambda *args:False)
    obj.client_action('{"type":"wake"}')
    obj.prompted_at=protocol.time.monotonic()                    # what va_pipecat does on a prompt
    obj.on_rtvi_message({'label':'rtvi-ai','type':'bot-output','data':{'text':answer}})
    event=json.loads(obj.on_rtvi_message({'label':'rtvi-ai','type':'bot-stopped-speaking'}))
    assert event['continuation_question'] is listens
    obj.client_action('{"type":"wake"}')                         # the user's own wake ends that conversation
    assert obj.prompted_at == 0.0
    obj.prompted_at=protocol.time.monotonic()-protocol.PROMPT_QUESTION_S-1
    obj.on_rtvi_message({'label':'rtvi-ai','type':'bot-output','data':{'text':'Which room?'}})
    assert json.loads(obj.on_rtvi_message({'label':'rtvi-ai','type':'bot-stopped-speaking'}))['continuation_question'] is False


def test_the_serializer_stamps_a_prompt_after_its_wake():
    path=ROOT/'dist/pipecat-assist-echomuse-dev/app/va_pipecat.py'
    if not path.exists():
        pytest.skip('Package pinned Pipecat source for adapter integration tests')
    text=path.read_text()
    assert text.index("client_action('{\"type\": \"wake\"}')") < text.index('self.protocol.prompted_at = time.monotonic()')
