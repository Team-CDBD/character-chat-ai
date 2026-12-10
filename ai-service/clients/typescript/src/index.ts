// HTTP adapter: the api-ai.md interfaces backed by the ai-service contract v2 (/internal/ai/v2).
//
//   const ai = createAiClient({ baseUrl: process.env.AI_BASE_URL!, token: process.env.AI_SERVICE_TOKEN! });
//   for await (const chunk of ai.replyGenerator.generate(input, signal)) { ... }
//   const { candidates, usage } = await ai.memoryAnalyzer.extract(analysisInput);
//
// Cancel = abort the signal: the HTTP connection closes and the AI stops the model call.

import { AiProviderError, AiTimeoutError, abortError, fromBody, parseSafety } from "./errors.js";
import type {
  AnalysisInput,
  CandidateBatch,
  MemoryAnalyzer,
  ReplyChunk,
  ReplyGenerator,
  ReplyInput,
  SummarizeInput,
  SummarizeResult,
  Summarizer,
  Usage,
} from "./types.js";

export * from "./errors.js";
export * from "./types.js";

export type AiClientOptions = {
  baseUrl: string;
  token: string;
  /**
   * Deadline for memory analysis and summary calls (ms, default 60 000). Keep it above the AI's own limit for these
   * calls (AI_CONTRACT__JSON_TOTAL_TIMEOUT_SECONDS, default 55 s: slot wait + model time), so the AI answers with
   * AiTimeoutError first and stops the model. Reply deadlines come from the caller's signal.
   */
  requestTimeoutMs?: number;
  fetch?: typeof fetch;
};

export type AiClient = {
  replyGenerator: ReplyGenerator;
  /** Assignable to api-ai.md `MemoryAnalyzer`, with typed results. */
  memoryAnalyzer: {
    extract(input: AnalysisInput, options?: { signal?: AbortSignal }): Promise<{ candidates: CandidateBatch; usage: Usage }>;
  };
  /** Assignable to api-ai.md `Summarizer`. */
  summarizer: {
    summarize(input: SummarizeInput, options?: { signal?: AbortSignal }): Promise<SummarizeResult>;
  };
};

const PREFIX = "/internal/ai/v2";

export function createAiClient(options: AiClientOptions): AiClient {
  const base = options.baseUrl.replace(/\/+$/, "") + PREFIX;
  const doFetch = options.fetch ?? fetch;
  const timeoutMs = options.requestTimeoutMs ?? 60_000;

  async function post(path: string, body: unknown, signal: AbortSignal): Promise<Response> {
    let res: Response;
    try {
      res = await doFetch(base + path, {
        method: "POST",
        headers: { "content-type": "application/json", authorization: `Bearer ${options.token}` },
        body: JSON.stringify(body),
        signal,
      });
    } catch (err) {
      if (signal.aborted) throw abortError(signal);
      throw new AiProviderError(`AI service unreachable: ${(err as Error).message}`);
    }
    if (!res.ok) {
      const text = await res.text().catch(() => "");
      let parsed: unknown;
      try {
        parsed = JSON.parse(text);
      } catch {
        parsed = undefined;
      }
      throw fromBody(parsed, `AI service HTTP ${res.status}`);
    }
    return res;
  }

  async function postJson<T>(path: string, body: unknown, signal?: AbortSignal): Promise<T> {
    const deadline = AbortSignal.timeout(timeoutMs);
    const combined = signal ? AbortSignal.any([signal, deadline]) : deadline;
    try {
      const res = await post(path, body, combined);
      return (await res.json()) as T;
    } catch (err) {
      if (signal?.aborted) throw abortError(signal);
      if (deadline.aborted) throw new AiTimeoutError(`AI service did not answer within ${timeoutMs} ms`);
      throw err;
    }
  }

  const replyGenerator: ReplyGenerator = {
    async *generate(input: ReplyInput, signal: AbortSignal): AsyncIterable<ReplyChunk> {
      const res = await post("/replies", input, signal);
      if (!res.body) throw new AiProviderError("reply stream has no body");
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buffer = "";
      let finished = false;
      try {
        while (true) {
          let read: ReadableStreamReadResult<Uint8Array>;
          try {
            read = await reader.read();
          } catch (err) {
            if (signal.aborted) throw abortError(signal);
            throw new AiProviderError(`reply stream broke: ${(err as Error).message}`);
          }
          if (read.done) break;
          buffer += decoder.decode(read.value, { stream: true });
          let nl: number;
          while ((nl = buffer.indexOf("\n")) >= 0) {
            const line = buffer.slice(0, nl).trim();
            buffer = buffer.slice(nl + 1);
            if (!line) continue;
            let msg: ReplyChunk | { type: "error"; error: string; message?: string };
            try {
              msg = JSON.parse(line);
            } catch {
              throw new AiProviderError(`reply stream sent a malformed line: ${line.slice(0, 80)}`);
            }
            if (msg.type === "error") throw fromBody(msg, "reply failed");
            if (msg.type === "delta") {
              yield { type: "delta", text: msg.text };
            } else if (msg.type === "done") {
              finished = true;
              const safety = parseSafety((msg as { safety?: unknown }).safety);
              yield safety ? { type: "done", text: msg.text, usage: msg.usage, safety } : { type: "done", text: msg.text, usage: msg.usage };
              return;
            }
          }
        }
      } finally {
        // Early exit (consumer stopped, error, abort): close the connection so the AI stops generating.
        if (!finished) await reader.cancel().catch(() => undefined);
      }
      if (signal.aborted) throw abortError(signal);
      throw new AiProviderError("reply stream ended without done");
    },
  };

  return {
    replyGenerator,
    memoryAnalyzer: {
      extract: (input: AnalysisInput, opts?: { signal?: AbortSignal }) => postJson("/memory-analyses", input, opts?.signal),
    },
    summarizer: {
      summarize: (input: SummarizeInput, opts?: { signal?: AbortSignal }) => postJson("/summaries", input, opts?.signal),
    },
  };
}

// Compile-time check that the adapter satisfies the api-ai.md interfaces.
type Assert<T extends true> = T;
export type _Checks = [
  Assert<AiClient["memoryAnalyzer"] extends MemoryAnalyzer ? true : false>,
  Assert<AiClient["summarizer"] extends Summarizer ? true : false>,
];
