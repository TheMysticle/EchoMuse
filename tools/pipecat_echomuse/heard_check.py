"""Refuse a Gemini Live tool call whose target the user never said.

Gemini Live picks tools from the audio, and its transcript of that audio is a
separate stream. On a false wake or a misheard command it acts on what it
guessed: "internal kitchen master" ran the kitchen vacuum script, Polish
chatter paused and turned off the TV, "Komm du jetzt in Salon ja?" sent the
vacuum to the corridor (all from the 2026-10-26..28 add-on logs). This checks
each acting call against the transcript of the turn and refuses one whose
target, or whose request, was not said. It never chooses an action, so it
cannot cause a wrong one; at worst a right one is refused and is repeated.

**It costs no latency, measured rather than assumed** (2026-10-28, 54 replayed
sessions against gemini-3.1-flash-live-preview with the add-on's own prompt
and tools, chained commands included): Gemini's input transcript was complete
150-550 ms after activity_end, and its tool calls came 355-713 ms after THAT,
a chain's calls together in one batch. In no session did a call arrive before
the words that justify it. `HeardState.evidence` still waits briefly for a
transcript that has not come, so a slower day degrades to a short wait rather
than a refusal.

Measured against the same sessions and the logged history: 37 of 38 real
commands pass (the one refused named a light Gemini invented), 22 of 24 junk
calls are refused. What words cannot catch is speech that really is a request,
made to someone else: "Mamo, posprzątasz potem kuchnię?" passes for the kitchen
vacuum script. Proactive audio, Gemini's own "was this for me" switch, was
measured too and made it worse on this model (it acted on more junk), which is
why this is done here rather than left to the model.

The check itself is pure text: `check()` has no I/O, model or clock.
"""
from __future__ import annotations

import asyncio
import functools
import json
import os
import re
import time
import unicodedata

from loguru import logger

# Tools that only read. A misheard read costs a wrong answer, not a vacuum run.
# An external bridge's tools say for themselves which only read (Hints, below).
READ_ONLY = re.compile(
    r"(GetLiveContext|GetDateTime|EchoMuseList|search_media|RequestContinuation|get_weather|web_search)$")

# GetDateTime is read-only, but on 2026-11-12..15 it was the model's answer to
# a false wake: 7 of its 9 calls followed a wake heard by one Echo only, at a
# score of 0.89-0.93, with nothing or unrelated speech heard ("Myślę, że
# wiem.", "O, wow."), and the Echo read out the time unasked. It runs only
# when the words ask about time, a date, or something scheduled. Matched as
# word STARTS (folded), so inflection does not matter.
TIME_STEMS = (
    "time", "clock", "oclock", "date", "day", "today", "tonight", "tomorrow", "yesterday",
    "week", "month", "year", "hour", "minute", "second", "late", "early", "noon", "midnight",
    "morning", "evening", "afternoon", "night", "when", "until", "till", "long",
    "alarm", "timer", "remind", "schedul", "calendar", "wake",
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
    # Polish (de-accented): która godzina, czas, data, dzień/dnia/dziś, jutro,
    # wczoraj, tydzień, miesiąc, rok, minuta, budzik, przypomnij, zegar, późno.
    "godzin", "ktora", "czas", "dat", "dzien", "dnia", "dzis", "jutr", "wczoraj",
    "tydz", "tygodn", "miesi", "rok", "roku", "minut", "sekund", "budzik", "przypom",
    "zegar", "pozno", "wczesn", "rano", "wieczor", "poludni", "polnoc", "kiedy", "ile",
    "poniedzial", "wtor", "srod", "czwart", "piat", "sobot", "niedziel",
)


def time_asked(transcript: str) -> bool:
    return any(w.startswith(TIME_STEMS) for w in words(transcript))


# Words that carry no target. Kept small: a word here can never be evidence.
GENERIC = {
    "the", "a", "an", "to", "of", "on", "off", "in", "at", "up", "down", "my", "your",
    "turn", "toggle", "power", "activate", "set", "please", "switch", "go", "and",
}

# Polish stems -> the English words Home Assistant names use. Matched as
# prefixes of the de-accented transcript word, so inflection does not matter.
STEMS = {
    "kuchn": "kitchen", "salon": "living room", "pokoj": "room", "sypial": "bedroom",
    "lazienk": "bathroom", "korytarz": "corridor", "przedpok": "corridor",
    "swiatl": "light lights", "swiatel": "light lights", "lamp": "lamp light",
    "stojac": "floor standing", "podlog": "floor", "telewiz": "tv", "odkurz": "vacuum", "sprzat": "clean",
    "posprzat": "clean", "komputer": "computer pc",
    # Email in Polish: poczta/poczcie/poczty, mail/maila/maile/mailu, mejl..., e-mail.
    "poczt": "email", "poczc": "email", "mail": "email", "mejl": "email", "wiadomosc": "email", "film": "movie", "kino": "movie",
    # Notifications (em_notify): "jakie mam powiadomienia", "co mnie ominęło".
    "powiadom": "notification notifications", "ominel": "missed", "omine": "missed",
    "noc": "night", "nocn": "night", "pogod": "weather", "klimatyz": "ac climate",
    "termostat": "thermostat", "nawilz": "humidifier", "budzik": "alarm", "minutnik": "timer",
    "przypom": "reminder", "glosn": "volume", "ciszej": "volume", "pauz": "pause",
    "zatrzym": "stop pause", "nastepn": "next", "poprzedn": "previous", "wznow": "resume play",
    "graj": "play", "zagraj": "play", "pusc": "play", "muzyk": "music", "przestan": "stop",
    "wystarcz": "stop", "wycisz": "mute", "nagryw": "recording", "przyciem": "dim",
    "rozjasn": "bright", "jasn": "bright", "procent": "percent", "kolor": "colour",
    "czerwon": "red", "niebiesk": "blue", "zielon": "green", "zolt": "yellow", "bial": "white",
    "ciepl": "warm", "zimn": "cold", "obudz": "wake alarm", "pobudk": "wake alarm",
    "cicho": "quiet", "anuluj": "cancel", "dosc": "enough", "koniec": "stop", "odwolaj": "cancel",
    "garaz": "garage",
    # rooms
    "jadaln": "dining room", "gabinet": "office study", "biur": "office desk", "dzieci": "kids children",
    "goscin": "guest", "ogrod": "garden", "taras": "terrace patio", "balkon": "balcony",
    "piwnic": "basement", "strych": "attic", "pralni": "laundry", "wejsci": "entrance",
    "schod": "stairs", "hall": "hall", "holu": "hall",
    # things
    "zarow": "bulb light", "zyrandol": "chandelier ceiling light", "sufit": "ceiling",
    "lampk": "lamp light", "kinkiet": "wall lamp light", "tasm": "strip led", "pasek": "strip led",
    "listw": "strip led", "biurk": "desk", "stolik": "table", "lozk": "bed", "szafk": "cabinet",
    "wentylat": "fan", "wiatrak": "fan", "grzejnik": "heater radiator", "grzalk": "heater",
    "ogrzew": "heating heat", "kaloryfer": "radiator heater", "oczyszcz": "purifier",
    "powietrz": "air", "osuszacz": "dehumidifier", "rolet": "blinds blind shade cover",
    "zaluzj": "blinds blind cover", "zaslon": "curtains curtain cover", "markiz": "awning cover",
    "brama": "gate", "bram": "gate", "furtk": "gate", "drzwi": "door", "okn": "window",
    "zamek": "lock", "zamk": "lock", "gniazd": "socket plug outlet", "wtyczk": "plug socket",
    "glosnik": "speaker", "konsol": "console", "ekspres": "coffee machine", "kaw": "coffee",
    "czajnik": "kettle", "pralk": "washer washing", "suszark": "dryer", "zmywark": "dishwasher",
    "drukark": "printer", "kamer": "camera", "monitor": "monitor screen", "ekran": "screen",
    "projektor": "projector", "router": "router", "choink": "christmas tree", "nastroj": "mood",
    "tryb": "mode", "scen": "scene", "nocnik": "night", "nocna": "night", "nocny": "night",
    "akwari": "aquarium", "pomp": "pump", "podlew": "sprinkler irrigation water",
    "zraszacz": "sprinkler", "oswietl": "lights light lighting",
    # light
    "sciemn": "dim", "ciemniej": "dim", "jasniej": "bright brighter", "fiolet": "purple",
    "rozow": "pink", "pomarancz": "orange", "turkus": "cyan", "jasnosc": "brightness bright",
    # media and volume
    "pomin": "skip next", "cofn": "back previous", "podglosn": "volume louder", "scisz": "volume quieter",
    "piosenk": "song", "utwor": "track song", "radio": "radio", "podcast": "podcast",
    # climate
    "temperatur": "temperature", "stopn": "degrees", "stopi": "degrees", "cieplej": "warm heat",
    "chlodn": "cool", "chlodz": "cool cooling", "grzan": "heat heating", "wilgotn": "humidity",
    "klima": "ac climate",
    # vacuum
    "robot": "robot vacuum", "stacj": "dock base",
}

# What a call must be about, by tool family, when the tool alone does not say.
INTENT_WORDS = {
    "stop": "stop pause cancel enough quiet shut dismiss snooze never nevermind silence",
    "media": "pause stop next skip previous back resume continue play music song track volume louder quieter mute unmute",
    "volume": "volume louder quieter loud quiet up down mute percent",
    # A time alone is not a request for an alarm: "wyłączyłabym go po 10
    # minutach", said of a film, set a 10-minute timer.
    "schedule": "alarm alarms timer timers reminder reminders remind wake snooze",
    "light": "light lights lamp lamps brightness bright brighter brighten dim dimmer jasniej ciemniej rozjasnij przyciemnij percent colour color "
             "red green blue yellow white warm cold cool purple pink orange",
    "climate": "temperature degrees heat heating cool cooling ac warm cold thermostat humidity",
    "vacuum": "vacuum clean hoover robot dock base",
    "broadcast": "broadcast announce tell everyone",
    # The ring pulses yellow while a notification waits, so "why is it yellow"
    # is a request for them too.
    "notify": "notification notifications notify alert alerts missed miss pending waiting yellow flagged urgent "
              "clear dismiss read tell light ring przeczytaj wyczysc skasuj zolty zolto swieci czemu dlaczego",
}

# HassTurnOn/Off act on whatever matches, an area alone included, so the
# request itself must have been said: "Kommst du jetzt in Salon" names the
# living room in Polish and asks nothing of it.
ON_OFF = set("""on off turn turned switch enable disable activate deactivate open close start
stop lock unlock shut kill power launch boot run""".split())
# Polish verbs inflect ("włączysz", "wyłączcie", "zgaście", "zapalmy"), so these
# are matched as the start of a word, and the two said most also with one slip
# ("włoncz", "wyłonczyć"), since the transcriber spells what it hears.
ON_OFF_STEMS = ("wlacz", "wylacz", "wloncz", "wylonc", "wlocz", "wylocz", "zalacz", "zapal", "zgas", "otworz", "otwor", "zamkn",
                "uruchom", "odpal", "zatrzym", "wystartuj", "aktywuj", "dezaktywuj")
ON_OFF_FUZZY = ("wlacz", "wylacz", "wlaczyc", "wylaczyc")


def on_off_said(transcript: str) -> bool:
    for w in words(transcript):
        if w in ON_OFF or w.startswith(ON_OFF_STEMS):
            return True
        if len(w) >= 5 and any(_one_edit(w, v) or _one_edit(w[:len(v)], v) for v in ON_OFF_FUZZY):
            return True
    return False

# Words that ask for music, after STEMS: "zagraj" and "pusc" arrive here as play.
PLAY_WORDS = {"play", "listen", "music", "song"}

# A number is a light level, volume or temperature. Not a schedule (above).
NUMBER = re.compile(r"\d")
NUMBER_FAMILIES = ("volume", "light", "climate")


def fold(text: str) -> str:
    text = text.lower().replace("ł", "l")
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c))


def words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+", fold(text))


def heard_words(transcript: str, extra_stems: dict | None = None) -> set[str]:
    """The transcript's words plus the English each Polish stem stands for.

    A stem of four letters or more also counts INSIDE a word, because Gemini's
    transcriber glues a word it misheard onto the next one: "Włącz lampę
    podłogową" came out as "Wunschlampe podłogową" and "frontlampę podłogową"
    (2026-11-03), and the lamp was in neither as a word of its own. Only at
    the END of a word, with at most an ending after it, so a stem in the
    middle of an unrelated word ("radiator", "dokładnie") does not count.
    """
    out = set()
    stems = {**STEMS, **extra_stems} if extra_stems else STEMS
    for w in words(transcript):
        out.add(w)
        for stem, en in stems.items():
            if w.startswith(stem) or (len(stem) >= 4 and 0 <= len(w) - w.rfind(stem) - len(stem) <= 3
                                      and stem in w):
                out.update(en.split())
    return out


def _one_edit(a: str, b: str) -> bool:
    if abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b)) <= 1
    if len(a) > len(b):
        a, b = b, a
    return any(a == b[:i] + b[i + 1:] for i in range(len(b)))


def word_heard(word: str, heard: set[str]) -> bool:
    if word in heard:
        return True
    for h in heard:
        n = min(len(word), len(h))
        # inflection: kitchen/kitchens, lights/light
        if n >= 4 and h[:max(4, n - 2)] == word[:max(4, n - 2)] and abs(len(h) - len(word)) <= 3:
            return True
        # one slip in a longer word: komputer/computer
        if len(word) >= 5 and _one_edit(word, h):
            return True
    return False


# Words that say nothing about WHAT a call is for, when a call's arguments are
# compared with the transcript (echoes()) or its own name is (tool_named()).
FILLER = GENERIC | {
    "for", "with", "it", "its", "is", "be", "this", "that", "and", "or", "but", "can", "could", "should",
    "would", "will", "me", "you", "what", "how", "do", "does", "make", "made", "get", "give", "want",
    "need", "some", "any", "all", "one", "new", "now", "then", "there", "here", "about", "from", "into",
    "just", "also", "very", "really", "like", "nie", "jest", "to", "na", "do", "sie", "mi", "za", "ze",
}
TOOL_FILLER = FILLER | {
    "hass", "echomuse", "intent", "script", "start", "stop", "list", "action", "create", "status",
    "reply", "cancel", "entry", "entries", "search", "check", "request", "update", "delete", "remove",
}


def content(text: str) -> list[str]:
    seen = []
    for w in words(text):
        if len(w) >= 3 and w not in FILLER and w not in seen:
            seen.append(w)
    return seen


def echoes(args: dict, heard: set[str]) -> bool:
    """The call's own words were said: most of them, and at least two.

    Gemini fills a tool's arguments from what it heard. On a real request they
    repeat the transcript ("Coffee Tamper Print" for "...3D print a coffee
    tamper..."); on a false wake they are its guesses, which the transcript does
    not hold. Checked only after the family rules, so it never lets through a
    device named without a request to it.
    """
    values = []
    for v in args.values():
        values.extend(x for x in (v if isinstance(v, list) else [v]) if isinstance(x, str))
    ws = content(" ".join(values))
    if len(ws) < 2:
        return False
    hit = sum(word_heard(w, heard) for w in ws)
    return hit >= 2 and hit >= 0.6 * len(ws)


def tool_named(tool: str, heard: set[str]) -> bool:
    """A distinctive word of the tool's own name was said ("Claude" for ClaudeStart)."""
    short = tool.rsplit("__", 1)[-1]
    parts = re.findall(r"[A-Z]?[a-z]+|[a-z]+", short.replace("_", " "))
    return any(word_heard(w.lower(), heard) for w in parts
               if len(w) >= 4 and w.lower() not in TOOL_FILLER)


class Heard(set):
    """heard_words(), plus the transcript run together, for names whose
    spacing the two sides disagree on: "kitchen W LED" against "kitchen WLED"."""

    def __init__(self, transcript: str, extra_stems: dict | None = None):
        super().__init__(heard_words(transcript, extra_stems))
        self.joined = "".join(words(transcript))
        self.tokens = words(transcript)


def _sound_key(text: str) -> str:
    """A conservative English/Polish consonant key for names, never intents."""
    text = "".join(words(text))
    for source, target in (("ph", "f"), ("th", "t"),
                           ("cz", "ch"), ("sz", "sh"), ("rz", "zh"),
                           ("qu", "k"), ("ck", "k"), ("c", "k"),
                           ("v", "f"), ("w", "f"), ("d", "t"), ("p", "b")):
        text = text.replace(source, target)
    text = re.sub(r"[aeiouy]", "", text)
    return re.sub(r"(.)\1+", r"\1", text)


def name_sounds_heard(phrase: str, heard: Heard) -> bool:
    """Match a whole name across transcript word/hyphen boundaries.

    Require a substantial full phrase and similar lengths; short commands,
    room fragments and arbitrary consonant subsequences are not evidence.
    """
    target = "".join(words(phrase))
    key = _sound_key(phrase)
    if len(target) < 8 or len(key) < 4:
        return False
    for start in range(len(heard.tokens)):
        for end in range(start + 1, min(len(heard.tokens), start + 12) + 1):
            candidate = "".join(heard.tokens[start:end])
            if not .7 <= len(candidate) / len(target) <= 1.3:
                continue
            sound = _sound_key(candidate)
            if sound == key or (len(key) >= 6 and _one_edit(sound, key)):
                return True
    return False


def media_title_heard(title: str, transcript: str) -> bool:
    # A digit-by-digit artist/title (White 2115) is often transcribed as words.
    # Keep this normalization out of action/stop evidence and HA entity names.
    digits = dict(zip("zero one two three four five six seven eight nine".split(), "0123456789"))
    digits.update(zip("zero jeden dwa trzy cztery piec szesc siedem osiem dziewiec".split(), "0123456789"))

    def normalize(text):
        text = " ".join(digits.get(token, token) for token in words(text))
        return re.sub(r"(?<=\d) +(?=\d)", "", text)

    heard = Heard(normalize(transcript))
    title = normalize(title)
    return phrase_heard(title, heard) or name_sounds_heard(title, heard)


def phrase_heard(phrase: str, heard: set[str]) -> bool:
    toks = [w for w in dict.fromkeys(words(phrase)) if w not in GENERIC]
    if not toks:
        return False
    if all(word_heard(w, heard) for w in toks):
        return True
    joined = getattr(heard, "joined", "")
    return len("".join(toks)) >= 5 and "".join(toks) in joined


# The longest utterance read as a bare command to a named device (below).
# Raised from 6 to 10 on 2026-12-04: "could you put the lamp in the living
# room on please" lost its verb and was refused. Past the old six words a
# question is still chatter ("Did you see the floor lamp in the living room
# fell over again yesterday?" must not switch it off).
SHORT_COMMAND_WORDS = 10
SHORT_QUESTION_WORDS = 6


def named_command(args: dict, transcript: str, heard: set[str], names: "Names") -> bool:
    """A short utterance that says the whole target of an on/off call.

    Stands in for the on/off verb, which is the word Gemini's transcriber loses
    most: it is said first, straight after the wake word, and in Polish it came
    back as "Wunsch" and "front" while Gemini itself acted on it correctly
    (2026-11-03, the floor lamp refused twice). Ten words or fewer (six for a question), and either
    every word of an entity Home Assistant knows ("lampę podłogową",
    "komputer"), or a room AND what to switch in it ("światło w salonie").
    A room alone is still not a request: "Kommst du jetzt in Salon ja" named
    the living room and asked nothing, and "Internal kitchen master" named no
    entity, so both are still refused.
    """
    n_words = len(words(transcript))
    if n_words > SHORT_COMMAND_WORDS:
        return False
    if n_words > SHORT_QUESTION_WORDS and transcript.rstrip().endswith("?"):
        return False
    name = args.get("name")
    if isinstance(name, str) and name.strip():
        for n in names.by_phrase.get(" ".join(words(name)), []):
            toks = [t for t in dict.fromkeys(words(n)) if t not in GENERIC]
            if toks and all(word_heard(t, heard) for t in toks):
                return True
        return False
    area = args.get("area")
    if not (isinstance(area, str) and area.strip()
            and any(phrase_heard(n, heard) for n in names.area(area))):
        return False
    for key in ("domain", "device_class"):
        vals = args.get(key) or []
        vals = [vals] if isinstance(vals, str) else vals
        if any(word_heard(str(v), heard) or (v == "light" and heard & {"light", "lights", "lamp", "lamps"})
               for v in vals):
            return True
    return False


class Names:
    """Every name an entity, script or area goes by in Home Assistant.

    Lets "Kitchen Lights" stand for a call naming Kitchen Master. Without it a
    call is checked against the name Gemini passed, which is what it heard in
    nearly every logged case; the aliases only widen what passes.
    """

    def __init__(self, groups=(), areas=(), scripts=None):
        self.by_phrase: dict[str, list[str]] = {}
        for names in groups:
            for n in names:
                self.by_phrase.setdefault(" ".join(words(n)), list(names))
        self.areas: dict[str, list[str]] = {}
        for names in areas:
            for n in names:
                self.areas[" ".join(words(n))] = list(names)
        self.scripts: dict[str, list[str]] = dict(scripts or {})

    def entity(self, name: str) -> list[str]:
        return self.by_phrase.get(" ".join(words(name)), [name])

    def area(self, name: str) -> list[str]:
        return self.areas.get(" ".join(words(name)), [name])


# --- an external bridge's own rules ------------------------------------------

BRIDGE_FAMILY = "bridge:"


class Hints:
    """What an external bridge declared about its tools (the controller's em_claude_bridge,
    sent as X-EchoMuse-Tool-Hints and checked by echomuse.tool_hints).

    Per tool: `read_only` (always) or `read_only_when` (argument -> values that only read)
    pass without words; `family` names a word list of the bridge's own (`families`), kept
    apart from INTENT_WORDS as "bridge:<name>"; `prompt_answer` passes right after the
    bridge's update was said here and the user answered (the answer names nothing);
    `consent_words` must still be said for such a call; `follow_up` makes the next turn an
    answer to this one; `name_ok` lets a word of the tool's name count as the request.
    `stems` add to STEMS for the bridge's own names. Unknown tools have no hints, so a call
    of one is judged as any tool no family knows.
    """

    def __init__(self, data: dict | None = None):
        data = data if isinstance(data, dict) else {}
        tools = data.get("tools")
        self.tools = {k: v for k, v in tools.items() if isinstance(v, dict)} if isinstance(tools, dict) else {}
        families = data.get("families")
        self.families = ({k: set(str(v).split()) for k, v in families.items()}
                         if isinstance(families, dict) else {})
        stems = data.get("stems")
        self.stems = {str(k): str(v) for k, v in stems.items()} if isinstance(stems, dict) else {}

    def of(self, tool: str) -> dict:
        return self.tools.get(tool.rsplit("__", 1)[-1], {})

    def family(self, tool: str) -> str | None:
        fam = self.of(tool).get("family")
        return BRIDGE_FAMILY + fam if isinstance(fam, str) and fam in self.families else None

    def words(self, fam: str) -> set[str]:
        return self.families.get(fam[len(BRIDGE_FAMILY):], set())

    def read_only(self, tool: str, args: dict | None = None) -> bool:
        hint = self.of(tool)
        if hint.get("read_only") is True:
            return True
        when = hint.get("read_only_when")
        if isinstance(when, dict) and args:
            return any(isinstance(v, list) and args.get(k) in v for k, v in when.items())
        return False

    def prompt_answer(self, tool: str) -> bool:
        return self.of(tool).get("prompt_answer") is True

    def consent_words(self, tool: str) -> frozenset:
        got = self.of(tool).get("consent_words")
        return frozenset(w for w in got if isinstance(w, str)) if isinstance(got, list) else frozenset()

    def follow_up(self, tool: str) -> bool:
        return self.of(tool).get("follow_up") is True

    def name_ok(self, tool: str) -> bool:
        return self.of(tool).get("name_ok") is True


NO_HINTS = Hints()


def intent_words(fam: str, hints: Hints = NO_HINTS) -> set[str]:
    if fam.startswith(BRIDGE_FAMILY):
        return hints.words(fam)
    return set(INTENT_WORDS[fam].split())


def request_said(short: str, fam: str | None, transcript: str, heard: set[str], hints: Hints = NO_HINTS) -> bool:
    """Whether the words ask for this kind of action, whatever its target."""
    if short in ("HassTurnOn", "HassTurnOff"):
        return on_off_said(transcript)
    if fam:
        return bool(heard & intent_words(fam, hints)
                    or (fam in NUMBER_FAMILIES and NUMBER.search(transcript)))
    return False


def family(tool: str, hints: Hints = NO_HINTS) -> str | None:
    t = tool.rsplit("__", 1)[-1]
    # An external bridge's tools carry their own family (Hints). Refused on 2026-11-15 as
    # "no target was said" with "Ask Claude to 3D print a coffee tamper" heard, because no
    # family knew them.
    if fam := hints.family(t):
        return fam
    if t == "EchoMuseStop":
        return "stop"
    if t == "EchoMuseNotifications":
        return "notify"
    if t == "EchoMuseVolume":
        return "volume"
    if t.startswith("EchoMuse") or "Timer" in t:
        return "schedule"
    if t.startswith(("HassMedia", "HassSetVolume", "play_media")):
        return "media"
    if t.startswith("HassLight"):
        return "light"
    if t.startswith(("HassClimate", "HassHumidifier")):
        return "climate"
    if t.startswith("HassVacuum"):
        return "vacuum"
    if t == "HassBroadcast":
        return "broadcast"
    return None


def check(tool: str, args: dict, transcript: str, names: Names | None = None,
          hints: Hints = NO_HINTS) -> tuple[bool, str]:
    """(allowed, reason) for one call, given what the user said this turn."""
    names = names or Names()
    if READ_ONLY.search(tool) or hints.read_only(tool):
        return True, "read-only"
    # A bridge tool that only reads with these arguments: a follow-up about what it read
    # rarely names it ("what else was in the report?", refused as no words of its family
    # once the report was over three minutes old, 2026-11-17).
    if hints.read_only(tool, args):
        return True, "reads only"
    heard = Heard(transcript, hints.stems)
    if not heard:
        return False, "nothing was transcribed"
    short = tool.rsplit("__", 1)[-1]
    if "script__" in tool:
        slug = tool.split("script__", 1)[1]
        cands = names.scripts.get(slug) or [slug.replace("_", " ")]
        if any(phrase_heard(n, heard) for n in cands):
            return True, "script name heard"
        return False, f"none of {cands} was said"
    fam = family(tool, hints)
    if (short in ("HassTurnOn", "HassTurnOff") and not on_off_said(transcript)
            and not named_command(args, transcript, heard, names)):
        return False, "no on/off request was said"
    # A device heard is not a request to it: "Virgil TV Paul" paused the TV and
    # "Kommst du jetzt in Salon ja?" set a light called "Salon ja".
    if fam in ("media", "light") and short != "play_media":
        if not (heard & set(INTENT_WORDS[fam].split()) or (fam == "light" and NUMBER.search(transcript))):
            return False, f"no {fam} request was said"
    name = args.get("name")
    if isinstance(name, str) and name.strip():
        cands = names.entity(name)
        if any(phrase_heard(n, heard) for n in cands):
            return True, f"'{name}' heard"
        if (fam != "stop" and request_said(short, fam, transcript, heard, hints)
                and any(name_sounds_heard(n, heard) for n in cands)):
            return True, f"'{name}' sounds like the heard name"
        # People say part of a name: "the fan" for Ceiling Fan, "rolety" for
        # Living Room Blinds, "kolor lampy" for Floor Lamp. Part of it is
        # enough once the request itself was said; which device of several
        # was meant is Home Assistant's to resolve, not this check's.
        if request_said(short, fam, transcript, heard, hints) and any(
                word_heard(t, heard) for n in cands for t in words(n)
                if t not in GENERIC and len(t) >= 3):
            return True, f"part of '{name}' heard with the request"
        return False, f"'{name}' was not said"
    if short == "play_media":
        # media_content_id is what HA's tool sends; the other two are older shapes.
        q = str(args.get("media_content_id") or args.get("search_query") or args.get("media_id") or "")
        # Gemini's title need not match its transcript ("2010 hits" for "Twenty
        # Ten hits"), and working out what a title means is the Spotify
        # integration's search, so here only the request has to have been said.
        if q and (heard & PLAY_WORDS or re.search(r"\bput\s+on\b", fold(transcript))):
            return True, "play request heard"
        return ((True, "query heard") if media_title_heard(q, transcript)
                else (False, f"'{q}' was not said"))
    if fam:
        if heard & intent_words(fam, hints) or (fam in NUMBER_FAMILIES and NUMBER.search(transcript)):
            return True, f"{fam} request heard"
    area = args.get("area")
    if isinstance(area, str) and area.strip():
        if any(phrase_heard(n, heard) for n in names.area(area)):
            return True, f"area '{area}' heard"
    for key in ("domain", "device_class"):
        vals = args.get(key) or []
        vals = [vals] if isinstance(vals, str) else vals
        if any(word_heard(str(v), heard) or (v == "light" and heard & {"lights", "lamp", "lamps"}) for v in vals):
            return True, f"{key} heard"
    # Before refusing: a call that repeats what was said, or a tool the user
    # named. Without these every tool no rule knew was refused ("no target was
    # said"), the bridge's tools included (2026-11-15).
    if echoes(args, heard):
        return True, "the call repeats what was said"
    if (fam is None or hints.name_ok(tool)) and tool_named(tool, heard):
        return True, "the tool was named"
    if fam:
        return False, f"no {fam} words were said"
    return False, "no target was said"


# --- names from Home Assistant -------------------------------------------

_SCRIPT_ALIASES = re.compile(r"Aliases:\s*(\[.*\])")


def script_names(tools) -> dict[str, list[str]]:
    """Script aliases, read from the MCP tool descriptions HA already sends."""
    import ast
    out = {}
    for t in tools:
        name = getattr(t, "name", "")
        if "script__" not in name:
            continue
        slug = name.split("script__", 1)[1]
        m = _SCRIPT_ALIASES.search(getattr(t, "description", "") or "")
        aliases = []
        if m:
            try:
                aliases = [a for a in ast.literal_eval(m.group(1)) if isinstance(a, str)]
            except (ValueError, SyntaxError):
                pass
        out[slug] = [slug.replace("_", " "), *aliases]
    return out


def live_context_groups(result_text: str) -> tuple[list[list[str]], list[list[str]]]:
    """(entity name groups, area name groups) from a GetLiveContext result.

    Same input as fast_path.parse_live_context, but keeps each entity's names
    together: an alias is only evidence for the entity it belongs to.
    """
    import yaml
    groups, areas = [], []
    try:
        outer = json.loads(result_text)
        text = outer.get("result", "") if isinstance(outer, dict) else ""
        _, _, list_text = text.partition("\n- ")
        records = yaml.safe_load("- " + list_text) if list_text else []
        for record in records if isinstance(records, list) else []:
            if not isinstance(record, dict):
                continue
            for key, into in (("names", groups), ("areas", areas)):
                raw = record.get(key)
                parts = raw.split(",") if isinstance(raw, str) else raw if isinstance(raw, list) else []
                parts = [str(p).strip() for p in parts if str(p).strip()]
                if parts and parts not in into:
                    into.append(parts)
    except Exception as err:
        logger.warning("Heard check: could not read live context names: {}", err)
    return groups, areas


_NAMES_TTL = 300.0
_names_cache: dict = {"at": 0.0, "groups": [], "areas": []}


async def load_names(state: "HeardState", bridge, tools) -> None:
    """Fill `state.names`, refreshing HA's names at most every five minutes."""
    scripts = script_names(tools)
    state.names = Names(_names_cache["groups"], _names_cache["areas"], scripts)
    if time.monotonic() - _names_cache["at"] < _NAMES_TTL:
        return
    tool = next((t.name for t in tools if t.name.endswith("GetLiveContext")), None)
    if not tool:
        return
    try:
        groups, areas = live_context_groups(await bridge.call_tool(tool, {}))
    except Exception as err:
        logger.warning("Heard check: GetLiveContext failed: {}", err)
        return
    _names_cache.update(at=time.monotonic(), groups=groups, areas=areas)
    state.names = Names(groups, areas, scripts)
    logger.info("Heard check: {} entity name groups, {} areas, {} scripts", len(groups), len(areas), len(scripts))


# --- the per-session state the Gemini Live service carries ----------------

# A clarification's answer ("yes", "the kitchen one") is checked with the
# question's turn included, for this long after it. A chain of questions keeps
# every turn of it: "set an alarm" / when? / "10am" / which day? / "tomorrow"
# was refused when only the last turn before the answer counted (2026-11-02).
FOLLOW_UP_SECONDS = 30.0
# An answer to a question an external bridge asked through this speaker (the
# controller's prompt session) names nothing ("PETG, about five centimetres"),
# so a tool it marks `prompt_answer` passes for this long after such a question arrived, once the
# user has said something since it. Before that the answer cannot exist: the
# Echo's microphone stays closed until the update has been said. On 2026-11-22
# at 13:34:42 Gemini called ClaudeReply 2 s after a task's "done" update
# arrived, before saying a word, with the update itself as the "answer"; Claude
# ran again and the user heard the same report twice. Every non-read-only call
# in that gap is now refused (PROMPT_UNANSWERED).
PROMPT_ANSWER_SECONDS = 180.0
# The shorter carry for a reply that invites an answer without a "?": "Tell
# me what to change." after a task report, or anything said after a Claude or
# notification tool turn. The answer that follows ("make the intro shorter")
# names nothing, and was judged alone when only a "?" carried the request
# (2026-12-04).
SOFT_FOLLOW_UP_SECONDS = 20.0
# A bot reply that asks for an answer though it ends in a full stop.
INVITES_ANSWER = re.compile(
    r"\b(tell me|let me know|which one|what (?:should|would|do)|should i|do you want|would you like|"
    r"want me to|say (?:yes|which|the)|your call|up to you|powiedz|daj znac|ktor[aey]|czy chcesz)\b",
    re.IGNORECASE)
# Tools whose turn is usually followed by an answer to it (and a bridge's marked `follow_up`).
FOLLOW_UP_TOOLS = ("EchoMuseNotifications",)
# How long a call waits for a transcript that has not arrived at all. Never
# reached in the 54 measured sessions.
EVIDENCE_WAIT_SECONDS = 0.5


class HeardState:
    def __init__(self):
        self.turn = ""
        self.previous = ""
        self.previous_at = 0.0
        self.previous_for = FOLLOW_UP_SECONDS
        self.tool_turn = False
        self.bot_since_user = False
        self.bot_text = ""
        self.asked = False
        self.awaiting = False
        self.prompted_at = 0.0
        self.prompt_answered = False
        self.names = Names()
        self.hints = NO_HINTS

    def set_hints(self, data: dict | None) -> None:
        """The external bridge's hints for this session (echomuse.tool_hints)."""
        self.hints = Hints(data) if data else NO_HINTS

    def read_only(self, tool: str, args: dict | None = None) -> bool:
        return bool(READ_ONLY.search(tool)) or self.hints.read_only(tool, args)

    def prompted(self) -> None:
        """The controller had a bridge's question or report said here (echomuse.take_prompt)."""
        self.prompted_at = time.monotonic()
        self.prompt_answered = False

    def _in_prompt_window(self) -> bool:
        return self.prompted_at > 0 and time.monotonic() - self.prompted_at < PROMPT_ANSWER_SECONDS

    def answering_prompt(self) -> bool:
        """The user has spoken since the bridge's question or report was said here."""
        return self._in_prompt_window() and self.prompt_answered

    def awaiting_prompt_answer(self) -> bool:
        """The bridge's update was handed to the model and the user has said nothing since."""
        return self._in_prompt_window() and not self.prompt_answered

    def user_started(self) -> None:
        """The user began a new turn; its transcript is still to come.

        Until it does, the text held is the PREVIOUS turn's. Judging a call
        on it refused a request at 21:47:57 on 2026-11-03 by the words of the
        "What time is it?" before it, because that turn's own transcript had
        not arrived and evidence() only waited when it held nothing at all.
        It now waits the same 0.5 s for this turn's words; if none come it
        judges as before, so the wait can only improve a decision.
        """
        self.awaiting = True

    def question_asked(self) -> None:
        """The model asked for a clarification (EchoMuseRequestContinuation).

        Its transcript need not end in "?": the tool is the surer sign.
        """
        self.asked = True

    def tool_called(self, tool: str) -> None:
        """A bridge or notification tool ran this model turn: an answer to it may follow."""
        if tool.rsplit("__", 1)[-1].startswith(FOLLOW_UP_TOOLS) or self.hints.follow_up(tool):
            self.tool_turn = True

    def user_text(self, text: str) -> None:
        if self.bot_since_user:
            asked = self.asked or self.bot_text.rstrip().endswith("?")
            soft = not asked and (self.tool_turn or bool(INVITES_ANSWER.search(self.bot_text)))
            if asked or soft:
                now = time.monotonic()
                chain = self.previous if now - self.previous_at < self.previous_for else ""
                self.previous = (chain + " " + self.turn).strip()
                self.previous_at = now
                self.previous_for = FOLLOW_UP_SECONDS if asked else SOFT_FOLLOW_UP_SECONDS
            else:
                self.previous, self.previous_at = "", 0.0
            self.turn, self.bot_text, self.bot_since_user, self.asked = "", "", False, False
            self.tool_turn = False
        self.turn += text
        self.awaiting = False
        if text.strip():
            self.prompt_answered = True

    def bot_text_out(self, text: str) -> None:
        self.bot_since_user = True
        self.bot_text += text

    def transcript(self) -> str:
        if self.previous and time.monotonic() - self.previous_at < self.previous_for:
            return self.previous + " " + self.turn
        return self.turn

    async def evidence(self) -> str:
        deadline = time.monotonic() + EVIDENCE_WAIT_SECONDS
        while (self.awaiting or not self.turn.strip()) and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        # If this turn's words never came, judge as before, on what is held.
        # A speech start can be noise or the reply's own echo while a call
        # from the previous request is still on its way; refusing that call
        # on "nothing heard" would turn a stray noise into a lost command.
        return self.transcript()


def state_of(service) -> HeardState:
    state = getattr(service, "_em_heard", None)
    if state is None:
        state = service._em_heard = HeardState()
    return state


PROMPT_UNANSWERED = ("Not done: the user has not answered yet. Say the update to them first and wait; "
                     "call a tool only with what they then actually say.")

REFUSAL = ("Not done: the user's words did not ask for this ({why}). Do not retry it and do "
           "not try another tool for it. If the user was talking to you, say only that you did "
           "not catch that; otherwise say nothing.")
# When the user plainly spoke to the Echo (several words this turn), "otherwise
# say nothing" let the model choose silence, and an Echo that says nothing
# after a real request looks broken (2026-12-04). Silence stays for an empty
# or one-word (noise) transcript.
REFUSAL_SPOKEN = ("Not done: the user's words did not ask for this ({why}). Do not retry it and "
                  "do not try another tool for it. Briefly say you didn't quite catch that and ask "
                  "them to say it again.")


def refusal(why: str, transcript: str) -> str:
    """The refusal text for a call judged on these words."""
    return (REFUSAL_SPOKEN if len(words(transcript)) >= 2 else REFUSAL).format(why=why)


def gated(service, handler):
    """Wrap a registered tool handler so an unheard call is refused.

    ECHOMUSE_HEARD_CHECK=off in the add-on's environment turns it off.
    """
    if handler is None or os.environ.get("ECHOMUSE_HEARD_CHECK", "").lower() == "off":
        return handler

    @functools.wraps(handler)
    async def gate(params):
        tool = params.function_name or ""
        if tool == "EchoMuseRequestContinuation":
            state_of(service).question_asked()
        state_of(service).tool_called(tool)
        state = state_of(service)
        if state.read_only(tool) and not tool.endswith("GetDateTime"):
            return await handler(params)
        # Waits only while this turn has no words at all (EVIDENCE_WAIT_SECONDS),
        # which for a real question has already passed by the time the model
        # calls a tool: the words arrive before the call.
        transcript = await state.evidence()
        if tool.endswith("GetDateTime"):
            if time_asked(transcript):
                return await handler(params)
            why = "nothing was transcribed" if not transcript.strip() else "no time or date was asked for"
            logger.info("Heard check refused {}: {} (heard {!r})", tool, why, transcript)
            await params.result_callback({"error": "not_heard", "message": refusal(why, transcript)})
            return
        if getattr(service, "_em_turn_expired", False):
            await params.result_callback({"error": "response_timeout"})
            return
        # The bridge's update is being said and the user has not spoken since
        # (PROMPT_ANSWER_SECONDS): whatever this call carries, it is not theirs.
        if state.awaiting_prompt_answer():
            logger.info("Heard check refused {}: called before the user answered the bridge's update", tool)
            await params.result_callback({"error": "not_heard", "message": PROMPT_UNANSWERED})
            return
        # Right after the Echo said a bridge's question or report, the answer names
        # nothing of it ("yes, PETG", "draft a reply to that one", "show it",
        # "cancel that"): the bridge's `prompt_answer` tools pass. One with
        # `consent_words` (a 3D print) still needs one of them said, so that
        # background noise never starts it.
        if state.answering_prompt():
            consent = state.hints.consent_words(tool)
            if consent and set(words(state.turn)) & consent:
                return await handler(params)
            if not consent and state.hints.prompt_answer(tool):
                return await handler(params)
        ok, why = check(tool, dict(params.arguments or {}), transcript, state.names, state.hints)
        if ok:
            return await handler(params)
        logger.info("Heard check refused {} {}: {} (heard {!r})",
                    tool, dict(params.arguments or {}), why, transcript)
        await params.result_callback({"error": "not_heard", "message": refusal(why, transcript)})

    return gate
