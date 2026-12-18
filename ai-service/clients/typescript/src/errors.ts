// Error names of api-ai.md §6. The BE tells errors apart by `error.name`.

import type { SafetyNotice } from "./types.js";

export class AiError extends Error {
  /**
   * Safety notice from the error body / stream error line (e.g. a blocked self-harm method request still carries
   * the crisis help message). Show it outside the bubble like `done.safety`. Undefined when none applies.
   */
  safety?: SafetyNotice;

  constructor(message = "", safety?: SafetyNotice) {
    super(message);
    this.name = new.target.name;
    if (safety !== undefined) this.safety = safety;
  }
}

/** Model did not answer within the deadline. */
export class AiTimeoutError extends AiError {}
/** Provider failure, rate limit, malformed or empty answer, open circuit, network failure to the AI service. */
export class AiProviderError extends AiError {}
/** Provider refused under its safety policy. */
export class AiContentBlockedError extends AiError {}
/** The AI service rejected the input (proposed name, not in api-ai.md §6 yet). A BE bug, not worth retrying. */
export class AiInvalidInputError extends AiError {}
/** Service token missing or wrong (proposed name). A deployment error. */
export class AiUnauthorizedError extends AiError {}

const BY_NAME: Record<string, new (message?: string, safety?: SafetyNotice) => AiError> = {
  AiTimeoutError,
  AiProviderError,
  AiContentBlockedError,
  AiInvalidInputError,
  AiUnauthorizedError,
};

/** `safety` of a body or line, if it is a well-formed notice. */
export function parseSafety(value: unknown): SafetyNotice | undefined {
  if (value === null || typeof value !== "object") return undefined;
  const v = value as Record<string, unknown>;
  const notice: SafetyNotice = { crisis: v.crisis === true, abuse: v.abuse === true, blocked: v.blocked === true };
  if (typeof v.message === "string") notice.message = v.message;
  return notice;
}

export function fromBody(body: unknown, fallback: string): AiError {
  const b = (body ?? {}) as { error?: unknown; message?: unknown; safety?: unknown };
  const message = typeof b.message === "string" && b.message ? b.message : fallback;
  const Ctor = typeof b.error === "string" ? BY_NAME[b.error] : undefined;
  return new (Ctor ?? AiProviderError)(message, parseSafety(b.safety));
}

/** `AbortError` as fetch throws it. Used when the BE's signal fired. */
export function abortError(signal: AbortSignal): Error {
  const reason = signal.reason;
  if (reason instanceof Error && reason.name === "AbortError") return reason;
  const err = new Error(typeof reason === "string" ? reason : "The operation was aborted");
  err.name = "AbortError";
  return err;
}
