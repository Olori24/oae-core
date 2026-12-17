# Prompt to preview

One prompt creates a mission that moves through visible stages with evidence:

```
prompt -> plan -> approval gate -> build job -> verify job -> deploy preview
```

## API

| Step | Call | Notes |
| --- | --- | --- |
| Create | `POST /v1/prompt-missions` `{prompt, name?}` | Requester role (owner/operator). Returns the product brief, engineering plan, stages, and `status: awaiting_approval`. Nothing is generated yet. |
| Approve | `POST /v1/prompt-missions/{id}/approve` | Approver role (owner/approver). Queues the build job; verify and deploy-preview jobs chain automatically. |
| Reject | `POST /v1/prompt-missions/{id}/reject` | Approver role. No build is started. |
| Retry | `POST /v1/prompt-missions/{id}/retry` | Approver role, from `failed` / `verification_failed`. |
| Watch | `GET /v1/prompt-missions/{id}/events?after=<seq>&timeout=<s>` | Long-poll timeline (same pattern as `/v1/events/poll`): events, cursor, status, stages. |
| Read | `GET /v1/prompt-missions/{id}` / `GET /v1/prompt-missions` | Full mission with stages, brief, plan, evidence, and `preview_url` once ready. |
| Preview | `GET /preview/{mission_id}/{token}` | Static preview of the generated scaffold. Signed URL (HMAC), `noindex`, script-free CSP. |

Mission statuses: `awaiting_approval`, `building`, `verifying`, `deploying`,
`preview_ready`, `verification_failed`, `failed`, `rejected`.

## What each stage proves

- **Plan** — product brief (users, workflows, screens, entities, missing
  decisions) plus the governed engineering plan. No mutation.
- **Approval gate** — recorded decision: approving principal, role, and
  `self_approved` when the creator approves their own mission. Operators and
  viewers cannot approve.
- **Build** — a `prompt_mission` job generates the greenfield scaffold into an
  isolated workspace (PostgreSQL workspace record + manifest in production;
  local ephemeral workspace in SQLite dev, labelled as such) and renders the
  static preview artifact. Evidence: workspace id, file count, manifest
  SHA-256, generation status/readiness/blockers.
- **Verify** — a job checks the evidence: generation verified, files present,
  manifest hash recorded, preview artifact built and script-free, workspace
  ready (PostgreSQL). If verification fails, the preview is **not** deployed
  and the mission ends `verification_failed` with the failing checks named.
- **Deploy preview** — marks the artifact deployed and exposes the signed
  preview URL. This is a static preview of the generated scaffold, labelled
  as such on the page — **not** a production deployment. Publishing the
  generated source to a production host remains a separate governed step
  (repository sync / pull request / deployment gates).

## Governance boundary

Build/verify/deploy-preview here only do what the existing greenfield
workspace endpoint already allows a requester to do: generate a scaffold into
an isolated workspace and render a preview. They do not mutate repositories,
run arbitrary shell commands, or publish code, so they are not `build`
worker-authorization jobs and cannot be used to bypass that gate. Repository
mutation still requires the worker-authorization flow.

## Production notes

- Jobs run on the durable PostgreSQL queue (`operation: prompt_mission`) and
  are claimed by the background worker; the approve request also drains a
  bounded number of jobs inline so progress starts immediately.
- Schema: migration `0103_prompt_missions.sql` (the API also creates the
  tables idempotently on first use). Missions and events are tenant-isolated
  with forced RLS; preview artifacts are served only by signed URL.
- Preview signing uses `API_KEY_PEPPER` (or `SECRET_KEY`); production
  missions fail the deploy stage honestly if neither is set.
- The browser UI panel (`frontend/prompt-mission.js`) creates missions,
  shows the stage timeline, exposes approve/reject/retry, long-polls events,
  and links the preview with its evidence.
