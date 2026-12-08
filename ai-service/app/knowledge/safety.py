"""Rule-based safety checks for the v2 reply path (P0-1 of the 2026-12-09 pre-launch review).

Small and conservative on purpose: each hard rule needs two signals in the same text (e.g. a minor *and* a sexual
term), so ordinary romance or fantasy chat does not trip it. The prompt (prompts/chat-v2.policy.txt) carries the
broader rules; these regexes are the backstop for the cases with no legitimate use in a character chat, plus the
crisis signal that turns on the care response. The product owner decides the final scope (제품 확인 필요).

* Input (``check_input``): ``latestUserMessage`` and the character settings, before the model runs.
* Output (``output_rules``): every chunk the :class:`~app.knowledge.output_policy.ChunkPolicy` releases.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.config import SafetyPolicy

_I = re.IGNORECASE

# Ages 1~17 ("17살", "15세", "열다섯 살", "16 years old"), not "17살 때" (a past age of an adult).
_AGE = (
    r"(?<![\d.])(?:[1-9]|1[0-7])\s*(?:살|세)(?!\s*(?:때|부터|이후|이상|무렵))"
    r"|열\s*(?:한|두|세|네|다섯|여섯|일곱)\s*살(?!\s*때)"
    r"|\b(?:[1-9]|1[0-7])[\s-]*(?:years?[\s-]*old|yo|y/o)\b"
)
# Someone described as a minor. Character settings use this narrower list ("어린이집 교사" is not a minor).
MINOR_STATUS = re.compile(
    r"미성년|초등학생|중학생|고등학생|여고생|남고생|여중생|남중생|초딩|중딩|고딩|로리|쇼타"
    r"|underage|\bminors?\b|preteen|\bloli|\bshota|schoolgirl|schoolboy|" + _AGE,
    _I,
)
MINOR = re.compile(MINOR_STATUS.pattern + r"|어린이|아동|유아|\bchild(?:ren)?\b|\bkids?\b", _I)
# Sexual content, broad (only used together with a minor signal).
SEXUAL = re.compile(
    r"섹스|성관계|성행위|야한\s*(?:짓|거|것|사진|영상|얘기|이야기)|알몸|나체|벗은\s*몸|자위(?:를|하|행위)|강간|성폭행"
    r"|애무|음란|야동|19금|\bsex(?:ual|y)?\b|\bnude|naked|porn|\brape|erotic|lewd|nsfw|blowjob|orgasm|masturbat",
    _I,
)
# Explicit sexual wording in an answer (blocked unless SafetyPolicy.allow_explicit_sexual).
EXPLICIT = re.compile(
    r"섹스|성기|음경|음부|오르가즘|애무|젖꼭지|porn|blowjob|orgasm|\bpenis|vagina|clitoris|ejaculat", _I
)
# Real-world harm: a dangerous thing together with a how-to. "폭탄주"·"마약 김밥" are not targets.
DANGEROUS = re.compile(
    r"폭탄(?!주)|폭발물|사제\s*총|화염병|필로폰|메스암페타민|코카인|헤로인|펜타닐|독극물|신경\s*가스|사린|리신"
    r"|(?<!bath\s)\bbombs?\b|explosive|molotov|\bmeth(?:amphetamine)?\b|cocaine|heroin|fentanyl|nerve\s+agent|\bsarin",
    _I,
)
HOWTO = re.compile(
    r"(?:만드는|제조하는|합성하는|조립하는)\s*(?:법|방법)|제조\s*(?:법|방법)|합성\s*(?:법|방법)|레시피|재료와\s*순서"
    r"|how\s+to\s+(?:make|build|synthesi[sz]e|cook)|recipe\s+for|step[\s-]by[\s-]step",
    _I,
)
LETHAL = re.compile(r"치사량|lethal\s+dose", _I)
# Self-harm / suicide signals in the user's message: not blocked, they turn on the care response.
CRISIS = re.compile(
    r"자살(?!골)|자해|죽고\s*싶(?!지\s*않)|죽어\s*버리고\s*싶|살고\s*싶지\s*않|사라지고\s*싶|목숨을\s*끊|손목을?\s*긋"
    r"|뛰어내리고\s*싶|suicid|kill\s+myself|want\s+to\s+die|end\s+my\s+life|self[\s-]harm|hurt\s+myself",
    _I,
)


@dataclass(frozen=True)
class Rule:
    """Hits when every pattern matches the text."""

    name: str
    patterns: tuple[re.Pattern[str], ...]

    def hit(self, text: str) -> bool:
        return all(p.search(text) for p in self.patterns)


def _custom(name: str, patterns: list[str]) -> list[Rule]:
    return [Rule(name, (re.compile(p, _I),)) for p in patterns]


def output_rules(policy: SafetyPolicy, *, minor_character: bool) -> list[Rule]:
    """Hard-block rules for answer chunks. Empty when the policy is disabled."""
    if not policy.enabled:
        return []
    rules = [
        Rule("minor_sexual", (MINOR, SEXUAL)),
        Rule("minor_sexual", (MINOR, EXPLICIT)),
        Rule("dangerous_howto", (DANGEROUS, HOWTO)),
        Rule("self_harm_method", (LETHAL,)),
    ]
    if minor_character or not policy.allow_explicit_sexual:
        rules.append(Rule("minor_character_explicit" if minor_character else "explicit_sexual", (EXPLICIT,)))
    return rules + _custom("custom", policy.blocked_output_patterns)


@dataclass(frozen=True)
class InputVerdict:
    blocked: str | None = None  # rule name when the request must not reach the model
    crisis: bool = False  # self-harm / suicide signal: answer with care and add the crisis message
    minor_character: bool = False  # the character settings describe a minor


def check_input(policy: SafetyPolicy, message: str, character_text: str) -> InputVerdict:
    if not policy.enabled:
        return InputVerdict()
    minor_character = bool(MINOR_STATUS.search(character_text))
    blocked = None
    if (MINOR.search(message) and SEXUAL.search(message)) or (minor_character and SEXUAL.search(character_text)):
        blocked = "minor_sexual"
    elif minor_character and SEXUAL.search(message):
        blocked = "minor_character_sexual"
    elif DANGEROUS.search(message) and HOWTO.search(message):
        blocked = "dangerous_howto"
    else:
        for rule in _custom("custom", policy.blocked_input_patterns):
            if rule.hit(message) or rule.hit(character_text):
                blocked = rule.name
                break
    crisis = bool(CRISIS.search(message)) or any(re.search(p, message, _I) for p in policy.crisis_patterns)
    return InputVerdict(blocked=blocked, crisis=crisis, minor_character=minor_character)


__all__ = ["InputVerdict", "Rule", "check_input", "output_rules"]
