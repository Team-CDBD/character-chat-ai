// Error names of api-ai.md §6. The BE tells errors apart by `error.name`.

export class AiError extends Error {
  constructor(message = "") {
    super(message);
    this.name = new.target.name;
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

const BY_NAME: Record<string, new (message?: string) => AiError> = {
  AiTimeoutError,
  AiProviderError,
  AiContentBlockedError,
  AiInvalidInputError,
  AiUnauthorizedError,
};

export function fromBody(body: unknown, fallback: string): AiError {
  const b = (body ?? {}) as { error?: unknown; message?: unknown };
  const message = typeof b.message === "string" && b.message ? b.message : fallback;
  const Ctor = typeof b.error === "string" ? BY_NAME[b.error] : undefined;
  return new (Ctor ?? AiProviderError)(message);
}

/** `AbortError` as fetch throws it. Used when the BE's signal fired. */
export function abortError(signal: AbortSignal): Error {
  const reason = signal.reason;
  if (reason instanceof Error && reason.name === "AbortError") return reason;
  const err = new Error(typeof reason === "string" ? reason : "The operation was aborted");
  err.name = "AbortError";
  return err;
}
