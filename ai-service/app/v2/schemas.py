"""BE contract v2: the values of api-ai.md (ReplyGenerator, MemoryAnalyzer, Summarizer, Usage, error names).

The BE spec defines TypeScript interfaces. The AI service runs as its own process, so the same values travel as
JSON over HTTP (api-ai.md §1 "별도 서비스로 나누게 되면 같은 값을 JSON으로 주고받는 HTTP 경로로 옮긴다"):

* field names are the spec's camelCase names, unchanged;
* every time is a Unix epoch **millisecond** number;
* the AI keeps no state between calls: everything it needs comes in the request (api-ai.md §1 범위).

Inputs ignore unknown fields so the BE can add fields without breaking the AI (tolerant reader). Outputs carry
exactly the spec's fields.

Inputs carry size limits (characters / items, the ``MAX_*`` constants below, docs/be-contract-v2.md 입력 상한) so
one request cannot blow the model context or the server's memory; the token budget is checked again per call.
"""

from __future__ import annotations

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

CONTRACT_VERSION = "2.0"

EpochMs = Annotated[int, Field(ge=0, description="Unix epoch milliseconds")]
Finite = Annotated[float, Field(allow_inf_nan=False)]

# Input limits. Characters for text, items for lists. Generous next to the token budget (≈7k tokens ≈ 10k Korean
# characters): they stop abuse and bugs; the per-call budget check decides what actually fits.
MAX_ID = 200
MAX_NAME = 100
MAX_SHORT = 200  # persona age / role, memory kind
MAX_FIELD = 4000  # one character / persona setting, first scene, one message, one previous candidate
MAX_LATEST_MESSAGE = 2000
MAX_SUMMARY = 8000
MAX_MEMORY_TEXT = 1000  # one memory / event content
MAX_RECENT_MESSAGES = 100
MAX_REPLY_MEMORIES = 50
MAX_REPLY_EVENTS = 50
MAX_PREVIOUS_CANDIDATES = 10
MAX_ANALYSIS_MESSAGES = 100
MAX_ACTIVE_MEMORIES = 200
MAX_OPEN_EVENTS = 100
MAX_SUMMARY_MESSAGES = 200
MAX_AXES = 20

Id = Annotated[str, Field(max_length=MAX_ID)]
Text = Annotated[str, Field(max_length=MAX_FIELD)]
Relationship = Annotated[dict[Annotated[str, Field(max_length=MAX_NAME)], Finite], Field(max_length=MAX_AXES)]
ReplyPurpose = Literal["REPLY", "RETRY", "REGENERATE"]
UsagePurpose = Literal["REPLY", "RETRY", "REGENERATE", "MEMORY_EXTRACTION", "SUMMARY", "EMBEDDING"]
MemoryKind = Literal["USER_FACT", "SCHEDULE", "SHARED_EVENT", "RELATIONSHIP_EVENT"]
MEMORY_KINDS: tuple[str, ...] = ("USER_FACT", "SCHEDULE", "SHARED_EVENT", "RELATIONSHIP_EVENT")
ErrorName = Literal[
    "AiTimeoutError", "AiProviderError", "AiContentBlockedError", "AiInvalidInputError", "AiUnauthorizedError"
]


class In(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class Out(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)


# ---------------------------------------------------------------- common


class Usage(Out):
    purpose: UsagePurpose
    provider: str
    model: str
    inputTokens: int = Field(ge=0)
    outputTokens: int = Field(ge=0)
    cachedInputTokens: int = Field(ge=0)


class Scope(In):
    chatRoomId: Id
    conversationCycle: Id


class SafetyNotice(Out):
    """Safety information for the BE, shown **outside** the character's bubble (banner / card). Present only when
    something applies; absent otherwise. How often to show ``message`` (e.g. at most once per N turns) is the BE's
    product decision (docs/be-contract-v2.md 안전 정책)."""

    crisis: bool = Field(False, description="the user's message carries self-harm / suicide signals")
    abuse: bool = Field(False, description="the user tells of sexual abuse or exploitation")
    blocked: bool = Field(False, description="the answer was stopped by the output rules and ends with a fallback "
                                              "sentence; done.text is what was actually sent")
    message: str | None = Field(None, description="help text to show next to the bubble (crisis / abuse); null "
                                                  "when none is configured or none applies")


class ErrorBody(Out):
    """Body of every non-2xx response, and of the ``error`` line of a reply stream."""

    error: ErrorName
    message: str = ""
    safety: SafetyNotice | None = None


# ---------------------------------------------------------------- 2. reply


class CharacterSettings(In):
    name: str = Field(min_length=1, max_length=MAX_NAME)
    introduction: Text = ""
    personality: Text = ""
    speechStyle: Text | None = None
    background: Text | None = None
    relationshipToUser: Text = ""
    additionalSettings: Text | None = None


class Persona(In):
    name: str = Field(min_length=1, max_length=MAX_NAME)
    age: str | None = Field(None, max_length=MAX_SHORT)
    role: str | None = Field(None, max_length=MAX_SHORT)
    relationshipNotes: Text | None = None
    description: Text | None = None


class RecentMessage(In):
    sequence: int
    role: Literal["SCENE", "USER", "CHARACTER"]
    content: Text


class GenerationMemory(In):
    kind: str = Field(max_length=MAX_SHORT)
    content: str = Field(max_length=MAX_MEMORY_TEXT)
    importance: int
    eventAt: EpochMs | None = None


class GenerationEvent(In):
    content: str = Field(max_length=MAX_MEMORY_TEXT)
    dueAt: EpochMs | None = None


class GenerationMaterials(In):
    relationship: Relationship = Field(default_factory=dict)
    memories: list[GenerationMemory] = Field(default_factory=list, max_length=MAX_REPLY_MEMORIES)
    unfinishedEvents: list[GenerationEvent] = Field(default_factory=list, max_length=MAX_REPLY_EVENTS)


class ReplyInput(In):
    requestId: str = Field(min_length=1, max_length=MAX_ID)
    purpose: ReplyPurpose
    character: CharacterSettings
    persona: Persona
    firstScene: Text = ""
    summary: str | None = Field(None, max_length=MAX_SUMMARY)
    recentMessages: list[RecentMessage] = Field(default_factory=list, max_length=MAX_RECENT_MESSAGES)
    latestUserMessage: str = Field(max_length=MAX_LATEST_MESSAGE)
    memory: GenerationMaterials = Field(default_factory=GenerationMaterials)
    now: EpochMs
    # Proposed addition (open question Q3): earlier candidates of the same message on REGENERATE, so the new
    # answer can differ from them. Optional; ignored when absent.
    previousCandidates: list[Text] = Field(default_factory=list, max_length=MAX_PREVIOUS_CANDIDATES)


class DeltaChunk(Out):
    type: Literal["delta"] = "delta"
    text: str


class DoneChunk(Out):
    type: Literal["done"] = "done"
    text: str = Field(description="the whole answer: exactly the concatenated delta texts sent before it. After an "
                                  "output block it holds the sent part plus the fallback sentence; the BE stores it "
                                  "as the bubble")
    usage: Usage
    safety: SafetyNotice | None = None


class ErrorChunk(Out):
    """Stream-only line: the generation failed after the HTTP response started. The TS adapter throws it."""

    type: Literal["error"] = "error"
    error: ErrorName
    message: str = ""
    safety: SafetyNotice | None = None


# ---------------------------------------------------------------- 3. memory analysis


class SourceRange(In):
    fromSequence: int
    toSequence: int


class AnalysisMessage(In):
    sequence: int
    content: Text
    # Proposed in api-ai.md §3 ("role을 더하자고 제안"). Optional until the BE sends it.
    role: Literal["USER", "CHARACTER", "SCENE"] | None = None


class AnalysisSource(In):
    sourceRange: SourceRange
    answerSelections: dict[Id, Id] = Field(default_factory=dict, max_length=MAX_ANALYSIS_MESSAGES)
    messages: list[AnalysisMessage] = Field(max_length=MAX_ANALYSIS_MESSAGES)


class ActiveMemory(In):
    id: Id
    kind: str = Field("", max_length=MAX_SHORT)
    content: str = Field("", max_length=MAX_MEMORY_TEXT)
    importance: int | None = None
    eventAt: EpochMs | None = None


class OpenEvent(In):
    id: Id
    content: str = Field("", max_length=MAX_MEMORY_TEXT)
    dueAt: EpochMs | None = None


class AnalysisMaterials(In):
    relationship: Relationship = Field(default_factory=dict)
    memories: list[ActiveMemory] = Field(default_factory=list, max_length=MAX_ACTIVE_MEMORIES)
    unfinishedEvents: list[OpenEvent] = Field(default_factory=list, max_length=MAX_OPEN_EVENTS)


class AnalysisInput(In):
    scope: Scope
    source: AnalysisSource
    materials: AnalysisMaterials = Field(default_factory=AnalysisMaterials)
    # Proposed addition (open question Q5): the time "다음 주 금요일" is relative to. Server time when absent.
    now: EpochMs | None = None


class ExistingEventRef(Out):
    kind: Literal["existing"] = "existing"
    id: str


class NewEventRef(Out):
    kind: Literal["new"] = "new"
    tempRef: str


class MemoryCandidate(Out):
    tempRef: str
    kind: MemoryKind
    content: str
    importance: int
    eventAt: EpochMs | None
    unfinishedEvent: ExistingEventRef | NewEventRef | None
    sourceSequence: int
    supersedes: list[str]


class OpenEventOp(Out):
    operation: Literal["open"] = "open"
    tempRef: str
    content: str
    dueAt: EpochMs | None
    sourceSequence: int


class CloseEventOp(Out):
    operation: Literal["resolve", "cancel"]
    id: str
    sourceSequence: int


class RelationshipDelta(Out):
    delta: dict[str, int]
    reason: str
    sourceSequence: int


class CandidateBatch(Out):
    memories: list[MemoryCandidate] = Field(default_factory=list)
    unfinishedEvents: list[OpenEventOp | CloseEventOp] = Field(default_factory=list)
    relationshipDelta: RelationshipDelta | None = None


class AnalysisResult(Out):
    candidates: CandidateBatch
    usage: Usage


# ---------------------------------------------------------------- 4. summary


class SummaryMessage(In):
    sequence: int
    role: Literal["USER", "CHARACTER", "SCENE"]
    content: Text


class SummarizeInput(In):
    scope: Scope
    previousSummary: str | None = Field(None, max_length=MAX_SUMMARY)
    messages: list[SummaryMessage] = Field(min_length=1, max_length=MAX_SUMMARY_MESSAGES)


class SummarizeResult(Out):
    summary: str
    coveredToSequence: int
    usage: Usage


def dump(model: BaseModel) -> dict[str, Any]:
    return model.model_dump(mode="json")


def dump_wire(model: ErrorBody | ErrorChunk | DeltaChunk | DoneChunk) -> dict[str, Any]:
    """Reply lines and error bodies: ``safety`` is left out when it does not apply (these models have no other
    nullable field)."""
    return model.model_dump(mode="json", exclude_none=True)
