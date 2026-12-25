(() => {
  // Prompt -> plan -> approve -> build -> verify -> deploy preview.
  // Single-chat design: there is no second composer/panel in the chat stage.
  // The one composer in command.js dispatches "oae:build-prompt"; plan,
  // approval and preview live in a bottom sheet opened on demand, so the
  // conversation screen stays free and calm.
  const KEY = "oae.api_key";
  const MISSION_KEY = "oae.active_prompt_mission";
  const state = { mission: null, cursor: 0, polling: false, mounted: false, open: false, notifiedKey: "", lastPrompt: "", toolApprovals: [], approvalsAt: 0, approvalsExpanded: false, approvalsBusy: false, approvalsFeedback: "", executionApprovalWaiting: false, submissions: null, submissionsAt: 0, submissionsMission: "" };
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

  // Typed, retryable API failures. A truncated or non-JSON success body
  // must never masquerade as {} (that blanked lists and hid approvals);
  // it throws an ApiError with retryable=true instead. GETs retry up to
  // 3 times with backoff + jitter on network errors, truncated bodies
  // and 502/503/504, honouring Retry-After. Writes never auto-retry unless the caller marks retrySafe (server-idempotent: approve/reject/mark-done).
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
  // Per-action idempotency key: auto-retries of a dropped create /
  // correction response reuse it, so the server returns the same
  // mission instead of duplicating the build or the correction.
  const idempotencyKey = () =>
    (window.crypto?.randomUUID ? window.crypto.randomUUID()
      : `k-${Date.now()}-${Math.random().toString(36).slice(2, 12)}`);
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
      headers.Authorization = `Bearer ${key()}`;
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
            apiDetailText(payload, `Request failed (${response.status})`),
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
        <div id="oae-pm-commerce" class="oae-pm-commerce" hidden></div>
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
    // Approvals can arrive while the user just watches the chat: poll
    // every 20s while visible, and refresh the moment the tab returns.
    setInterval(() => {
      if (document.visibilityState === "visible") refreshToolApprovals(true);
    }, 20000);
    document.addEventListener("visibilitychange", () => {
      if (document.visibilityState === "visible") refreshToolApprovals(true);
    });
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

  let toastTimer = null;
  function showToast(text) {
    const t = $("toast");
    if (!t) return;
    t.hidden = false;
    t.textContent = text;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, 5000);
  }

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
    if (!state.open) showToast(`Build ${label} — tap Preview to see what happened and retry.`);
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
        body: JSON.stringify({ prompt, idempotency_key: idempotencyKey() }),
        retrySafe: true, timeoutMs: 60000,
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
    message(action === "approve" ? "Building now…" : "Rejecting plan…");
    try {
      // Approve builds inline server-side; give it room, and retry
      // safely if the response drops (approve is idempotent).
      state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}/${action}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
        retrySafe: true, timeoutMs: 60000,
      });
      render();
      poll();
      return true;
    } catch (e) { message(`${action === "approve" ? "Approval" : "Rejection"} failed: ${e.message}`); if (!state.open) setOpen(true); return false; }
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
      // Corrections rebuild inline server-side (20-40s live): the old
      // 25s default aborted healthy corrections and reported failure
      // for work that had actually applied. Idempotency key makes
      // auto-retry after a dropped response safe.
      state.mission = await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}/iterate`, {
        method: "POST", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ prompt, idempotency_key: idempotencyKey() }),
        retrySafe: true, timeoutMs: 90000,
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
    // Transient failures (network, truncated body, 502/503/504 — already
    // retried inside api()) must not kill watching: keep polling with
    // backoff and only surface after repeated consecutive failures.
    // Non-transient errors (auth, gone) surface immediately.
    let failures = 0;
    let hiccupShown = false;
    try {
      for (let attempt = 0; attempt < 200 && state.mission; attempt++) {
        try {
          const result = await api(
            `/v1/prompt-missions/${encodeURIComponent(state.mission.id)}/events?after=${state.cursor}&timeout=10`
          );
          failures = 0;
          if (hiccupShown) { message(""); hiccupShown = false; }
          state.cursor = result.cursor;
          (result.events || []).forEach(appendEvent);
          state.mission = result.mission
            || await api(`/v1/prompt-missions/${encodeURIComponent(state.mission.id)}`);
          render();
          if (result.terminal || state.mission.status === "awaiting_approval") break;
          if (attempt === 199) throw new Error("still not finished after a long wait");
        } catch (e) {
          if (e?.retryable !== true || attempt === 199) throw e;
          failures += 1;
          if (failures >= 5) throw e;
          if (failures >= 2 && !hiccupShown) {
            message("Connection hiccup — still watching your build…");
            hiccupShown = true;
          }
          const backoff = Math.min(15000, 1000 * 2 ** (failures - 1)) + Math.random() * 500;
          await new Promise((res) => setTimeout(res, backoff));
        }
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

  const SENSITIVE_ARG = /(token|secret|password|credential|api[_-]?key|authorization)/i;
  function approvalArgs(approval) {
    let args = approval?.arguments;
    if (typeof args === "string") {
      try { args = JSON.parse(args); } catch { return { value: args }; }
    }
    return args && typeof args === "object" && !Array.isArray(args) ? args : { value: args };
  }
  function redactArgs(value) {
    if (Array.isArray(value)) return value.map(redactArgs);
    if (value && typeof value === "object") {
      return Object.fromEntries(Object.entries(value).map(([k, v]) =>
        [k, SENSITIVE_ARG.test(k) ? "[hidden]" : redactArgs(v)]));
    }
    return value;
  }
  const shortArgValue = (v) => {
    const text = String(v ?? "");
    return text.length > 48 ? `${text.slice(0, 47)}…` : text;
  };
  // One-line summary from the actual arguments + requester, so the
  // approver sees what will run without opening anything.
  function approvalSummary(approval) {
    const priority = ["repository", "repo", "owner", "title", "name", "project",
      "path", "url", "method", "branch", "deployment_id", "issue_number",
      "query", "to", "recipient", "amount", "currency"];
    const rank = (k) => { const i = priority.indexOf(k); return i === -1 ? priority.length : i; };
    const entries = Object.entries(approvalArgs(approval))
      .filter(([, v]) => v !== null && v !== undefined && v !== "" && typeof v !== "object")
      .sort(([a], [b]) => rank(a) - rank(b));
    const parts = entries.slice(0, 3).map(([k, v]) =>
      `${k}: ${SENSITIVE_ARG.test(k) ? "[hidden]" : shortArgValue(v)}`);
    const requester = approval.requested_by
      ? ` · requested by ${shortArgValue(approval.requested_by)}` : "";
    return `${approval.tool_name || "connected tool"}${parts.length ? ` — ${parts.join(" · ")}` : " — no arguments"}${requester}`;
  }

  let approvalsFeedbackTimer = null;
  function setApprovalsFeedback(text) {
    state.approvalsFeedback = text;
    showToast(text);
    clearTimeout(approvalsFeedbackTimer);
    approvalsFeedbackTimer = setTimeout(() => {
      state.approvalsFeedback = "";
      renderApprovals();
    }, 6000);
  }
  // Disable every button in the bar while a decision is in flight, so a
  // second tap cannot race the first (double-approve / approve+reject).
  function setApprovalsBusy(busy, activeButton, busyLabel) {
    state.approvalsBusy = busy;
    const bar = $("oae-approvals-bar");
    if (!bar) return;
    bar.setAttribute("aria-busy", busy ? "true" : "false");
    bar.querySelectorAll("button").forEach((b) => { b.disabled = busy; });
    if (busy && activeButton) activeButton.textContent = busyLabel;
  }

  async function decideToolApproval(id, action, button) {
    if (state.approvalsBusy) return;
    setApprovalsBusy(true, button, action === "approve" ? "Approving…" : "Rejecting…");
    try {
      await api(`/v1/tool-call-approvals/${encodeURIComponent(id)}/${action}`, {
        method: "POST", headers: { "Content-Type": "application/json" }, body: "{}",
      });
      const text = action === "approve" ? "Approved and executed." : "Tool call rejected.";
      message(text);
      setApprovalsFeedback(text);
    } catch (e) {
      const text = /another approver|Approver role|Self-approval/i.test(e.message)
        ? "Another approver must decide this one."
        : `Approval failed: ${e.message}`;
      message(text);
      setApprovalsFeedback(text);
      setOpen(true);
    } finally {
      state.approvalsBusy = false;
      await refreshToolApprovals(true);
      renderApprovals();
    }
  }

  function renderApprovals() {
    const bar = $("oae-approvals-bar");
    if (!bar) return;
    const mission = state.mission;
    const disabled = state.approvalsBusy ? " disabled" : "";
    const rows = [];
    if (mission?.status === "awaiting_approval") {
      rows.push(`<div class="oae-approval-row">
        <span class="oae-approval-summary" title="${esc(`Plan ready: ${mission.name || "your build"} is waiting for approval.`)}"><strong>Plan ready:</strong> ${esc(mission.name || "your build")} is waiting for approval.</span>
        <span class="oae-approval-actions">
          <button type="button" class="oae-approval-primary" data-approval-mission="approve"${disabled}>Approve &amp; build</button>
          <button type="button" class="oae-approval-quiet" data-approval-mission="review"${disabled}>Review</button>
          <button type="button" class="oae-approval-quiet" data-approval-mission="reject"${disabled}>Reject</button>
        </span></div>`);
    }
    if (state.executionApprovalWaiting) {
      rows.push(`<div class="oae-approval-row"><span class="oae-approval-summary"><strong>Execution approval waiting.</strong> Another approver must decide before OAE can mutate the workspace.</span></div>`);
    }
    (state.toolApprovals || []).forEach((approval) => {
      const summary = approvalSummary(approval);
      const details = JSON.stringify(redactArgs(approvalArgs(approval)), null, 2);
      rows.push(`<div class="oae-approval-row">
        <span class="oae-approval-main">
          <span class="oae-approval-summary" title="${esc(summary)}"><strong>Tool write:</strong> ${esc(summary)}</span>
          <details class="oae-approval-details"><summary>Details</summary>
            <pre>${esc(details)}</pre>
            <small>Requested by ${esc(approval.requested_by || "unknown")}${approval.created_at ? ` · ${esc(approval.created_at)}` : ""}</small>
          </details>
        </span>
        <span class="oae-approval-actions">
          <button type="button" class="oae-approval-primary" data-approval-tool="${esc(approval.id)}" data-approval-action="approve"${disabled}>Approve &amp; run</button>
          <button type="button" class="oae-approval-quiet" data-approval-tool="${esc(approval.id)}" data-approval-action="reject"${disabled}>Reject</button>
        </span></div>`);
    });
    bar.hidden = rows.length === 0 && !state.approvalsFeedback;
    bar.setAttribute("aria-busy", state.approvalsBusy ? "true" : "false");
    // Phone: show the first two rows, collapse the rest behind one
    // expander; the bar itself is height-capped with its own scroll
    // (prompt-mission.css) so it can never bury the composer.
    const visible = rows.slice(0, 2);
    const extra = rows.slice(2);
    bar.innerHTML =
      (state.approvalsFeedback
        ? `<div class="oae-approval-feedback" role="status">${esc(state.approvalsFeedback)}</div>` : "")
      + visible.join("")
      + (extra.length ? `
        <button type="button" class="oae-approval-more" data-approval-more aria-expanded="${state.approvalsExpanded}"${disabled}>${state.approvalsExpanded ? "Show fewer approvals" : `Show ${extra.length} more approval${extra.length === 1 ? "" : "s"}`}</button>
        <div class="oae-approval-extra"${state.approvalsExpanded ? "" : " hidden"}>${extra.join("")}</div>` : "");
    const more = bar.querySelector("[data-approval-more]");
    if (more) more.onclick = () => {
      state.approvalsExpanded = !state.approvalsExpanded;
      renderApprovals();
    };
    bar.querySelectorAll("[data-approval-mission]").forEach((button) => {
      button.onclick = async () => {
        const action = button.dataset.approvalMission;
        if (action === "review") { setOpen(true); return; }
        if (state.approvalsBusy) return;
        setApprovalsBusy(true, button, action === "approve" ? "Approving…" : "Rejecting…");
        try {
          const ok = await decide(action);
          if (ok) setApprovalsFeedback(action === "approve"
            ? "Plan approved — building now." : "Plan rejected.");
        } finally {
          state.approvalsBusy = false;
          renderApprovals();
        }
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
    const a = state.submissions.analytics || {};
    const money = (v) => "\u20a6" + Number(v || 0).toLocaleString();
    const liveUrl = mission.live_url || (location.origin + (state.submissions.share?.live_path || ""));
    const shareText = (state.submissions.share?.share_text || "Order here: {url}").replace("{url}", liveUrl);
    const waShare = "https://wa.me/?text=" + encodeURIComponent(shareText);
    const nextActions = { pending: [["confirmed", "Confirm"], ["cancelled", "Cancel"]],
      confirmed: [["done", "Mark done"], ["cancelled", "Cancel"]] };
    const biz = state.submissions.business || {};
    const bs = biz.settings || {};
    const branding = bs.branding || {};
    const payment = biz.payment || {};
    const notif = biz.notifications || {};
    const catalogue = biz.catalogue || [];
    box.hidden = false;
    box.innerHTML = `<p class="oae-pm-kicker">OWNER DASHBOARD \u00b7 ORDERS &amp; BOOKINGS</p>
      <div class="oae-pm-stats">
        <div><strong>${money(a.revenue_today_ngn)}</strong><span>Today (${a.today_count || 0})</span></div>
        <div><strong>${money(a.revenue_7d_ngn)}</strong><span>Last 7 days</span></div>
        <div><strong>${money(a.revenue_total_ngn)}</strong><span>All time</span></div>
        <div><strong>${a.pending_count || 0}</strong><span>Pending</span></div>
        <div><strong>${money(a.avg_value_ngn)}</strong><span>Avg value</span></div>
      </div>
      ${(a.top_items || []).length ? `<p class="oae-pm-sub">Top sellers: ${a.top_items.map((t) => `${esc(t.name)} \u00d7${t.quantity}`).join(" \u00b7 ")}</p>` : ""}
      <p class="oae-pm-sub">${a.orders_count || 0} orders \u00b7 ${a.bookings_count || 0} bookings \u00b7 ${a.done_count || 0} done. Only your workspace sees customer details.</p>
      <div class="oae-pm-share">
        <a class="oae-pm-secondary" href="${esc(waShare)}" target="_blank" rel="noopener">Share on WhatsApp</a>
        <button type="button" class="oae-pm-secondary" data-copy-live>Copy live link</button>
      </div>
      <details class="oae-pm-business">
        <summary>Owner controls — catalogue, stock, branding, Paystack, alerts</summary>
        <p class="oae-pm-sub">Edit and save: your live link updates immediately. Payment: ${payment.ready ? `Paystack ${esc(payment.mode)} link ready` : "add a Paystack payment link"} · Alerts: ${notif.ready ? "email ready" : "add owner email"}. Never paste a secret key.</p>
        <div class="oae-pm-form-grid">
          <label>Business name<input data-biz="business_name" value="${esc(branding.business_name || "")}"></label>
          <label>Tagline<input data-biz="tagline" value="${esc(branding.tagline || "")}"></label>
          <label>Accent<input data-biz="accent" type="color" value="${esc(branding.accent || "#e8c476")}"></label>
          <label>Announcement<input data-biz="announcement" value="${esc(branding.announcement || "")}"></label>
          <label>WhatsApp phone<input data-biz="whatsapp_phone" value="${esc(branding.whatsapp_phone || "")}" placeholder="0803..."></label>
          <label>Owner email for new orders<input data-biz="owner_email" type="email" value="${esc(notif.owner_email || "")}" placeholder="you@example.com"></label>
          <label>Paystack payment link<input data-biz="payment_link_url" value="${esc(payment.payment_link_url || "")}" placeholder="https://paystack.com/pay/..."></label>
          <label>Paystack mode<select data-biz="payment_mode"><option value="test" ${payment.mode === "test" ? "selected" : ""}>Test</option><option value="live" ${payment.mode === "live" ? "selected" : ""}>Live</option></select></label>
        </div>
        <div class="oae-pm-catalogue">
          ${catalogue.map((item, i) => `<div class="oae-pm-cat-row" data-cat-row="${i}">
            <input data-cat="name" value="${esc(item.name)}" aria-label="Item name">
            <input data-cat="price_ngn" type="number" min="0" value="${Number(item.price_ngn || 0)}" aria-label="Price">
            <input data-cat="stock" type="number" min="0" value="${item.stock == null ? "" : Number(item.stock)}" placeholder="Stock ∞" aria-label="Stock">
            <input data-cat="detail" value="${esc(item.detail || "")}" aria-label="Detail">
            <label class="oae-pm-check"><input data-cat="active" type="checkbox" checked> Live</label>
          </div>`).join("")}
          <div class="oae-pm-cat-row" data-cat-row="new">
            <input data-cat="name" value="" placeholder="New item" aria-label="New item name">
            <input data-cat="price_ngn" type="number" min="0" value="" placeholder="Price" aria-label="New price">
            <input data-cat="stock" type="number" min="0" value="" placeholder="Stock" aria-label="New stock">
            <input data-cat="detail" value="" placeholder="Detail" aria-label="New detail">
            <label class="oae-pm-check"><input data-cat="active" type="checkbox" checked> Live</label>
          </div>
        </div>
        ${(biz.inventory?.low_stock || []).length ? `<p class="oae-pm-sub">Low stock: ${biz.inventory.low_stock.map((x) => `${esc(x.name)} (${x.stock})`).join(" · ")}</p>` : ""}
        ${(biz.inventory?.sold_out || []).length ? `<p class="oae-pm-sub">Sold out: ${biz.inventory.sold_out.map((x) => esc(x.name)).join(" · ")}</p>` : ""}
        <button type="button" class="oae-pm-primary" data-save-business>Save owner controls</button>
        <span class="oae-pm-sub" data-business-msg></span>
      </details>
      ${submissions.length ? submissions.slice(0, 20).map((item) => `
        <div class="oae-pm-submission">
          <span><strong>${esc(item.customer_name)}</strong> \u00b7 ${esc(item.phone)}<br>
          <span class="oae-pm-sub">${esc((item.items || []).map((x) => `${x.quantity} \u00d7 ${x.name}`).join(", "))}${item.scheduled_date ? ` \u00b7 ${esc(item.scheduled_date)}` : ""} \u00b7 ${money(item.total_ngn)} \u00b7 ${esc(item.status)} \u00b7 ${esc(item.payment_status || "unpaid")}${item.payment_reference ? ` \u00b7 ${esc(item.payment_reference)}` : ""}</span></span>
          <span class="oae-pm-actions">
            ${item.whatsapp_url ? `<a class="oae-pm-secondary" href="${esc(item.whatsapp_url)}" target="_blank" rel="noopener">WhatsApp</a>` : ""}
            ${(nextActions[item.status] || []).map(([st, label]) =>
              `<button type="button" class="oae-pm-secondary" data-submission-status="${esc(item.id)}" data-status="${st}">${label}</button>`).join("")}
            ${item.payment_status !== "paid" ? `<button type="button" class="oae-pm-secondary" data-mark-paid="${esc(item.id)}" data-status="${esc(item.status)}">Mark paid</button>` : ""}
          </span>
        </div>`).join("") : '<p class="oae-pm-sub">No customer submissions yet. Share the live link on WhatsApp and orders will appear here.</p>'}`;
    const copyBtn = box.querySelector("[data-copy-live]");
    if (copyBtn) copyBtn.onclick = async () => {
      try { await navigator.clipboard.writeText(liveUrl); copyBtn.textContent = "Copied"; }
      catch { copyBtn.textContent = liveUrl; }
    };
    const saveBiz = box.querySelector("[data-save-business]");
    if (saveBiz) saveBiz.onclick = async () => {
      const val = (name) => box.querySelector(`[data-biz="${name}"]`)?.value?.trim() || "";
      const rows = [...box.querySelectorAll("[data-cat-row]")].map((row) => {
        const get = (n) => row.querySelector(`[data-cat="${n}"]`);
        return { name: get("name").value.trim(), price_ngn: Number(get("price_ngn").value || 0),
          detail: get("detail").value.trim(),
          stock: get("stock").value === "" ? null : Number(get("stock").value),
          active: get("active").checked };
      }).filter((r) => r.name);
      saveBiz.disabled = true; saveBiz.textContent = "Saving…";
      try {
        await api(`/v1/prompt-missions/${encodeURIComponent(mission.id)}/business`, {
          method: "PATCH", headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            branding: { business_name: val("business_name"), tagline: val("tagline"),
              accent: val("accent"), announcement: val("announcement"),
              whatsapp_phone: val("whatsapp_phone") },
            catalogue: rows,
            notifications: { owner_email: val("owner_email") || null, enabled: true },
            payment: { provider: "Paystack", mode: val("payment_mode") || "test",
              payment_link_url: val("payment_link_url") || null },
          }), retrySafe: true,
        });
        await refreshSubmissions(true);
        message("Owner controls saved — live app updated.");
      } catch (e) {
        const msg = box.querySelector("[data-business-msg]");
        if (msg) msg.textContent = e.message;
        saveBiz.disabled = false; saveBiz.textContent = "Save owner controls";
      }
    };
    box.querySelectorAll("[data-mark-paid]").forEach((button) => {
      button.onclick = async () => {
        button.disabled = true;
        try {
          await api(`/v1/prompt-missions/${encodeURIComponent(mission.id)}/submissions/${encodeURIComponent(button.dataset.markPaid)}`, {
            method: "PATCH", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ status: button.dataset.status, payment_status: "paid" }),
            retrySafe: true,
          });
          await refreshSubmissions(true);
        } catch (e) { message(`Could not mark paid: ${e.message}`); }
      };
    });
    box.querySelectorAll("[data-submission-status]").forEach((button) => {
      button.onclick = async () => {
        button.disabled = true;
        button.textContent = "Saving\u2026";
        try {
          await api(`/v1/prompt-missions/${encodeURIComponent(mission.id)}/submissions/${encodeURIComponent(button.dataset.submissionStatus)}`, {
            method: "PATCH", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ status: button.dataset.status }), retrySafe: true,
          });
          await refreshSubmissions(true);
        } catch (e) { message(`Could not update submission: ${e.message}`); }
      };
    });
  }


  // Commerce defaults, beginner-simple and visible in the preview:
  // Paystack test checkout, shipping zones, VAT line, NDPA/GDPR privacy
  // footer, plus a storefront UI mockup. Rendered defensively from
  // brief fields when the backend provides them (brief.commerce /
  // storefront / checkout / commerce_defaults, or flat brief keys);
  // sensible Nigerian defaults otherwise for commerce domains.
  // No questionnaire: every default is editable by prompting in chat.
  const COMMERCE_DOMAINS = ["shop", "fashion", "bakery", "restaurant", "pharmacy", "farm"];
  function renderCommerce(mission) {
    const box = $("oae-pm-commerce");
    if (!box) return;
    const brief = mission.brief || {};
    const c = [brief.commerce, brief.storefront, brief.checkout,
      brief.commerce_defaults, mission.commerce]
      .find((x) => x && typeof x === "object") || {};
    const hasFields = Object.keys(c).length > 0
      || brief.shipping_zones || brief.vat_rate != null || brief.payment_note;
    const haystack = `${mission.name || ""} ${mission.prompt || ""} ${brief.problem || ""}`.toLowerCase();
    const isCommerce = hasFields || COMMERCE_DOMAINS.includes(brief.domain)
      || /\b(shop|store|bakery|restaurant|fashion|boutique|commerce|checkout|paystack|sell|selling|orders?|menu|pharmacy)\b/.test(haystack);
    if (!isCommerce) { box.hidden = true; box.innerHTML = ""; return; }

    const money = (v) => `₦${Number(v || 0).toLocaleString()}`;
    const live = String(c.payment_mode || c.paystack_mode || brief.payment_mode || "test").toLowerCase() === "live";
    const paymentNote = c.payment_note || c.checkout_note || c.paystack_note || brief.payment_note
      || (live
        ? "Paystack live checkout is on — real payments go to your Paystack account."
        : "Paystack test checkout — customers can try paying, but no real money moves until you connect your live Paystack key.");
    let zones = c.shipping_zones || c.shipping || brief.shipping_zones;
    if (zones && !Array.isArray(zones) && typeof zones === "object") {
      zones = Object.entries(zones).map(([name, fee]) => ({ name, fee }));
    }
    if (!Array.isArray(zones) || !zones.length) {
      zones = [{ name: "Lagos", fee: 1500 }, { name: "Nationwide", fee: 3500 }, { name: "Pickup", fee: 0 }];
    }
    const zoneText = zones.slice(0, 5).map((z) => typeof z === "string" ? z
      : `${z.name || z.zone || z.label || "Delivery"} ${Number(z.fee ?? z.price ?? z.amount ?? 0) ? money(z.fee ?? z.price ?? z.amount) : "free"}`).join(" · ");
    const vatRate = c.vat_rate ?? brief.vat_rate ?? 7.5;
    const vatIncluded = c.vat_included ?? c.prices_include_vat ?? brief.vat_included ?? true;
    const vatLine = c.vat_note || brief.vat_note
      || (vatIncluded ? `Prices include ${vatRate}% VAT.` : `Prices exclude VAT — ${vatRate}% VAT is added at checkout.`);
    const privacyUrl = c.privacy_url || brief.privacy_url || "/privacy";
    let products = c.products || brief.products || brief.custom_items || brief.items;
    if (!Array.isArray(products) || !products.length) {
      products = {
        bakery: [{ name: "Sourdough loaf", price: 4500 }, { name: "Birthday cake", price: 25000 }],
        restaurant: [{ name: "Jollof rice + chicken", price: 6500 }, { name: "Grilled fish", price: 12000 }],
        fashion: [{ name: "Ankara dress", price: 35000 }, { name: "Classic shirt", price: 18000 }],
        pharmacy: [{ name: "Vitamin C 1000mg", price: 8500 }, { name: "First-aid kit", price: 15000 }],
        farm: [{ name: "Fresh eggs (crate)", price: 6000 }, { name: "Organic vegetables box", price: 20000 }],
      }[brief.domain] || [{ name: "Everyday essential", price: 5000 }, { name: "Premium pick", price: 15000 }];
    }
    const items = products.slice(0, 3).map((item) => typeof item === "string"
      ? { name: item, price: null }
      : { name: item.name || item.title || "Item", price: item.price ?? item.amount ?? null });
    const firstPrice = Number(items.find((i) => i.price != null)?.price || 0);
    const firstZoneFee = Number((zones.find((z) => typeof z === "object") || {}).fee ?? 0);

    box.hidden = false;
    box.innerHTML = `
      <p class="oae-pm-kicker">STOREFRONT PREVIEW · SELLING DEFAULTS</p>
      <div class="oae-pm-mock" role="img" aria-label="Mockup of your storefront checkout">
        <div class="oae-pm-mock-head"><strong>${esc(mission.name || "Your shop")}</strong><span>Cart · ${items.length}</span></div>
        ${items.map((i) => `<div class="oae-pm-mock-row"><span>${esc(i.name)}</span><span>${i.price != null ? money(i.price) : ""} <span class="oae-pm-mock-add" aria-hidden="true">Add</span></span></div>`).join("")}
        <div class="oae-pm-mock-row oae-pm-mock-total"><span>Total with delivery</span><strong>${firstPrice ? money(firstPrice + firstZoneFee) : "—"}</strong></div>
        <div class="oae-pm-mock-pay" aria-hidden="true">Pay with Paystack${live ? "" : " (test)"}</div>
        <p class="oae-pm-mock-note">${esc(paymentNote)}</p>
        <p class="oae-pm-mock-note"><strong>Shipping:</strong> ${esc(zoneText)}</p>
        <p class="oae-pm-mock-note">${esc(vatLine)}</p>
        <p class="oae-pm-mock-foot">We protect customer data under Nigeria's NDPA and the GDPR. <a href="${esc(privacyUrl)}" target="_blank" rel="noopener">Privacy policy</a></p>
      </div>
      <p class="oae-pm-sub">Change any of this just by chatting — try: “shipping is ₦2,000 in Lagos” · “prices exclude VAT” · “add Ankara dress ₦35,000” · “connect my live Paystack key”.</p>`;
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
    renderCommerce(mission);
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
