(() => {
  const state = {
    token: localStorage.getItem("twiggy_token") || "",
    sessionId: null,
    activeOrderId: null,
    profile: null,
  };

  const els = {
    messages: document.getElementById("messages"),
    chatForm: document.getElementById("chatForm"),
    chatInput: document.getElementById("chatInput"),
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

  function appendMessage(role, text) {
    const wrapper = document.createElement("div");
    wrapper.className = `msg ${role}`;
    const body = document.createElement("div");
    body.className = "msg-body";
    body.innerHTML = escapeHtml(text).replace(/\*\*(.+?)\*\*/g, "<strong>$1</strong>");
    wrapper.appendChild(body);
    els.messages.appendChild(wrapper);
    els.messages.scrollTop = els.messages.scrollHeight;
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
    let res;
    try {
      res = await fetch("/api/chat", {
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
        state.token = "";
        state.sessionId = null;
        localStorage.removeItem("twiggy_token");
        els.profileBadge.classList.add("hidden");
        openModal();
        showAuthErr(`Session invalid or expired: ${msg}`);
      }
      return;
    }
    const data = await res.json();
    state.sessionId = data.session_id;
    appendMessage("assistant", data.reply);
    renderCart(data.cart);
    renderTrace(data.tool_trace);
    if (data.active_order) {
      renderOrder(data.active_order);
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
    state.token = token;
    state.sessionId = null;
    state.activeOrderId = null;
    localStorage.setItem("twiggy_token", token);
    els.messages.innerHTML = "";
    renderCart(null);
    renderTrace([]);
    renderOrder(null);
    await refreshProfile();
    closeModal();
    appendMessage("assistant", "Session ready! What would you like to order?");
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
