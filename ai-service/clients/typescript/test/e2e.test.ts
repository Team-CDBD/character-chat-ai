// End-to-end against a running ai-service (mock provider is enough):
//   AI_PROVIDER=mock uvicorn app.main:app --port 8080
//   AI_E2E_BASE_URL=http://localhost:8080 AI_E2E_TOKEN=local-dev-token npm test
import assert from "node:assert/strict";
import { test } from "node:test";

import { createAiClient, type ReplyChunk, type ReplyInput } from "../src/index.js";

const baseUrl = process.env.AI_E2E_BASE_URL;
const skip = !baseUrl && "set AI_E2E_BASE_URL to run against a live ai-service";
const ai = () => createAiClient({ baseUrl: baseUrl ?? "", token: process.env.AI_E2E_TOKEN ?? "local-dev-token" });

const reply: ReplyInput = {
  requestId: "e2e-1",
  purpose: "REPLY",
  character: {
    name: "서윤", introduction: "카페 사장", personality: "무뚝뚝", speechStyle: "반말", background: null,
    relationshipToUser: "단골", additionalSettings: null,
  },
  persona: { name: "민준", age: null, role: null, relationshipNotes: null, description: null },
  firstScene: "비 오는 저녁.",
  summary: null,
  recentMessages: [{ sequence: 0, role: "SCENE", content: "비 오는 저녁." }],
  latestUserMessage: "나 다음 주 금요일에 면접 있어",
  memory: { relationship: {}, memories: [], unfinishedEvents: [] },
  now: Date.now(),
};

test("reply streams to done", { skip }, async () => {
  const chunks: ReplyChunk[] = [];
  for await (const c of ai().replyGenerator.generate(reply, new AbortController().signal)) chunks.push(c);
  const done = chunks.at(-1);
  assert.equal(done?.type, "done");
  if (done?.type !== "done") return;
  const deltas = chunks.filter((c) => c.type === "delta").map((c) => c.text).join("");
  assert.equal(deltas, done.text);
  assert.equal(done.usage.purpose, "REPLY");
});

test("abort ends with AbortError", { skip }, async () => {
  const ctrl = new AbortController();
  const it = ai().replyGenerator.generate(reply, ctrl.signal)[Symbol.asyncIterator]();
  await it.next();
  ctrl.abort();
  await assert.rejects(it.next(), { name: "AbortError" });
});

test("memory analysis and summary", { skip }, async () => {
  const { candidates, usage } = await ai().memoryAnalyzer.extract({
    scope: { chatRoomId: "room", conversationCycle: "cycle" },
    source: {
      sourceRange: { fromSequence: 1, toSequence: 2 },
      answerSelections: {},
      messages: [
        { sequence: 1, content: "나 다음 주 금요일에 면접 있어", role: "USER" },
        { sequence: 2, content: "잘 될 거야", role: "CHARACTER" },
      ],
    },
    materials: { relationship: {}, memories: [], unfinishedEvents: [] },
  });
  assert.deepEqual(Object.keys(candidates).sort(), ["memories", "relationshipDelta", "unfinishedEvents"]);
  assert.equal(usage.purpose, "MEMORY_EXTRACTION");
  const s = await ai().summarizer.summarize({
    scope: { chatRoomId: "room", conversationCycle: "cycle" },
    previousSummary: null,
    messages: [{ sequence: 1, role: "USER", content: "안녕" }],
  });
  assert.equal(s.coveredToSequence, 1);
  await assert.rejects(
    ai().summarizer.summarize({ scope: { chatRoomId: "r", conversationCycle: "c" }, previousSummary: null, messages: [] }),
    { name: "AiInvalidInputError" },
  );
});
