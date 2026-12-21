(() => {
  // Prompt -> plan -> approve -> build -> verify -> deploy preview.
  // Single-chat design: there is no second composer/panel in the chat stage.
  // The one composer in command.js dispatches "oae:build-prompt"; plan,
  // approval and preview live in a bottom sheet opened on demand, so the
  // conversation screen stays free and calm.
  const KEY = "oae.api_key";
  const MISSION_KEY = "oae.active_prompt_mission";
  const state = { mission: null, cursor: 0, polling: false, mounted: false, open: false, notifiedKey: "", lastPrompt: "", toolApprovals: [], approvalsAt: 0, executionApprovalWaiting: false, submissions: null, submissionsAt: 0, submissionsMission: "" };
  // Premium loaders (premium_css_loaders skill), same OAE family as
  // command.js: Skeleton shimmer rows for the stage list, Orbit dots
  // beside clear status text while a stage runs, Button loading state
  // for approve/reject/retry. No fake percent — queued / running /
  // waiting / failed / done come from the mission's real status.
  const LOADER_DELAY_MS = 300;
  const orbitDots = `<span class="oae-orbit-dots" aria-hidden="true"><span></span><span></span><span></span></span>`;
  const stageSkeleton = (label) => `<li class="oae-skeleton oae-pm-skeleton" role="status" aria-live="polite"><span class="oae-sr-only">${esc(label)}</span>${[0,1,2].map(() => `<span class="oae-skel-row" aria-hidden="true"><span class="oae-skel-avatar"></span><span class="oae-skel-lines"><span class="oae-skel-line oae-skel-w72"></span><span class="oae-skel-line oae-skel-w44"></span></span></span>`).join("")}</li>`;
  function honestMissionStatus(mission) {
    const stages = mission.stages || [];
    const running = stages.find((s) => s.status === "running");
    if (running) return `Running — ${running.title}`;
    return {
      queued: "Queued — waiting for a worker",
      planning: "Running — preparing the plan",
      awaiting_approval: "Waiting for your approval — nothing is generated yet",
      building: "Running — building",
      verifying: "Running — verifying",
      deploying: "Running — deploying the preview",
      preview_ready: "Done — preview ready",
      completed: "Done",
      failed: "Failed — see the stage timeline, then retry",
      verification_failed: "Failed — verification did not pass",
      rejected: "Rejected",
      blocked: "Blocked",
    }[mission.status] || (stages.some((s) => s.status === "pending")
      ? "Queued — waiting for the next stage" : "Waiting");
  }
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
    const center = $("oae-command-center");
    const header = document.querySelector(".oae-command-header");
    if (!center || !header || !key()) return;
    state.mounted = true;
    const toggle = document.createElement("button");
    toggle.id = "oae-pm-toggle";
    toggle.type = "button";
    toggle.className = "oae-pm-toggle";
    toggle.setAttribute("aria-expanded", "false");
    toggle.setAttribute("aria-controls", "oae-prompt-mission");
    toggle.innerHTML = `Preview <span id="oae-pm-toggle-dot" class="oae-pm-toggle-dot" hidden></span>`;
    header.appendChild(toggle);
    toggle.onclick = () => setOpen(!state.open);

    const backdrop = document.createElement("div");
    backdrop.id = "oae-pm-backdrop";
    backdrop.className = "oae-pm-backdrop";
    backdrop.hidden = true;
    backdrop.onclick = () => setOpen(false);
    center.appendChild(backdrop);

    const panel = document.createElement("section");
    panel.id = "oae-prompt-mission";
    panel.className = "oae-pm oae-pm-sheet";
    panel.hidden = true;
    panel.setAttribute("role", "dialog");
    panel.setAttribute("aria-busy", "false");
    panel.setAttribute("aria-labelledby", "oae-pm-title");
    panel.innerHTML = `
      <div class="oae-pm-grab" aria-hidden="true"></div>
      <div class="oae-pm-head">
        <div><p class="oae-pm-kicker">PLAN &amp; PREVIEW</p>
        <h2 id="oae-pm-title">Your build, when you want it.</h2>
        <p class="oae-pm-sub">Plan, approval gate, build, verify, then the preview — kept out of the conversation until you open it.</p></div>
        <span id="oae-pm-status" class="oae-pm-badge" hidden></span>
        <button id="oae-pm-close" class="oae-pm-close" type="button" aria-label="Close preview"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 6l12 12M18 6L6 18"/></svg></button>
      </div>
      <p id="oae-pm-message" class="oae-pm-message" role="status" aria-live="polite"></p>
      <p id="oae-pm-honest-status" class="oae-pm-honest-status" role="status" aria-live="polite" hidden></p>
      <div id="oae-pm-empty" class="oae-pm-empty">
        <p>No build yet. Describe what to build in the chat below — for example, “Build a booking app for my solar business” — and the plan will appear here.</p>
      </div>
      <div id="oae-pm-body" hidden>
        <ol id="oae-pm-stages" class="oae-pm-stages" aria-label="Mission stages"></ol>
        <div id="oae-pm-plan" class="oae-pm-card"></div>
        <p id="oae-pm-watchdog" class="oae-pm-message" role="status" aria-live="polite" hidden></p>
        <div id="oae-pm-gate" class="oae-pm-gate" hidden>
          <p><strong>Approval gate.</strong> Review the plan above. Approving starts the build, verification, and preview deploy jobs. Nothing is generated before you approve.</p>
          <div class="oae-pm-actions">
            <button id="oae-pm-approve" class="oae-pm-primary" type="button">Approve &amp; build</button>
            <button id="oae-pm-reject" class="oae-pm-secondary" type="button">Reject plan</button>
          </div>
        </div>
        <div id="oae-pm-preview" class="oae-pm-preview" hidden></div>
        <div id="oae-pm-submissions" class="oae-pm-submissions" hidden></div>
        <div id="oae-pm-retry" class="oae-pm-gate" hidden>
          <p id="oae-pm-retry-text"></p>
          <button id="oae-pm-retry-button" class="oae-pm-secondary" type="button">Retry mission</button>
        </div>
        <div id="oae-pm-poll-retry" class="oae-pm-gate" hidden>
          <p id="oae-pm-poll-retry-text"></p>
          <button id="oae-pm-poll-retry-button" class="oae-pm-secondary" type="button">Resume watching</button>
        </div>
        <h3 class="oae-pm-timeline-title">Progress &amp; evidence</h3>
        <ol id="oae-pm-timeline" class="oae-pm-timeline" aria-live="polite"></ol>
        <details class="oae-pm-evidence"><summary>Full mission evidence (JSON)</summary>
        <pre id="oae-pm-evidence-json"></pre></details>
      </div>`;
    const approvalsBar = document.createElement("section");
    approvalsBar.id = "oae-approvals-bar";
    approvalsBar.className = "oae-approvals-bar";
    approvalsBar.hidden = true;
    approvalsBar.setAttribute("role", "status");
    approvalsBar.setAttribute("aria-live", "polite");
    approvalsBar.setAttribute("aria-label", "Approvals waiting");
    const composerWrap = center.querySelector(".oae-composer-wrap");
    const brainBanner = $("oae-brain-banner");
    if (composerWrap && brainBanner) composerWrap.insertBefore(approvalsBar, brainBanner);
    else if (composerWrap) composerWrap.prepend(approvalsBar);
    center.appendChild(panel);
    $("oae-pm-close").onclick = () => setOpen(false);
    $("oae-pm-approve").onclick = () => decide("approve");
    $("oae-pm-reject").onclick = () => decide("reject");
    $("oae-pm-retry-button").onclick = retry;
    $("oae-pm-poll-retry-button").onclick = () => { $("oae-pm-poll-retry").hidden = true; message("Watching again — queued and running stages will update here."); poll(); };
    document.addEventListener("keydown", (e) => { if (e.key === "Escape" && state.open) setOpen(false); });
    // Swipe down on the sheet header/grab closes it on touch devices.
    let touchY = null;
    panel.addEventListener("touchstart", (e) => { touchY = e.changedTouches?.[0]?.clientY ?? null; }, { passive: true });
    panel.addEventListener("touchend", (e) => {
      const y = e.changedTouches?.[0]?.clientY;
      if (touchY !== null && y !== undefined && y - touchY > 70 && panel.scrollTop <= 0) setOpen(false);
      touchY = null;
    }, { passive: true });
    window.addEventListener("oae:build-prompt", (e) => createMission(e.detail?.prompt || ""));
    window.addEventListener("oae:iterate-prompt", (e) => iterateMission(e.detail?.prompt || ""));
    restore();
    refreshToolApprovals(true);
    window.addEventListener("focus", () => refreshToolApprovals(true));
    window.addEventListener("oae:execution-approval", (event) => {
      state.executionApprovalWaiting = !!event.detail?.waiting;
      renderApprovals();
    });
  }

  function setOpen(open) {
    state.open = open;
    const panel = $("oae-prompt-mission");
    const backdrop = $("oae-pm-backdrop");
    const toggle = $("oae-pm-toggle");
    if (panel) panel.hidden = !open;
    if (backdrop) backdrop.hidden = !open;
    if (toggle) toggle.setAttribute("aria-expanded", open ? "true" : "false");
    document.body.classList.toggle("oae-pm-open", open);
    if (open) $("oae-pm-close")?.focus();
  }

  async function restore() {
    let saved = null;
    try { saved = localStorage.getItem(MISSION_KEY); } catch {}
    if (!saved) {
      // Persistent across devices: mission lives server-side per
      // workspace, so a fresh browser restores the latest build.
      try {
        const list = await api("/v1/prompt-missions?limit=1");
        if (Array.isArray(list) && list[0]?.id) {
          saved = list[0].id;
          try { localStorage.setItem(MISSION_KEY, saved); } catch {}
        }
      } catch {}
    }
    if (!saved) return;
    const panel = $("oae-prompt-mission");
    panel?.setAttribute("aria-busy", "true");
    const skeletonTimer = setTimeout(() => {
      const stages = $("oae-pm-stages");
      if (stages && !state.mission) { $("oae-pm-empty").hidden = true; $("oae-pm-body").hidden = false; stages.innerHTML = stageSkeleton("Loading your build"); }
    }, LOADER_DELAY_MS);
    try {
      state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(saved)}`);
      state.cursor = 0;
      render();
      poll();
    } catch { try { localStorage.removeItem(MISSION_KEY); } catch {} }
    finally { clearTimeout(skeletonTimer); panel?.setAttribute("aria-busy", "false"); }
  }

  const BUSY_VERB = { "oae-pm-approve": "Approving…", "oae-pm-reject": "Rejecting…", "oae-pm-retry-button": "Retrying…" };
  function setBusy(busy, activeId) {
    $("oae-prompt-mission")?.setAttribute("aria-busy", busy ? "true" : "false");
    ["oae-pm-approve", "oae-pm-reject", "oae-pm-retry-button"].forEach((id) => {
      const el = $(id); if (!el) return;
      el.disabled = busy;
      if (busy && id === activeId) {
        if (!el.dataset.idleLabel) el.dataset.idleLabel = el.textContent;
        el.style.minWidth = `${el.offsetWidth}px`;
        el.setAttribute("aria-busy", "true");
        el.classList.add("oae-btn-loading");
        el.textContent = BUSY_VERB[id];
      } else if (!busy) {
        el.setAttribute("aria-busy", "false");
        el.classList.remove("oae-btn-loading");
        if (el.dataset.idleLabel) { el.textContent = el.dataset.idleLabel; delete el.dataset.idleLabel; }
        el.style.minWidth = "";
      }
    });
  }

  function message(text) { const el = $("oae-pm-message"); if (el) el.textContent = text || ""; }

  const FAILED_STATUSES = ["failed", "verification_failed", "rejected", "blocked"];
  // A build that fails while the sheet is closed used to fail silently:
  // the message lived inside the hidden panel and the toggle dot only
  // lit for awaiting-approval/preview-ready. Surface it on the toggle
  // and via the app toast, once per mission+status.
  function notifyIfFailed(mission) {
    if (!mission || !FAILED_STATUSES.includes(mission.status)) return;
    const key = `${mission.id}:${mission.status}`;
    if (state.notifiedKey === key) return;
    state.notifiedKey = key;
    const label = mission.status.replace(/_/g, " ");
    const toggle = $("oae-pm-toggle");
    if (toggle) {
      toggle.setAttribute("aria-label", `Preview — build ${label}. Open to see what happened and retry.`);
      toggle.firstChild.textContent = `Preview — ${label} `;
    }
    if (!state.open) {
      const t = $("toast");
      if (t) {
        t.hidden = false;
        t.textContent = `Build ${label} — tap Preview to see what happened and retry.`;
        setTimeout(() => { t.hidden = true; }, 6000);
      }
    }
  }

  async function createMission(rawPrompt) {
    const prompt = String(rawPrompt || "").trim();
    if (prompt.length < 10) { message("Describe the product in at least 10 characters in the chat."); setOpen(true); return; }
    state.lastPrompt = prompt;
    setBusy(true);
    message("Queued — creating your mission and plan…");
    const skeletonTimer = setTimeout(() => {
      const stages = $("oae-pm-stages");
      if (stages) { $("oae-pm-empty").hidden = true; $("oae-pm-body").hidden = false; stages.innerHTML = stageSkeleton("Creating your mission and plan"); }
    }, LOADER_DELAY_MS);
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
      setOpen(true);
      poll();
    } catch (e) {
      message(`Failed to create mission: ${e.message}`);
      setOpen(true);
      const box = $("oae-pm-poll-retry");
      if (box) {
        box.hidden = false;
        $("oae-pm-poll-retry-text").textContent = "The mission was not created. Retry sends the same prompt again — no duplicate build.";
        const btn = $("oae-pm-poll-retry-button");
        btn.textContent = "Retry creating mission";
        btn.onclick = () => { box.hidden = true; createMission(state.lastPrompt); };
      }
    }
    finally { clearTimeout(skeletonTimer); setBusy(false); }
  }

  async function decide(action) {
    if (!state.mission) return;
    setBusy(true, action === "approve" ? "oae-pm-approve" : "oae-pm-reject");
    message(action === "approve" ? "Queued — build job is waiting for a worker…" : "Rejecting plan…");
    try {
      state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}/${action}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
      });
      render();
      poll();
    } catch (e) { message(`${action === "approve" ? "Approval" : "Rejection"} failed: ${e.message}`); if (!state.open) setOpen(true); }
    finally { setBusy(false); render(); }
  }

  async function retry() {
    if (!state.mission) return;
    setBusy(true, "oae-pm-retry-button");
    message("Queued — retry is waiting for a worker…");
    try {
      state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}/retry`, { method: "POST" });
      render();
      poll();
    } catch (e) { message(`Retry failed: ${e.message}`); if (!state.open) setOpen(true); }
    finally { setBusy(false); render(); }
  }

  async function iterateMission(rawPrompt) {
    const prompt = String(rawPrompt || "").trim();
    if (!state.mission || prompt.length < 3) return;
    setBusy(true);
    message("Queued — applying your correction to the same app…");
    try {
      state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}/iterate`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ prompt }),
      });
      message("Correction queued — same live URL, new version when verified.");
      render(); setOpen(true); poll();
    } catch (e) { message(`Correction failed: ${e.message}`); setOpen(true); }
    finally { setBusy(false); render(); }
  }

  async function rollbackMission(version) {
    if (!state.mission) return;
    setBusy(true);
    try {
      state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}/rollback`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ version }),
      });
      message(`Rolled back to version ${version} — same live URL.`);
      render();
    } catch (e) { message(`Rollback failed: ${e.message}`); }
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
        state.mission = result.mission
          || await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}`);
        render();
        if (result.terminal || state.mission.status === "awaiting_approval") break;
        if (attempt === 199) throw new Error("still not finished after a long wait");
      }
    } catch (e) {
      // Honest timeout: watching stopped, the build itself may not have.
      // Surface a resume wired to the existing poll, plus the mission
      // retry when the watchdog already says one is available.
      message(`Timed out watching progress: ${e.message}. The build has not been marked failed.`);
      const box = $("oae-pm-poll-retry");
      if (box) {
        box.hidden = false;
        $("oae-pm-poll-retry-text").textContent = "Watching timed out. Resume watching to see the real queued / running / failed state, or retry the mission if it is stuck.";
        const btn = $("oae-pm-poll-retry-button");
        btn.textContent = "Resume watching";
        btn.onclick = () => { box.hidden = true; message("Watching again — queued and running stages will update here."); poll(); };
      }
      if (!state.open) setOpen(true);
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

  const STAGE_ICON = { completed: "Done", running: "Running", awaiting: "Waiting", pending: "Queued", failed: "Failed", rejected: "Rejected", blocked: "Blocked" };


  async function refreshToolApprovals(force = false) {
    if (!force && Date.now() - state.approvalsAt < 15000) return;
    state.approvalsAt = Date.now();
    try {
      const result = await api("/v1/tool-call-approvals?status=pending");
      state.toolApprovals = Array.isArray(result.approvals) ? result.approvals : [];
    } catch { state.toolApprovals = state.toolApprovals || []; }
    renderApprovals();
  }

  async function decideToolApproval(id, action, button) {
    if (button) { button.disabled = true; button.textContent = action === "approve" ? "Approving…" : "Rejecting…"; }
    try {
      await api(`/v1/tool-call-approvals/${encodeURIComponent(id)}/${action}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
      });
      message(action === "approve" ? "Approved and executed." : "Tool call rejected.");
    } catch (e) {
      message(/another approver|Approver role|Self-approval/i.test(e.message)
        ? "Another approver must decide this one."
        : `Approval failed: ${e.message}`);
      setOpen(true);
    } finally {
      await refreshToolApprovals(true);
      renderApprovals();
    }
  }

  function renderApprovals() {
    const bar = $("oae-approvals-bar");
    if (!bar) return;
    const mission = state.mission;
    const rows = [];
    if (mission?.status === "awaiting_approval") {
      rows.push(`<div class="oae-approval-row">
        <span><strong>Plan ready:</strong> ${esc(mission.name || "your build")} is waiting for approval.</span>
        <span class="oae-approval-actions">
          <button type="button" class="oae-approval-primary" data-approval-mission="approve">Approve &amp; build</button>
          <button type="button" class="oae-approval-quiet" data-approval-mission="review">Review</button>
          <button type="button" class="oae-approval-quiet" data-approval-mission="reject">Reject</button>
        </span></div>`);
    }
    if (state.executionApprovalWaiting) {
      rows.push(`<div class="oae-approval-row"><span><strong>Execution approval waiting.</strong> Another approver must decide before OAE can mutate the workspace.</span></div>`);
    }
    (state.toolApprovals || []).slice(0, 3).forEach((approval) => {
      rows.push(`<div class="oae-approval-row">
        <span><strong>Tool write waiting:</strong> ${esc(approval.tool_name || "connected tool")} needs approval before it runs.</span>
        <span class="oae-approval-actions">
          <button type="button" class="oae-approval-primary" data-approval-tool="${esc(approval.id)}" data-approval-action="approve">Approve &amp; run</button>
          <button type="button" class="oae-approval-quiet" data-approval-tool="${esc(approval.id)}" data-approval-action="reject">Reject</button>
        </span></div>`);
    });
    if ((state.toolApprovals || []).length > 3) {
      rows.push(`<div class="oae-approval-row"><span>${state.toolApprovals.length - 3} more tool approvals waiting.</span></div>`);
    }
    bar.hidden = rows.length === 0;
    bar.innerHTML = rows.join("");
    bar.querySelectorAll("[data-approval-mission]").forEach((button) => {
      button.onclick = () => {
        if (button.dataset.approvalMission === "review") setOpen(true);
        else decide(button.dataset.approvalMission);
      };
    });
    bar.querySelectorAll("[data-approval-tool]").forEach((button) => {
      button.onclick = () => decideToolApproval(
        button.dataset.approvalTool, button.dataset.approvalAction, button);
    });
  }

  async function refreshSubmissions(force = false) {
    const mission = state.mission;
    const box = $("oae-pm-submissions");
    if (!mission || !box || !(mission.live_url || mission.current_version)) {
      if (box) box.hidden = true;
      return;
    }
    if (!force && state.submissionsMission === mission.id
        && Date.now() - state.submissionsAt < 10000) return;
    state.submissionsAt = Date.now();
    state.submissionsMission = mission.id;
    try {
      const result = await api(`/v1/prompt-missions/${encodeURIComponent(mission.id)}/submissions`);
      state.submissions = result;
    } catch {
      state.submissions = null;
      box.hidden = true;
      return;
    }
    const submissions = state.submissions.submissions || [];
    box.hidden = false;
    box.innerHTML = `<p class="oae-pm-kicker">CUSTOMER ORDERS &amp; BOOKINGS</p>
      <p class="oae-pm-sub">${state.submissions.pending_count} pending · ₦${Number(state.submissions.total_ngn || 0).toLocaleString()} total. Only your workspace can see these details.</p>
      ${submissions.length ? submissions.slice(0, 20).map((item) => `
        <div class="oae-pm-submission">
          <span><strong>${esc(item.customer_name)}</strong> · ${esc(item.phone)}<br>
          <span class="oae-pm-sub">${esc((item.items || []).map((x) => `${x.quantity} × ${x.name}`).join(", "))}${item.scheduled_date ? ` · ${esc(item.scheduled_date)}` : ""} · ₦${Number(item.total_ngn || 0).toLocaleString()} · ${esc(item.status)}</span></span>
          ${item.status === "pending" ? `<button type="button" class="oae-pm-secondary" data-submission-done="${esc(item.id)}">Mark done</button>` : ""}
        </div>`).join("") : '<p class="oae-pm-sub">No customer submissions yet. Share the live app link and orders will appear here.</p>'}`;
    box.querySelectorAll("[data-submission-done]").forEach((button) => {
      button.onclick = async () => {
        button.disabled = true;
        button.textContent = "Saving…";
        try {
          await api(`/v1/prompt-missions/${encodeURIComponent(mission.id)}/submissions/${encodeURIComponent(button.dataset.submissionDone)}`, {
            method: "PATCH", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ status: "done" }),
          });
          await refreshSubmissions(true);
        } catch (e) { message(`Could not update submission: ${e.message}`); }
      };
    });
  }

  function render() {
    const mission = state.mission;
    if (!mission) return;
    $("oae-pm-empty").hidden = true;
    $("oae-pm-body").hidden = false;
    const dot = $("oae-pm-toggle-dot");
    if (dot) dot.hidden = !["awaiting_approval", "preview_ready", ...FAILED_STATUSES].includes(mission.status) && !(mission.watchdog || {}).stale;
    notifyIfFailed(mission);
    if (!FAILED_STATUSES.includes(mission.status)) {
      const toggle = $("oae-pm-toggle");
      if (toggle && toggle.firstChild?.textContent !== "Preview ") {
        toggle.firstChild.textContent = "Preview ";
        toggle.removeAttribute("aria-label");
      }
    }
    $("oae-prompt-mission")?.setAttribute("aria-busy",
      ["queued", "planning", "building", "verifying", "deploying"].includes(mission.status)
      || (mission.stages || []).some((s) => s.status === "running") ? "true" : "false");
    const honest = $("oae-pm-honest-status");
    if (honest) {
      const active = ["queued", "planning", "building", "verifying", "deploying"].includes(mission.status)
        || (mission.stages || []).some((s) => s.status === "running");
      honest.hidden = false;
      honest.dataset.status = mission.status;
      honest.innerHTML = `${active ? orbitDots : ""}<span>${esc(honestMissionStatus(mission))}</span>`;
    }
    const badge = $("oae-pm-status");
    badge.hidden = false;
    badge.textContent = mission.status.replace(/_/g, " ").toUpperCase();
    badge.dataset.status = mission.status;
    $("oae-pm-stages").innerHTML = (mission.stages || []).map((stage) => `
      <li class="oae-pm-stage" data-status="${esc(stage.status)}">
        <span class="oae-pm-stage-icon" data-status="${esc(stage.status)}" aria-hidden="true">${stage.status === "running" ? orbitDots : ""}</span>
        <span class="oae-pm-stage-title">${esc(stage.title)}</span>
        <span class="oae-pm-stage-status">${esc({pending: "queued", awaiting: "waiting"}[stage.status] || stage.status.replace(/_/g, " "))}</span>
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
    // Keep the live link during an iterate rebuild: the previous
    // version is still up at the same URL until the new one verifies.
    if ((mission.live_url || mission.preview_url)
        && (mission.status === "preview_ready" || mission.current_version)) {
      const build = (mission.evidence || {}).build || {};
      const verification = (mission.evidence || {}).verification || {};
      preview.hidden = false;
      preview.innerHTML = `
        <div class="oae-pm-success"><svg class="oae-pm-success-check" viewBox="0 0 40 40" aria-hidden="true"><circle cx="20" cy="20" r="18"/><path d="M12 21l6 6 11-12"/></svg><p class="oae-pm-kicker" style="margin:0">${mission.status === "preview_ready" ? "Done — your app is live" : "Updating — previous version still live"}${mission.current_version ? ` (version ${esc(mission.current_version)})` : ""}</p></div>
        <p><a class="oae-pm-preview-link" href="${esc((mission.live_url || mission.preview_url))}" target="_blank" rel="noopener">Open the generated app preview ↗</a></p>
        <p class="oae-pm-sub">Static preview of the generated scaffold — not a production deployment.
        Workspace <code>${esc(build.workspace_id || mission.workspace_id || "")}</code> ·
        ${esc(build.file_count ?? "?")} files · verification ${verification.verified ? "passed" : "not passed"}.</p>
        <p class="oae-pm-sub">Not right yet? Just prompt a correction in chat — “add …”, “rename it to …”, “make it purple” — OAE updates this same app at the same URL.</p>
        ${(mission.versions || []).length ? `<div class="oae-pm-versions"><p class="oae-pm-kicker">VERSIONS</p>${mission.versions.slice().reverse().map((v) => `
          <div class="oae-pm-version"><span><b>v${esc(v.version)}</b> ${esc(v.summary || v.prompt || "")}</span>
          ${v.version !== mission.current_version ? `<button type="button" class="oae-pm-secondary" data-rollback="${esc(v.version)}">Roll back</button>` : "<span>current</span>"}</div>`).join("")}</div>` : ""}`;
      preview.querySelectorAll("[data-rollback]").forEach((b) =>
        b.addEventListener("click", () => rollbackMission(Number(b.dataset.rollback))));
    } else {
      preview.hidden = true;
      preview.innerHTML = "";
    }
    const watchdog = mission.watchdog || {};
    const watchdogEl = $("oae-pm-watchdog");
    if (watchdogEl) {
      const showWatchdog = Boolean(watchdog.message || watchdog.stale);
      watchdogEl.hidden = !showWatchdog;
      watchdogEl.textContent = showWatchdog
        ? `Watchdog: ${watchdog.message || "build looks stuck"}${watchdog.seconds_waiting != null ? ` (waiting ${watchdog.seconds_waiting}s)` : ""}`
        : "";
    }
    const retryBox = $("oae-pm-retry");
    if (["failed", "verification_failed"].includes(mission.status) || watchdog.retry_available) {
      retryBox.hidden = false;
      $("oae-pm-retry-text").textContent = mission.status === "verification_failed"
        ? "Verification did not pass, so the preview was not deployed. Retry regenerates and re-verifies."
        : watchdog.stale
          ? "This build looks stuck. Retry reclaims/drains the queue or requeues the stage — no duplicate build."
          : "A stage failed. The timeline above shows where; retry resumes from the failed stage.";
      $("oae-pm-retry-button").textContent = watchdog.stale ? "Retry stuck build" : "Retry mission";
    } else {
      retryBox.hidden = true;
    }
    renderApprovals();
    refreshToolApprovals();
    refreshSubmissions();
    $("oae-pm-evidence-json").textContent = JSON.stringify(
      { id: mission.id, status: mission.status, stages: mission.stages, evidence: mission.evidence }, null, 2);
  }

  window.OAEPromptMission = { create: createMission, iterate: iterateMission,
    canIterate: () => Boolean(state.mission && ["preview_ready", "failed", "verification_failed"].includes(state.mission.status)),
    current: () => state.mission,
    open: () => setOpen(true), close: () => setOpen(false), toggle: () => setOpen(!state.open) };

  const boot = setInterval(() => {
    mount();
    if (state.mounted) clearInterval(boot);
  }, 300);
  window.addEventListener("storage", mount);
})();
