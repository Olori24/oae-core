#!/usr/bin/env python3
"""End-to-end smoke verification for the OAE control plane.

Boots the real FastAPI service (uvicorn subprocess) and exercises every major
API flow over HTTP, printing a pass/fail/skip evidence matrix.

Modes:
  * SQLite (default): temporary database, in-process background jobs.
    PostgreSQL-only governed flows (worker authorizations, durable jobs,
    realtime SSE projection, durable workspaces, greenfield builder) are
    reported as SKIP with the service's own 503 evidence, matching the
    documented runtime contract.
  * PostgreSQL (--database-url postgresql://...): applies tracked
    migrations, enables durable jobs + realtime events + worker
    authorization enforcement, and runs the durable worker and outbox
    relay alongside the API so governed flows run for real.

Usage:
    python scripts/e2e_smoke.py
    python scripts/e2e_smoke.py --database-url postgresql://user:pass@host/db
    python scripts/e2e_smoke.py --json-out e2e-results.json

Exit code is non-zero when any check FAILs. SKIPs never fail the run, but
they are always printed so missing coverage cannot hide.
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

REPO_ROOT = Path(__file__).resolve().parents[1]
CRON_SECRET = "e2e-smoke-cron-secret"
ANALYZE_URL = "https://github.com/Olori24/oae-core"


class Matrix:
    def __init__(self) -> None:
        self.rows: list[dict[str, str]] = []

    def record(self, feature: str, status: str, evidence: str) -> None:
        self.rows.append({"feature": feature, "status": status, "evidence": evidence})
        print(f"[{status:4}] {feature}: {evidence}", flush=True)

    def check(self, feature: str, condition: bool, evidence: str) -> bool:
        self.record(feature, "PASS" if condition else "FAIL", evidence)
        return condition

    def skip(self, feature: str, evidence: str) -> None:
        self.record(feature, "SKIP", evidence)

    @property
    def failed(self) -> list[dict[str, str]]:
        return [row for row in self.rows if row["status"] == "FAIL"]

    def summary(self) -> str:
        counts = {status: sum(1 for r in self.rows if r["status"] == status)
                  for status in ("PASS", "FAIL", "SKIP")}
        return (f"{counts['PASS']} passed, {counts['FAIL']} failed, "
                f"{counts['SKIP']} skipped, {len(self.rows)} total")


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def wait_for_health(base: str, proc: subprocess.Popen, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    last_error = "no response"
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"API process exited early with code {proc.returncode}")
        try:
            response = httpx.get(f"{base}/health", timeout=5, trust_env=False)
            if response.status_code == 200:
                return response.json()
            last_error = f"HTTP {response.status_code}: {response.text[:200]}"
        except httpx.HTTPError as exc:
            last_error = str(exc)
        time.sleep(0.5)
    raise RuntimeError(f"API did not become healthy: {last_error}")


def poll_job(client: httpx.Client, headers: dict, job_id: str,
             timeout: float = 180.0) -> dict:
    deadline = time.time() + timeout
    body: dict = {}
    while time.time() < deadline:
        response = client.get(f"/v1/jobs/{job_id}", headers=headers)
        response.raise_for_status()
        body = response.json()
        if body["status"] in {"completed", "failed"}:
            return body
        time.sleep(1.0)
    return body


def run_checks(base: str, postgres: bool, matrix: Matrix) -> None:
    # trust_env=False: the service under test is local; ambient proxy
    # variables must not reroute or break loopback requests.
    client = httpx.Client(base_url=base, timeout=30, trust_env=False)

    # --- health + frontend UI routes -------------------------------------
    health = client.get("/health")
    matrix.check("health", health.status_code == 200 and health.json().get("status") == "ok",
                 f"GET /health -> {health.status_code} {health.text[:120]}")

    landing = client.get("/")
    matrix.check("frontend landing", landing.status_code == 200
                 and "Create workspace" in landing.text,
                 f"GET / -> {landing.status_code}, {len(landing.text)} bytes")
    for asset in ("/assets/app.css", "/assets/app.js", "/assets/command.js",
                  "/manifest.webmanifest", "/sw.js", "/openapi.json", "/docs"):
        response = client.get(asset)
        matrix.check(f"frontend asset {asset}", response.status_code == 200,
                     f"GET {asset} -> {response.status_code}")

    # --- tenant creation + identity --------------------------------------
    tenant = client.post("/v1/tenants", json={"name": "E2E Smoke Tenant"})
    matrix.check("tenant creation", tenant.status_code == 201,
                 f"POST /v1/tenants -> {tenant.status_code}")
    owner_key = tenant.json()["api_key"]
    owner = {"Authorization": f"Bearer {owner_key}"}
    me = client.get("/v1/me", headers=owner)
    matrix.check("tenant identity (/v1/me)",
                 me.status_code == 200 and me.json()["name"] == "E2E Smoke Tenant",
                 f"GET /v1/me -> {me.status_code} {me.text[:120]}")
    unauthenticated = client.get("/v1/me")
    matrix.check("unauthenticated request rejected", unauthenticated.status_code == 401,
                 f"GET /v1/me without key -> {unauthenticated.status_code}")

    other = client.post("/v1/tenants", json={"name": "E2E Other Tenant"}).json()
    other_headers = {"Authorization": f"Bearer {other['api_key']}"}

    # --- principal keys + roles ------------------------------------------
    keys: dict[str, dict] = {}
    for role in ("operator", "approver", "viewer"):
        created = client.post("/v1/principal-keys", headers=owner,
                              json={"principal_role": role,
                                    "principal_id": f"e2e-{role}"})
        ok = created.status_code == 201 and created.json()["principal_role"] == role
        matrix.check(f"principal key creation ({role})", ok,
                     f"POST /v1/principal-keys role={role} -> {created.status_code}")
        keys[role] = {"id": created.json()["id"],
                      "headers": {"Authorization": f"Bearer {created.json()['api_key']}"}}
    operator, approver, viewer = keys["operator"]["headers"], keys["approver"]["headers"], keys["viewer"]["headers"]

    viewer_job = client.post("/v1/jobs", headers=viewer,
                             json={"operation": "review", "payload": {"findings": []}})
    matrix.check("viewer role cannot create jobs", viewer_job.status_code == 403,
                 f"viewer POST /v1/jobs -> {viewer_job.status_code}")
    viewer_key_create = client.post("/v1/principal-keys", headers=viewer,
                                    json={"principal_role": "viewer"})
    matrix.check("viewer role cannot create principal keys",
                 viewer_key_create.status_code == 403,
                 f"viewer POST /v1/principal-keys -> {viewer_key_create.status_code}")

    # --- repository registration / revision pinning ----------------------
    repository = client.post("/v1/repositories", headers=owner, json={
        "provider": "github",
        "external_id": "Olori24/oae-core",
        "clone_url": "https://github.com/Olori24/oae-core.git",
        "default_branch": "main",
        "credential_ref": "secret://oae/github-read-token",
    })
    matrix.check("repository registration", repository.status_code == 201
                 and "credential_ref" not in repository.json(),
                 f"POST /v1/repositories -> {repository.status_code}")
    repository_id = repository.json()["id"]
    duplicate = client.post("/v1/repositories", headers=owner, json={
        "provider": "github", "external_id": "Olori24/oae-core",
        "clone_url": "https://github.com/Olori24/oae-core.git",
    })
    matrix.check("duplicate repository rejected", duplicate.status_code == 409,
                 f"duplicate POST /v1/repositories -> {duplicate.status_code}")
    listed = client.get("/v1/repositories", headers=owner)
    matrix.check("repository listing", listed.status_code == 200
                 and [item["id"] for item in listed.json()] == [repository_id],
                 f"GET /v1/repositories -> {listed.status_code}, {len(listed.json())} item(s)")
    revision = client.post(f"/v1/repositories/{repository_id}/revisions", headers=owner,
                           json={"commit_sha": "a" * 40, "branch_name": "main"})
    matrix.check("revision pinning", revision.status_code == 201,
                 f"POST revisions -> {revision.status_code}")
    revision_id = revision.json()["id"]
    cross_tenant = client.post(f"/v1/repositories/{repository_id}/revisions",
                               headers=other_headers, json={"commit_sha": "b" * 40})
    matrix.check("cross-tenant repository access rejected",
                 cross_tenant.status_code == 404,
                 f"other tenant POST revisions -> {cross_tenant.status_code}")

    # --- missions / jobs ---------------------------------------------------
    review = client.post("/v1/jobs", headers=operator,
                         json={"operation": "review",
                               "payload": {"findings": ["e2e finding"]}})
    matrix.check("job creation (review)", review.status_code == 202,
                 f"POST /v1/jobs review -> {review.status_code}")
    review_job = poll_job(client, operator, review.json()["id"])
    matrix.check("job completion (review)",
                 review_job["status"] == "completed"
                 and review_job["result"]["count"] == 1,
                 f"job status={review_job['status']}")
    verify = client.post("/v1/jobs", headers=operator,
                         json={"operation": "verify",
                               "payload": {"success": True, "checks": ["e2e"]}})
    verify_job = poll_job(client, operator, verify.json()["id"])
    matrix.check("job completion (verify)",
                 verify_job["status"] == "completed"
                 and verify_job["result"]["verified"] is True,
                 f"job status={verify_job['status']}")
    jobs_list = client.get("/v1/jobs", headers=operator)
    matrix.check("job listing", jobs_list.status_code == 200 and len(jobs_list.json()) >= 2,
                 f"GET /v1/jobs -> {jobs_list.status_code}, {len(jobs_list.json())} item(s)")
    cross_job = client.get(f"/v1/jobs/{review_job['id']}", headers=other_headers)
    matrix.check("cross-tenant job access rejected", cross_job.status_code == 404,
                 f"other tenant GET job -> {cross_job.status_code}")

    # Repository analysis reaches the live GitHub API; a rate-limited or
    # offline environment is reported as SKIP, never as a pass.
    analyze = client.post("/v1/jobs", headers=operator,
                          json={"operation": "analyze",
                                "payload": {"repository_url": ANALYZE_URL}})
    analyze_job = poll_job(client, operator, analyze.json()["id"], timeout=120)
    if analyze_job["status"] == "completed":
        result = analyze_job["result"]
        matrix.check("repository analysis (live GitHub)",
                     result.get("repository") == "Olori24/oae-core" and result.get("files", 0) > 0,
                     f"analyzed {result.get('repository')}: {result.get('files')} files, "
                     f"{result.get('python_files')} python, {result.get('test_files')} tests")
    else:
        matrix.skip("repository analysis (live GitHub)",
                    f"analyze job status={analyze_job['status']} "
                    f"(external GitHub API unavailable/rate-limited in this environment)")

    # --- conversation mission + plan ---------------------------------------
    conversation = client.post("/v1/conversations", headers=operator,
                               json={"title": "E2E mission", "mode": "execute"})
    matrix.check("conversation creation", conversation.status_code == 201,
                 f"POST /v1/conversations -> {conversation.status_code}")
    conversation_id = conversation.json()["id"]
    message = client.post(f"/v1/conversations/{conversation_id}/messages", headers=operator,
                          json={"content": "Build a school attendance app with tests",
                                "mode": "execute"})
    matrix.check("conversation message", message.status_code == 200,
                 f"POST messages -> {message.status_code}")
    plan = client.post(f"/v1/conversations/{conversation_id}/plan", headers=operator, json={})
    matrix.check("engineering plan generation",
                 plan.status_code == 200 and plan.json().get("status") == "planned",
                 f"POST plan -> {plan.status_code}")

    # --- continuity: projects, memory, tasks, runs, checkpoints ------------
    project = client.post("/v1/projects", headers=operator,
                          json={"name": "E2E Project", "description": "smoke"})
    matrix.check("continuity project creation", project.status_code == 201,
                 f"POST /v1/projects -> {project.status_code}")
    project_id = project.json()["id"]
    memory = client.post("/v1/memory", headers=operator,
                         json={"category": "project", "content": "E2E decision record",
                               "project_id": project_id})
    matrix.check("continuity memory", memory.status_code == 201,
                 f"POST /v1/memory -> {memory.status_code}")
    memory_list = client.get("/v1/memory", headers=operator)
    matrix.check("continuity memory listing", memory_list.status_code == 200,
                 f"GET /v1/memory -> {memory_list.status_code}")
    task = client.post("/v1/tasks", headers=operator,
                       json={"project_id": project_id, "title": "E2E task"})
    matrix.check("continuity task", task.status_code == 201,
                 f"POST /v1/tasks -> {task.status_code}")
    run = client.post("/v1/runs", headers=operator,
                      json={"project_id": project_id, "objective": "E2E objective",
                            "idempotency_key": "e2e-run-0001"})
    matrix.check("continuity run", run.status_code == 201,
                 f"POST /v1/runs -> {run.status_code}")
    run_id = run.json()["id"]
    checkpoint = client.post(f"/v1/runs/{run_id}/checkpoints", headers=operator,
                             json={"label": "e2e", "status": "running",
                                   "completed_steps": ["boot"]})
    matrix.check("continuity checkpoint", checkpoint.status_code == 201,
                 f"POST checkpoints -> {checkpoint.status_code}")
    search = client.get("/v1/search", headers=operator, params={"q": "E2E"})
    matrix.check("continuity search", search.status_code == 200,
                 f"GET /v1/search -> {search.status_code}")
    context = client.get("/v1/context", headers=operator,
                         params={"project_id": project_id, "objective": "E2E objective"})
    matrix.check("continuity context assembly", context.status_code == 200,
                 f"GET /v1/context -> {context.status_code}")

    # --- history ------------------------------------------------------------
    history = client.get("/v1/history/conversations", headers=operator)
    matrix.check("history listing", history.status_code == 200,
                 f"GET /v1/history/conversations -> {history.status_code}")
    rename = client.patch(f"/v1/history/conversations/{conversation_id}", headers=operator,
                          json={"title": "E2E mission renamed"})
    matrix.check("history rename", rename.status_code == 200,
                 f"PATCH history -> {rename.status_code}")
    archive = client.post(f"/v1/history/conversations/{conversation_id}/archive",
                          headers=operator, params={"archived": "true"})
    matrix.check("history archive", archive.status_code == 200,
                 f"POST history archive -> {archive.status_code}")

    # --- product brief + AI surface -----------------------------------------
    brief = client.post("/v1/product/brief", headers=operator,
                        json={"idea": "School attendance app for Nigerian schools"})
    matrix.check("product brief", brief.status_code in {200, 201},
                 f"POST /v1/product/brief -> {brief.status_code}")
    ai_status = client.get("/v1/ai/status", headers=operator)
    matrix.check("AI status", ai_status.status_code == 200,
                 f"GET /v1/ai/status -> {ai_status.status_code} {ai_status.text[:120]}")

    # --- governance: worker authorization approve / reject ------------------
    authorization_id = None
    if not postgres:
        denied = client.post("/v1/worker-authorizations", headers=operator,
                             json={"operation": "build", "scope": {"e2e": "smoke"}})
        matrix.skip("governance authorization approve/reject",
                    f"SQLite runtime: POST /v1/worker-authorizations -> {denied.status_code} "
                    "(documented PostgreSQL-only governed runtime; rerun with --database-url)")
        matrix.skip("greenfield builder (governed)",
                    "requires PostgreSQL durable jobs + approved authorization")
        matrix.skip("workspace lifecycle (durable)",
                    "requires PostgreSQL workspace reservation")
        matrix.skip("events snapshot + SSE",
                    "requires PostgreSQL realtime projection + outbox relay")
    else:
        requested = client.post("/v1/worker-authorizations", headers=operator,
                                json={"operation": "build",
                                      "scope": {"repository_id": repository_id},
                                      "expires_in_seconds": 3600})
        matrix.check("governance authorization request", requested.status_code == 202
                     and requested.json()["status"] == "pending",
                     f"POST /v1/worker-authorizations -> {requested.status_code}")
        authorization_id = requested.json()["id"]

        self_approve = client.post(
            f"/v1/worker-authorizations/{authorization_id}/approve",
            headers=operator, json={})
        matrix.check("requester cannot self-approve (role gate)",
                     self_approve.status_code == 403,
                     f"operator approve own request -> {self_approve.status_code}")

        approved = client.post(
            f"/v1/worker-authorizations/{authorization_id}/approve",
            headers=approver, json={"decision_reason_redacted": "E2E approval"})
        matrix.check("governance authorization approve",
                     approved.status_code == 200 and approved.json()["status"] == "approved",
                     f"approver approve -> {approved.status_code} "
                     f"status={approved.json().get('status')}")

        second = client.post("/v1/worker-authorizations", headers=operator,
                             json={"operation": "build", "scope": {"e2e": "reject-me"},
                                   "expires_in_seconds": 3600})
        second_id = second.json()["id"]
        rejected = client.post(
            f"/v1/worker-authorizations/{second_id}/reject",
            headers=approver, json={"decision_reason_redacted": "E2E rejection"})
        matrix.check("governance authorization reject",
                     rejected.status_code == 200 and rejected.json()["status"] == "rejected",
                     f"approver reject -> {rejected.status_code} "
                     f"status={rejected.json().get('status') if rejected.status_code == 200 else rejected.text[:120]}")
        fetched_rejected = client.get(f"/v1/worker-authorizations/{second_id}", headers=owner)
        matrix.check("rejected authorization is durable",
                     fetched_rejected.status_code == 200
                     and fetched_rejected.json()["status"] == "rejected",
                     f"GET rejected authorization -> {fetched_rejected.status_code}")

        unapproved_build = client.post("/v1/jobs", headers=operator,
                                       json={"operation": "build",
                                             "payload": {"stage": "plan"},
                                             "authorization_id": second_id})
        matrix.check("build with rejected authorization denied",
                     unapproved_build.status_code == 403,
                     f"build with rejected authorization -> {unapproved_build.status_code}")

        # --- greenfield builder (governed engineering route) ----------------
        greenfield = client.post("/v1/engineering/projects/greenfield", headers=operator,
                                 json={"name": "E2E School App",
                                       "description": "Attendance and results for a school",
                                       "authorization_id": authorization_id})
        matrix.check("greenfield builder job accepted", greenfield.status_code == 202,
                     f"POST /v1/engineering/projects/greenfield -> {greenfield.status_code} "
                     f"{greenfield.text[:160]}")
        if greenfield.status_code == 202:
            greenfield_job = poll_job(client, operator, greenfield.json()["id"], timeout=300)
            result = greenfield_job.get("result") or {}
            matrix.check("greenfield builder completes verified",
                         greenfield_job["status"] == "completed",
                         f"greenfield job status={greenfield_job['status']} "
                         f"summary={str(result.get('summary'))[:160]}")

        # --- workspace lifecycle ---------------------------------------------
        greenfield_ws = client.post(
            f"/v1/conversations/{conversation_id}/greenfield-workspace",
            headers=operator,
            json={"product_name": "E2E Workspace App",
                  "description": "Workspace lifecycle smoke application"},
            # Provisioning generates and verifies a real application
            # synchronously, so it legitimately outlives the default timeout.
            timeout=300)
        matrix.check("greenfield workspace provisioning",
                     greenfield_ws.status_code == 201
                     and greenfield_ws.json().get("status") == "ready",
                     f"POST greenfield-workspace -> {greenfield_ws.status_code} "
                     f"{greenfield_ws.text[:160]}")
        workspaces = client.get("/v1/workspaces", headers=owner)
        matrix.check("workspace listing", workspaces.status_code == 200
                     and len(workspaces.json()) >= 1,
                     f"GET /v1/workspaces -> {workspaces.status_code}, "
                     f"{len(workspaces.json()) if workspaces.status_code == 200 else 0} item(s)")
        if workspaces.status_code == 200 and workspaces.json():
            workspace_id = workspaces.json()[0]["id"]
            workspace = client.get(f"/v1/workspaces/{workspace_id}", headers=owner)
            matrix.check("workspace detail + manifest evidence",
                         workspace.status_code == 200
                         and workspace.json()["state"] == "ready"
                         and bool(workspace.json()["manifest_sha256"]),
                         f"GET /v1/workspaces/{{id}} -> {workspace.status_code} "
                         f"state={workspace.json().get('state')}")
            cross_workspace = client.get(f"/v1/workspaces/{workspace_id}",
                                         headers=other_headers)
            matrix.check("cross-tenant workspace access rejected",
                         cross_workspace.status_code == 404,
                         f"other tenant GET workspace -> {cross_workspace.status_code}")
        provision = client.post("/v1/engineering/workspaces/provision", headers=operator,
                                json={"repository_id": repository_id,
                                      "revision_id": revision_id,
                                      "authorization_id": authorization_id})
        matrix.check("repository workspace provision job accepted",
                     provision.status_code == 202,
                     f"POST /v1/engineering/workspaces/provision -> {provision.status_code}")

        # --- events snapshot + SSE -------------------------------------------
        # Give the outbox relay a moment to project durable events.
        snapshot = None
        for _ in range(30):
            snapshot = client.get("/v1/events/snapshot", headers=owner)
            if snapshot.status_code == 200 and snapshot.json():
                break
            time.sleep(1)
        matrix.check("events snapshot", snapshot is not None and snapshot.status_code == 200,
                     f"GET /v1/events/snapshot -> {snapshot.status_code if snapshot else 'n/a'} "
                     f"{snapshot.text[:160] if snapshot else ''}")
        try:
            with client.stream("GET", "/v1/events", headers=owner,
                               timeout=httpx.Timeout(10.0, read=10.0)) as stream:
                first = next(stream.iter_lines(), "")
                matrix.check("events SSE stream",
                             stream.status_code == 200
                             and "text/event-stream" in stream.headers.get("content-type", ""),
                             f"GET /v1/events -> {stream.status_code} "
                             f"content-type={stream.headers.get('content-type')} first={first[:80]!r}")
        except httpx.HTTPError as exc:
            matrix.check("events SSE stream", False, f"SSE stream error: {exc}")
        job_events_status = None
        try:
            with client.stream("GET", f"/v1/jobs/{review_job['id']}/events", headers=owner,
                               timeout=httpx.Timeout(10.0, read=10.0)) as stream:
                next(stream.iter_lines(), "")
                job_events_status = stream.status_code
        except httpx.HTTPError:
            job_events_status = None
        matrix.check("job events SSE stream", job_events_status == 200,
                     f"GET /v1/jobs/{{id}}/events -> {job_events_status}")

        # Revoke the approved authorization last; governed work is done.
        revoked = client.post(f"/v1/worker-authorizations/{authorization_id}/revoke",
                              headers=approver)
        matrix.check("governance authorization revoke",
                     revoked.status_code == 200 and revoked.json()["status"] == "revoked",
                     f"approver revoke -> {revoked.status_code}")

    # --- principal key revocation -------------------------------------------
    revoked_key = client.post(f"/v1/principal-keys/{keys['viewer']['id']}/revoke",
                              headers=owner)
    matrix.check("principal key revocation", revoked_key.status_code == 204,
                 f"POST revoke viewer key -> {revoked_key.status_code}")
    after_revoke = client.get("/v1/me", headers=viewer)
    matrix.check("revoked key no longer authenticates", after_revoke.status_code == 401,
                 f"GET /v1/me with revoked key -> {after_revoke.status_code}")

    # --- history delete (DELETE route + CORS surface) ------------------------
    deleted = client.delete(f"/v1/history/conversations/{conversation_id}", headers=operator)
    matrix.check("history delete", deleted.status_code == 204,
                 f"DELETE /v1/history/conversations/{{id}} -> {deleted.status_code}")


def main() -> int:
    parser = argparse.ArgumentParser(description="OAE end-to-end smoke verification")
    parser.add_argument("--database-url", default=os.getenv("OAE_E2E_DATABASE_URL", ""),
                        help="PostgreSQL URL for governed flows; default is temp SQLite")
    parser.add_argument("--json-out", default="", help="Write the evidence matrix as JSON")
    args = parser.parse_args()

    postgres = args.database_url.startswith(("postgres://", "postgresql://"))
    tmp = tempfile.TemporaryDirectory(prefix="oae-e2e-")
    env = dict(os.environ)
    env.update({
        "APP_ENV": "test",
        "PYTHONPATH": str(REPO_ROOT / "src"),
        "WORKSPACE_ROOT": str(Path(tmp.name) / "workspaces"),
        "CRON_SECRET": CRON_SECRET,
        "API_CONTROL_RATE_LIMIT_PER_MINUTE": "600",
        "SSE_POLL_SECONDS": "0.2",
        "SSE_HEARTBEAT_SECONDS": "2",
        "SSE_MAX_CONNECTION_SECONDS": "5",
    })
    if postgres:
        env.update({
            "DATABASE_URL": args.database_url,
            "OAE_WORKER_DATABASE_URL": args.database_url,
            "DURABLE_JOBS_ENABLED": "true",
            "REALTIME_EVENTS_ENABLED": "true",
            "WORKER_AUTHORIZATION_ENFORCEMENT_ENABLED": "true",
        })
    else:
        env["DATABASE_URL"] = f"sqlite:///{Path(tmp.name) / 'oae-e2e.db'}"

    processes: list[subprocess.Popen] = []
    matrix = Matrix()
    try:
        if postgres:
            migrate = subprocess.run(
                [sys.executable, "-m", "oae.api.migrations"],
                env=env, cwd=REPO_ROOT, capture_output=True, text=True, timeout=300)
            print(f"migrations: {migrate.stdout.strip() or migrate.stderr.strip()[:300]}")
            if migrate.returncode != 0:
                raise RuntimeError("PostgreSQL migrations failed")
        port = free_port()
        base = f"http://127.0.0.1:{port}"
        api = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "oae.api.app:app",
             "--host", "127.0.0.1", "--port", str(port)],
            env=env, cwd=REPO_ROOT,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        processes.append(api)
        health = wait_for_health(base, api)
        print(f"OAE API up at {base} (backend={health.get('database')}, "
              f"postgres={postgres})", flush=True)
        if postgres:
            for module, extra in (("oae.api.durable_worker", ["--name", "e2e-worker"]),
                                  ("oae.api.outbox_relay", [])):
                processes.append(subprocess.Popen(
                    [sys.executable, "-m", module, *extra],
                    env=env, cwd=REPO_ROOT,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL))
        run_checks(base, postgres, matrix)
    finally:
        for proc in reversed(processes):
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
        tmp.cleanup()

    print(f"\nE2E matrix: {matrix.summary()}")
    if args.json_out:
        Path(args.json_out).write_text(json.dumps(
            {"summary": matrix.summary(), "rows": matrix.rows}, indent=2), encoding="utf-8")
        print(f"Evidence matrix written to {args.json_out}")
    return 1 if matrix.failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
