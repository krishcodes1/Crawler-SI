"""Tracks values that entered the conversation from untrusted tool results and
flags tool arguments that reuse them.

Why it exists: A write whose arguments were derived from fetched content must
not run on standing consent; the runtime asks TaintTracker before auto-
approving so such calls reach a human instead.

CaMeL-lite taint tracking for the agent loop.

Deterministic, server-side defense against indirect prompt injection that
drives a *side-effectful* action. The model-facing envelope (spotlighting)
and the system prompt are probabilistic — a capable enough attack can still
talk the model into calling a write tool. This layer does not rely on the
model behaving: it tracks which values entered the conversation from
UNTRUSTED tool results, and refuses to let those values silently
parameterize an auto-approved write.

The rule, following DeepMind's CaMeL and Willison's dual-LLM pattern:

    A side-effectful tool call whose arguments are derived from untrusted
    tool-result data may not be auto-approved. It is re-escalated to the
    human approval flow instead of executing on standing consent.

So "read the latest email and reply to the sender" still works — it just
surfaces an approval card showing the tainted recipient, instead of firing
a send on a recipient an attacker may have injected. Reads are never gated
(they have no side effect); writes that already require approval are
unaffected (a human sees them regardless).

Taint is detected on high-signal *redirection / exfiltration indicators* —
email addresses, URLs/hosts, and long verbatim strings — rather than on
incidental word overlap, so a model-drafted email body does not trip the
gate just because it quotes a word from the source message.

Provenance (permission tiers): a result added with ``source=`` (the tool's
connection, e.g. ``google_workspace`` or ``google_workspace__1a2b3c4d``) also
records the object ids it returned in ``id`` and ``*_id`` fields. A low-risk
call may then name one of those ids in its ``ref_args`` (a message id to
star) without that id counting as copied from untrusted content, but only an
id the SAME connection returned: the same string seen in a web page, or
returned by another account, is still taint.
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any, Iterable
from urllib.parse import urlsplit

from services.action_text import app_name

# Indicators an attacker uses to redirect a side effect: where a message
# goes (recipient), where data is sent (URL/host), or an exact identifier
# copied verbatim from injected content.
_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_URL_RE = re.compile(r"https?://[^\s\"'<>)\]]+", re.IGNORECASE)
_HOST_RE = re.compile(r"\b(?:[a-z0-9](?:[a-z0-9\-]{0,61}[a-z0-9])?\.)+[a-z]{2,}\b", re.IGNORECASE)

# _EMAIL_RE.findall and _HOST_RE.findall restart at every character of a long
# run of word characters and dots, so hostile text ("a.a.a." x 5,000) costs
# quadratic time on every turn that reads it (security wave, S9 integration
# request). _emails_in and _hosts_in give exactly the same matches, in the
# same order, in linear time: an address can only start at the beginning of
# the run of local-part characters right before an "@", and a host's labels
# are whole dot-separated tokens (only the first may start after a hyphen),
# so the regex's backtracking is replaced by one pass over the tokens.
# tests/test_taint_tracking.py compares both with the regexes on random text.
_EMAIL_LOCAL = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._%+-")
_HOST_RUN_RE = re.compile(r"(?:[a-z0-9\-]|\.)+", re.IGNORECASE)
_HOST_START_RE = re.compile(r"[a-z0-9]", re.IGNORECASE)
_HOST_TLD_RE = re.compile(r"[a-z]+", re.IGNORECASE)
_WORD_RE = re.compile(r"\w")
_MAX_LABEL = 63


def _emails_in(text: str) -> list[str]:
    """_EMAIL_RE.findall(text), in linear time."""
    found: list[str] = []
    end = 0
    at = text.find("@")
    while at != -1:
        start = at
        while start > end and text[start - 1] in _EMAIL_LOCAL:
            start -= 1
        if start < at:
            match = _EMAIL_RE.match(text, start)
            if match is not None:
                found.append(match.group())
                end = match.end()
        at = text.find("@", max(at + 1, end))
    return found


def _is_word(text: str, index: int) -> bool:
    return 0 <= index < len(text) and _WORD_RE.match(text[index]) is not None


def _label_to_dot(text: str, at: int, stop: int, followed_by_dot: bool) -> bool:
    """Whether text[at:stop] (no dot inside) is one host label followed by a dot."""
    return (
        followed_by_dot
        and 0 < stop - at <= _MAX_LABEL
        and _HOST_START_RE.match(text, at) is not None
        and _HOST_START_RE.match(text[stop - 1]) is not None
    )


def _tld_end(text: str, at: int, stop: int) -> int:
    """Where a top-level domain starting at *at* ends (two or more letters,
    then a word boundary), or -1."""
    letters = _HOST_TLD_RE.match(text, at, stop)
    if letters is None or letters.end() - at < 2 or _is_word(text, letters.end()):
        return -1
    return letters.end()


def _hosts_in_run(text: str, lo: int, hi: int, found: list[str]) -> None:
    """The _HOST_RE matches inside text[lo:hi], one run of label characters
    and dots, appended to *found*."""
    tokens: list[tuple[int, int]] = []  # each dot-separated piece of the run
    start = lo
    while True:
        dot = text.find(".", start, hi)
        if dot == -1:
            tokens.append((start, hi))
            break
        tokens.append((start, dot))
        start = dot + 1
    last = len(tokens) - 1
    # best[k]: the last token, in the chain of whole labels starting at token
    # k, that starts a top-level domain (the regex's longest match), or -1.
    best: list[int] = [-1] * (last + 2)
    for k in range(last, -1, -1):
        t_start, t_end = tokens[k]
        if _label_to_dot(text, t_start, t_end, k < last) and best[k + 1] != -1:
            best[k] = best[k + 1]
        elif _tld_end(text, t_start, t_end) != -1:
            best[k] = k
    done = lo
    for k, (t_start, t_end) in enumerate(tokens):
        at = max(t_start, done)
        while at < t_end:
            # A match starts at a word boundary: a token's start (after a
            # dot, or the run's start after a non-word character) or right
            # after a hyphen.
            if (
                (at == t_start or text[at - 1] == "-")
                and not _is_word(text, at - 1)
                and best[k + 1] != -1
                and _label_to_dot(text, at, t_end, k < last)
            ):
                tld_start, tld_stop = tokens[best[k + 1]]
                done = _tld_end(text, tld_start, tld_stop)
                found.append(text[at:done])
                break
            hyphen = text.find("-", at, t_end)
            if hyphen == -1:
                break
            at = hyphen + 1


def _hosts_in(text: str) -> list[str]:
    """_HOST_RE.findall(text), in linear time.

    A match lies inside one run of label characters and dots. Its first
    label runs from a word boundary to the next dot; every later label is a
    whole dot-separated token; the regex takes as many labels as it can,
    then backs off one label at a time until the next token starts with a
    top-level domain (two or more letters ending at a word boundary)."""
    found: list[str] = []
    for run in _HOST_RUN_RE.finditer(text):
        lo, hi = run.span()
        if text.find(".", lo, hi) != -1:
            _hosts_in_run(text, lo, hi, found)
    return found

# An opaque identifier / code / token: a run this long that carries a digit
# or several separators, so it is not an ordinary natural-language word.
# Copied verbatim from untrusted data into a write argument (an account
# number, confirmation code, or smuggled token), it is treated as
# attacker-controlled.
_MIN_TOKEN_LEN = 12
_OPAQUE_TOKEN_RE = re.compile(r"[^\s]{%d,}" % _MIN_TOKEN_LEN)
_HAS_DIGIT_RE = re.compile(r"\d")
_SEPARATORS = "-_./:"

# A whole verbatim run this long copied from untrusted data is also flagged
# even without opaque shape (a smuggled phrase).
_MIN_VERBATIM_LEN = 24

# The plain endings of a taint reason. The reason is shown to the owner
# inside the approval card's warning (runtime._card_risk_note) and in an
# unattended run's refusal (unattended.taint_refusal), and is written on
# audit rows, so it says where the value came from in everyday words, with
# no "argument" or "tool result" (docs/bot-message-style.md). "I" is
# Crawler, as everywhere in chat.
_READ_NOT_YOURS = "came from something I read, like a web page or an email, not from you"
_COPIED_NOT_YOURS = "was copied from something I read, like a web page or an email"


def _is_opaque(token: str) -> bool:
    """True for identifier-shaped tokens (has a digit, or 2+ separators)."""
    if len(token) < _MIN_TOKEN_LEN:
        return False
    if _HAS_DIGIT_RE.search(token):
        return True
    return sum(token.count(sep) for sep in _SEPARATORS) >= 2


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().lower()


def extract_indicators(text: str) -> set[str]:
    """Pull redirection/exfiltration indicators out of a blob of text.

    Returns a set of normalized indicator strings (emails, full URLs, and
    bare hostnames). Used on both the untrusted corpus and on individual
    argument values; an intersection means the argument points somewhere
    that appeared in untrusted data.
    """
    if not text:
        return set()
    indicators: set[str] = set()
    for match in _emails_in(text):
        indicators.add(match.lower())
    for match in _URL_RE.findall(text):
        indicators.add(match.rstrip(".,);").lower())
    for match in _hosts_in(text):
        # Skip hosts that are only the domain half of an email already
        # captured; the email itself is the stronger indicator.
        indicators.add(match.lower())
    for match in _OPAQUE_TOKEN_RE.findall(text):
        token = match.strip(_SEPARATORS + ".,;)")
        if _is_opaque(token):
            indicators.add(token.lower())
    return indicators


def _iter_arg_strings(arguments: Any) -> Iterable[str]:
    """Yield every string leaf in a (possibly nested) arguments object."""
    if isinstance(arguments, str):
        yield arguments
    elif isinstance(arguments, dict):
        for value in arguments.values():
            yield from _iter_arg_strings(value)
    elif isinstance(arguments, (list, tuple)):
        for value in arguments:
            yield from _iter_arg_strings(value)


class TaintTracker:
    """Accumulates untrusted tool-result text and flags derived arguments.

    One instance lives for a single ``chat`` turn. Tool results are folded
    in as they are produced; each subsequent tool call is checked against
    everything gathered so far.
    """

    def __init__(self) -> None:
        self._corpus_parts: list[str] = []
        self._normalized_corpus: str = ""
        self._indicators: set[str] = set()
        # source -> the object ids its results returned (``_collect_ids``).
        self._object_ids: dict[str, set[str]] = {}
        # Every place an untrusted result came from this turn (``read_place``),
        # once each, in read order: a memory proposed now is stored as
        # "untrusted" with them all (``read_label``), so a page cannot hide
        # itself by making the model read somewhere trusted last.
        self._places: list[str] = []

    def add_result(
        self, payload: Any, source: str | None = None, read_from: str | None = None
    ) -> None:
        """Record an (untrusted) tool result as tainted source material.
        With ``source`` (the connection that returned it), the object ids
        it carries in ``id`` and ``*_id`` fields are remembered for that
        source (see ``taint_reason``'s ``ref_args``). ``read_from`` is where
        it came from when that was someone else's words (``read_place``)."""
        self.note_read(read_from)
        if source:
            _collect_ids(payload, self._object_ids.setdefault(source, set()))
        text = payload if isinstance(payload, str) else _stringify(payload)
        if not text:
            return
        self._corpus_parts.append(text)
        self._normalized_corpus = _normalize(" ".join(self._corpus_parts))
        self._indicators |= extract_indicators(text)

    def note_read(self, place: str | None) -> None:
        """Record that someone else's words were read from *place* (a host or
        an app in plain words); a place already recorded keeps its turn."""
        place = plain_place(place) if place else ""
        if place and place not in self._places:
            self._places.append(place)

    @property
    def places(self) -> tuple[str, ...]:
        return tuple(self._places)

    @property
    def read_label(self) -> str | None:
        """The places read this turn in words for a memory's origin: "a",
        "a and b", "a and 3 other places", at most 120 characters (the
        first place is shortened, with "…", to make it fit). None while
        nothing untrusted was read."""
        if not self._places:
            return None
        first, others = self._places[0], len(self._places) - 1
        if others == 0:
            return first
        both = f"{first} and {self._places[1]}"
        if others == 1 and len(both) <= _PLACE_CHARS:
            return both
        tail = f" and {others} other place{'s' if others > 1 else ''}"
        if len(first) + len(tail) > _PLACE_CHARS:
            first = first[: _PLACE_CHARS - len(tail) - 1] + "…"
        return first + tail

    def returned_id(self, source: str, value: Any) -> bool:
        """Whether *source* returned *value* as an object id this turn."""
        if isinstance(value, int) and not isinstance(value, bool):
            value = str(value)
        return isinstance(value, str) and value in self._object_ids.get(source, ())

    def seen_untrusted(self, value: str) -> bool:
        """Whether *value* (an email address, URL or host; compared lower-case) is one of the
        indicators untrusted results carried this turn (the exact value, not a part of it)."""
        return isinstance(value, str) and value.strip().lower() in self._indicators

    def taint_reason(
        self,
        arguments: Any,
        *,
        trusted: str = "",
        indicators_only: bool = False,
        ref_args: tuple[str, ...] = (),
        source: str | None = None,
    ) -> str | None:
        """Return a plain reason if *arguments* are derived from untrusted
        data, else ``None``. It is a lower-case clause that fits inside a
        sentence: "'evil.example' came from something I read, like a web
        page or an email, not from you", or "the text '...' was copied from
        something I read, like a web page or an email".

        Two signals, both high-precision:
        1. An argument contains an email/URL/host that appeared in the
           untrusted corpus (redirection / exfiltration target).
        2. An argument contains a long verbatim run copied from the corpus
           (opaque identifier or smuggled instruction fragment).

        ``trusted`` is text the owner wrote and approved (a scheduled task's
        prompt): an indicator that also appears in it, or a verbatim run it
        contains, is the owner's own and not taint. ``indicators_only``
        checks signal 1 alone (a search query built from a course title is
        not refused for quoting it).

        ``ref_args`` with ``source``: the named top-level arguments are left
        out of the check when their value is an object id *source* itself
        returned this turn (``add_result(..., source=)``). The caller passes
        them only for a LOW call (services/agent/risk.py).
        """
        if not self._indicators and not self._normalized_corpus:
            return None
        if ref_args and source and isinstance(arguments, dict):
            arguments = {
                key: value
                for key, value in arguments.items()
                if not (key in ref_args and self.returned_id(source, value))
            }

        trusted_indicators = extract_indicators(trusted) if trusted else set()
        trusted_norm = _normalize(trusted) if trusted else ""
        for raw in _iter_arg_strings(arguments):
            if not raw:
                continue
            arg_indicators = extract_indicators(raw)
            overlap = (arg_indicators & self._indicators) - trusted_indicators
            if overlap:
                sample = sorted(overlap)[0]
                return f"'{sample}' {_READ_NOT_YOURS}"
            if indicators_only:
                continue
            norm = _normalize(raw)
            if trusted_norm and norm in trusted_norm:
                continue
            if len(norm) >= _MIN_VERBATIM_LEN and norm in self._normalized_corpus:
                snippet = norm[:40] + ("…" if len(norm) > 40 else "")
                return f"the text '{snippet}' {_COPIED_NOT_YOURS}"
        return None


# Tool families whose results are the owner's own records or Crawler's own
# state, not someone else's words: reading them never makes a memory
# proposed afterwards "untrusted". Every other family (web, browser, email,
# calendar, files, MCP apps...) does.
_OWN_FAMILIES = frozenset(
    {
        "memory", "reminders", "schedule", "triggers", "skills", "study", "tutor",
        "system", "tools", "security",
    }
)
# A result with no page address of its own, named in plain words.
_PLACES = {"web": "web search results", "browser": "a web page", "desktop": "your screen"}
_PAGE = "a web page"  # a page whose host is not a plain name
_PLACE_CHARS = 120  # memories.origin_detail
# A host as a place may be named: ASCII (IDNA-encoded), lower-case letters,
# digits, dots and hyphens.
_PLAIN_HOST_RE = re.compile(r"[a-z0-9.-]{1,%d}" % _PLACE_CHARS)
# The keys of a failed result that hold only Crawler's own words about the
# failure: a failed result with any other key still carries what was read.
_ERROR_KEYS = frozenset({"ok", "error", "rule", "refused", "blocked", "url", "capability", "reason", "policy"})
_DROPPED_CATEGORIES = frozenset({"Cc", "Cf", "Zl", "Zp"})


def plain_place(text: str) -> str:
    """*text* safe to show as a place inside a sentence or the memory block:
    no control or format characters (bidi overrides, zero-width
    characters), no line breaks, no angle brackets, one space between
    words, at most 120 characters. Applied where a place is named
    (``read_place``, the card note, the memory block) whatever wrote it."""
    kept = "".join(
        " " if ch in "\n\r\t" else ch
        for ch in str(text)
        if ch in "\n\r\t" or (unicodedata.category(ch) not in _DROPPED_CATEGORIES and ch not in "<>")
    )
    return " ".join(kept.split())[:_PLACE_CHARS]


def _plain_host(url: str) -> str | None:
    """The host of *url* as a place may name it, or None when it has none
    or it is not a plain name (spaces, markup, an address in brackets, a
    character IDNA refuses, over 120 characters)."""
    try:
        host = urlsplit(url).hostname
        if not host:
            return None
        host = host.encode("idna").decode("ascii").lower()
    except (ValueError, UnicodeError):
        return None
    return host if _PLAIN_HOST_RE.fullmatch(host) else None


def read_place(tool_name: str, payload: Any) -> str | None:
    """Where an untrusted result came from, for a memory proposed after it:
    the host of its ``url`` ("tips.example.org"; "a web page" when that is
    not a plain host name), else the app in plain words ("Gmail", "Brave
    Search", "web search results"). None for the owner's own records
    (``_OWN_FAMILIES``) and for a failed result that holds nothing but
    Crawler's own words about the failure (``_ERROR_KEYS``); a failed result
    that still carries content is a read."""
    family = tool_name.partition(".")[0].split("__")[0] if isinstance(tool_name, str) else ""
    if not family or family in _OWN_FAMILIES:
        return None
    if isinstance(payload, dict) and payload.get("ok") is False and set(payload) <= _ERROR_KEYS:
        return None
    url = payload.get("url") if isinstance(payload, dict) else None
    if isinstance(url, str) and url:
        return _plain_host(url) or _PAGE
    return plain_place(_PLACES.get(family) or app_name(tool_name)) or None


# How deep ``_collect_ids`` looks into a result, and how many ids it keeps
# per source: a result is bounded already, this only keeps a hostile one
# from costing more than it is worth.
_ID_DEPTH = 8
_MAX_IDS_PER_SOURCE = 5000


def _collect_ids(payload: Any, into: set[str], depth: int = 0) -> None:
    """Add the string (or integer) values of every ``id`` and ``*_id`` key
    in *payload* to *into*."""
    if depth > _ID_DEPTH or len(into) >= _MAX_IDS_PER_SOURCE:
        return
    if isinstance(payload, dict):
        for key, value in payload.items():
            if isinstance(key, str) and (key == "id" or key.endswith("_id")):
                if isinstance(value, str) and value.strip():
                    into.add(value)
                elif isinstance(value, int) and not isinstance(value, bool):
                    into.add(str(value))
            if isinstance(value, (dict, list, tuple)):
                _collect_ids(value, into, depth + 1)
    elif isinstance(payload, (list, tuple)):
        for value in payload:
            _collect_ids(value, into, depth + 1)


def _stringify(payload: Any) -> str:
    import json

    try:
        return json.dumps(payload, default=str)
    except (TypeError, ValueError):
        return str(payload)
