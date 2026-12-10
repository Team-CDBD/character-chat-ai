// Types of api-ai.md (AI 연동 계약), unchanged field names. Times are Unix epoch milliseconds.

export type Usage = {
  purpose: "REPLY" | "RETRY" | "REGENERATE" | "MEMORY_EXTRACTION" | "SUMMARY" | "EMBEDDING";
  provider: string;
  model: string;
  inputTokens: number;
  outputTokens: number;
  cachedInputTokens: number;
};

// ---------------------------------------------------------------- 2. reply

export type ReplyInput = {
  requestId: string;
  purpose: "REPLY" | "RETRY" | "REGENERATE";
  character: {
    name: string;
    introduction: string;
    personality: string;
    speechStyle: string | null;
    background: string | null;
    relationshipToUser: string;
    additionalSettings: string | null;
  };
  persona: {
    name: string;
    age: string | null;
    role: string | null;
    relationshipNotes: string | null;
    description: string | null;
  };
  firstScene: string;
  summary: string | null;
  recentMessages: { sequence: number; role: "SCENE" | "USER" | "CHARACTER"; content: string }[];
  latestUserMessage: string;
  memory: {
    relationship: Record<string, number>;
    memories: { kind: string; content: string; importance: number; eventAt: number | null }[];
    unfinishedEvents: { content: string; dueAt: number | null }[];
  };
  now: number;
  /** Proposed (not in api-ai.md yet): earlier candidates of the same message, used on REGENERATE. */
  previousCandidates?: string[];
};

/**
 * Safety notice (contract v2 addition). Show `message` as a banner / card **outside** the character's bubble; it is
 * never part of the character's text. How often to show it (e.g. at most once per N turns) is the BE's decision.
 * Present on `done`, on AiError (`error.safety`) and on 422 bodies only when something applies.
 */
export type SafetyNotice = {
  /** The user's message carries self-harm / suicide signals. */
  crisis: boolean;
  /** The user tells of sexual abuse or exploitation. */
  abuse: boolean;
  /** The output rules stopped the answer; it ends with a neutral fallback sentence. Store `done.text` as the bubble. */
  blocked: boolean;
  /** Help text (hotlines) to show next to the bubble; absent when none is configured. */
  message?: string | null;
};

export type ReplyChunk =
  | { type: "delta"; text: string }
  /** `text` is exactly the concatenated delta texts (after an output block: sent part + fallback sentence). */
  | { type: "done"; text: string; usage: Usage; safety?: SafetyNotice };

export interface ReplyGenerator {
  generate(input: ReplyInput, signal: AbortSignal): AsyncIterable<ReplyChunk>;
}

// ---------------------------------------------------------------- 3. memory analysis

export type Memory = {
  id: string;
  kind: string;
  content: string;
  importance: number;
  eventAt: number | null;
  [key: string]: unknown;
};

export type UnfinishedEvent = { id: string; content: string; dueAt: number | null; [key: string]: unknown };

export type AnalysisInput = {
  scope: { chatRoomId: string; conversationCycle: string };
  source: {
    sourceRange: { fromSequence: number; toSequence: number };
    answerSelections: Record<string, string>;
    /** `role` is the api-ai.md §3 proposal; send it once the BE has it. */
    messages: { sequence: number; content: string; role?: "USER" | "CHARACTER" | "SCENE" }[];
  };
  materials: {
    relationship: Record<string, number>;
    memories: Memory[];
    unfinishedEvents: UnfinishedEvent[];
  };
  /** Proposed: the time relative dates are resolved against. The AI uses its clock when absent. */
  now?: number;
};

export type MemoryCandidate = {
  tempRef: string;
  kind: "USER_FACT" | "SCHEDULE" | "SHARED_EVENT" | "RELATIONSHIP_EVENT";
  content: string;
  importance: number;
  eventAt: number | null;
  unfinishedEvent: null | { kind: "existing"; id: string } | { kind: "new"; tempRef: string };
  sourceSequence: number;
  supersedes: string[];
};

export type UnfinishedEventOperation =
  | { operation: "open"; tempRef: string; content: string; dueAt: number | null; sourceSequence: number }
  | { operation: "resolve" | "cancel"; id: string; sourceSequence: number };

export type CandidateBatch = {
  memories: MemoryCandidate[];
  unfinishedEvents: UnfinishedEventOperation[];
  relationshipDelta: { delta: Record<string, number>; reason: string; sourceSequence: number } | null;
};

export interface MemoryAnalyzer {
  extract(input: AnalysisInput): Promise<{ candidates: unknown; usage: unknown }>;
}

// ---------------------------------------------------------------- 4. summary

export type SummarizeInput = {
  scope: { chatRoomId: string; conversationCycle: string };
  previousSummary: string | null;
  messages: { sequence: number; role: "USER" | "CHARACTER"; content: string }[];
};

export type SummarizeResult = { summary: string; coveredToSequence: number; usage: Usage };

export interface Summarizer {
  summarize(input: SummarizeInput): Promise<SummarizeResult>;
}
