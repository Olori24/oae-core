(() => {
  // Prompt -> plan -> approve -> build -> verify -> deploy preview.
  // Self-contained panel injected into the command center chat stage so it
  // survives layout changes in command.js; talks only to /v1/prompt-missions.
  const KEY = "oae.api_key";
  const MISSION_KEY = "oae.active_prompt_mission";
  const state = { mission: null, cursor: 0, polling: false, mounted: false };
  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const key = () => { try { return localStorage.getItem(KEY) || ""; } catch { return ""; } };

  async function api(path, options = {}) {
    const headers = { ...(options.headers || {}), Authorization: `Bearer ${key()}` };
    let r;
    try { r = await fetch(path, { ...options, headers }); }
    catch (e) {
      if ((options.method || "GET") !== "GET") throw e;
      await new Promise((res) => setTimeout(res, 600));
      r = await fetch(path, { ...options, headers });
    }
    if (r.status >= 500 && (options.method || "GET") === "GET") {
      await new Promise((res) => setTimeout(res, 600));
      r = await fetch(path, { ...options, headers });
    }
    let body = {};
    try { body = await r.json(); } catch {}
    if (!r.ok) throw new Error(typeof body.detail === "string" ? body.detail : `Request failed (${r.status})`);
    return body;
  }

  function mount() {
    if (state.mounted) return;
    const stage = document.querySelector(".oae-chat-stage");
    if (!stage || !key()) return;
    state.mounted = true;
    const panel = document.createElement("section");
    panel.id = "oae-prompt-mission";
    panel.className = "oae-pm";
    panel.setAttribute("aria-labelledby", "oae-pm-title");
    panel.innerHTML = `
      <div class="oae-pm-head">
        <div><p class="oae-pm-kicker">PROMPT → PREVIEW</p>
        <h2 id="oae-pm-title">Describe it. Approve the plan. Get a preview.</h2>
        <p class="oae-pm-sub">One prompt creates a mission: plan, approval gate, build, verify, then a static preview of the generated app with its evidence.</p></div>
        <span id="oae-pm-status" class="oae-pm-badge" hidden></span>
      </div>
      <form id="oae-pm-form" class="oae-pm-form">
        <label class="oae-pm-label" for="oae-pm-input">What should OAE build?</label>
        <textarea id="oae-pm-input" rows="2" minlength="10" maxlength="4000" required
          placeholder="Build a booking app for my solar business with quotes and customer reminders"></textarea>
        <div class="oae-pm-actions">
          <button id="oae-pm-start" class="oae-pm-primary" type="submit">Create mission &amp; plan</button>
          <span id="oae-pm-message" role="status" aria-live="polite"></span>
        </div>
      </form>
      <div id="oae-pm-body" hidden>
        <ol id="oae-pm-stages" class="oae-pm-stages" aria-label="Mission stages"></ol>
        <div id="oae-pm-plan" class="oae-pm-card"></div>
        <div id="oae-pm-gate" class="oae-pm-gate" hidden>
          <p><strong>Approval gate.</strong> Review the plan above. Approving starts the build, verification, and preview deploy jobs. Nothing is generated before you approve.</p>
          <div class="oae-pm-actions">
            <button id="oae-pm-approve" class="oae-pm-primary" type="button">Approve &amp; build</button>
            <button id="oae-pm-reject" class="oae-pm-secondary" type="button">Reject plan</button>
          </div>
        </div>
        <div id="oae-pm-preview" class="oae-pm-preview" hidden></div>
        <div id="oae-pm-retry" class="oae-pm-gate" hidden>
          <p id="oae-pm-retry-text"></p>
          <button id="oae-pm-retry-button" class="oae-pm-secondary" type="button">Retry mission</button>
        </div>
        <h3 class="oae-pm-timeline-title">Progress &amp; evidence</h3>
        <ol id="oae-pm-timeline" class="oae-pm-timeline" aria-live="polite"></ol>
        <details class="oae-pm-evidence"><summary>Full mission evidence (JSON)</summary>
        <pre id="oae-pm-evidence-json"></pre></details>
      </div>`;
    stage.prepend(panel);
    $("oae-pm-form").addEventListener("submit", (e) => { e.preventDefault(); createMission(); });
    $("oae-pm-approve").onclick = () => decide("approve");
    $("oae-pm-reject").onclick = () => decide("reject");
    $("oae-pm-retry-button").onclick = retry;
    restore();
  }

  async function restore() {
    let saved = null;
    try { saved = localStorage.getItem(MISSION_KEY); } catch {}
    if (!saved) return;
    try {
      state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(saved)}`);
      state.cursor = 0;
      render();
      poll();
    } catch { try { localStorage.removeItem(MISSION_KEY); } catch {} }
  }

  function setBusy(busy, label) {
    const start = $("oae-pm-start");
    if (start) { start.disabled = busy; start.textContent = busy ? label : "Create mission & plan"; }
    ["oae-pm-approve", "oae-pm-reject", "oae-pm-retry-button"].forEach((id) => {
      const el = $(id); if (el) el.disabled = busy;
    });
  }

  function message(text) { const el = $("oae-pm-message"); if (el) el.textContent = text || ""; }

  async function createMission() {
    const prompt = $("oae-pm-input").value.trim();
    if (prompt.length < 10) { message("Describe the product in at least 10 characters."); return; }
    setBusy(true, "Planning…");
    message("Creating mission and plan…");
    try {
      state.mission = await api("/v1/prompt-missions", {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ prompt }),
      });
      state.cursor = 0;
      $("oae-pm-timeline").innerHTML = "";
      try { localStorage.setItem(MISSION_KEY, state.mission.id); } catch {}
      message("Plan ready. Review it, then approve to build.");
      render();
      poll();
    } catch (e) { message(`Could not create mission: ${e.message}`); }
    finally { setBusy(false); }
  }

  async function decide(action) {
    if (!state.mission) return;
    setBusy(true, action === "approve" ? "Approving…" : "Rejecting…");
    message(action === "approve" ? "Approved. Build job queued…" : "Rejecting plan…");
    try {
      state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}/${action}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
      });
      render();
      poll();
    } catch (e) { message(`${action === "approve" ? "Approval" : "Rejection"} failed: ${e.message}`); }
    finally { setBusy(false); render(); }
  }

  async function retry() {
    if (!state.mission) return;
    setBusy(true, "Retrying…");
    try {
      state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}/retry`, { method: "POST" });
      render();
      poll();
    } catch (e) { message(`Retry failed: ${e.message}`); }
    finally { setBusy(false); render(); }
  }

  async function poll() {
    if (state.polling || !state.mission) return;
    state.polling = true;
    try {
      for (let attempt = 0; attempt < 200 && state.mission; attempt++) {
        const result = await api(
          `/v1/prompt-missions/${encodeURIComponent(state.mission.id)}/events?after=${state.cursor}&timeout=10`
        );
        state.cursor = result.cursor;
        (result.events || []).forEach(appendEvent);
        state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}`);
        render();
        if (result.terminal || state.mission.status === "awaiting_approval") break;
      }
    } catch (e) {
      message(`Progress polling paused: ${e.message}. Reload to resume watching this mission.`);
    } finally { state.polling = false; }
  }

  function appendEvent(event) {
    const list = $("oae-pm-timeline");
    if (!list || list.querySelector(`[data-seq="${event.seq}"]`)) return;
    const item = document.createElement("li");
    item.dataset.seq = event.seq;
    item.innerHTML = `<span class="oae-pm-event-type">${esc(event.event_type)}</span>
      <span>${esc(event.message)}</span>
      <time>${esc(new Date(event.created_at).toLocaleTimeString())}</time>`;
    list.appendChild(item);
  }

  const STAGE_ICON = { completed: "✓", running: "…", awaiting: "◐", pending: "○", failed: "✕", rejected: "✕", blocked: "⊘" };

  function render() {
    const mission = state.mission;
    if (!mission) return;
    $("oae-pm-body").hidden = false;
    const badge = $("oae-pm-status");
    badge.hidden = false;
    badge.textContent = mission.status.replace(/_/g, " ").toUpperCase();
    badge.dataset.status = mission.status;
    $("oae-pm-stages").innerHTML = (mission.stages || []).map((stage) => `
      <li class="oae-pm-stage" data-status="${esc(stage.status)}">
        <span class="oae-pm-stage-icon" aria-hidden="true">${STAGE_ICON[stage.status] || "○"}</span>
        <span class="oae-pm-stage-title">${esc(stage.title)}</span>
        <span class="oae-pm-stage-status">${esc(stage.status.replace(/_/g, " "))}</span>
        ${stage.detail ? `<small>${esc(stage.detail)}</small>` : ""}
      </li>`).join("");
    const brief = mission.brief || {};
    const workflows = (brief.core_workflows || []).slice(0, 6).map((w) => `<li>${esc(w)}</li>`).join("");
    const missing = (brief.missing || []).slice(0, 6).map((w) => `<li>${esc(w)}</li>`).join("");
    const planSteps = ((mission.plan || {}).steps || []).map(
      (step) => `<li><strong>${esc(step.id)}</strong> · ${esc(step.purpose || "")}</li>`).join("");
    $("oae-pm-plan").innerHTML = `
      <p class="oae-pm-kicker">PLAN · ${esc(mission.name)}</p>
      <p>${esc(brief.problem || mission.prompt)}</p>
      ${workflows ? `<h4>Core workflows</h4><ol>${workflows}</ol>` : ""}
      ${planSteps ? `<h4>Engineering plan</h4><ol>${planSteps}</ol>` : ""}
      ${missing ? `<h4>Still missing before a full build</h4><ol>${missing}</ol>` : ""}`;
    $("oae-pm-gate").hidden = mission.status !== "awaiting_approval";
    const preview = $("oae-pm-preview");
    if (mission.status === "preview_ready" && mission.preview_url) {
      const build = (mission.evidence || {}).build || {};
      const verification = (mission.evidence || {}).verification || {};
      preview.hidden = false;
      preview.innerHTML = `
        <p class="oae-pm-kicker">PREVIEW DEPLOYED</p>
        <p><a class="oae-pm-preview-link" href="${esc(mission.preview_url)}" target="_blank" rel="noopener">Open the generated app preview ↗</a></p>
        <p class="oae-pm-sub">Static preview of the generated scaffold — not a production deployment.
        Workspace <code>${esc(build.workspace_id || mission.workspace_id || "")}</code> ·
        ${esc(build.file_count ?? "?")} files · verification ${verification.verified ? "passed" : "not passed"}.</p>`;
    } else {
      preview.hidden = true;
      preview.innerHTML = "";
    }
    const retryBox = $("oae-pm-retry");
    if (["failed", "verification_failed"].includes(mission.status)) {
      retryBox.hidden = false;
      $("oae-pm-retry-text").textContent = mission.status === "verification_failed"
        ? "Verification did not pass, so the preview was not deployed. Retry regenerates and re-verifies."
        : "A stage failed. The timeline above shows where; retry resumes from the failed stage.";
    } else {
      retryBox.hidden = true;
    }
    $("oae-pm-evidence-json").textContent = JSON.stringify(
      { id: mission.id, status: mission.status, stages: mission.stages, evidence: mission.evidence }, null, 2);
  }

  const boot = setInterval(() => {
    mount();
    if (state.mounted) clearInterval(boot);
  }, 300);
  window.addEventListener("storage", mount);
})();
