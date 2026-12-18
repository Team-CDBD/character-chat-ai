"""Output Policy (plan §05).

Text is buffered to a sentence boundary and checked *before* it is sent. The role-break / speech-style
checks only produce metrics flags. Hard safety rules (``rules``, built by app/knowledge/safety.py for the v2
reply path) block: the chunk is never sent and :class:`PolicyBlocked` stops the stream (the v2 reply then ends
with a neutral fallback sentence). Rules see the chunk together with the previous released chunk, so a signal in
one sentence and its pair in the next still hit.

A sentence longer than ``max_buffer_chars`` is released early, cut at its last whitespace (never mid-word); the
rest stays buffered.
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
# Hold limit when the answer may be cut at the output-token limit (v2 replies): a longer unfinished sentence stays
# buffered and can be dropped whole instead of ending the answer mid-sentence.
TRUNCATION_BUFFER_CHARS = 300


@dataclass
class PolicyVerdict:
    blocked: bool = False
    flags: set[str] = field(default_factory=set)


class BlockRule(Protocol):
    name: str

    def hit(self, text: str) -> bool: ...


class ChunkPolicy:
    def __init__(
        self, *, expects_banmal: bool, rules: Sequence[BlockRule] = (), max_buffer_chars: int = MAX_BUFFER_CHARS
    ) -> None:
        self.expects_banmal = expects_banmal
        self.rules = tuple(rules)
        self.max_buffer_chars = max(1, max_buffer_chars)
        self.buffer = ""
        self.previous = ""  # last released chunk: rules see it together with the next one
        self.flags: set[str] = set()
        self.emitted_any = False

    def _check(self, text: str, *, window: str | None = None) -> PolicyVerdict:
        verdict = PolicyVerdict()
        scan = text if window is None else window
        for rule in self.rules:
            if rule.hit(scan):
                if getattr(rule, "action", "block") != "block":
                    verdict.flags.add(f"RULE_{rule.name.upper()}")
                    continue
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
                while len(self.buffer) >= self.max_buffer_chars:
                    # last whitespace within the limit; a single over-long word goes out whole up to its end
                    cut = max(self.buffer.rfind(" ", 0, self.max_buffer_chars),
                              self.buffer.rfind("\t", 0, self.max_buffer_chars)) + 1
                    if cut <= 0:
                        space = self.buffer.find(" ", self.max_buffer_chars)
                        cut = space + 1 if space >= 0 else len(self.buffer)
                    ready.append(self.buffer[:cut])
                    self.buffer = self.buffer[cut:]
                    if not self.buffer.strip():
                        break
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
        verdict = self._check(chunk, window=self.previous + chunk)
        if verdict.blocked:
            raise PolicyBlocked("chunk blocked: " + ", ".join(sorted(f for f in verdict.flags if f.startswith("BLOCKED_"))))
        self.previous = chunk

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
