# External bridges: tools and spoken updates from a service you run

An external bridge is a separate program, usually on your own server, that gives
Pipecat Echoes extra tools and has updates said on them. A Claude Code bridge is
the usual example: "ask Claude to look into X" starts a task there, and its
question or result is said on the Echo that asked.

EchoMuse holds no bridge's tools. The controller fetches what the bridge
declares and offers that to the Echoes, so a bridge can add, change or remove
tools without a controller release. A bridge you write yourself only has to
implement the HTTP interface below.

## Setting it up

In the add-on options, set **Claude Code bridge URL** (for example
`http://192.0.2.10:8790`) and **Claude Code bridge token**. On the container,
set `CLAUDE_BRIDGE_URL` and `CLAUDE_BRIDGE_TOKEN`. Leave both empty to keep it
off. The tools are offered only to Echoes on the Pipecat adapter.

The controller connects out to the bridge. Nothing is added to the controller's
own routes, and the token is never logged.

## The interface a bridge implements

Every request carries `Authorization: Bearer <token>`. Bodies are JSON.

### `GET /bridge/tools`

```json
{
  "rev": "a1b2c3",
  "tools": [
    {
      "name": "HelperStart",
      "description": "Start a task on the user's server ...",
      "inputSchema": {"type": "object", "additionalProperties": false, "required": ["request"],
                      "properties": {"request": {"type": "string", "maxLength": 4000}}},
      "timeout_s": 15,
      "heard": {"family": "task", "prompt_answer": true, "follow_up": true}
    }
  ],
  "families": {"task": "helper make build write"},
  "stems": {"pomocnik": "helper"}
}
```

- **`name`**: letters, digits and `_`, starting with a letter, at most 64
  characters. A name starting with `EchoMuse` or `Hass`, or `GetLiveContext` /
  `GetDateTime`, is refused, so a bridge can never stand in for the
  controller's or Home Assistant's own tools.
- **`inputSchema`**: an object of **string** properties only, each with a
  `maxLength` (at most 8000), optionally an `enum` and a `description`. The
  controller checks every call against it before forwarding.
- **`timeout_s`**: how long the controller waits for a call, 1–120 s
  (default 15).
- **`heard`**: how the Pipecat add-on's heard check judges a call. The check
  refuses a call the user's words never asked for, so a false wake cannot
  start anything.

  | Key | Meaning |
  |-----|---------|
  | `read_only` | Always passes: the tool only reads. |
  | `read_only_when` | Passes when an argument has one of these values, e.g. `{"action": ["list"]}`. |
  | `family` | A key of `families`: the words that count as asking for this tool. |
  | `prompt_answer` | Passes right after one of the bridge's updates was said and the user answered, since an answer ("yes, the blue one") names nothing. |
  | `consent_words` | Such an answer must contain one of these words (for anything physical, like starting a 3D print). |
  | `follow_up` | The next turn is judged as an answer to this one. |
  | `name_ok` | A word of the tool's own name said counts as asking for it. |

- **`families`** and **`stems`**: lower-case ASCII word lists. A stem is a word
  start (Polish inflects) mapped to the English words it stands for.
- **`rev`**: any string that changes when anything above changes.

A listing that fails any of these checks is refused whole, and the last good one
stays in use.

### `POST /bridge/tool`

```json
{"name": "HelperStart", "arguments": {"request": "..."}, "device": "<echo id>"}
```

`device` is the Echo whose session made the call. The controller takes it
from the satellite key, never from the model, so a tool cannot be pointed at
another Echo. Answer with any JSON object, which the model reads as the result.
An HTTP status of 400 or more is an error, with the reason in `error`.

### `GET /events?after=<seq>&wait=<s>`

A long poll. Answer when something happens or `wait` runs out:

```json
{
  "events": [{"seq": 7, "type": "ask", "task_id": "t-1", "device": "<echo id>",
              "say": "Ask the user, in your own words: which colour?", "listen": true}],
  "notify_rev": 3,
  "tools_rev": "a1b2c3"
}
```

- **`say`**: what the Echo's model is asked to say, at most 5,500 characters.
  The controller says it as given and never writes one itself. An event without
  `say` is not spoken.
- **`listen`**: `false` keeps the microphone closed afterwards (a report that
  needs no answer). The default is to listen.
- A newer event with the same `task_id` replaces one still waiting to be said.
  A busy Echo is retried every 15 s for 30 min.
- **`tools_rev`**: when it differs from the listing's `rev`, the controller
  fetches `/bridge/tools` again.

### Notifications (optional)

When `notify_rev` changes, the controller fetches `GET /notifications`
(`{"items": [{"id", "title", "text", "device", "link", "created"}]}`, the last three optional) and shows them on the Echoes
(the ring pulses yellow). What the user hears or clears is sent back as
`POST /notifications/heard` with `{"ids": [...]}` (and `"spoken": false` when
it was cleared without being said).

## Order of upgrades

A controller with this interface offers no bridge tools until the bridge
answers `GET /bridge/tools`, so upgrade the bridge first.
