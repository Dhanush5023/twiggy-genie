/* Pure, zero-dependency helpers shared by app.js (browser) and node --test (unit tests). */
(function (root, factory) {
  const api = factory();
  if (typeof module === "object" && module.exports) {
    module.exports = api;
  }
  if (root) {
    root.TwiggyUI = api;
  }
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  const ORDER_STAGES = Object.freeze([
    { key: "PLACED", label: "Placed" },
    { key: "ACCEPTED", label: "Accepted" },
    { key: "PREPARING", label: "Preparing" },
    { key: "OUT_FOR_DELIVERY", label: "Out for delivery" },
    { key: "DELIVERED", label: "Delivered" },
  ]);

  const CANCELLABLE_STATUSES = Object.freeze(["PLACED", "ACCEPTED", "PREPARING"]);
  const TERMINAL_STATUSES = Object.freeze(["DELIVERED", "CANCELLED"]);
  const MAX_CART_QTY = 50;
  const MAX_TRACE_TURNS = 12;

  const SENSITIVE_KEY_RE = /(authorization|cookie|password|passwd|secret|api[_-]?key|token)/i;
  const SENSITIVE_VALUE_RE = /(Bearer\s+[A-Za-z0-9._-]+|\btwg_[A-Za-z0-9_-]{8,})/gi;

  function parseSingleSSEBlock(block) {
    if (!block) return null;
    const lines = block.split("\n");
    let eventName = "message";
    const dataLines = [];
    for (const rawLine of lines) {
      if (!rawLine || rawLine.startsWith(":")) continue;
      const colonIdx = rawLine.indexOf(":");
      const field = colonIdx === -1 ? rawLine : rawLine.slice(0, colonIdx);
      let value = colonIdx === -1 ? "" : rawLine.slice(colonIdx + 1);
      if (value.startsWith(" ")) value = value.slice(1);
      if (field === "event") {
        eventName = value.trim() || "message";
      } else if (field === "data") {
        dataLines.push(value);
      }
    }
    if (dataLines.length === 0) return null;
    const rawData = dataLines.join("\n");
    try {
      return { event: eventName, data: JSON.parse(rawData), raw: rawData, malformed: false };
    } catch (_err) {
      return { event: eventName, data: null, raw: rawData, malformed: true };
    }
  }

  function parseSSEChunk(prevBuffer, chunkText) {
    const normalized = (String(prevBuffer || "") + String(chunkText || ""))
      .replaceAll("\r\n", "\n")
      .replaceAll("\r", "\n");
    const blocks = normalized.split("\n\n");
    const rest = blocks.pop() || "";
    const events = [];
    for (const block of blocks) {
      const parsed = parseSingleSSEBlock(block);
      if (parsed) events.push(parsed);
    }
    return { events, rest };
  }

  function flushSSEBuffer(buffer) {
    const cleaned = String(buffer || "")
      .replaceAll("\r\n", "\n")
      .replaceAll("\r", "\n")
      .trim();
    if (!cleaned) return [];
    const parsed = parseSingleSSEBlock(cleaned);
    return parsed ? [parsed] : [];
  }

  function redactSensitive(value, depth = 0) {
    if (depth > 5) return "[Truncated]";
    if (value === null || value === undefined) return value;
    if (typeof value === "string") {
      return value.replace(SENSITIVE_VALUE_RE, "[REDACTED]");
    }
    if (typeof value !== "object") return value;
    if (Array.isArray(value)) {
      return value.slice(0, 20).map((item) => redactSensitive(item, depth + 1));
    }
    const out = {};
    for (const key of Object.keys(value)) {
      if (SENSITIVE_KEY_RE.test(key)) {
        out[key] = "[REDACTED]";
      } else {
        out[key] = redactSensitive(value[key], depth + 1);
      }
    }
    return out;
  }

  function parseBoldSegments(text) {
    const src = String(text ?? "");
    const segments = [];
    const re = /\*\*([^*\n]+?)\*\*/g;
    let last = 0;
    let match;
    while ((match = re.exec(src)) !== null) {
      if (match.index > last) {
        segments.push({ text: src.slice(last, match.index), bold: false });
      }
      segments.push({ text: match[1], bold: true });
      last = re.lastIndex;
    }
    if (last < src.length) {
      segments.push({ text: src.slice(last), bold: false });
    }
    return segments;
  }

  function computeBackoffMs(attempt, baseMs = 1500, maxMs = 15000, rand = Math.random) {
    const exp = Math.min(maxMs, baseMs * Math.pow(2, Math.max(0, attempt)));
    const jitter = Math.floor(rand() * Math.min(1000, Math.round(exp * 0.25)));
    return Math.min(maxMs, exp + jitter);
  }

  function isTerminalStatus(status) {
    return TERMINAL_STATUSES.includes(String(status || "").toUpperCase());
  }

  function isCancellableStatus(status) {
    return CANCELLABLE_STATUSES.includes(String(status || "").toUpperCase());
  }

  function getStageIndex(status) {
    const upper = String(status || "").toUpperCase();
    return ORDER_STAGES.findIndex((s) => s.key === upper);
  }

  function validateCartQuantity(qty) {
    const n = Number(qty);
    if (!Number.isInteger(n)) {
      return { ok: false, reason: "Quantity must be a whole number." };
    }
    if (n < 1) {
      return { ok: false, reason: "Quantity must be at least 1 (use Remove to delete)." };
    }
    if (n > MAX_CART_QTY) {
      return { ok: false, reason: `Maximum quantity per item is ${MAX_CART_QTY}.` };
    }
    return { ok: true, value: n };
  }

  function extractErrorMessage(body, fallback) {
    if (!body) return fallback || "Request failed";
    if (body.error && typeof body.error.message === "string") return body.error.message;
    if (typeof body.detail === "string") return body.detail;
    if (body.detail && typeof body.detail.message === "string") return body.detail.message;
    if (Array.isArray(body.detail) && body.detail.length > 0) {
      return body.detail.map((d) => (d && d.msg ? d.msg : String(d))).join("; ");
    }
    return fallback || "Request failed";
  }

  function extractErrorCode(body) {
    if (!body) return null;
    if (body.error && typeof body.error.code === "string") return body.error.code;
    if (body.detail && typeof body.detail.code === "string") return body.detail.code;
    return null;
  }

  function titleCaseWord(word) {
    const cleaned = String(word || "").replaceAll("_", " ").trim();
    if (!cleaned) return "";
    return cleaned.charAt(0).toUpperCase() + cleaned.slice(1).toLowerCase();
  }

  function formatProfileBadge(profile) {
    if (!profile) return "";
    const parts = [];
    if (profile.diet) parts.push(String(profile.diet).toUpperCase());
    if (Array.isArray(profile.allergens) && profile.allergens.length > 0) {
      parts.push(profile.allergens.map((a) => `${titleCaseWord(a)}-free`).join(", "));
    }
    if (profile.default_city) parts.push(String(profile.default_city));
    if (profile.default_budget !== null && profile.default_budget !== undefined) {
      const num = Number(profile.default_budget);
      const formatted = Number.isFinite(num)
        ? Number.isInteger(num)
          ? String(num)
          : num.toFixed(2)
        : String(profile.default_budget);
      parts.push(`₹${formatted} budget`);
    }
    return parts.join(" · ");
  }

  function formatAllergenLabel(raw) {
    return titleCaseWord(raw);
  }

  function formatDietLabel(vegType) {
    const val = String(vegType || "").toLowerCase();
    if (val === "veg") return "VEG";
    if (val === "nonveg") return "NON-VEG";
    if (val === "egg") return "EGG";
    return "";
  }

  function boundTraceHistory(turns, maxTurns = MAX_TRACE_TURNS) {
    if (!Array.isArray(turns)) return [];
    if (turns.length <= maxTurns) return turns;
    return turns.slice(turns.length - maxTurns);
  }

  return {
    ORDER_STAGES,
    CANCELLABLE_STATUSES,
    TERMINAL_STATUSES,
    MAX_CART_QTY,
    MAX_TRACE_TURNS,
    parseSSEChunk,
    flushSSEBuffer,
    redactSensitive,
    parseBoldSegments,
    computeBackoffMs,
    isTerminalStatus,
    isCancellableStatus,
    getStageIndex,
    validateCartQuantity,
    extractErrorMessage,
    extractErrorCode,
    formatProfileBadge,
    formatAllergenLabel,
    formatDietLabel,
    boundTraceHistory,
  };
});
