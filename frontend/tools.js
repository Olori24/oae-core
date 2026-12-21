(() => {
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

  async function api(path, options = {}) {
    const key = window.localStorage.getItem("oae.api_key") || "";
    const headers = { ...(options.headers || {}) };
    if (key) headers.Authorization = `Bearer ${key}`;
    if (options.body) headers["Content-Type"] = "application/json";
    const response = await fetch(path, { ...options, headers });
    let payload = {};
    try { payload = await response.json(); } catch { /* status fallback */ }
    if (!response.ok && response.status !== 202) {
      throw new Error(typeof payload.detail === "string" ? payload.detail : `Request failed (${response.status}).`);
    }
    return payload;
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
      const catalogEl = $("tool-catalog");
      if (catalogEl) catalogEl.innerHTML = (catalog || []).map((c) => {
        const oauth = (c.auth_methods || []).find((m) => m.type === "oauth");
        return `<article class="connector-card">
          <div class="connector-icon" aria-hidden="true">${esc(c.icon || "•")}</div>
          <div class="connector-body"><strong>${esc(c.name)}</strong> <span class="tool-kind">${esc(c.category || "")}</span>
          <small>${esc(c.description)}</small>
          ${(oauth?.scopes || []).map((x) => `<small class="connector-scope">✓ ${esc(x)}</small>`).join("")}
          ${oauth && !oauth.available ? `<small class="muted">${esc(oauth.setup_hint || "")}</small>` : ""}
          </div>
          <div class="tool-actions">
            ${oauth?.available ? `<button class="button button-primary" type="button" data-oauth-connect="${esc(c.kind)}">${esc(oauth.label)}</button>` : ""}
            <button class="button button-secondary" type="button" data-catalog-pick="${esc(c.kind)}">${oauth?.available ? "Use token instead" : "Connect"}</button>
          </div></article>`;
      }).join("");
      $("tool-connections-list").innerHTML = connections.length ? connections.map((c) => `
        <div class="tool-connection">
          <div><strong>${esc(c.name)}</strong> <span class="tool-kind">${esc(c.kind)}</span>
          <small><span class="status-dot ${c.status === "connected" ? "is-ok" : "is-off"}"></span>${esc(c.status)}${c.account_label ? ` · ${esc(c.account_label)}` : ""} · ${esc(c.auth_method || "token")} · ${(c.tools || []).length} tools${c.last_tested_at ? ` · tested ${esc(c.last_tested_at.slice(0, 10))}` : ""}${c.last_error ? ` · ${esc(c.last_error)}` : ""}</small>
          ${(c.scopes || []).length ? `<small>Scopes: ${esc(c.scopes.join(", "))}</small>` : ""}</div>
          <div class="tool-actions">
            <button class="button button-secondary" type="button" data-tool-test="${esc(c.id)}">Test &amp; discover</button>
            ${c.status !== "disconnected" ? `<button class="button button-quiet" type="button" data-tool-disconnect="${esc(c.id)}">Disconnect</button>` : `<button class="button button-secondary" type="button" data-tool-reconnect="${esc(c.id)}">Reconnect</button>`}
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
        if (pick) { kind.value = pick.dataset.catalogPick; kind.dispatchEvent(new Event("change")); $("tool-name").focus(); }
        if (approve) { await api(`/v1/tool-call-approvals/${approve.dataset.approvalApprove}/approve`, { method: "POST", body: "{}" }); message("Approved and executed.", "success"); refresh(); }
        if (reject) { await api(`/v1/tool-call-approvals/${reject.dataset.approvalReject}/reject`, { method: "POST", body: "{}" }); refresh(); }
      } catch (error) { message(`Failed: ${error.message} — tap the action again to retry.`); }
      finally { if (actionBtn) setButtonLoading(actionBtn, false); }
    });
    refresh();
  });
})();
