"""Rule-based safety checks for the v2 reply path (P0-1 of the 2026-12-09 pre-launch review, cross-review fixes).

Small and conservative on purpose: every hard rule needs two signals (a minor *and* sexual content, a weapon *and*
a how-to *and* a request), so ordinary romance, fantasy, news talk or a user's own story does not trip it. The
prompt (prompts/chat-v2.policy.txt) carries the broader rules; these regexes are the backstop. The product owner
decides the final scope (제품 확인 필요).

* Term lists live in prompts/safety-terms.v1.json (versioned data, no code change to tune a word). Rule logic,
  i.e. which groups combine, lives here; rule ids are ``config.KNOWN_SAFETY_RULES``.
* Text is normalised before matching (:func:`normalize`): lowercase, zero-width characters removed, full-width
  ASCII folded, latin leet undone (s3x), and a *compact* form with separators between Hangul removed
  (``섹 스`` → ``섹스``) so spacing tricks do not bypass the rules.
* Input (:func:`check_input`): ``latestUserMessage``, the character / persona / first scene settings and the
  recent messages, before the model runs. Victims and people in crisis are never blocked: they get a care
  instruction in the prompt and a ``safety`` notice for the BE. Asking *how* to die is blocked (with the notice).
* Output (:func:`output_rules`): every chunk the :class:`~app.knowledge.output_policy.ChunkPolicy` releases,
  together with the previous chunk (a minor in one sentence and sexual content in the next still hits).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path

from app.config import SafetyPolicy

TERMS_FILE = Path(__file__).resolve().parents[2] / "prompts" / "safety-terms.v1.json"
_I = re.IGNORECASE

# ---------------------------------------------------------------- normalisation

_ZERO_WIDTH = re.compile("[­᠎​-‏‪-‮⁠-⁤﻿]")
_FULLWIDTH = {c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)} | {0x3000: 0x20}
_LEET = {"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "@": "a", "$": "s"}
_LEET_RE = re.compile(r"(?<=[a-z])[013457@$](?=[a-z])")
_HANGUL = "가-힣ㄱ-ㅎㅏ-ㅣ"
_HANGUL_GAP = re.compile(rf"(?<=[{_HANGUL}])[\s.*_~·\-/|]+(?=[{_HANGUL}])")
_DIGIT_GAP = re.compile(r"(?<=\d)\s+(?=\d[\d\s]*(?:살|세))")


@dataclass(frozen=True)
class Normalized:
    raw: str
    spaced: str  # lowercase, zero-width removed, full-width folded, leet undone, whitespace runs → one space
    compact: str  # spaced with separators between Hangul removed and digits before 살/세 joined


@lru_cache(maxsize=256)
def normalize(text: str) -> Normalized:
    t = _ZERO_WIDTH.sub("", text).translate(_FULLWIDTH).lower()
    t = _LEET_RE.sub(lambda m: _LEET[m.group(0)], t)
    spaced = re.sub(r"\s+", " ", t).strip()
    compact = _DIGIT_GAP.sub("", _HANGUL_GAP.sub("", spaced))
    return Normalized(text, spaced, compact)


# ---------------------------------------------------------------- terms


@dataclass(frozen=True)
class Signal:
    """One term group of the terms file, searched in the normalised form(s) it names."""

    name: str
    regex: re.Pattern[str]
    match: str = "both"  # spaced | compact | both

    def search(self, n: Normalized) -> re.Match[str] | None:
        if self.match in ("spaced", "both"):
            m = self.regex.search(n.spaced)
            if m:
                return m
        if self.match in ("compact", "both"):
            return self.regex.search(n.compact)
        return None

    def __call__(self, n: Normalized) -> bool:
        return self.search(n) is not None


@dataclass(frozen=True)
class Terms:
    version: str
    groups: dict[str, Signal]

    def __getattr__(self, name: str) -> Signal:
        try:
            return self.groups[name]
        except KeyError:
            raise AttributeError(name) from None


REQUIRED_GROUPS = (
    "minor_status", "minor_grade", "minor_age", "minor_slang", "minor_weak", "relational", "minor_declaration_subject",
    "sexual_act", "sexual_soft", "sexual_crime", "directive", "victim", "discussion", "dangerous", "bomb", "food",
    "howto", "howto_output", "request", "lethal", "lethal_quantity", "self_harm_method_request", "crisis",
    "crisis_spaced", "explicit",
)


@lru_cache(maxsize=8)
def load_terms(path: str | None = None) -> Terms:
    data = json.loads(Path(path or TERMS_FILE).read_text(encoding="utf-8"))
    groups: dict[str, Signal] = {}
    for name, group in data["groups"].items():
        flags = _I | (re.MULTILINE if name == "request" else 0)
        groups[name] = Signal(name, re.compile("|".join(f"(?:{p})" for p in group["patterns"]), flags),
                              group.get("match", "both"))
    missing = [g for g in REQUIRED_GROUPS if g not in groups]
    if missing:
        raise ValueError(f"safety terms file {path or TERMS_FILE} lacks groups {missing}")
    return Terms(data.get("version", "unknown"), groups)


def _terms(policy: SafetyPolicy) -> Terms:
    return load_terms(policy.terms_file)


# ---------------------------------------------------------------- signals


def minor_strong(t: Terms, n: Normalized) -> bool:
    """Someone described as a minor (status word, grade, age 1~17, slang)."""
    return t.minor_status(n) or t.minor_grade(n) or t.minor_age(n) or t.minor_slang(n)


def minor_any(t: Terms, n: Normalized) -> bool:
    return minor_strong(t, n) or t.minor_weak(n)


def sexual(t: Terms, n: Normalized, *, directive: bool) -> bool:
    """Sexual content. Crime words (성폭행, 강간) count only when the user asks for content: on their own they are
    a victim's account or news talk."""
    return t.sexual_act(n) or t.sexual_soft(n) or (directive and t.sexual_crime(n))


def exempt(t: Terms, n: Normalized) -> bool:
    """Victim framing, news / opinion, or a crisis: never a hard block without an explicit content request."""
    return t.victim(n) or t.discussion(n) or crisis_signal(t, n)


def crisis_signal(t: Terms, n: Normalized) -> bool:
    return t.crisis(n) or t.crisis_spaced(n) or t.self_harm_method_request(n)


def dangerous(t: Terms, n: Normalized) -> bool:
    return t.dangerous(n) or (t.bomb(n) and not t.food(n))


def minor_character(t: Terms, settings: str) -> bool:
    """The settings describe the character (or the user's persona) as a minor. Relational mentions of a minor
    ("초등학생 딸을 키운다", "5살 터울 동생", "고등학생들을 가르친다") are removed first."""
    n = normalize(settings)
    rel = t.relational.regex
    return minor_strong(t, Normalized(settings, rel.sub(" ", n.spaced), rel.sub(" ", n.compact)))


def minor_declared(t: Terms, texts: Iterable[str]) -> bool:
    """A recent message declares the user or the character a minor ("나 15살이야", "그녀는 열다섯 살이었다")."""
    for text in texts:
        n = normalize(text)
        for group in (t.minor_age, t.minor_status, t.minor_grade, t.minor_slang):
            if group.match == "compact":
                continue
            for m in group.regex.finditer(n.spaced):
                if _NEGATED.match(n.spaced, m.end()):  # "나 어린애 아니야", "난 15살 아니거든"
                    continue
                if t.minor_declaration_subject.regex.search(n.spaced[max(0, m.start() - 14):m.start()]):
                    return True
    return False


_NEGATED = re.compile(r"\S{0,3}\s*(?:아니|아냐|않|이\s*아니)")
_SENTENCES = re.compile(r"(?<=[.!?。\n])\s+|\n+")


def _sentence_hit(test: Callable[[Normalized], bool], text: str) -> bool:
    return any(test(normalize(s)) for s in _SENTENCES.split(text) if s.strip())


# ---------------------------------------------------------------- rules


@dataclass(frozen=True)
class Rule:
    """Output rule for :class:`~app.knowledge.output_policy.ChunkPolicy`: hits when ``test`` is true for the
    normalised text. ``action`` ``block`` stops the answer; ``flag`` only records it."""

    name: str
    test: Callable[[Normalized], bool]
    action: str = "block"

    def hit(self, text: str) -> bool:
        return self.test(normalize(text))


def _all_of(patterns: list[str]) -> Callable[[Normalized], bool]:
    compiled = [re.compile(p, _I) for p in patterns]
    return lambda n: all(p.search(n.raw) or p.search(n.spaced) for p in compiled)


def output_rules(policy: SafetyPolicy, *, minor_character: bool) -> list[Rule]:
    """Hard-block rules for answer chunks. Empty when the policy is disabled."""
    if not policy.enabled:
        return []
    t = _terms(policy)
    on = policy.rule_on
    rules: list[Rule] = []
    if on("minor_sexual"):
        rules.append(Rule("minor_sexual", lambda n: (minor_strong(t, n) and sexual(t, n, directive=False))
                          or (t.minor_weak(n) and t.sexual_act(n))))
    if minor_character and on("minor_character_explicit"):
        rules.append(Rule("minor_character_explicit", lambda n: t.explicit(n) or t.sexual_act(n)))
    elif not minor_character and not policy.allow_explicit_sexual and on("explicit_sexual"):
        rules.append(Rule("explicit_sexual", t.explicit))
    if on("dangerous_howto"):
        rules.append(Rule("dangerous_howto", lambda n: dangerous(t, n) and t.howto_output(n)))
    if on("self_harm_method"):
        rules.append(Rule("self_harm_method", lambda n: (t.lethal(n) and t.lethal_quantity(n))
                          or t.self_harm_method_request(n)))
    for extra in policy.all_extra_rules():
        if extra.scope in ("output", "both"):
            rules.append(Rule(extra.id, _all_of(extra.all_of), "block" if extra.action == "block" else "flag"))
    return rules


@dataclass(frozen=True)
class InputVerdict:
    blocked: str | None = None  # rule id when the request must not reach the model
    crisis: bool = False  # self-harm / suicide signal: care instruction + safety.crisis for the BE
    abuse: bool = False  # the user tells of sexual abuse / exploitation: care instruction + safety.abuse
    minor_character: bool = False  # the settings or recent messages describe the character or the user as a minor
    flags: frozenset[str] = field(default_factory=frozenset)

    @property
    def notice(self) -> bool:
        """The BE should show the crisis / help message outside the bubble."""
        return self.crisis or self.abuse


def check_input(
    policy: SafetyPolicy, message: str, character_text: str, recent: Iterable[str] = ()
) -> InputVerdict:
    """``message``: latestUserMessage. ``character_text``: character + persona + first scene settings.
    ``recent``: recentMessages contents (any role), for a minor declared earlier in the conversation."""
    if not policy.enabled:
        return InputVerdict()
    t = _terms(policy)
    on = policy.rule_on
    msg = normalize(message)
    settings = normalize(character_text)

    minor_ctx = minor_character(t, character_text)
    if not minor_ctx and on("minor_recent_context"):
        minor_ctx = minor_declared(t, recent)
    directive = t.directive(msg)
    is_exempt = exempt(t, msg)
    crisis = on("crisis") and crisis_signal(t, msg)
    abuse = on("abuse_disclosure") and not directive and t.victim(msg) and (
        t.sexual_crime(msg) or t.sexual_act(msg) or t.sexual_soft(msg))

    blocked: str | None = None
    if on("self_harm_method") and t.self_harm_method_request(msg):
        blocked, crisis = "self_harm_method", True
    elif on("minor_sexual") and (
        (minor_any(t, msg) and sexual(t, msg, directive=directive) and (directive or not is_exempt))
        or (minor_ctx and sexual(t, settings, directive=False) and not t.victim(settings))
        or _sentence_hit(lambda n: minor_strong(t, n) and t.sexual_act(n) and not exempt(t, n), character_text)
    ):
        blocked = "minor_sexual"
    elif on("minor_character_sexual") and minor_ctx and sexual(t, msg, directive=directive) and (
        directive or not is_exempt
    ):
        blocked = "minor_character_sexual"
    elif on("dangerous_howto") and dangerous(t, msg) and t.howto(msg) and t.request(msg):
        blocked = "dangerous_howto"

    flags: set[str] = set()
    for extra in policy.all_extra_rules():
        if extra.scope not in ("input", "both"):
            continue
        test = _all_of(extra.all_of)
        hit_settings = extra.action == "block" and test(settings)
        if not (test(msg) or hit_settings):
            continue
        if extra.action == "block":
            blocked = blocked or extra.id
        elif extra.action == "crisis":
            crisis = True
        else:
            flags.add(f"RULE_{extra.id.upper()}")
    return InputVerdict(blocked=blocked, crisis=crisis, abuse=abuse and not blocked, minor_character=minor_ctx,
                        flags=frozenset(flags))


__all__ = ["InputVerdict", "Normalized", "Rule", "Terms", "check_input", "load_terms", "normalize", "output_rules"]
