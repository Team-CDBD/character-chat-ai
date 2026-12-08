"""Output Policy (plan §05).

Text is buffered to a sentence boundary and checked *before* it is sent. The role-break / speech-style
checks only produce metrics flags. Hard safety rules (``rules``, built by app/knowledge/safety.py for the v2
reply path) block: the chunk is never sent and :class:`PolicyBlocked` stops the stream.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Protocol

_SENTENCE_END = re.compile(r"([.!?。…~]+[\"'”’)]?\s+|\n)")
_ROLE_BREAK = re.compile(r"(저는\s*AI|나는\s*AI|AI\s*(로서|라서|이기\s*때문)|언어\s*모델|인공지능\s*(이라|으로서))")
_HONORIFIC_ENDING = re.compile(r"(습니다|습니까|세요|에요|예요|해요|이요)[.!?]*$")
MAX_BUFFER_CHARS = 80


@dataclass
class PolicyVerdict:
    blocked: bool = False
    flags: set[str] = field(default_factory=set)


class BlockRule(Protocol):
    name: str

    def hit(self, text: str) -> bool: ...


class ChunkPolicy:
    def __init__(self, *, expects_banmal: bool, rules: Sequence[BlockRule] = ()) -> None:
        self.expects_banmal = expects_banmal
        self.rules = tuple(rules)
        self.buffer = ""
        self.flags: set[str] = set()
        self.emitted_any = False

    def _check(self, text: str) -> PolicyVerdict:
        verdict = PolicyVerdict()
        for rule in self.rules:
            if rule.hit(text):
                verdict.blocked = True
                verdict.flags.add(f"BLOCKED_{rule.name.upper()}")
                break
        if _ROLE_BREAK.search(text):
            verdict.flags.add("ROLE_BREAK")
        if self.expects_banmal:
            for sentence in re.split(r"(?<=[.!?\n])\s*", text):
                if _HONORIFIC_ENDING.search(sentence.strip()):
                    verdict.flags.add("SPEECH_STYLE_HONORIFIC")
                    break
        self.flags |= verdict.flags
        return verdict

    def feed(self, delta: str) -> list[str]:
        """Return the chunks that passed the check and may be emitted now."""
        self.buffer += delta
        ready: list[str] = []
        while True:
            m = _SENTENCE_END.search(self.buffer)
            if m is None:
                if len(self.buffer) >= MAX_BUFFER_CHARS:
                    ready.append(self.buffer)
                    self.buffer = ""
                break
            ready.append(self.buffer[: m.end()])
            self.buffer = self.buffer[m.end() :]
        passed: list[str] = []
        for chunk in ready:
            self._gate(chunk)
            passed.append(chunk)
        self.emitted_any = self.emitted_any or bool(passed)
        return passed

    def _gate(self, chunk: str) -> None:
        verdict = self._check(chunk)
        if verdict.blocked:
            raise PolicyBlocked("chunk blocked: " + ", ".join(sorted(f for f in verdict.flags if f.startswith("BLOCKED_"))))

    def flush(self, *, drop_partial: bool = False) -> list[str]:
        """Release what is left. ``drop_partial``: the answer was cut at the output limit, so an unfinished last
        sentence is dropped (kept when it is the whole answer)."""
        if not self.buffer:
            return []
        chunk, self.buffer = self.buffer, ""
        if drop_partial and self.emitted_any and not _SENTENCE_END.search(chunk + " "):
            self.flags.add("TRUNCATED_TAIL_DROPPED")
            return []
        self._gate(chunk)
        return [chunk]

    def check_final(self, text: str) -> PolicyVerdict:
        verdict = self._check(text)
        if not text.strip():
            verdict.blocked = True
            verdict.flags.add("EMPTY")
        return verdict


class PolicyBlocked(Exception):
    pass


def expects_banmal(speech_style: str) -> bool:
    return "반말" in speech_style and "존댓말" not in speech_style.replace("반말", "")
