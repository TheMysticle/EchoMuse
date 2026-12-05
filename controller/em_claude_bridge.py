"""The external bridge adapter: tools and spoken updates from a bridge service the user runs.

A bridge (for example a Claude Code bridge on the user's own server, docs/external-bridge.md)
is a separate program reached over HTTP with a bearer token (`CLAUDE_BRIDGE_URL`,
`CLAUDE_BRIDGE_TOKEN`). This module is its only client. It holds no tool of its own: what the
Echoes are offered comes from the bridge, so nothing about the user's own workflows is in
EchoMuse. Nothing on the voice, wake or audio path imports it.

- **Discovery.** `GET /bridge/tools` returns the tool declarations (`name`, `description`,
  `inputSchema`), a `timeout_s` per tool, and `heard` hints for the Pipecat add-on's heard
  check, with word lists (`families`, `stems`) and a `rev`. Fetched at start, again when the
  bridge comes back after a failure, and whenever `/events` carries another `tools_rev`. A
  listing that fails validation is dropped whole; the last good one stays until a fetch
  succeeds. While none has been fetched, no bridge tool is listed.
- **Tools.** `em_workflow_tools.handle` lists `tools()` on a Pipecat satellite's own MCP
  endpoint and forwards a call here with the satellite the bearer key belongs to. The model
  cannot pick a different speaker: `device` is never an argument. Arguments are checked
  against the declared schema first (string properties with `maxLength`, `enum`, `required`);
  the call is `POST /bridge/tool {name, arguments, device}`.
- **Hints.** `addon_hints()` is what em_workflow hands the add-on for the session
  (`X-EchoMuse-Tool-Hints`), so its allowlist admits these tools and its heard check judges
  them by the bridge's own rules.
- **Events.** `poll_loop` long-polls `/events` and hands each event's `say` to that Echo's
  `Bridge.prompt`, which opens a session that speaks first and then, when `listen` is not
  false, hears the answer. A busy Echo is retried (`RETRY_S`) for `DELIVER_FOR_S`. An event
  without `say` is not spoken: the controller never composes one.
- **Notifications.** Every long-poll answer carries the bridge's `notify_rev`; when it moves,
  `sync_notifications` fetches the open list (`GET /notifications`) and hands it to
  em_notify as the source "claude". What the user hears or clears on an Echo goes back as
  `POST /notifications/heard`, retried on the next sync until it lands.

The controller connects OUT to the bridge, so no route is added to the controller and
nothing on the LAN can reach it through this. The bridge's token is never logged.
"""
import asyncio
import base64
import json
import logging
import os
import re

import aiohttp

import em_notify

log = logging.getLogger("echomuse.claude_bridge")

POLL_WAIT_S = 25
RETRY_S = 15.0
DELIVER_FOR_S = 30 * 60
CALL_TIMEOUT_S = 15
TIMEOUT_MAX_S = 120
SAY_MAX = 5500                    # em_workflow.PROMPT_MAX
LISTING_MAX = 64 * 1024
TOOLS_MAX = 64
PROP_MAX = 8000
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}\Z")
WORDS = re.compile(r"^[a-z0-9 ]{0,4000}\Z")
# The controller's own tools and Home Assistant's: a bridge never shadows them.
RESERVED = ("EchoMuse", "Hass", "GetLiveContext", "GetDateTime")
HEARD_KEYS = {"read_only", "read_only_when", "family", "prompt_answer", "consent_words", "follow_up", "name_ok"}

_listing = {"tools": [], "rev": None, "hints": None}


def settings():
    """(url, token) when the bridge is configured, else None. Read per call: no restart to test."""
    url = os.environ.get("CLAUDE_BRIDGE_URL", "").strip().rstrip("/")
    token = os.environ.get("CLAUDE_BRIDGE_TOKEN", "").strip()
    if not url or not token or not url.startswith(("http://", "https://")):
        return None
    return url, token


def enabled():
    return settings() is not None


def _check_heard(heard, families):
    if not isinstance(heard, dict) or set(heard) - HEARD_KEYS:
        raise ValueError("heard")
    for key in ("read_only", "prompt_answer", "follow_up", "name_ok"):
        if key in heard and not isinstance(heard[key], bool):
            raise ValueError(key)
    if "family" in heard and heard["family"] not in families:
        raise ValueError("family")
    when = heard.get("read_only_when", {})
    if not isinstance(when, dict) or len(when) > 4 or not all(
            isinstance(k, str) and NAME.match(k) and isinstance(v, list) and len(v) <= 16
            and all(isinstance(x, str) and len(x) <= 40 for x in v) for k, v in when.items()):
        raise ValueError("read_only_when")
    words = heard.get("consent_words", [])
    if not isinstance(words, list) or len(words) > 100 or not all(isinstance(w, str) and WORDS.match(w) for w in words):
        raise ValueError("consent_words")


def _check_schema(schema):
    if (not isinstance(schema, dict) or schema.get("type") != "object"
            or not isinstance(schema.get("properties"), dict) or len(schema["properties"]) > 16
            or not isinstance(schema.get("required", []), list)):
        raise ValueError("inputSchema")
    for key, prop in schema["properties"].items():
        if (not NAME.match(key) or not isinstance(prop, dict) or prop.get("type") != "string"
                or type(prop.get("maxLength")) is not int or not 0 < prop["maxLength"] <= PROP_MAX
                or set(prop) - {"type", "maxLength", "enum", "description"}):
            raise ValueError("property " + str(key)[:64])
        if "enum" in prop and not (isinstance(prop["enum"], list) and all(isinstance(x, str) for x in prop["enum"])):
            raise ValueError("enum")
    if set(schema.get("required", [])) - schema["properties"].keys():
        raise ValueError("required")


def parse_listing(data):
    """The listing as the controller keeps it, or ValueError. Pure."""
    if not isinstance(data, dict) or len(json.dumps(data)) > LISTING_MAX:
        raise ValueError("not a listing")
    families, stems = data.get("families") or {}, data.get("stems") or {}
    if (not isinstance(families, dict) or len(families) > 16
            or not all(isinstance(k, str) and NAME.match(k) and isinstance(v, str) and WORDS.match(v)
                       for k, v in families.items())):
        raise ValueError("families")
    if (not isinstance(stems, dict) or len(stems) > 64
            or not all(isinstance(k, str) and WORDS.match(k) and k.strip() and isinstance(v, str) and WORDS.match(v)
                       for k, v in stems.items())):
        raise ValueError("stems")
    raw = data.get("tools")
    if not isinstance(raw, list) or len(raw) > TOOLS_MAX:
        raise ValueError("tools")
    tools, hints, seen = [], {}, set()
    for tool in raw:
        if not isinstance(tool, dict):
            raise ValueError("tool")
        name = tool.get("name")
        if not isinstance(name, str) or not NAME.match(name) or name.startswith(RESERVED) or name in seen:
            raise ValueError("tool name")
        seen.add(name)
        if not isinstance(tool.get("description"), str) or len(tool["description"]) > PROP_MAX:
            raise ValueError("description of " + name)
        _check_schema(tool.get("inputSchema"))
        timeout = tool.get("timeout_s", CALL_TIMEOUT_S)
        if type(timeout) not in (int, float) or not 1 <= timeout <= TIMEOUT_MAX_S:
            raise ValueError("timeout of " + name)
        heard = tool.get("heard") or {}
        _check_heard(heard, families)
        tools.append({"name": name, "description": tool["description"], "inputSchema": tool["inputSchema"],
                      "timeout_s": float(timeout)})
        hints[name] = heard
    return {"tools": tools, "rev": str(data.get("rev") or "")[:64] or None,
            "hints": {"tools": hints, "families": families, "stems": stems}}


async def refresh_tools(timeout=CALL_TIMEOUT_S):
    """Fetch the bridge's tools; keeps the last good listing when the fetch or the listing fails."""
    got = parse_listing(await _call("GET", "/bridge/tools", timeout=timeout))
    if got["rev"] != _listing["rev"] or [t["name"] for t in got["tools"]] != [t["name"] for t in _listing["tools"]]:
        log.info("PC bridge tools: %s", ", ".join(t["name"] for t in got["tools"]) or "none")
    _listing.update(got)
    return got


async def ensure_tools():
    """One quick fetch when a session lists tools before the poll loop has any. Never raises."""
    if enabled() and not _listing["tools"]:
        try:
            await refresh_tools(timeout=3)
        except Exception as error:                     # offline: listed once the poll loop reaches it
            log.debug("PC bridge tools not fetched (%s)", type(error).__name__)


def tools():
    """The MCP declarations to list, or [] when the bridge is not configured or not fetched yet."""
    if not enabled():
        return []
    return [{k: t[k] for k in ("name", "description", "inputSchema")} for t in _listing["tools"]]


def owns(name):
    return any(t["name"] == name for t in _listing["tools"])


def addon_hints():
    """The heard check's hints for the add-on, or None without tools."""
    if not enabled() or not _listing["tools"]:
        return None
    return _listing["hints"]


HINTS_HEADER_MAX = 12 * 1024       # the add-on refuses more (echomuse.TOOL_HINTS_MAX)


def addon_hints_header():
    """`addon_hints()` as the add-on reads it (X-EchoMuse-Tool-Hints: base64url JSON), or None."""
    hints = addon_hints()
    if not hints:
        return None
    value = base64.urlsafe_b64encode(json.dumps(hints, separators=(",", ":")).encode()).decode()
    if len(value) > HINTS_HEADER_MAX:
        log.warning("PC bridge hints too large for the add-on (%d bytes); its tools are not offered", len(value))
        return None
    return value


def add_session_headers(headers):
    """X-EchoMuse-Tool-Hints on a Pipecat session (em_workflow): the add-on admits and checks
    only what the bridge declared."""
    if hints := addon_hints_header():
        headers["X-EchoMuse-Tool-Hints"] = hints


def check_args(name, args):
    """The arguments as the declared schema allows them, or ValueError with a sentence the model can use."""
    spec = next((tool for tool in _listing["tools"] if tool["name"] == name), None)
    if spec is None or not isinstance(args, dict):
        raise ValueError("Unknown tool or invalid arguments")
    schema = spec["inputSchema"]
    if set(args) - schema["properties"].keys():
        raise ValueError("Unsupported argument: " + ", ".join(sorted(set(args) - schema["properties"].keys())))
    missing = set(schema.get("required", [])) - {k for k, v in args.items() if isinstance(v, str) and v.strip()}
    if missing:
        raise ValueError("Missing: " + ", ".join(sorted(missing)))
    out = {}
    for key, value in args.items():
        prop = schema["properties"][key]
        if not isinstance(value, str) or len(value) > prop["maxLength"]:
            raise ValueError("Invalid " + key)
        if "enum" in prop and value.strip() not in prop["enum"]:
            raise ValueError("Invalid " + key)
        out[key] = value.strip()
    return out


async def _call(method, path, body=None, *, timeout=CALL_TIMEOUT_S):
    conf = settings()
    if conf is None:
        raise RuntimeError("The PC bridge is not configured")
    url, token = conf
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    async with aiohttp.ClientSession(timeout=client_timeout) as session:
        async with session.request(method, url + path, json=body,
                                   headers={"Authorization": "Bearer " + token}) as resp:
            data = await resp.json(content_type=None)
            if resp.status >= 400:
                raise RuntimeError((data or {}).get("error") or f"Bridge answered {resp.status}")
            return data


async def tool(name, args, device_id):
    """Run one bridge tool for the satellite `device_id`; returns the MCP result object."""
    try:
        args = check_args(name, args)
        timeout = next(t["timeout_s"] for t in _listing["tools"] if t["name"] == name)
        data = await _call("POST", "/bridge/tool", {"name": name, "arguments": args, "device": device_id},
                           timeout=timeout)
        return {"content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}], "isError": False}
    except (ValueError, RuntimeError) as error:
        return {"content": [{"type": "text", "text": str(error)}], "isError": True}
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return {"content": [{"type": "text", "text": "The PC is not answering; it may be off or the bridge not running."}],
                "isError": True}


def listens(event):
    """Whether the Echo opens its microphone after saying this event (the bridge decides)."""
    return event.get("listen") is not False


def spoken_instruction(event):
    """What the model is asked to say for a bridge event, or None for an event not to be spoken."""
    say = event.get("say")
    if not isinstance(say, str) or not say.strip():
        return None
    return " ".join(say.split())[:SAY_MAX]


_deliveries: dict[str, asyncio.Task] = {}


async def deliver(event, devices, *, retry_s=RETRY_S, give_up_s=DELIVER_FOR_S):
    """Say one event on the Echo that started the task, retrying while it is busy."""
    instruction = spoken_instruction(event)
    device_id = event.get("device")
    if instruction is None or not isinstance(device_id, str):
        return False
    loop = asyncio.get_running_loop()
    until = loop.time() + give_up_s
    while True:
        live = devices.get(device_id)
        workflow = getattr(live, "workflow", None) if live else None
        why = await workflow.prompt(instruction, listen=listens(event)) if workflow is not None else "offline"
        if why is None:
            log.info("[%s] PC task %s: said the %s update", device_id, event.get("task_id"), event.get("type"))
            return True
        if why in ("adapter_required", "empty"):
            log.warning("[%s] PC task %s: cannot say the update (%s)", device_id, event.get("task_id"), why)
            return False
        if loop.time() + retry_s > until:
            log.info("[%s] PC task %s: gave up saying the %s update (%s); it waits in the task's status",
                     device_id, event.get("task_id"), event.get("type"), why)
            return False
        await asyncio.sleep(retry_s)


def _schedule(event, devices):
    """One delivery per task: a newer event (an answer arrived, then it finished) replaces the older."""
    key = str(event.get("task_id"))
    old = _deliveries.get(key)
    if old is not None and not old.done():
        old.cancel()
    task = asyncio.get_running_loop().create_task(deliver(event, devices))
    _deliveries[key] = task
    task.add_done_callback(lambda done, key=key: _deliveries.pop(key, None) if _deliveries.get(key) is done else None)


NOTIFY_SOURCE = "claude"


async def _tell_heard(ids, spoken=True):
    body = {"ids": list(ids)[:100]}
    if not spoken:
        body["spoken"] = False         # cleared, not said: the bridge still briefs them
    await _call("POST", "/notifications/heard", body)


async def sync_notifications():
    """Bring em_notify in line with the bridge's open notifications, then repeat any
    dismissal the bridge has not acknowledged yet. Raises on a transport error."""
    data = await _call("GET", "/notifications")
    items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(items, list):
        raise RuntimeError("The bridge sent no notification list")
    await em_notify.sync_source(NOTIFY_SOURCE, [i for i in items if isinstance(i, dict)])
    for spoken in (True, False):
        owed = em_notify.undelivered(NOTIFY_SOURCE, spoken=spoken)
        if owed:
            await _tell_heard(owed, spoken=spoken)
            em_notify.acknowledged(NOTIFY_SOURCE, owed)


async def poll_loop(devices):
    """Long-poll the bridge for events while it is configured, keeping its tools current. Never raises."""
    cursor = 0
    delay = 5.0
    notify_rev = None
    tools_due = True                      # at start, after a failure, and when tools_rev moves
    em_notify.on_dismiss(NOTIFY_SOURCE, _tell_heard)
    while True:
        if not enabled():
            tools_due = True
            await asyncio.sleep(60)
            continue
        try:
            if tools_due:
                try:
                    await refresh_tools()
                    tools_due = False
                except ValueError as error:
                    log.warning("PC bridge tools refused (%s); keeping the last listing", error)
                    tools_due = False                 # a bad listing is not retried until tools_rev moves
            data = await _call("GET", f"/events?after={cursor}&wait={POLL_WAIT_S}", timeout=POLL_WAIT_S + 10)
            delay = 5.0
            for event in data.get("events", []):
                if isinstance(event, dict) and isinstance(event.get("seq"), int):
                    cursor = max(cursor, event["seq"])
                    if event.get("type") != "notify":          # a nudge: notify_rev below says it
                        _schedule(event, devices)
            if data.get("tools_rev") is not None and data.get("tools_rev") != _listing["rev"]:
                tools_due = True
            rev = data.get("notify_rev")
            if isinstance(rev, int) and (rev != notify_rev or em_notify.undelivered(NOTIFY_SOURCE)):
                try:
                    await sync_notifications()
                    notify_rev = rev
                except (RuntimeError, aiohttp.ClientError, asyncio.TimeoutError, ValueError) as error:
                    log.debug("PC bridge notifications not synced (%s)", type(error).__name__)
        except asyncio.CancelledError:
            raise
        except Exception as error:
            tools_due = True
            log.debug("PC bridge poll failed (%s); retrying in %.0fs", type(error).__name__, delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 120.0)
