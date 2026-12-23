(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  // Typed, retryable API failures. A truncated or non-JSON success body
  // must never masquerade as {} (that blanked lists and hid approvals);
  // it throws an ApiError with retryable=true instead. GETs retry up to
  // 3 times with backoff + jitter on network errors, truncated bodies
  // and 502/503/504, honouring Retry-After. Writes never auto-retry unless the caller marks retrySafe (server-idempotent).
  // The AbortController timeout covers reading the body, not just the
  // response headers.
  class ApiError extends Error {
    constructor(message, { status = 0, retryable = false, retryAfterMs = 0 } = {}) {
      super(message);
      this.name = "ApiError";
      this.status = status;
      this.retryable = retryable;
      this.retryAfterMs = retryAfterMs;
    }
  }
  const apiSleep = (ms) => new Promise((res) => setTimeout(res, ms));
  function apiRetryAfterMs(response) {
    const raw = response.headers?.get?.("Retry-After");
    if (!raw) return 0;
    const secs = Number(raw);
    const ms = Number.isFinite(secs) ? secs * 1000 : Date.parse(raw) - Date.now();
    return Number.isFinite(ms) ? Math.min(30000, Math.max(0, ms)) : 0;
  }
  function apiDetailText(payload, fallback) {
    const detail = payload?.detail ?? payload?.error;
    if (typeof detail === "string" && detail) return detail;
    if (Array.isArray(detail)) return detail.map((i) => i.msg || i.message || "Invalid input").join(" ");
    if (detail && typeof detail === "object") return detail.message || detail.error || fallback;
    return fallback;
  }
  async function api(path, options = {}) {
    const method = String(options.method || "GET").toUpperCase();
    const maxAttempts = (method === "GET" || options.retrySafe) ? 4 : 1; // initial try + up to 3 retries
    let lastError = null;
    for (let attempt = 0; attempt < maxAttempts; attempt++) {
      if (attempt > 0) {
        const backoff = Math.min(8000, 400 * 2 ** (attempt - 1)) + Math.random() * 250;
        await apiSleep(Math.max(lastError?.retryAfterMs || 0, backoff));
      }
      const headers = { ...(options.headers || {}) };
      const storedKey = window.localStorage.getItem("oae.api_key") || "";
      if (storedKey) headers.Authorization = `Bearer ${storedKey}`;
      if (options.body && !headers["Content-Type"]) headers["Content-Type"] = "application/json";
      const { timeoutMs, signal: callerSignal, retrySafe, ...fetchOptions } = options;
      const controller = new AbortController();
      let timedOut = false;
      const timer = setTimeout(() => { timedOut = true; controller.abort(); }, timeoutMs ?? 25000);
      const onCallerAbort = () => controller.abort();
      if (callerSignal) {
        if (callerSignal.aborted) controller.abort();
        else callerSignal.addEventListener("abort", onCallerAbort, { once: true });
      }
      try {
        const response = await fetch(path, { ...fetchOptions, method, headers, signal: controller.signal });
        const text = await response.text();
        let payload = null;
        let parsed = true;
        if (text.trim()) {
          try { payload = JSON.parse(text); } catch { parsed = false; }
        }
        if (!response.ok) {
          throw new ApiError(
            apiDetailText(payload, `Request failed (${response.status}).`),
            { status: response.status,
              retryable: [408, 425, 429, 500, 502, 503, 504].includes(response.status),
              retryAfterMs: apiRetryAfterMs(response) });
        }
        if (response.status === 204) return {};
        if (!parsed || payload === null) {
          throw new ApiError(
            "The service sent an incomplete response. Please try again.",
            { status: response.status, retryable: true,
              retryAfterMs: apiRetryAfterMs(response) });
        }
        return payload;
      } catch (error) {
        if (error?.name === "AbortError" && !timedOut) throw error; // caller cancelled
        lastError = error instanceof ApiError ? error
          : new ApiError(
              error?.name === "AbortError"
                ? "The service took too long to respond. Please try again."
                : "Network error — check your connection and try again.",
              { retryable: true });
        if ((method !== "GET" && !options.retrySafe) || !lastError.retryable || attempt === maxAttempts - 1) throw lastError;
      } finally {
        clearTimeout(timer);
        if (callerSignal) callerSignal.removeEventListener("abort", onCallerAbort);
      }
    }
    throw lastError;
  }

  function message(text, type = "") {
    const el = $("tools-message");
    if (el) { el.textContent = text; el.className = `inline-message${type ? ` message-${type}` : ""}`; }
  }

  // Premium loaders: Skeleton shimmer rows + Button loading state,
  // same family as command.js. Delayed ~300ms, aria-busy while loading,
  // honest failed state with retry, no fake percent.
  const skeletonRows = (label) => `<div class="oae-skeleton" role="status" aria-live="polite"><span class="oae-sr-only">${esc(label)}</span>${[0,1].map(() => `<div class="oae-skel-row" aria-hidden="true"><span class="oae-skel-avatar"></span><span class="oae-skel-lines"><span class="oae-skel-line oae-skel-w72"></span><span class="oae-skel-line oae-skel-w44"></span></span></div>`).join("")}</div>`;
  function setButtonLoading(btn, busy, busyLabel) {
    if (!btn) return;
    if (busy) {
      if (!btn.dataset.idleLabel) btn.dataset.idleLabel = btn.textContent;
      btn.style.minWidth = `${btn.offsetWidth}px`;
      btn.disabled = true; btn.setAttribute("aria-busy", "true");
      btn.classList.add("oae-btn-loading"); btn.textContent = busyLabel;
    } else {
      btn.disabled = false; btn.setAttribute("aria-busy", "false");
      btn.classList.remove("oae-btn-loading");
      if (btn.dataset.idleLabel) { btn.textContent = btn.dataset.idleLabel; delete btn.dataset.idleLabel; }
      btn.style.minWidth = "";
    }
  }

  async function refresh() {
    if (!$("tool-connections-list")) return;
    const listEl = $("tool-connections-list");
    listEl.setAttribute("aria-busy", "true");
    const skeletonTimer = setTimeout(() => { listEl.innerHTML = skeletonRows("Loading connected tools"); }, 300);
    try {
      const [{ connections }, { approvals }, { events }, { catalog }] = await Promise.all([
        api("/v1/tool-connections"),
        api("/v1/tool-call-approvals?status=pending"),
        api("/v1/tool-connection-events?limit=10"),
        api("/v1/tool-connections/catalog").catch(() => ({ catalog: [] })),
      ]);
      // Catalog leads (GitHub, Vercel, Web, MCP, HTTP); the token/custom
      // form stays collapsed below it in index.html.
      const ORDER = { github: 0, vercel: 1, web: 2, mcp_http: 3, http_api: 4 };
      const byKind = {};
      const rank = { connected: 0, error: 1, disconnected: 2 };
      (connections || []).forEach((c) => {
        const prev = byKind[c.kind];
        if (!prev || (rank[c.status] ?? 3) < (rank[prev.status] ?? 3)) byKind[c.kind] = c;
      });
      const catalogEl = $("tool-catalog");
      if (catalogEl) catalogEl.innerHTML = [...(catalog || [])]
        .sort((a, b) => (ORDER[a.kind] ?? 99) - (ORDER[b.kind] ?? 99))
        .map((c) => {
        const oauth = (c.auth_methods || []).find((m) => m.type === "oauth");
        const existing = byKind[c.kind];
        let actions;
        if (existing && existing.status !== "connected") {
          // One gold primary: Reconnect (stored credential) or Retry.
          actions = `
            <small class="connector-error">${existing.status === "error"
              ? `Connection error${existing.last_error ? `: ${esc(existing.last_error)}` : ""}`
              : `Disconnected${existing.account_label ? ` · ${esc(existing.account_label)}` : ""}${existing.has_credential ? " · saved credential kept" : ""}`}</small>
            <div class="tool-actions">
              ${existing.status === "error"
                ? `<button class="button button-primary" type="button" data-tool-test="${esc(existing.id)}">Retry</button>`
                : `<button class="button button-primary" type="button" data-tool-reconnect="${esc(existing.id)}">Reconnect</button>`}
              ${oauth?.available
                ? `<button class="button button-quiet" type="button" data-oauth-connect="${esc(c.kind)}">Use a different account</button>`
                : `<button class="button button-quiet" type="button" data-different-account="${esc(c.kind)}">Use a different account</button>`}
            </div>`;
        } else if (existing) {
          actions = `<small class="connector-connected">Connected${existing.account_label ? ` as ${esc(existing.account_label)}` : ""}</small>`;
        } else {
          actions = `<div class="tool-actions">
            ${oauth?.available ? `<button class="button button-primary" type="button" data-oauth-connect="${esc(c.kind)}">${esc(oauth.label)}</button>` : ""}
            <button class="button ${oauth?.available ? "button-quiet" : "button-primary"}" type="button" data-catalog-pick="${esc(c.kind)}">${oauth?.available ? "Use token instead" : "Connect"}</button>
          </div>`;
        }
        return `<article class="connector-card">
          <div class="connector-icon" aria-hidden="true">${esc(c.icon || "•")}</div>
          <div class="connector-body"><strong>${esc(c.name)}</strong> <span class="tool-kind">${esc(c.category || "")}</span>
          <small>${esc(c.description)}</small>
          ${(oauth?.scopes || []).map((x) => `<small class="connector-scope">✓ ${esc(x)}</small>`).join("")}
          ${oauth && !oauth.available && !existing ? `<small class="muted">${esc(oauth.setup_hint || "")}</small>` : ""}
          </div>
          ${actions}</article>`;
      }).join("");
      $("tool-connections-list").innerHTML = connections.length ? connections.map((c) => `
        <div class="tool-connection">
          <div><strong>${esc(c.name)}</strong> <span class="tool-kind">${esc(c.kind)}</span>
          <small><span class="status-dot ${c.status === "connected" ? "is-ok" : "is-off"}"></span>${esc(c.status)}${c.account_label ? ` · ${esc(c.account_label)}` : ""} · ${esc(c.auth_method || "token")} · ${(c.tools || []).length} tools${c.last_tested_at ? ` · tested ${esc(c.last_tested_at.slice(0, 10))}` : ""}</small>
          ${c.status === "error" && c.last_error ? `<small class="connector-error">Last error: ${esc(c.last_error)}</small>` : ""}
          ${c.status === "disconnected" && c.has_credential ? `<small>Saved credential kept — Reconnect uses it, no token needed.</small>` : ""}
          ${(c.scopes || []).length ? `<small>Scopes: ${esc(c.scopes.join(", "))}</small>` : ""}</div>
          <div class="tool-actions">
            ${c.status === "disconnected" ? `
              <button class="button button-primary" type="button" data-tool-reconnect="${esc(c.id)}">Reconnect</button>
              <button class="button button-quiet" type="button" data-different-account="${esc(c.kind)}">Use a different account</button>`
            : c.status === "error" ? `
              <button class="button button-primary" type="button" data-tool-test="${esc(c.id)}">Retry</button>
              <button class="button button-quiet" type="button" data-tool-disconnect="${esc(c.id)}">Disconnect</button>`
            : `
              <button class="button button-secondary" type="button" data-tool-test="${esc(c.id)}">Test &amp; discover</button>
              <button class="button button-quiet" type="button" data-tool-disconnect="${esc(c.id)}">Disconnect</button>`}
            <button class="button button-quiet" type="button" data-tool-delete="${esc(c.id)}">Remove</button>
          </div>
          <div class="tool-tools">${(c.tools || []).map((t) => `<span class="tool-chip" title="${esc(t.description || "")}">${esc(t.name)}${t.read_only ? "" : " · approval"}</span>`).join("")}</div>
        </div>`).join("") : '<p class="muted">No tools connected yet.</p>';
      $("tool-approvals-list").innerHTML = approvals.length ? approvals.map((a) => `
        <div class="tool-connection"><div><strong>${esc(a.tool_name)}</strong>
        <small>requested by ${esc(a.requested_by)}</small></div>
        <div class="tool-actions">
          <button class="button button-primary" type="button" data-approval-approve="${esc(a.id)}">Approve &amp; run</button>
          <button class="button button-quiet" type="button" data-approval-reject="${esc(a.id)}">Reject</button>
        </div></div>`).join("") : '<p class="muted">Nothing waiting.</p>';
      $("tool-events-list").innerHTML = events.length ? events.map((e) =>
        `<p class="tool-event">${esc(e.created_at)} — ${esc(e.event_type.replaceAll("_", " "))}</p>`).join("")
        : '<p class="muted">No activity yet.</p>';
    } catch (error) {
      message(`Connected tools failed to load: ${error.message}`);
      listEl.innerHTML = `<div class="oae-load-failed" role="alert"><strong>Connected tools failed to load: ${esc(error.message)}</strong><button type="button" class="button button-secondary oae-load-retry">Retry</button></div>`;
      listEl.querySelector(".oae-load-retry").onclick = refresh;
    } finally { clearTimeout(skeletonTimer); listEl.setAttribute("aria-busy", "false"); }
  }

  document.addEventListener("DOMContentLoaded", () => {
    const form = $("tool-connect-form");
    if (!form) return;
    const kind = $("tool-kind");
    const hints = { github: "No token needed for public repositories. Add a GitHub token (github.com/settings/tokens) for private repos.", vercel: "Paste a Vercel API token from vercel.com/account/tokens — validated on connect, stored encrypted.", mcp_http: "Any Streamable HTTP MCP server; tools are discovered and governed.", http_api: "REST API under a base URL; non-GET requests need approval.", web: "Read-only web fetch and search. No token needed." };
    const syncUrl = () => { $("tool-url-label").hidden = !["mcp_http", "http_api"].includes(kind.value); const hint = $("tool-hint"); if (hint) hint.textContent = hints[kind.value] || ""; };
    kind.addEventListener("change", syncUrl); syncUrl();
    form.addEventListener("submit", async (event) => {
      event.preventDefault();
      const submitBtn = form.querySelector('button[type="submit"]');
      setButtonLoading(submitBtn, true, "Connecting…");
      message("Connecting tool — waiting for it to respond…");
      try {
        const body = { kind: kind.value, name: $("tool-name").value.trim() };
        if (!$("tool-url-label").hidden && $("tool-url").value.trim()) body.base_url = $("tool-url").value.trim();
        if ($("tool-credential").value) body.credential = $("tool-credential").value;
        const created = await api("/v1/tool-connections", { method: "POST", body: JSON.stringify(body) });
        $("tool-credential").value = "";
        message(`Connected ${created.name}. Testing…`, "success");
        try { await api(`/v1/tool-connections/${created.id}/test`, { method: "POST" }); message("Connected and tools discovered.", "success"); }
        catch (error) { message(`Connected, but test failed: ${error.message}`); }
        refresh();
      } catch (error) { message(`Connect failed: ${error.message}`); }
      finally { setButtonLoading(submitBtn, false); }
    });
    document.addEventListener("click", async (event) => {
      const test = event.target.closest("[data-tool-test]");
      const del = event.target.closest("[data-tool-delete]");
      const approve = event.target.closest("[data-approval-approve]");
      const reject = event.target.closest("[data-approval-reject]");
      const nav = event.target.closest('[data-panel="tools"]');
      const disconnect = event.target.closest("[data-tool-disconnect]");
      const reconnect = event.target.closest("[data-tool-reconnect]");
      const oauthBtn = event.target.closest("[data-oauth-connect]");
      const pick = event.target.closest("[data-catalog-pick]");
      const different = event.target.closest("[data-different-account]");
      const actionBtn = test || del || disconnect || reconnect || oauthBtn || approve || reject;
      const busyVerb = test ? "Testing…" : del ? "Removing…" : disconnect ? "Disconnecting…" : reconnect ? "Reconnecting…"
        : oauthBtn ? "Connecting…" : approve ? "Running…" : reject ? "Rejecting…" : "";
      if (actionBtn) { setButtonLoading(actionBtn, true, busyVerb); message(`${busyVerb} waiting for the tool to respond…`); }
      try {
        if (nav) refresh();
        if (test) { await api(`/v1/tool-connections/${test.dataset.toolTest}/test`, { method: "POST" }); message("Tools discovered.", "success"); refresh(); }
        if (del) { await api(`/v1/tool-connections/${del.dataset.toolDelete}`, { method: "DELETE" }); refresh(); }
        if (reconnect) { const r = await api(`/v1/tool-connections/${reconnect.dataset.toolReconnect}/reconnect`, { method: "POST", body: "{}" }); message(`Reconnected ✓ ${(r.tools || []).length} tools verified.`, "success"); refresh(); }
        if (disconnect) { await api(`/v1/tool-connections/${disconnect.dataset.toolDisconnect}/disconnect`, { method: "POST" }); message("Disconnected. Credential kept for one-tap reconnect — Remove wipes it.", "success"); refresh(); }
        if (oauthBtn) { const r = await api(`/v1/tool-connections/oauth/${oauthBtn.dataset.oauthConnect}/start`, { method: "POST", body: JSON.stringify({ name: oauthBtn.dataset.oauthConnect }) }); window.location.href = r.authorize_url; }
        if (pick || different) {
          kind.value = (pick || different).dataset.catalogPick || different.dataset.differentAccount;
          kind.dispatchEvent(new Event("change"));
          const details = $("tool-custom-details");
          if (details) details.open = true;
          if (different) message("Paste a token for the other account, then tap Connect.");
          ($("tool-credential") || $("tool-name")).focus();
          details?.scrollIntoView({ block: "nearest" });
        }
        if (approve) { await api(`/v1/tool-call-approvals/${approve.dataset.approvalApprove}/approve`, { method: "POST", body: "{}" }); message("Approved and executed.", "success"); refresh(); }
        if (reject) { await api(`/v1/tool-call-approvals/${reject.dataset.approvalReject}/reject`, { method: "POST", body: "{}" }); refresh(); }
      } catch (error) { message(`Failed: ${error.message} — tap the action again to retry.`); }
      finally { if (actionBtn) setButtonLoading(actionBtn, false); }
    });
    const renderSkills = async (q = "") => {
      const el = $("skills-list"); if (!el) return;
      try {
        const data = await api(`/v1/skills?limit=30${q ? `&q=${encodeURIComponent(q)}` : ""}`);
        el.innerHTML = `<p class="muted">${data.installed_count} installed of ${data.count} skills</p>` +
          data.skills.map((s) => `<div class="tool-connection"><div><strong>${esc(s.name)}</strong><small>${esc(s.description)}</small></div><div class="tool-actions">${s.installed ? '<span class="connector-connected">Installed ✓</span>' : `<button class="button button-primary" type="button" data-skill-install="${esc(s.slug)}" style="min-height:44px">Install</button>`}</div></div>`).join("");
      } catch (e) { el.innerHTML = `<p class="muted">Skills failed to load: ${esc(e.message)}</p>`; }
    };
    $("skill-search")?.addEventListener("input", (e) => renderSkills(e.target.value.trim()));
    document.addEventListener("click", async (e) => {
      const b = e.target.closest("[data-skill-install]"); if (!b) return;
      setButtonLoading(b, true, "Installing…");
      try { await api(`/v1/skills/${b.dataset.skillInstall}/install`, { method: "POST", body: "{}" }); message("Skill installed ✓", "success"); renderSkills($("skill-search")?.value.trim() || ""); }
      catch (err) { message(`Install failed: ${err.message}`); setButtonLoading(b, false); }
    });
    renderSkills();
    refresh();
  });
})();
