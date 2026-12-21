(() => {
  "use strict";

  const UI = window.TwiggyUI;

  const state = {
    token: localStorage.getItem("twiggy_token") || "",
    sessionId: null,
    activeOrder: null,
    profile: null,
    cart: null,
    pendingPreview: null, // { source: "chat"|"rest", data: {...}, uiStatus: "...", errorMsg: "" }
    requestState: "idle", // idle | connecting | streaming | awaiting_confirmation | placing_order | error
    chatSeq: 0,
    chatAbort: null,
    pendingCartItems: new Set(),
    orderStreamAbort: null,
    orderStreamId: null,
    orderReconnectTimer: null,
    orderReconnectAttempt: 0,
    cancelPending: false,
    traceTurns: [],
    turnCounter: 0,
    ttsEnabled: false,
    lastFocusedBeforeModal: null,
  };

  const els = {
    messages: document.getElementById("messages"),
    statusBanner: document.getElementById("statusBanner"),
    statusText: document.getElementById("statusText"),
    previewMount: document.getElementById("previewMount"),
    chatForm: document.getElementById("chatForm"),
    chatInput: document.getElementById("chatInput"),
    sendBtn: document.getElementById("sendBtn"),
    micBtn: document.getElementById("micBtn"),
    ttsBtn: document.getElementById("ttsBtn"),
    usualChip: document.getElementById("usualChip"),
    timeChip: document.getElementById("timeChip"),
    cartBody: document.getElementById("cartBody"),
    cartCount: document.getElementById("cartCount"),
    cartError: document.getElementById("cartError"),
    previewBtn: document.getElementById("previewBtn"),
    clearCartBtn: document.getElementById("clearCartBtn"),
    orderBody: document.getElementById("orderBody"),
    orderError: document.getElementById("orderError"),
    orderStreamBadge: document.getElementById("orderStreamBadge"),
    orderActions: document.getElementById("orderActions"),
    advanceOrderBtn: document.getElementById("advanceOrderBtn"),
    cancelOrderBtn: document.getElementById("cancelOrderBtn"),
    cancelConfirmBox: document.getElementById("cancelConfirmBox"),
    confirmCancelOrderBtn: document.getElementById("confirmCancelOrderBtn"),
    abortCancelOrderBtn: document.getElementById("abortCancelOrderBtn"),
    traceDetails: document.getElementById("traceDetails"),
    traceCount: document.getElementById("traceCount"),
    traceBody: document.getElementById("traceBody"),
    profileBadge: document.getElementById("profileBadge"),
    authBtn: document.getElementById("authBtn"),
    authModal: document.getElementById("authModal"),
    closeModalBtn: document.getElementById("closeModalBtn"),
    sessionSummary: document.getElementById("sessionSummary"),
    sessionSummaryText: document.getElementById("sessionSummaryText"),
    logoutBtn: document.getElementById("logoutBtn"),
    authError: document.getElementById("authError"),
    quickForm: document.getElementById("quickForm"),
    registerForm: document.getElementById("registerForm"),
    loginForm: document.getElementById("loginForm"),
  };

  // -------------------------------------------------------------------------
  // Safe DOM Helpers (never interpolate untrusted strings into innerHTML)
  // -------------------------------------------------------------------------
  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function appendRichText(parent, text) {
    const segments = UI.parseBoldSegments(text);
    for (const seg of segments) {
      if (seg.bold) {
        parent.appendChild(el("strong", "", seg.text));
      } else {
        parent.appendChild(document.createTextNode(seg.text));
      }
    }
  }

  function isNearBottom(container, thresholdPx = 64) {
    return container.scrollHeight - container.scrollTop - container.clientHeight <= thresholdPx;
  }

  function scrollToBottomIfNear(container, force = false) {
    if (force || isNearBottom(container)) {
      container.scrollTop = container.scrollHeight;
    }
  }

  function authHeaders() {
    const h = { "Content-Type": "application/json" };
    if (state.token) h.Authorization = `Bearer ${state.token}`;
    return h;
  }

  function showInlineAlert(node, msg) {
    if (!msg) {
      node.textContent = "";
      node.classList.add("hidden");
      return;
    }
    node.textContent = msg;
    node.classList.remove("hidden");
  }

  // -------------------------------------------------------------------------
  // Centralized Request State & Controls
  // -------------------------------------------------------------------------
  function isChatBusy() {
    return (
      state.requestState === "connecting" ||
      state.requestState === "streaming" ||
      state.requestState === "placing_order"
    );
  }

  function setRequestState(nextState, statusLabel = "") {
    state.requestState = nextState;
    const busy = isChatBusy();
    els.sendBtn.disabled = busy;
    els.chatInput.disabled = busy;
    els.sendBtn.textContent = busy ? "Working…" : "Send";
    document.querySelectorAll(".quick-prompts .chip").forEach((btn) => {
      btn.disabled = busy;
    });
    if (els.micBtn && els.micBtn.dataset.supported === "true") {
      els.micBtn.disabled = busy;
    }
    if (busy && statusLabel) {
      els.statusText.textContent = statusLabel;
      els.statusBanner.classList.remove("hidden");
    } else {
      els.statusBanner.classList.add("hidden");
    }
    if (state.pendingPreview) {
      renderPreviewCard();
    }
  }

  function appendMessage(role, text, extraClass = "") {
    const shouldScroll = role === "user" || isNearBottom(els.messages);
    const wrapper = el("div", `msg ${role} ${extraClass}`.trim());
    const body = el("div", "msg-body");
    appendRichText(body, text);
    wrapper.appendChild(body);
    els.messages.appendChild(wrapper);
    scrollToBottomIfNear(els.messages, shouldScroll);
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

  // -------------------------------------------------------------------------
  // Dietary & Allergen Safety Badges (only from backend-supplied fields)
  // -------------------------------------------------------------------------
  function buildSafetyTags(item) {
    const row = el("div", "tag-row");
    const dietLabel = UI.formatDietLabel(item.veg_type);
    if (dietLabel === "VEG") row.appendChild(el("span", "tag tag-veg", "VEG"));
    else if (dietLabel === "EGG") row.appendChild(el("span", "tag tag-egg", "EGG"));
    else if (dietLabel === "NON-VEG") row.appendChild(el("span", "tag tag-nonveg", "NON-VEG"));

    if (item.jain_friendly === true) {
      row.appendChild(el("span", "tag tag-jain", "JAIN"));
    }
    if (typeof item.spice_level === "number") {
      row.appendChild(el("span", "tag tag-spice", `Spice ${item.spice_level}`));
    }
    if (Array.isArray(item.allergens)) {
      for (const alg of item.allergens) {
        const label = UI.formatAllergenLabel(alg);
        if (label) {
          row.appendChild(el("span", "tag tag-allergen", `Contains ${label}`));
        }
      }
    }
    return row;
  }

  // -------------------------------------------------------------------------
  // Improvement 1: Interactive Order Preview Card & Explicit Confirmation
  // -------------------------------------------------------------------------
  function setPendingPreview(source, rawPreview, uiStatus = null, errorMsg = "") {
    if (!rawPreview) {
      state.pendingPreview = null;
      els.previewMount.textContent = "";
      els.previewMount.classList.add("hidden");
      return;
    }
    const merged = { ...rawPreview };
    // Enrich chat preview with matching authoritative cart fields if missing
    if (
      state.cart &&
      Array.isArray(state.cart.items) &&
      state.cart.items.length > 0 &&
      state.cart.restaurant_name === merged.restaurant_name
    ) {
      if (merged.subtotal === undefined) merged.subtotal = state.cart.subtotal;
      if (merged.delivery_fee === undefined) merged.delivery_fee = state.cart.delivery_fee;
      if (merged.eta_minutes === undefined) merged.eta_minutes = state.cart.eta_minutes;
      if (merged.delivery_address === undefined) merged.delivery_address = state.cart.delivery_address;
      if (merged.exceeds_user_budget === undefined) {
        merged.exceeds_user_budget = state.cart.exceeds_user_budget;
      }
      if (merged.profile_budget === undefined) merged.profile_budget = state.cart.profile_budget;
    }
    const resolvedStatus =
      uiStatus ||
      (merged.requires_high_value_confirmation ? "high_value_required" : "awaiting_confirmation");
    state.pendingPreview = {
      source,
      data: merged,
      uiStatus: resolvedStatus,
      highValueStepDone: Boolean(merged.high_value_prompted),
      errorMsg,
    };
    renderPreviewCard();
  }

  function invalidatePreviewForCartChange() {
    if (!state.pendingPreview) return;
    if (state.pendingPreview.uiStatus === "placed") return;
    state.pendingPreview.uiStatus = "cart_changed";
    state.pendingPreview.errorMsg = "Cart changed after preview. Request a fresh preview before ordering.";
    renderPreviewCard();
  }

  function renderPreviewCard() {
    const p = state.pendingPreview;
    els.previewMount.textContent = "";
    if (!p) {
      els.previewMount.classList.add("hidden");
      return;
    }
    els.previewMount.classList.remove("hidden");

    const d = p.data;
    const isHighValue = Boolean(d.requires_high_value_confirmation);
    let cardStateClass = "state-normal";
    let statusBadgeClass = "badge warn";
    let statusLabel = "Confirmation required";

    if (p.uiStatus === "high_value_required") {
      cardStateClass = "state-high-value";
      statusBadgeClass = "badge warn";
      statusLabel = p.highValueStepDone
        ? "Second confirmation required (> ₹2,000)"
        : "High-value order (> ₹2,000)";
    } else if (p.uiStatus === "placing") {
      cardStateClass = isHighValue ? "state-high-value" : "state-normal";
      statusBadgeClass = "badge";
      statusLabel = "Placing order…";
    } else if (p.uiStatus === "placed") {
      cardStateClass = "state-placed";
      statusBadgeClass = "badge ok";
      statusLabel = "Order placed";
    } else if (p.uiStatus === "expired") {
      cardStateClass = "state-expired";
      statusBadgeClass = "badge err";
      statusLabel = "Confirmation expired";
    } else if (p.uiStatus === "cart_changed") {
      cardStateClass = "state-expired";
      statusBadgeClass = "badge warn";
      statusLabel = "Cart changed — preview again";
    } else if (p.uiStatus === "failed") {
      cardStateClass = "state-error";
      statusBadgeClass = "badge err";
      statusLabel = "Order failed";
    }

    const card = el("div", `preview-card ${cardStateClass}`);
    card.setAttribute("role", "region");
    card.setAttribute("aria-label", "Order preview and confirmation");

    const head = el("div", "preview-head");
    const headLeft = el("div");
    headLeft.appendChild(el("h3", "", `Order Preview · ${d.restaurant_name || "Restaurant"}`));
    const metaParts = [];
    if (d.eta_minutes !== undefined && d.eta_minutes !== null) {
      metaParts.push(`ETA ~${d.eta_minutes} min`);
    }
    if (d.delivery_address && d.delivery_address.address_line) {
      metaParts.push(`To: ${d.delivery_address.address_line}, ${d.delivery_address.city || ""}`);
    }
    if (metaParts.length > 0) headLeft.appendChild(el("div", "preview-meta", metaParts.join(" · ")));
    head.appendChild(headLeft);
    head.appendChild(el("span", statusBadgeClass, statusLabel));
    card.appendChild(head);

    if (Array.isArray(d.items) && d.items.length > 0) {
      const itemsWrap = el("div", "preview-items");
      for (const item of d.items) {
        const row = el("div", "preview-item");
        const left = el("div", "preview-item-left");
        left.appendChild(
          el("span", "", `${item.quantity}x ${item.name} (₹${item.unit_price} each)`)
        );
        const tags = buildSafetyTags(item);
        if (tags.childElementCount > 0) left.appendChild(tags);
        row.appendChild(left);
        row.appendChild(el("strong", "", `₹${item.line_total}`));
        itemsWrap.appendChild(row);
      }
      card.appendChild(itemsWrap);
    }

    const totals = el("div", "preview-totals");
    if (d.subtotal !== undefined && d.delivery_fee !== undefined) {
      totals.appendChild(el("div", "", `Subtotal: ₹${d.subtotal} · Delivery: ₹${d.delivery_fee}`));
    }
    totals.appendChild(el("div", "total-line", `Total: ₹${d.total}`));
    card.appendChild(totals);

    if (isHighValue && p.uiStatus !== "placed") {
      const hvWarn = el(
        "div",
        "preview-warning",
        p.highValueStepDone
          ? `Warning: Total ₹${d.total} exceeds ₹2,000. Click once more to explicitly confirm placement.`
          : `Warning: Total ₹${d.total} exceeds ₹2,000. Extra confirmation is required before ordering.`
      );
      card.appendChild(hvWarn);
    } else if (d.exceeds_user_budget && d.profile_budget && p.uiStatus !== "placed") {
      card.appendChild(
        el(
          "div",
          "preview-warning",
          `Note: Total ₹${d.total} exceeds your default budget of ₹${d.profile_budget}.`
        )
      );
    }

    if (p.errorMsg) {
      card.appendChild(el("div", "preview-msg", p.errorMsg));
    }

    const actions = el("div", "preview-actions");
    const busy = isChatBusy() || p.uiStatus === "placing";
    if (p.uiStatus === "awaiting_confirmation" || p.uiStatus === "high_value_required") {
      const confirmLabel =
        isHighValue && p.highValueStepDone
          ? "Yes, Place High-Value Order"
          : isHighValue
            ? "Continue to High-Value Check"
            : "Confirm Order";
      const confirmBtn = el("button", "btn btn-primary small", confirmLabel);
      confirmBtn.type = "button";
      confirmBtn.disabled = busy;
      confirmBtn.setAttribute("aria-label", confirmLabel);
      confirmBtn.addEventListener("click", handleConfirmPreview);

      const cancelBtn = el("button", "btn btn-danger-ghost small", "Cancel Order");
      cancelBtn.type = "button";
      cancelBtn.disabled = busy;
      cancelBtn.setAttribute("aria-label", "Cancel order preview without placing order");
      cancelBtn.addEventListener("click", handleCancelPreview);

      actions.appendChild(confirmBtn);
      actions.appendChild(cancelBtn);
    } else if (p.uiStatus === "expired" || p.uiStatus === "cart_changed" || p.uiStatus === "failed") {
      const refreshBtn = el("button", "btn btn-primary small", "Refresh Preview");
      refreshBtn.type = "button";
      refreshBtn.disabled = busy || !state.cart || !state.cart.items || state.cart.items.length === 0;
      refreshBtn.addEventListener("click", requestRestPreview);

      const dismissBtn = el("button", "btn btn-ghost small", "Dismiss");
      dismissBtn.type = "button";
      dismissBtn.addEventListener("click", () => setPendingPreview(null, null));

      actions.appendChild(refreshBtn);
      actions.appendChild(dismissBtn);
    } else if (p.uiStatus === "placing") {
      actions.appendChild(el("span", "preview-meta", "Submitting confirmation to server…"));
    }

    if (actions.childElementCount > 0) card.appendChild(actions);
    els.previewMount.appendChild(card);
  }

  async function requestRestPreview() {
    if (!state.token || isChatBusy()) return;
    setRequestState("connecting", "Generating fresh order preview…");
    try {
      const res = await fetch("/api/orders/preview", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({}),
      });
      const body = await res.json().catch(() => ({}));
      if (handleUnauthorized(res.status, body)) return;
      if (!res.ok) {
        const msg = UI.extractErrorMessage(body, res.statusText);
        showInlineAlert(els.cartError, msg);
        setRequestState("error");
        return;
      }
      showInlineAlert(els.cartError, "");
      setPendingPreview("rest", body);
      setRequestState("awaiting_confirmation");
      scrollToBottomIfNear(els.messages, true);
    } catch (_err) {
      showInlineAlert(els.cartError, "Network error while generating preview.");
      setRequestState("error");
    }
  }

  async function handleConfirmPreview() {
    const p = state.pendingPreview;
    if (!p || isChatBusy()) return;
    if (p.uiStatus !== "awaiting_confirmation" && p.uiStatus !== "high_value_required") return;

    // For chat-originated previews, drive through /api/chat/stream so server session state stays synced
    if (p.source === "chat") {
      await sendMessage("yes");
      return;
    }

    // For REST previews: exact two-step gate for high-value orders (> ₹2,000)
    if (p.data.requires_high_value_confirmation && !p.highValueStepDone) {
      p.highValueStepDone = true;
      p.uiStatus = "high_value_required";
      renderPreviewCard();
      return;
    }

    p.uiStatus = "placing";
    setRequestState("placing_order", "Placing order with server confirmation…");
    try {
      const res = await fetch("/api/orders", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({
          confirmation_id: p.data.confirmation_id,
          confirm_high_value: Boolean(
            p.data.requires_high_value_confirmation && p.highValueStepDone
          ),
        }),
      });
      const body = await res.json().catch(() => ({}));
      if (handleUnauthorized(res.status, body)) return;
      if (!res.ok) {
        const code = UI.extractErrorCode(body);
        const msg = UI.extractErrorMessage(body, res.statusText);
        if (code === "CONFIRMATION_EXPIRED") {
          setPendingPreview("rest", p.data, "expired", msg);
        } else if (
          code === "CART_CHANGED_AFTER_PREVIEW" ||
          code === "CONFIRMATION_INVALIDATED"
        ) {
          setPendingPreview("rest", p.data, "cart_changed", msg);
        } else if (code === "HIGH_VALUE_CONFIRMATION_REQUIRED") {
          p.highValueStepDone = true;
          setPendingPreview("rest", p.data, "high_value_required", msg);
        } else {
          setPendingPreview("rest", p.data, "failed", msg);
        }
        appendMessage("assistant", `Order not placed: ${msg}`, "error-msg");
        setRequestState("error");
        return;
      }

      setPendingPreview(null, null);
      renderOrder(body);
      watchOrderEvents(body.order_id);
      appendMessage(
        "assistant",
        `Order **${body.order_id}** placed from ${body.restaurant_name}! Total: ₹${body.total} | Status: **${body.status}**.`
      );
      await fetchAuthoritativeCart();
      await refreshPersonalization();
      setRequestState("idle");
    } catch (_err) {
      setPendingPreview("rest", p.data, "failed", "Network error while placing order. Check Active Order before retrying.");
      setRequestState("error");
    }
  }

  async function handleCancelPreview() {
    const p = state.pendingPreview;
    if (!p || isChatBusy()) return;
    if (p.source === "chat") {
      await sendMessage("no");
      return;
    }
    setPendingPreview(null, null);
    appendMessage("assistant", "Cancelled that preview — no order was placed. Your cart is unchanged.");
    setRequestState("idle");
  }

  // -------------------------------------------------------------------------
  // Improvement 3: Interactive Cart Rows & Safety Badges
  // -------------------------------------------------------------------------
  async function fetchAuthoritativeCart() {
    if (!state.token) return;
    try {
      const res = await fetch("/api/cart", { headers: authHeaders() });
      if (res.ok) {
        const data = await res.json();
        renderCart(data);
      }
    } catch (_err) {
      // Keep current cart visible on transient failure
    }
  }

  function renderCart(cart) {
    state.cart = cart || null;
    els.cartBody.textContent = "";
    if (!cart || !Array.isArray(cart.items) || cart.items.length === 0) {
      els.cartCount.textContent = "0 items";
      els.cartBody.className = "cart-body empty";
      els.cartBody.textContent = "Cart is empty.";
      els.previewBtn.disabled = true;
      els.clearCartBtn.disabled = true;
      return;
    }

    els.cartCount.textContent = `${cart.item_count} item${cart.item_count === 1 ? "" : "s"}`;
    els.cartBody.className = "cart-body";

    const restHead = el("div", "cart-rest");
    restHead.appendChild(el("strong", "", cart.restaurant_name || "Restaurant"));
    if (cart.eta_minutes !== null && cart.eta_minutes !== undefined) {
      restHead.appendChild(document.createTextNode(` · ETA ~${cart.eta_minutes} min`));
    }
    els.cartBody.appendChild(restHead);

    for (const item of cart.items) {
      const itemBusy = state.pendingCartItems.has(item.dish_id);
      const row = el("div", `cart-row${itemBusy ? " busy" : ""}`);

      const top = el("div", "cart-row-top");
      const nameWrap = el("div");
      nameWrap.appendChild(el("div", "cart-item-name", item.name));
      nameWrap.appendChild(el("div", "cart-item-price", `₹${item.unit_price} each`));
      top.appendChild(nameWrap);
      top.appendChild(el("strong", "", `₹${item.line_total}`));
      row.appendChild(top);

      const tags = buildSafetyTags(item);
      if (tags.childElementCount > 0) row.appendChild(tags);

      const bottom = el("div", "cart-row-bottom");
      const qtyGroup = el("div", "qty-controls");

      const decBtn = el("button", "qty-btn", "−");
      decBtn.type = "button";
      decBtn.disabled = itemBusy || item.quantity <= 1;
      decBtn.setAttribute("aria-label", `Decrease quantity of ${item.name}`);
      decBtn.addEventListener("click", () => updateCartItemQty(item.dish_id, item.quantity - 1));

      const qtyVal = el("span", "qty-val", String(item.quantity));
      qtyVal.setAttribute("aria-label", `Quantity of ${item.name}: ${item.quantity}`);

      const incBtn = el("button", "qty-btn", "+");
      incBtn.type = "button";
      incBtn.disabled = itemBusy || item.quantity >= UI.MAX_CART_QTY;
      incBtn.setAttribute("aria-label", `Increase quantity of ${item.name}`);
      incBtn.addEventListener("click", () => updateCartItemQty(item.dish_id, item.quantity + 1));

      qtyGroup.appendChild(decBtn);
      qtyGroup.appendChild(qtyVal);
      qtyGroup.appendChild(incBtn);

      const remBtn = el("button", "remove-btn", "Remove");
      remBtn.type = "button";
      remBtn.disabled = itemBusy;
      remBtn.setAttribute("aria-label", `Remove ${item.name} from cart`);
      remBtn.addEventListener("click", () => removeCartItem(item.dish_id));

      bottom.appendChild(qtyGroup);
      bottom.appendChild(remBtn);
      row.appendChild(bottom);

      els.cartBody.appendChild(row);
    }

    const totals = el("div", "cart-totals");
    totals.appendChild(el("div", "", `Subtotal: ₹${cart.subtotal} · Delivery: ₹${cart.delivery_fee}`));
    totals.appendChild(el("div", "total-line", `Total: ₹${cart.total}`));
    els.cartBody.appendChild(totals);

    if (cart.requires_high_value_confirmation) {
      els.cartBody.appendChild(
        el("div", "warning-box", "Above ₹2,000 — secondary confirmation required.")
      );
    } else if (cart.exceeds_user_budget && cart.profile_budget) {
      els.cartBody.appendChild(
        el("div", "warning-box", `Above your default budget (₹${cart.profile_budget}).`)
      );
    }

    els.previewBtn.disabled = false;
    els.clearCartBtn.disabled = false;
  }

  async function updateCartItemQty(dishId, nextQty) {
    if (!state.token || state.pendingCartItems.has(dishId)) return;
    const check = UI.validateCartQuantity(nextQty);
    if (!check.ok) {
      showInlineAlert(els.cartError, check.reason);
      return;
    }
    showInlineAlert(els.cartError, "");
    state.pendingCartItems.add(dishId);
    renderCart(state.cart);
    try {
      const res = await fetch(`/api/cart/items/${encodeURIComponent(dishId)}`, {
        method: "PATCH",
        headers: authHeaders(),
        body: JSON.stringify({ quantity: check.value }),
      });
      const body = await res.json().catch(() => ({}));
      if (handleUnauthorized(res.status, body)) return;
      if (!res.ok) {
        showInlineAlert(els.cartError, UI.extractErrorMessage(body, res.statusText));
        await fetchAuthoritativeCart();
        return;
      }
      renderCart(body);
      invalidatePreviewForCartChange();
    } catch (_err) {
      showInlineAlert(els.cartError, "Could not update item quantity. Restoring cart.");
      await fetchAuthoritativeCart();
    } finally {
      state.pendingCartItems.delete(dishId);
      if (state.cart) renderCart(state.cart);
    }
  }

  async function removeCartItem(dishId) {
    if (!state.token || state.pendingCartItems.has(dishId)) return;
    showInlineAlert(els.cartError, "");
    state.pendingCartItems.add(dishId);
    renderCart(state.cart);
    try {
      const res = await fetch(`/api/cart/items/${encodeURIComponent(dishId)}`, {
        method: "DELETE",
        headers: authHeaders(),
      });
      const body = await res.json().catch(() => ({}));
      if (handleUnauthorized(res.status, body)) return;
      if (!res.ok) {
        showInlineAlert(els.cartError, UI.extractErrorMessage(body, res.statusText));
        await fetchAuthoritativeCart();
        return;
      }
      renderCart(body);
      invalidatePreviewForCartChange();
    } catch (_err) {
      showInlineAlert(els.cartError, "Could not remove item. Restoring cart.");
      await fetchAuthoritativeCart();
    } finally {
      state.pendingCartItems.delete(dishId);
      if (state.cart) renderCart(state.cart);
    }
  }

  // -------------------------------------------------------------------------
  // Improvement 4: Order Lifecycle Stepper, Cancellation & Reconnecting SSE
  // -------------------------------------------------------------------------
  function stopOrderStream() {
    if (state.orderReconnectTimer) {
      clearTimeout(state.orderReconnectTimer);
      state.orderReconnectTimer = null;
    }
    if (state.orderStreamAbort) {
      state.orderStreamAbort.abort();
      state.orderStreamAbort = null;
    }
    state.orderStreamId = null;
    state.orderReconnectAttempt = 0;
    els.orderStreamBadge.classList.add("hidden");
  }

  function renderOrder(order) {
    const prevOrderId = state.activeOrder ? state.activeOrder.order_id : null;
    state.activeOrder = order || null;
    const isDifferentOrder = Boolean(prevOrderId && order && prevOrderId !== order.order_id);
    if (isDifferentOrder) {
      stopOrderStream();
    }
    els.orderBody.textContent = "";

    if (!order) {
      els.cancelConfirmBox.classList.add("hidden");
      els.orderBody.className = "order-body empty";
      els.orderBody.textContent = "No active order placed yet.";
      els.orderActions.classList.add("hidden");
      els.advanceOrderBtn.classList.add("hidden");
      els.cancelOrderBtn.classList.add("hidden");
      return;
    }

    els.orderBody.className = "order-body";
    const head = el("div", "order-summary-head");
    head.appendChild(el("strong", "", order.order_id));
    const upperStatus = String(order.status || "").toUpperCase();
    const terminal = UI.isTerminalStatus(upperStatus);
    const cancellable = UI.isCancellableStatus(upperStatus);
    // Keep the inline cancel confirmation open across SSE refreshes of the same cancellable order
    if (isDifferentOrder || !cancellable) {
      els.cancelConfirmBox.classList.add("hidden");
    }
    const badgeCls =
      upperStatus === "CANCELLED"
        ? "badge err"
        : upperStatus === "DELIVERED"
          ? "badge ok"
          : "badge";
    head.appendChild(el("span", badgeCls, upperStatus));
    els.orderBody.appendChild(head);

    els.orderBody.appendChild(
      el("div", "order-meta", `${order.restaurant_name} · ₹${order.total} · ETA: ${order.eta_minutes} min`)
    );

    if (upperStatus === "CANCELLED") {
      const reason = order.cancellation_reason ? ` (${order.cancellation_reason})` : "";
      els.orderBody.appendChild(
        el("div", "order-cancelled-banner", `Order cancelled${reason}.`)
      );
    } else {
      const stageIdx = UI.getStageIndex(upperStatus);
      const list = el("ol", "stepper");
      list.setAttribute("aria-label", "Order progress");
      UI.ORDER_STAGES.forEach((stage, idx) => {
        const cls = idx < stageIdx ? "done" : idx === stageIdx ? "current" : "pending";
        const li = el("li", `step ${cls}`);
        if (idx === stageIdx) li.setAttribute("aria-current", "step");
        const dotText = idx < stageIdx ? "✓" : String(idx + 1);
        li.appendChild(el("span", "step-dot", dotText));
        li.appendChild(el("span", "", stage.label));
        list.appendChild(li);
      });
      els.orderBody.appendChild(list);
    }

    els.advanceOrderBtn.classList.toggle("hidden", terminal);
    els.cancelOrderBtn.classList.toggle("hidden", !cancellable);
    els.cancelOrderBtn.disabled = state.cancelPending;
    els.orderActions.classList.toggle("hidden", terminal && !cancellable);
  }

  async function watchOrderEvents(orderId) {
    if (!state.token || !orderId) return;
    if (state.orderStreamId === orderId && state.orderStreamAbort) return;
    stopOrderStream();
    state.orderStreamId = orderId;
    await openOrderStream(orderId);
  }

  async function openOrderStream(orderId) {
    if (!state.token || state.orderStreamId !== orderId) return;
    const ctrl = new AbortController();
    state.orderStreamAbort = ctrl;
    try {
      const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}/events`, {
        headers: { Authorization: `Bearer ${state.token}` },
        signal: ctrl.signal,
      });
      if (res.status === 401 || res.status === 404) {
        stopOrderStream();
        return;
      }
      if (!res.ok || !res.body) {
        scheduleOrderReconnect(orderId);
        return;
      }
      state.orderReconnectAttempt = 0;
      els.orderStreamBadge.textContent = "Live";
      els.orderStreamBadge.className = "stream-badge";
      els.orderStreamBadge.classList.remove("hidden");

      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";
      let prevStatus = state.activeOrder ? state.activeOrder.status : null;

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        const parsed = UI.parseSSEChunk(buf, decoder.decode(value, { stream: true }));
        buf = parsed.rest;
        for (const ev of parsed.events) {
          if (ev.malformed || !ev.data) continue;
          const ord = ev.data;
          renderOrder(ord);
          if (prevStatus && ord.status !== prevStatus) {
            appendMessage(
              "assistant",
              `Live update · Order **${ord.order_id}** is now **${ord.status}** (ETA: ${ord.eta_minutes} min).`,
              "status-update"
            );
          }
          prevStatus = ord.status;
          if (UI.isTerminalStatus(ord.status)) {
            stopOrderStream();
            return;
          }
        }
      }
      const tail = UI.flushSSEBuffer(buf);
      for (const ev of tail) {
        if (!ev.malformed && ev.data) {
          renderOrder(ev.data);
          if (UI.isTerminalStatus(ev.data.status)) {
            stopOrderStream();
            return;
          }
        }
      }
      // Server closed stream after max window; reconnect only if non-terminal
      if (state.orderStreamId === orderId) {
        scheduleOrderReconnect(orderId);
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      scheduleOrderReconnect(orderId);
    }
  }

  function scheduleOrderReconnect(orderId) {
    if (!state.token || state.orderStreamId !== orderId) return;
    if (state.orderReconnectAttempt >= 5) {
      els.orderStreamBadge.textContent = "Disconnected";
      els.orderStreamBadge.className = "stream-badge reconnecting";
      els.orderStreamBadge.classList.remove("hidden");
      return;
    }
    const delay = UI.computeBackoffMs(state.orderReconnectAttempt);
    state.orderReconnectAttempt += 1;
    els.orderStreamBadge.textContent = "Reconnecting…";
    els.orderStreamBadge.className = "stream-badge reconnecting";
    els.orderStreamBadge.classList.remove("hidden");
    state.orderReconnectTimer = setTimeout(async () => {
      state.orderReconnectTimer = null;
      if (!state.token || state.orderStreamId !== orderId) return;
      try {
        const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}`, {
          headers: authHeaders(),
        });
        if (res.ok) {
          const latest = await res.json();
          renderOrder(latest);
          if (UI.isTerminalStatus(latest.status)) {
            stopOrderStream();
            return;
          }
        } else if (res.status === 401 || res.status === 404) {
          stopOrderStream();
          return;
        }
      } catch (_err) {
        // Proceed to reconnect attempt below
      }
      openOrderStream(orderId);
    }, delay);
  }

  // -------------------------------------------------------------------------
  // Improvement 5: Turn-grouped Expandable MCP Tool Trace (Redacted & Safe)
  // -------------------------------------------------------------------------
  function renderTrace() {
    els.traceBody.textContent = "";
    const count = state.traceTurns.length;
    els.traceCount.textContent = `${count} turn${count === 1 ? "" : "s"}`;
    if (count === 0) {
      els.traceBody.className = "trace-body empty";
      els.traceBody.textContent = "No tool calls yet.";
      return;
    }
    els.traceBody.className = "trace-body";

    // Newest turn first so it's immediately visible
    for (let i = state.traceTurns.length - 1; i >= 0; i -= 1) {
      const turn = state.traceTurns[i];
      const details = el("details", "trace-turn");
      if (i === state.traceTurns.length - 1 && turn.entries.some((e) => e.ok === false || e.incomplete)) {
        details.open = true;
      }
      const summary = el("summary");
      summary.appendChild(el("span", "trace-turn-prompt", `#${turn.id}: ${turn.prompt}`));
      const hasErr = turn.entries.some((e) => e.ok === false);
      const countBadgeCls = turn.incomplete
        ? "badge warn"
        : hasErr
          ? "badge err"
          : "badge ok";
      summary.appendChild(
        el(
          "span",
          countBadgeCls,
          turn.incomplete ? "Incomplete" : `${turn.entries.length} call${turn.entries.length === 1 ? "" : "s"}`
        )
      );
      details.appendChild(summary);

      const itemsWrap = el("div", "trace-turn-items");
      if (turn.entries.length === 0) {
        itemsWrap.appendChild(
          el("div", "preview-meta", turn.incomplete ? "Stream ended before tool trace completed." : "No tool calls in this turn.")
        );
      } else {
        for (const t of turn.entries) {
          const itemCls = t.incomplete ? "incomplete" : t.ok ? "ok" : "err";
          const itemEl = el("div", `trace-item ${itemCls}`);

          const head = el("div", "trace-item-head");
          head.appendChild(el("span", "trace-name", t.tool || "unknown_tool"));
          const rightMeta = el("span");
          if (t.error_code) {
            rightMeta.appendChild(el("span", "trace-err-code", t.error_code));
            rightMeta.appendChild(document.createTextNode(" "));
          }
          if (typeof t.latency_ms === "number" && Number.isFinite(t.latency_ms)) {
            rightMeta.appendChild(document.createTextNode(`${t.latency_ms} ms`));
          } else if (t.incomplete) {
            rightMeta.appendChild(document.createTextNode("incomplete"));
          }
          head.appendChild(rightMeta);
          itemEl.appendChild(head);

          if (t.summary) {
            itemEl.appendChild(el("div", "", t.summary));
          }
          if (t.arguments !== undefined && t.arguments !== null) {
            const argDetails = el("details");
            argDetails.appendChild(el("summary", "", "Arguments"));
            const pre = el("pre", "trace-args");
            pre.textContent = JSON.stringify(UI.redactSensitive(t.arguments), null, 2);
            argDetails.appendChild(pre);
            itemEl.appendChild(argDetails);
          }
          itemsWrap.appendChild(itemEl);
        }
      }
      details.appendChild(itemsWrap);
      els.traceBody.appendChild(details);
    }
  }

  // -------------------------------------------------------------------------
  // Auth / Profile / Personalization
  // -------------------------------------------------------------------------
  function handleUnauthorized(status, body) {
    if (status !== 401) return false;
    clearSessionState();
    const msg = UI.extractErrorMessage(body, "Session expired or invalid.");
    openModal(`Session invalid or expired: ${msg}`);
    return true;
  }

  function clearSessionState() {
    stopOrderStream();
    if (state.chatAbort) {
      state.chatAbort.abort();
      state.chatAbort = null;
    }
    state.token = "";
    state.sessionId = null;
    state.profile = null;
    state.traceTurns = [];
    localStorage.removeItem("twiggy_token");
    els.profileBadge.classList.add("hidden");
    els.usualChip.classList.add("hidden");
    els.timeChip.classList.add("hidden");
    els.sessionSummary.classList.add("hidden");
    setPendingPreview(null, null);
    renderCart(null);
    renderOrder(null);
    renderTrace();
    setRequestState("idle");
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
      // Non-critical hints
    }
  }

  async function refreshProfile() {
    if (!state.token) return false;
    const res = await fetch("/api/profile", { headers: authHeaders() });
    if (!res.ok) {
      clearSessionState();
      return false;
    }
    const profile = await res.json();
    state.profile = profile;
    const badgeText = UI.formatProfileBadge(profile);
    els.profileBadge.textContent = badgeText;
    els.profileBadge.classList.remove("hidden");
    els.sessionSummaryText.textContent = `Active: ${badgeText}`;
    els.sessionSummary.classList.remove("hidden");

    const cartRes = await fetch("/api/cart", { headers: authHeaders() });
    if (cartRes.ok) renderCart(await cartRes.json());

    const ordRes = await fetch("/api/orders", { headers: authHeaders() });
    if (ordRes.ok) {
      const orders = await ordRes.json();
      if (Array.isArray(orders) && orders.length > 0) {
        renderOrder(orders[0]);
        if (!UI.isTerminalStatus(orders[0].status)) {
          watchOrderEvents(orders[0].order_id);
        }
      }
    }
    await refreshPersonalization();
    return true;
  }

  // -------------------------------------------------------------------------
  // Improvement 2: Resilient SSE Chat Stream with Stale-Request Guard
  // -------------------------------------------------------------------------
  async function sendMessage(rawText) {
    const text = String(rawText || "").trim();
    if (!text) return;
    if (!state.token) {
      openModal();
      return;
    }
    if (isChatBusy()) return;

    const mySeq = ++state.chatSeq;
    const ctrl = new AbortController();
    state.chatAbort = ctrl;

    appendMessage("user", text);
    els.chatInput.value = "";
    showInlineAlert(els.cartError, "");
    showInlineAlert(els.orderError, "");

    state.turnCounter += 1;
    const turn = {
      id: state.turnCounter,
      prompt: text,
      entries: [],
      incomplete: false,
    };
    state.traceTurns = UI.boundTraceHistory([...state.traceTurns, turn]);
    renderTrace();

    let bodyEl = null;
    let accumulated = "";
    let finalPayload = null;
    let malformedCount = 0;

    setRequestState("connecting", "Connecting to Genie…");
    try {
      const res = await fetch("/api/chat/stream", {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ message: text, session_id: state.sessionId }),
        signal: ctrl.signal,
      });
      if (mySeq !== state.chatSeq) return;
      if (!res.ok) {
        const errBody = await res.json().catch(() => ({}));
        if (handleUnauthorized(res.status, errBody)) return;
        const msg = UI.extractErrorMessage(errBody, res.statusText || "Request failed");
        turn.incomplete = true;
        renderTrace();
        appendMessage("assistant", `Error (${res.status}): ${msg}. No order was placed.`, "error-msg");
        els.chatInput.value = text;
        setRequestState("error");
        return;
      }

      if (!res.body) {
        throw new Error("Streaming is unavailable in this browser.");
      }

      setRequestState("streaming", "Calling MCP tools…");
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = "";

      const handleEvent = (ev) => {
        if (ev.malformed) {
          malformedCount += 1;
          return;
        }
        if (ev.event === "tool_call" && ev.data) {
          turn.entries.push(ev.data);
          renderTrace();
          els.statusText.textContent = `Calling MCP tools… (${ev.data.tool})`;
        } else if (ev.event === "token" && ev.data && typeof ev.data.delta === "string") {
          if (!bodyEl) {
            bodyEl = appendMessage("assistant", "");
            els.statusText.textContent = "Streaming reply…";
          }
          const near = isNearBottom(els.messages);
          accumulated += ev.data.delta;
          bodyEl.textContent = "";
          appendRichText(bodyEl, accumulated);
          if (near) els.messages.scrollTop = els.messages.scrollHeight;
        } else if (ev.event === "error" && ev.data) {
          const msg = UI.extractErrorMessage({ error: ev.data }, "Server stream error.");
          appendMessage("assistant", `Stream error: ${msg}. No order was placed.`, "error-msg");
        } else if (ev.event === "done" && ev.data) {
          finalPayload = ev.data;
        }
      };

      while (true) {
        const { done, value } = await reader.read();
        if (mySeq !== state.chatSeq) {
          try {
            await reader.cancel();
          } catch (_e) {
            // Ignore cancel errors
          }
          return;
        }
        if (done) break;
        const parsed = UI.parseSSEChunk(buf, decoder.decode(value, { stream: true }));
        buf = parsed.rest;
        for (const ev of parsed.events) handleEvent(ev);
      }
      for (const ev of UI.flushSSEBuffer(buf)) handleEvent(ev);

      if (!finalPayload) {
        turn.incomplete = true;
        renderTrace();
        appendMessage(
          "assistant",
          "Connection ended before the response completed. Please check your cart or Active Order before retrying.",
          "error-msg"
        );
        setRequestState("error");
        return;
      }

      state.sessionId = finalPayload.session_id;
      if (Array.isArray(finalPayload.tool_trace)) {
        turn.entries = finalPayload.tool_trace;
      }
      renderTrace();

      if (!bodyEl) {
        appendMessage("assistant", finalPayload.reply || "");
      } else {
        const near = isNearBottom(els.messages);
        bodyEl.textContent = "";
        appendRichText(bodyEl, finalPayload.reply || "");
        if (near) els.messages.scrollTop = els.messages.scrollHeight;
      }

      renderCart(finalPayload.cart);
      speakText(finalPayload.reply || "");

      if (finalPayload.pending_confirmation) {
        setPendingPreview("chat", finalPayload.pending_confirmation);
        setRequestState("awaiting_confirmation");
      } else {
        setPendingPreview(null, null);
        setRequestState("idle");
      }

      if (finalPayload.active_order) {
        renderOrder(finalPayload.active_order);
        refreshPersonalization();
        if (!UI.isTerminalStatus(finalPayload.active_order.status)) {
          watchOrderEvents(finalPayload.active_order.order_id);
        }
      }
      if (malformedCount > 0) {
        console.warn(`Ignored ${malformedCount} malformed SSE frame(s).`);
      }
    } catch (err) {
      if (err && err.name === "AbortError") return;
      if (mySeq !== state.chatSeq) return;
      turn.incomplete = true;
      renderTrace();
      appendMessage(
        "assistant",
        `Network error: ${err && err.message ? err.message : "stream interrupted"}. No order was confirmed.`,
        "error-msg"
      );
      els.chatInput.value = text;
      setRequestState("error");
    } finally {
      if (mySeq === state.chatSeq) {
        state.chatAbort = null;
        if (isChatBusy()) {
          setRequestState(state.pendingPreview ? "awaiting_confirmation" : "idle");
        }
      }
    }
  }

  // -------------------------------------------------------------------------
  // Modal Focus Management & Event Handlers
  // -------------------------------------------------------------------------
  function openModal(errorText = "") {
    state.lastFocusedBeforeModal = document.activeElement;
    if (errorText) {
      els.authError.textContent = errorText;
      els.authError.classList.remove("hidden");
    } else {
      els.authError.classList.add("hidden");
    }
    els.authModal.classList.remove("hidden");
    els.closeModalBtn.focus();
  }

  function closeModal() {
    els.authModal.classList.add("hidden");
    if (state.lastFocusedBeforeModal && typeof state.lastFocusedBeforeModal.focus === "function") {
      state.lastFocusedBeforeModal.focus();
    }
  }

  function parseAllergens(raw) {
    return String(raw || "")
      .split(",")
      .map((s) => s.trim())
      .filter(Boolean);
  }

  async function finishAuth(token) {
    clearSessionState();
    state.token = token;
    localStorage.setItem("twiggy_token", token);
    els.messages.textContent = "";
    await refreshProfile();
    closeModal();
    appendMessage("assistant", "Session ready! What would you like to order (English or Hinglish)?");
  }

  function showAuthErr(msg) {
    els.authError.textContent = msg;
    els.authError.classList.remove("hidden");
  }

  // Wire listeners ONCE
  els.chatForm.addEventListener("submit", (e) => {
    e.preventDefault();
    const text = els.chatInput.value.trim();
    if (text) sendMessage(text);
  });

  document.querySelectorAll(".quick-prompts .chip").forEach((btn) => {
    btn.addEventListener("click", () => sendMessage(btn.dataset.prompt));
  });

  els.previewBtn.addEventListener("click", requestRestPreview);

  els.clearCartBtn.addEventListener("click", async () => {
    if (!state.token) return;
    showInlineAlert(els.cartError, "");
    try {
      const res = await fetch("/api/cart", { method: "DELETE", headers: authHeaders() });
      const body = await res.json().catch(() => ({}));
      if (handleUnauthorized(res.status, body)) return;
      if (!res.ok) {
        showInlineAlert(els.cartError, UI.extractErrorMessage(body, res.statusText));
        return;
      }
      renderCart(body);
      invalidatePreviewForCartChange();
    } catch (_err) {
      showInlineAlert(els.cartError, "Could not clear cart.");
    }
  });

  els.advanceOrderBtn.addEventListener("click", async () => {
    if (!state.activeOrder || !state.token) return;
    showInlineAlert(els.orderError, "");
    els.advanceOrderBtn.disabled = true;
    try {
      const res = await fetch(
        `/api/orders/${encodeURIComponent(state.activeOrder.order_id)}/advance`,
        { method: "POST", headers: authHeaders() }
      );
      const body = await res.json().catch(() => ({}));
      if (handleUnauthorized(res.status, body)) return;
      if (!res.ok) {
        showInlineAlert(els.orderError, UI.extractErrorMessage(body, res.statusText));
        return;
      }
      renderOrder(body);
      if (UI.isTerminalStatus(body.status)) stopOrderStream();
    } catch (_err) {
      showInlineAlert(els.orderError, "Network error advancing order.");
    } finally {
      els.advanceOrderBtn.disabled = false;
    }
  });

  els.cancelOrderBtn.addEventListener("click", () => {
    els.cancelConfirmBox.classList.remove("hidden");
    els.confirmCancelOrderBtn.focus();
  });

  els.abortCancelOrderBtn.addEventListener("click", () => {
    els.cancelConfirmBox.classList.add("hidden");
    els.cancelOrderBtn.focus();
  });

  els.confirmCancelOrderBtn.addEventListener("click", async () => {
    if (!state.activeOrder || !state.token || state.cancelPending) return;
    state.cancelPending = true;
    els.confirmCancelOrderBtn.disabled = true;
    els.cancelOrderBtn.disabled = true;
    showInlineAlert(els.orderError, "");
    try {
      const oid = state.activeOrder.order_id;
      const res = await fetch(`/api/orders/${encodeURIComponent(oid)}/cancel`, {
        method: "POST",
        headers: authHeaders(),
        body: JSON.stringify({ reason: "Cancelled by user via web UI" }),
      });
      const body = await res.json().catch(() => ({}));
      if (handleUnauthorized(res.status, body)) return;
      if (!res.ok) {
        showInlineAlert(els.orderError, UI.extractErrorMessage(body, res.statusText));
        els.cancelConfirmBox.classList.add("hidden");
        return;
      }
      renderOrder(body);
      stopOrderStream();
      refreshPersonalization();
      appendMessage("assistant", `Order **${body.order_id}** has been **CANCELLED**.`, "status-update");
    } catch (_err) {
      showInlineAlert(els.orderError, "Network error cancelling order.");
    } finally {
      state.cancelPending = false;
      els.confirmCancelOrderBtn.disabled = false;
      els.cancelOrderBtn.disabled = false;
    }
  });

  els.authBtn.addEventListener("click", () => openModal());
  els.closeModalBtn.addEventListener("click", closeModal);
  els.authModal.addEventListener("click", (e) => {
    if (e.target === els.authModal) closeModal();
  });
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape" && !els.authModal.classList.contains("hidden")) {
      closeModal();
    }
  });

  els.logoutBtn.addEventListener("click", async () => {
    const tok = state.token;
    clearSessionState();
    els.messages.textContent = "";
    appendMessage("assistant", "Logged out. Sign in or start a new Quick Eval Session anytime.");
    closeModal();
    if (tok) {
      fetch("/api/auth/logout", {
        method: "POST",
        headers: { Authorization: `Bearer ${tok}` },
      }).catch(() => {});
    }
  });

  document.querySelectorAll(".tab").forEach((tab) => {
    tab.addEventListener("click", () => {
      document.querySelectorAll(".tab").forEach((t) => {
        t.classList.remove("active");
        t.setAttribute("aria-selected", "false");
      });
      tab.classList.add("active");
      tab.setAttribute("aria-selected", "true");
      const name = tab.dataset.tab;
      els.quickForm.classList.toggle("hidden", name !== "quick");
      els.registerForm.classList.toggle("hidden", name !== "register");
      els.loginForm.classList.toggle("hidden", name !== "login");
    });
  });

  els.quickForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    try {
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
      if (!res.ok) return showAuthErr(UI.extractErrorMessage(data, "Could not create session."));
      await finishAuth(data.token);
    } catch (_err) {
      showAuthErr("Network error creating session.");
    }
  });

  els.registerForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    try {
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
      if (!res.ok) return showAuthErr(UI.extractErrorMessage(data, "Registration failed."));
      await finishAuth(data.token);
    } catch (_err) {
      showAuthErr("Network error creating account.");
    }
  });

  els.loginForm.addEventListener("submit", async (e) => {
    e.preventDefault();
    const f = new FormData(e.target);
    try {
      const res = await fetch("/api/auth/login", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ email: f.get("email"), password: f.get("password") }),
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) return showAuthErr(UI.extractErrorMessage(data, "Login failed."));
      await finishAuth(data.token);
    } catch (_err) {
      showAuthErr("Network error logging in.");
    }
  });

  // Bonus: Voice input & spoken output via Web Speech API (zero external API keys)
  const SpeechRec = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SpeechRec && els.micBtn) {
    els.micBtn.disabled = true;
    els.micBtn.dataset.supported = "false";
    els.micBtn.title = "Speech recognition unavailable in this browser";
  } else if (els.micBtn) {
    els.micBtn.dataset.supported = "true";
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
      if (isChatBusy()) return;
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

  refreshProfile().then((ok) => {
    if (!ok) openModal();
  });
})();
