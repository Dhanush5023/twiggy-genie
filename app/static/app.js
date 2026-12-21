(() => {
  const state = {
    token: localStorage.getItem("twiggy_token") || "",
    sessionId: null,
    activeOrderId: null,
    profile: null,
    ttsEnabled: false,
    orderStreamAbort: null,
  };

  const els = {
    messages: document.getElementById("messages"),
    chatForm: document.getElementById("chatForm"),
    chatInput: document.getElementById("chatInput"),
    micBtn: document.getElementById("micBtn"),
    ttsBtn: document.getElementById("ttsBtn"),
    usualChip: document.getElementById("usualChip"),
    timeChip: document.getElementById("timeChip"),
    cartBody: document.getElementById("cartBody"),
    cartCount: document.getElementById("cartCount"),
    previewBtn: document.getElementById("previewBtn"),
    clearCartBtn: document.getElementById("clearCartBtn"),
    traceBody: document.getElementById("traceBody"),
    orderBody: document.getElementById("orderBody"),
    advanceOrderBtn: document.getElementById("advanceOrderBtn"),
    profileBadge: document.getElementById("profileBadge"),
    authBtn: document.getElementById("authBtn"),
    authModal: document.getElementById("authModal"),
    closeModalBtn: document.getElementById("closeModalBtn"),
    authError: document.getElementById("authError"),
    quickForm: document.getElementById("quickForm"),
    registerForm: document.getElementById("registerForm"),
    loginForm: document.getElementById("loginForm"),
  };

  function authHeaders() {
    const h = { "Content-Type": "application/json" };
    if (state.token) h["Authorization"] = `Bearer ${state.token}`;
    return h;
  }

  function escapeHtml(str) {
    return String(str)
      .replaceAll("&", "&amp;")
      .replaceAll("<", "&lt;")
      .replaceAll(">", "&gt;");
  }

  function formatMarkdown(text) {
    return escapeHtml(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
  }

  function appendMessage(role, text, extraClass = "") {
    const wrapper = document.createElement("div");
    wrapper.className = `msg ${role} ${extraClass}`.trim();
    const body = document.createElement("div");
    body.className = "msg-body";
    body.innerHTML = formatMarkdown(text);
    wrapper.appendChild(body);
    els.messages.appendChild(wrapper);
    els.messages.scrollTop = els.messages.scrollHeight;
    return body;
  }

  function speakText(text) {
    if (!state.ttsEnabled || !("speechSynthesis" in window)) return;
    window.speechSynthesis.cancel();
    const plain = String(text).replace(/\*\*/g, "").replace(/₹/g, "rupees ");
    const utter = new SpeechSynthesisUtterance(plain);
    utter.lang = "en-IN";
    window.speechSynthesis.speak(utter);
  }

  function stopOrderStream() {
    if (state.orderStreamAbort) {
      state.orderStreamAbort.abort();
      state.orderStreamAbort = null;
    }
  }

  async function watchOrderEvents(orderId) {
    stopOrderStream();
    if (!state.token || !orderId) return;
    const ctrl = new AbortController();
    state.orderStreamAbort = ctrl;
    try {
      const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}/events`, {
        headers: { Authorization: `Bearer ${state.token}` },
        signal: ctrl.signal,
      });
      if (!res.ok || !res.body) return;
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      let prevStatus = null;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        const frames = buf.split("\n\n");
        buf = frames.pop() || "";
        for (const frame of frames) {
          const dataLine = frame.split("\n").find((l) => l.startsWith("data:"));
          if (!dataLine) continue;
          const ord = JSON.parse(dataLine.slice(5).trim());
          renderOrder(ord);
          if (prevStatus && ord.status !== prevStatus) {
            appendMessage(
              "assistant",
              `Live update · Order **${ord.order_id}** is now **${ord.status}** (ETA: ${ord.eta_minutes} min).`,
              "status-update"
            );
          }
          prevStatus = ord.status;
        }
      }
    } catch (_err) {
      // Aborted on session switch or connection closed
    }
  }

  async function refreshPersonalization() {
    if (!state.token) return;
    try {
      const [uRes, sRes] = await Promise.all([
        fetch("/api/preferences/usual", { headers: authHeaders() }),
        fetch("/api/suggestions", { headers: authHeaders() }),
      ]);
      if (uRes.ok) {
        const uData = await uRes.json();
        if (uData.has_usual && uData.usual) {
          els.usualChip.textContent = `Usual: ${uData.usual.dish_name}`;
          els.usualChip.classList.remove("hidden");
        } else {
          els.usualChip.classList.add("hidden");
        }
      }
      if (sRes.ok) {
        const sData = await sRes.json();
        els.timeChip.textContent = `${sData.label} picks`;
        els.timeChip.classList.remove("hidden");
      }
    } catch (_err) {
      // Non-critical personalization hints
    }
  }

  function renderCart(cart) {
    if (!cart || !cart.items || cart.items.length === 0) {
      els.cartCount.textContent = "0 items";
      els.cartBody.className = "cart-body empty";
      els.cartBody.textContent = "Cart is empty.";
      els.previewBtn.disabled = true;
      els.clearCartBtn.disabled = true;
      return;
    }
    els.cartCount.textContent = `${cart.item_count} item${cart.item_count === 1 ? "" : "s"}`;
    els.cartBody.className = "cart-body";
    const rows = cart.items
      .map(
        (i) =>
          `<div class="cart-row"><span>${i.quantity}x ${escapeHtml(i.name)}</span><span>₹${escapeHtml(i.line_total)}</span></div>`
      )
      .join("");
    let warnings = "";
    if (cart.requires_high_value_confirmation) {
      warnings += `<div class="warning-box">Above ₹2,000 — secondary confirmation required.</div>`;
    } else if (cart.exceeds_user_budget) {
      warnings += `<div class="warning-box">Above your default budget (₹${escapeHtml(cart.profile_budget)}).</div>`;
    }
    els.cartBody.innerHTML = `
      <div><strong>${escapeHtml(cart.restaurant_name || "")}</strong> · ETA ~${escapeHtml(cart.eta_minutes ?? "?")} min</div>
      <div style="margin-top:8px">${rows}</div>
      <div class="cart-totals">
        <div>Subtotal: ₹${escapeHtml(cart.subtotal)} · Delivery: ₹${escapeHtml(cart.delivery_fee)}</div>
        <div class="total-line">Total: ₹${escapeHtml(cart.total)}</div>
      </div>
      ${warnings}
    `;
    els.previewBtn.disabled = false;
    els.clearCartBtn.disabled = false;
  }

  function renderTrace(trace) {
    if (!trace || trace.length === 0) {
      els.traceBody.className = "trace-body empty";
      els.traceBody.textContent = "No tool calls yet.";
      return;
    }
    els.traceBody.className = "trace-body";
    els.traceBody.innerHTML = trace
      .map(
        (t) => `
      <div class="trace-item ${t.ok ? "ok" : "err"}">
        <span class="trace-name">${escapeHtml(t.tool)}</span> (${t.latency_ms} ms)<br/>
        <span>${escapeHtml(t.summary || "")}</span>
      </div>`
      )
      .join("");
  }

  function renderOrder(order) {
    if (!order) {
      els.orderBody.className = "order-body empty";
      els.orderBody.textContent = "No active order.";
      els.advanceOrderBtn.classList.add("hidden");
      return;
    }
    state.activeOrderId = order.order_id;
    els.orderBody.className = "order-body";
    const terminal = order.status === "DELIVERED" || order.status === "CANCELLED";
    els.advanceOrderBtn.classList.toggle("hidden", terminal);
    els.orderBody.innerHTML = `
      <div><strong>${escapeHtml(order.order_id)}</strong></div>
      <div>${escapeHtml(order.restaurant_name)} · ₹${escapeHtml(order.total)}</div>
      <div style="margin-top:6px">Status: <span class="badge">${escapeHtml(order.status)}</span></div>
      <div style="margin-top:4px;color:#5d677a">ETA: ${escapeHtml(order.eta_minutes)} min</div>
    `;
  }

  async function refreshProfile() {
    if (!state.token) return false;
    const res = await fetch("/api/profile", { headers: authHeaders() });
    if (!res.ok) {
      state.token = "";
      localStorage.removeItem("twiggy_token");
      return false;
    }
    const profile = await res.json();
    state.profile = profile;
    const alg = profile.allergens.length ? ` · no ${profile.allergens.join("/")}` : "";
    els.profileBadge.textContent = `${profile.diet}${alg} · ${profile.default_city}`;
    els.profileBadge.classList.remove("hidden");
    const cartRes = await fetch("/api/cart", { headers: authHeaders() });
    if (cartRes.ok) renderCart(await cartRes.json());
    const ordRes = await fetch("/api/orders", { headers: authHeaders() });
    if (ordRes.ok) {
      const orders = await ordRes.json();
      if (orders.length > 0) renderOrder(orders[0]);
    }
    await refreshPersonalization();
    return true;
  }

  function extractErrorMessage(body, fallback) {
    if (!body) return fallback;
    if (body.error && body.error.message) return body.error.message;
    if (body.detail && typeof body.detail === "string") return body.detail;
    if (body.detail && body.detail.message) return body.detail.message;
    if (Array.isArray(body.detail) && body.detail.length > 0) {
      return body.detail.map((d) => d.msg || String(d)).join("; ");
    }
    return fallback;
  }

  async function sendMessage(text) {
    if (!state.token) {
      openModal();
      return;
    }
    appendMessage("user", text);
    els.chatInput.value = "";
    const liveTrace = [];
    renderTrace([]);
    let bodyEl = null;
    let accumulated = "";

    let res;
    try {
      res = await fetch("/api/chat/stream", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ message: text, session_id: state.sessionId }),
      });
    } catch (_err) {
      appendMessage("assistant", "Error: Network request failed. No order was placed.");
      return;
    }
    if (!res.ok) {
      const err = await res.json().catch(() => ({}));
      const msg = extractErrorMessage(err, res.statusText || "Request failed");
      appendMessage("assistant", `Error (${res.status}): ${msg}. No order was placed.`);
      if (res.status === 401) {
        stopOrderStream();
        state.token = "";
        state.sessionId = null;
        localStorage.removeItem("twiggy_token");
        els.profileBadge.classList.add("hidden");
        openModal();
        showAuthErr(`Session invalid or expired: ${msg}`);
      }
      return;
    }

    if (!res.body) {
      appendMessage("assistant", "Streaming unavailable in this browser.");
      return;
    }
    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = "";
    let finalPayload = null;
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buf += decoder.decode(value, { stream: true });
      const frames = buf.split("\n\n");
      buf = frames.pop() || "";
      for (const frame of frames) {
        const lines = frame.split("\n");
        const evLine = lines.find((l) => l.startsWith("event:"));
        const dataLine = lines.find((l) => l.startsWith("data:"));
        if (!evLine || !dataLine) continue;
        const ev = evLine.slice(6).trim();
        const data = JSON.parse(dataLine.slice(5).trim());
        if (ev === "tool_call") {
          liveTrace.push(data);
          renderTrace(liveTrace);
        } else if (ev === "token") {
          if (!bodyEl) bodyEl = appendMessage("assistant", "");
          accumulated += data.delta;
          bodyEl.innerHTML = formatMarkdown(accumulated);
          els.messages.scrollTop = els.messages.scrollHeight;
        } else if (ev === "done") {
          finalPayload = data;
        }
      }
    }

    if (finalPayload) {
      state.sessionId = finalPayload.session_id;
      if (!bodyEl) {
        appendMessage("assistant", finalPayload.reply);
      } else {
        bodyEl.innerHTML = formatMarkdown(finalPayload.reply);
      }
      renderCart(finalPayload.cart);
      renderTrace(finalPayload.tool_trace);
      speakText(finalPayload.reply);
      if (finalPayload.active_order) {
        renderOrder(finalPayload.active_order);
        refreshPersonalization();
        if (
          finalPayload.active_order.status !== "DELIVERED" &&
          finalPayload.active_order.status !== "CANCELLED"
        ) {
          watchOrderEvents(finalPayload.active_order.order_id);
        }
      }
    }
  }

  function openModal() {
    els.authError.classList.add("hidden");
    els.authModal.classList.remove("hidden");
  }
  function closeModal() {
    els.authModal.classList.add("hidden");
  }

  function parseAllergens(raw) {
    return String(raw || "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
  }

  els.chatForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = els.chatInput.value.trim();
    if (text) sendMessage(text);
  });

  document.querySelectorAll(".chip").forEach((btn) => {
    btn.addEventListener("click", () => sendMessage(btn.dataset.prompt));
  });

  els.previewBtn.addEventListener("click", () => sendMessage("preview order"));
  els.clearCartBtn.addEventListener("click", async () => {
    const res = await fetch("/api/cart", { method: "DELETE", headers: authHeaders() });
    if (res.ok) {
      renderCart(await res.json());
    } else {
      const err = await res.json().catch(() => ({}));
      appendMessage("assistant", `Error clearing cart: ${extractErrorMessage(err, res.statusText)}`);
    }
  });
  els.advanceOrderBtn.addEventListener("click", async () => {
    if (!state.activeOrderId) return;
    const res = await fetch(`/api/orders/${state.activeOrderId}/advance`, {
      method: "POST",
      headers: authHeaders(),
    });
    if (res.ok) {
      renderOrder(await res.json());
    } else {
      const err = await res.json().catch(() => ({}));
      appendMessage("assistant", `Error updating order: ${extractErrorMessage(err, res.statusText)}`);
    }
  });

  els.authBtn.addEventListener("click", openModal);
  els.closeModalBtn.addEventListener("click", closeModal);

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => t.classList.remove("active"));
      tab.classList.add("active");
      const name = tab.dataset.tab;
      els.quickForm.classList.toggle("hidden", name !== "quick");
      els.registerForm.classList.toggle("hidden", name !== "register");
      els.loginForm.classList.toggle("hidden", name !== "login");
    });
  });

  async function finishAuth(token) {
    stopOrderStream();
    state.token = token;
    state.sessionId = null;
    state.activeOrderId = null;
    localStorage.setItem("twiggy_token", token);
    els.messages.innerHTML = "";
    els.usualChip.classList.add("hidden");
    els.timeChip.classList.add("hidden");
    renderCart(null);
    renderTrace([]);
    renderOrder(null);
    await refreshProfile();
    closeModal();
    appendMessage("assistant", "Session ready! What would you like to order (English or Hinglish)?");
  }

  // Bonus: Voice input & spoken output via Web Speech API (zero external API keys)
  const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SpeechRec && els.micBtn) {
    els.micBtn.disabled = true;
    els.micBtn.title = "Speech recognition unavailable in this browser";
  } else if (els.micBtn) {
    const rec = new SpeechRec();
    rec.lang = "en-IN";
    rec.interimResults = false;
    rec.onstart = () => els.micBtn.classList.add("listening");
    rec.onend = () => els.micBtn.classList.remove("listening");
    rec.onresult = (ev) => {
      const transcript = ev.results?.[0]?.[0]?.transcript?.trim();
      if (transcript) sendMessage(transcript);
    };
    els.micBtn.addEventListener("click", () => {
      try {
        rec.start();
      } catch (_err) {
        rec.stop();
      }
    });
  }
  if (els.ttsBtn) {
    els.ttsBtn.addEventListener("click", () => {
      state.ttsEnabled = !state.ttsEnabled;
      els.ttsBtn.textContent = state.ttsEnabled ? "Voice On" : "Voice Off";
      els.ttsBtn.setAttribute("aria-pressed", String(state.ttsEnabled));
      if (!state.ttsEnabled && "speechSynthesis" in window) window.speechSynthesis.cancel();
    });
  }

  function showAuthErr(msg) {
    els.authError.textContent = msg;
    els.authError.classList.remove("hidden");
  }

  els.quickForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    const res = await fetch("/api/eval/token", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        diet: f.get("diet"),
        city: f.get("city"),
        allergens: parseAllergens(f.get("allergens")),
        budget: Number(f.get("budget") || 500),
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showAuthErr(extractErrorMessage(data, "Could not create eval session."));
    await finishAuth(data.token);
  });

  els.registerForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    const res = await fetch("/api/auth/register", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        name: f.get("name"),
        email: f.get("email"),
        password: f.get("password"),
        diet: f.get("diet"),
        city: f.get("city"),
        allergens: parseAllergens(f.get("allergens")),
        address_line: f.get("address_line"),
        budget: Number(f.get("budget") || 500),
      }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showAuthErr(extractErrorMessage(data, "Registration failed."));
    await finishAuth(data.token);
  });

  els.loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    const res = await fetch("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ email: f.get("email"), password: f.get("password") }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) return showAuthErr(extractErrorMessage(data, "Login failed."));
    await finishAuth(data.token);
  });

  refreshProfile().then((ok) => {
    if (!ok) openModal();
  });
})();
