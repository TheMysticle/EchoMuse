"""A bare stop that finds nothing on the Echo pauses the Echo's own room (field 2026-11-19 15:37)."""
import asyncio
import json
from pathlib import Path
import sys
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import echomuse
import package

NOTHING = json.dumps({"stopped": [], "errors": [], "left_running": []})


class Bridge:
    def __init__(self, said='{"speech": {"plain": {"speech": "Paused"}}}', fail=None):
        self.calls, self.said, self.fail = [], said, fail

    async def call_tool(self, name, arguments):
        self.calls.append((name, arguments))
        if self.fail:
            raise self.fail
        return self.said


def live(bridge, area='Living Room', pause='media_player__HassMediaPause'):
    return SimpleNamespace(_em_area=area, _em_bridge=bridge, _em_pause_tool=pause)


def run_stop(service, result, name='EchoMuseStop'):
    got = []

    async def handler(params):
        await params.result_callback(result)

    async def deliver(value, *a, **k):
        got.append(value)

    async def go():
        wrapped = echomuse.stop_then_pause_area(service, name, handler)
        await wrapped(SimpleNamespace(result_callback=deliver, arguments={}))
    asyncio.run(go())
    return got[0]


def test_nothing_stopped_here_pauses_this_echos_own_room():
    bridge = Bridge()
    out = json.loads(run_stop(live(bridge), NOTHING))
    assert bridge.calls == [('media_player__HassMediaPause', {'area': 'Living Room'})]
    assert out['area_pause'] == {'area': 'Living Room', 'home_assistant': bridge.said}
    assert out['stopped'] == []


@pytest.mark.parametrize('result', [
    json.dumps({"stopped": [{"type": "spotify_connect"}], "errors": [], "left_running": []}),
    json.dumps({"stopped": [], "errors": ["timer x: offline"], "left_running": []}),
    json.dumps({"stopped": [], "errors": [], "left_running": [{"type": "timer"}]}),
    'not json',
])
def test_a_stop_that_did_or_kept_something_is_passed_through(result):
    bridge = Bridge()
    assert run_stop(live(bridge), result) == result
    assert bridge.calls == []


@pytest.mark.parametrize('service', [live(Bridge(), area=None), live(Bridge(), pause=None), live(None)])
def test_without_an_area_or_pause_tool_the_old_behaviour_stays(service):
    assert run_stop(service, NOTHING) == NOTHING


def test_other_tools_are_not_wrapped():
    async def handler(params):
        pass
    assert echomuse.stop_then_pause_area(live(Bridge()), 'media_player__HassMediaPause', handler) is handler


def test_a_failed_connection_is_reported_not_raised():
    out = json.loads(run_stop(live(Bridge(fail=RuntimeError('MCP down'))), NOTHING))
    assert out['area_pause']['home_assistant'] == 'error: MCP down'


@pytest.mark.parametrize('said, acted', [
    ('{"speech": {"plain": {"speech": "Paused"}}}', True),
    ('Error: MatchFailedError: no media player is playing', False),
])
def test_acted_follows_what_home_assistant_said(said, acted):
    service = SimpleNamespace()
    echomuse.reply_user_turn(service)
    result = {'value': json.dumps({"stopped": [], "errors": [], "left_running": [],
                                   "area_pause": {"area": "Living Room", "home_assistant": said}})}
    echomuse.reply_tool_result(service, 'EchoMuseStop', result)
    assert echomuse._reply_watch(service).acted is acted
    echomuse.reply_user_turn(service)
    echomuse.reply_tool_result(service, 'EchoMuseStop', {'value': NOTHING})
    assert echomuse._reply_watch(service).acted is False


UPSTREAM = Path.home() / 'pipecat-upstream/addons/pipecat_assist/app'


@pytest.mark.skipif(not UPSTREAM.exists(), reason='pinned upstream checkout not present')
def test_packaged_service_wraps_stop_and_knows_its_room():
    source = package.adapt((UPSTREAM / 'main.py').read_text())
    compile(source, '<adapted>', 'exec')
    assert 'echomuse.stop_then_pause_area(self, function_name, handler)' in source
    assert 'llm._em_area = (session_body.get("echomuse") or {}).get("area")' in source
    assert 'endswith("__HassMediaPause")' in source
    assert 'never look up or pause players in any other room for a bare stop' in source
