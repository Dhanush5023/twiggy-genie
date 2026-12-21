"use strict";

const test = require("node:test");
const assert = require("node:assert/strict");
const UI = require("../../app/static/ui_utils.js");

test("SSE parses multiple events in a single chunk (LF & CRLF)", () => {
  const chunk =
    'event: tool_call\r\ndata: {"tool":"view_cart","ok":true}\r\n\r\n' +
    'event: token\ndata: {"delta":"Hello "}\n\n' +
    'event: done\ndata: {"reply":"Hello"}\n\n';
  const { events, rest } = UI.parseSSEChunk("", chunk);
  assert.equal(rest, "");
  assert.equal(events.length, 3);
  assert.equal(events[0].event, "tool_call");
  assert.equal(events[0].data.tool, "view_cart");
  assert.equal(events[1].event, "token");
  assert.equal(events[2].event, "done");
});

test("SSE handles an event split across multiple chunks and EOF flush", () => {
  const r1 = UI.parseSSEChunk("", 'event: token\ndata: {"del');
  assert.equal(r1.events.length, 0);
  const r2 = UI.parseSSEChunk(r1.rest, 'ta":"world"}\n\nevent: done\ndata: {"ok":true}');
  assert.equal(r2.events.length, 1);
  assert.equal(r2.events[0].data.delta, "world");
  const tail = UI.flushSSEBuffer(r2.rest);
  assert.equal(tail.length, 1);
  assert.equal(tail[0].event, "done");
  assert.equal(tail[0].data.ok, true);
});

test("SSE marks malformed JSON without throwing", () => {
  const { events } = UI.parseSSEChunk("", "event: token\ndata: {broken-json\n\n");
  assert.equal(events.length, 1);
  assert.equal(events[0].malformed, true);
  assert.equal(events[0].data, null);
});

test("redactSensitive masks tokens, passwords, and Bearer headers without altering dish IDs", () => {
  const out = UI.redactSensitive({
    dish_id: "D0001",
    authorization: "Bearer twg_secret12345678",
    note: "use twg_abcdef1234567890",
    nested: { api_key: "sk-123", password: "pw", quantity: 2 },
  });
  assert.equal(out.dish_id, "D0001");
  assert.equal(out.authorization, "[REDACTED]");
  assert.equal(out.note, "use [REDACTED]");
  assert.equal(out.nested.api_key, "[REDACTED]");
  assert.equal(out.nested.password, "[REDACTED]");
  assert.equal(out.nested.quantity, 2);
});

test("parseBoldSegments treats HTML/script payloads as plain text", () => {
  const segs = UI.parseBoldSegments('Hi **<img src=x onerror=alert(1)>** safe');
  assert.deepEqual(segs, [
    { text: "Hi ", bold: false },
    { text: "<img src=x onerror=alert(1)>", bold: true },
    { text: " safe", bold: false },
  ]);
});

test("computeBackoffMs is exponential and bounded with jitter", () => {
  assert.equal(UI.computeBackoffMs(0, 1000, 10000, () => 0), 1000);
  assert.equal(UI.computeBackoffMs(1, 1000, 10000, () => 0), 2000);
  assert.equal(UI.computeBackoffMs(10, 1000, 10000, () => 1), 10000);
});

test("validateCartQuantity enforces 1..50 integers", () => {
  assert.equal(UI.validateCartQuantity(0).ok, false);
  assert.equal(UI.validateCartQuantity(-2).ok, false);
  assert.equal(UI.validateCartQuantity(51).ok, false);
  assert.equal(UI.validateCartQuantity(1.5).ok, false);
  assert.deepEqual(UI.validateCartQuantity(2), { ok: true, value: 2 });
});

test("order lifecycle helpers reflect backend statuses", () => {
  assert.equal(UI.getStageIndex("PLACED"), 0);
  assert.equal(UI.getStageIndex("DELIVERED"), 4);
  assert.equal(UI.isCancellableStatus("PLACED"), true);
  assert.equal(UI.isCancellableStatus("PREPARING"), true);
  assert.equal(UI.isCancellableStatus("OUT_FOR_DELIVERY"), false);
  assert.equal(UI.isTerminalStatus("DELIVERED"), true);
  assert.equal(UI.isTerminalStatus("CANCELLED"), true);
  assert.equal(UI.isTerminalStatus("ACCEPTED"), false);
});

test("formatProfileBadge formats active profile accurately without secrets", () => {
  assert.equal(
    UI.formatProfileBadge({
      diet: "veg",
      allergens: ["peanut", "tree_nut"],
      default_city: "Bengaluru",
      default_budget: "500.00",
    }),
    "VEG · Peanut-free, Tree nut-free · Bengaluru · ₹500 budget"
  );
});

test("extractErrorMessage & extractErrorCode support domain and FastAPI errors", () => {
  assert.equal(
    UI.extractErrorMessage({ error: { code: "RESTAURANT_CLOSED", message: "Closed" } }),
    "Closed"
  );
  assert.equal(UI.extractErrorCode({ error: { code: "CONFIRMATION_EXPIRED" } }), "CONFIRMATION_EXPIRED");
  assert.equal(UI.extractErrorMessage({ detail: "Unauthorized" }), "Unauthorized");
});

test("boundTraceHistory keeps only the newest MAX_TRACE_TURNS entries", () => {
  const turns = Array.from({ length: 20 }, (_, i) => ({ id: i + 1 }));
  const bounded = UI.boundTraceHistory(turns, 12);
  assert.equal(bounded.length, 12);
  assert.equal(bounded[0].id, 9);
  assert.equal(bounded[11].id, 20);
});
