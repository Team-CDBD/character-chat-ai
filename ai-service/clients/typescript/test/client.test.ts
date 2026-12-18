// Adapter tests against a stub HTTP server (no Python needed). E2E against the real service: test/e2e.test.ts.
import assert from "node:assert/strict";
import { once } from "node:events";
import { createServer, type IncomingMessage, type Server, type ServerResponse } from "node:http";
import type { AddressInfo } from "node:net";
import { after, before, test } from "node:test";

import {
  AiContentBlockedError,
  AiProviderError,
  AiTimeoutError,
  createAiClient,
  type ReplyChunk,
  type ReplyInput,
} from "../src/index.js";

type Handler = (req: IncomingMessage, res: ServerResponse, body: string) => void;
let handler: Handler = () => undefined;
let server: Server;
let baseUrl = "";
let closedEarly = false;

before(async () => {
  server = createServer((req, res) => {
    let body = "";
    req.on("data", (c) => (body += c));
    req.on("end", () => handler(req, res, body));
    res.on("close", () => {
      if (!res.writableEnded) closedEarly = true;
    });
  });
  server.listen(0);
  await once(server, "listening");
  baseUrl = `http://127.0.0.1:${(server.address() as AddressInfo).port}`;
});
after(() => server.close());

const input = { requestId: "r1", purpose: "REPLY", latestUserMessage: "안녕" } as unknown as ReplyInput;
const usage = { purpose: "REPLY", provider: "mock", model: "m", inputTokens: 1, outputTokens: 2, cachedInputTokens: 0 };
const client = () => createAiClient({ baseUrl, token: "tok", requestTimeoutMs: 300 });

async function collect(it: AsyncIterable<ReplyChunk>): Promise<ReplyChunk[]> {
  const out: ReplyChunk[] = [];
  for await (const c of it) out.push(c);
  return out;
}

test("streams delta then done, sends the token and the input", async () => {
  let seen: { auth?: string; body?: string; path?: string } = {};
  handler = (req, res, body) => {
    seen = { auth: req.headers.authorization, body, path: req.url };
    res.writeHead(200, { "content-type": "application/x-ndjson" });
    res.write(JSON.stringify({ type: "delta", text: "안" }) + "\n" + JSON.stringify({ type: "delta", text: "녕" }));
    res.end("\n" + JSON.stringify({ type: "done", text: "안녕", usage }) + "\n");
  };
  const chunks = await collect(client().replyGenerator.generate(input, new AbortController().signal));
  assert.deepEqual(chunks, [
    { type: "delta", text: "안" },
    { type: "delta", text: "녕" },
    { type: "done", text: "안녕", usage },
  ]);
  assert.equal(seen.auth, "Bearer tok");
  assert.equal(seen.path, "/internal/ai/v2/replies");
  assert.equal(JSON.parse(seen.body ?? "{}").requestId, "r1");
});

test("error line becomes a named error", async () => {
  handler = (_req, res) => {
    res.writeHead(200);
    res.end(JSON.stringify({ type: "delta", text: "a" }) + "\n" + JSON.stringify({ type: "error", error: "AiTimeoutError", message: "slow" }) + "\n");
  };
  await assert.rejects(collect(client().replyGenerator.generate(input, new AbortController().signal)), {
    name: "AiTimeoutError",
    message: "slow",
  });
});

test("stream without done is a provider error", async () => {
  handler = (_req, res) => {
    res.writeHead(200);
    res.end(JSON.stringify({ type: "delta", text: "a" }) + "\n");
  };
  await assert.rejects(collect(client().replyGenerator.generate(input, new AbortController().signal)), {
    name: "AiProviderError",
  });
});

test("HTTP error body maps to its name", async () => {
  handler = (_req, res) => {
    res.writeHead(502, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "AiContentBlockedError", message: "blocked" }));
  };
  await assert.rejects(collect(client().replyGenerator.generate(input, new AbortController().signal)), {
    name: "AiContentBlockedError",
  });
  await assert.rejects(client().memoryAnalyzer.extract({} as never), { name: "AiContentBlockedError" });
});

test("abort mid-stream throws AbortError and closes the connection", async () => {
  closedEarly = false;
  handler = (_req, res) => {
    res.writeHead(200);
    res.write(JSON.stringify({ type: "delta", text: "a" }) + "\n");
    // never ends on its own
  };
  const ctrl = new AbortController();
  const it = client().replyGenerator.generate(input, ctrl.signal)[Symbol.asyncIterator]();
  assert.deepEqual((await it.next()).value, { type: "delta", text: "a" });
  const pending = it.next();
  ctrl.abort();
  await assert.rejects(pending, { name: "AbortError" });
  await new Promise((r) => setTimeout(r, 50));
  assert.equal(closedEarly, true);
});

test("memory analysis and summary post JSON; slow calls time out", async () => {
  handler = (req, res, body) => {
    res.writeHead(200, { "content-type": "application/json" });
    res.end(JSON.stringify({ path: req.url, echo: JSON.parse(body) }));
  };
  const r = (await client().memoryAnalyzer.extract({ scope: { chatRoomId: "c" } } as never)) as unknown as { path: string };
  assert.equal(r.path, "/internal/ai/v2/memory-analyses");
  const s = (await client().summarizer.summarize({} as never)) as unknown as { path: string };
  assert.equal(s.path, "/internal/ai/v2/summaries");

  handler = () => undefined; // never answers
  await assert.rejects(client().summarizer.summarize({} as never), { name: "AiTimeoutError" });
});

test("unreachable service is a provider error", async () => {
  const c = createAiClient({ baseUrl: "http://127.0.0.1:1", token: "t" });
  await assert.rejects(c.memoryAnalyzer.extract({} as never), { name: "AiProviderError" });
});

test("a malformed stream line is an AiProviderError, not a SyntaxError", async () => {
  handler = (_req, res) => {
    res.writeHead(200, { "content-type": "application/x-ndjson" });
    res.end('{"type":"delta","text":"안"}\nnot-json\n');
  };
  await assert.rejects(collect(client().replyGenerator.generate(input, new AbortController().signal)), {
    name: "AiProviderError",
  });
});

test("done and error lines carry the safety notice; absent when nothing applies", async () => {
  const notice = { crisis: true, abuse: false, blocked: false, message: "109" };
  handler = (_req, res) => {
    res.writeHead(200, { "content-type": "application/x-ndjson" });
    res.write(JSON.stringify({ type: "delta", text: "괜찮아?" }) + "\n");
    res.end(JSON.stringify({ type: "done", text: "괜찮아?", usage, safety: notice }) + "\n");
  };
  const chunks = await collect(client().replyGenerator.generate(input, new AbortController().signal));
  assert.deepEqual(chunks.at(-1), { type: "done", text: "괜찮아?", usage, safety: notice });

  handler = (_req, res) => {
    res.writeHead(422, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "AiContentBlockedError", message: "blocked", safety: notice }));
  };
  await assert.rejects(collect(client().replyGenerator.generate(input, new AbortController().signal)), (err: unknown) => {
    assert.ok(err instanceof AiContentBlockedError);
    assert.deepEqual(err.safety, notice);
    return true;
  });

  handler = (_req, res) => {
    res.writeHead(200, { "content-type": "application/x-ndjson" });
    res.end(JSON.stringify({ type: "error", error: "AiTimeoutError", message: "late", safety: notice }) + "\n");
  };
  await assert.rejects(collect(client().replyGenerator.generate(input, new AbortController().signal)), (err: unknown) => {
    assert.ok(err instanceof AiTimeoutError);
    assert.equal(err.safety?.crisis, true);
    return true;
  });

  handler = (_req, res) => {
    res.writeHead(502, { "content-type": "application/json" });
    res.end(JSON.stringify({ error: "AiProviderError", message: "down" }));
  };
  await assert.rejects(collect(client().replyGenerator.generate(input, new AbortController().signal)), (err: unknown) => {
    assert.ok(err instanceof AiProviderError);
    assert.equal(err.safety, undefined);
    return true;
  });
});
