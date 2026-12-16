# Deploying OAE

Production target: **https://oae.nsos.top** on Enzonic Deploy (Docker),
with DNS in Cloudflare. The same image runs anywhere that can run a
container and inject environment variables.

## Runtime contract

| Item | Value |
| --- | --- |
| Image | Built from the repo-root `Dockerfile` (Python 3.12 slim, non-root user `oae`, uid 10001) |
| Start command | `uvicorn oae.api.app:app --host 0.0.0.0 --port ${PORT:-8000}` (Dockerfile `CMD`; the `oae-api` console script is equivalent) |
| Port | `$PORT` if the platform injects one, otherwise `8000` |
| Health check | `GET /health` (no prefix) → `{"status": "ok", "service": "oae-api", "database": "postgres"}`. It executes `SELECT 1`, so it also proves database connectivity. The image `HEALTHCHECK` polls it. |
| Frontend | Bundled `frontend/` is copied into the image; `OAE_FRONTEND_DIR=/app/frontend` is set in the Dockerfile |
| Migrations | `oae-migrate` (tracked files in `migrations/postgres/`) |
| Optional processes | `oae-worker` (durable jobs), `oae-relay` (outbox relay) as separate services from the same image |

## Required environment variables

Production refuses to start with wildcard hosts/CORS
(`src/oae/api/config.py`), so set all of these explicitly:

```dotenv
APP_ENV=production
DATABASE_URL=postgresql://<user>:<password>@<host>:5432/<database>
API_KEY_PEPPER=<generate: python -c "import secrets; print(secrets.token_urlsafe(48))">
SECRET_KEY=<generate the same way; used for generated applications>
ALLOWED_HOSTS=["oae.nsos.top"]
CORS_ORIGINS=["https://oae.nsos.top"]
```

Notes:

- `ALLOWED_HOSTS` / `CORS_ORIGINS` accept JSON lists (as above) or
  comma-separated values. Add the Enzonic default hostname
  (e.g. `oae.enzonic.dev`) to `ALLOWED_HOSTS` only if you need to reach
  the service before DNS cutover; remove it afterwards.
- `DATABASE_URL` must be PostgreSQL in production. Without it the app
  deliberately has no database rather than silently using SQLite.
- Optional but recommended: `SENTRY_DSN`, `WORKSPACE_ROOT=/app/data/oae-workspaces`
  with a persistent volume mounted at `/app/data`.
- Durable jobs additionally require `DURABLE_JOBS_ENABLED=true` and a
  **separate** worker database role via `OAE_WORKER_DATABASE_URL`
  (must differ from `DATABASE_URL`); run `oae-worker` and `oae-relay`
  as their own services. Leave disabled for a first deploy.
- Full annotated template: `.env.production.example`.

## Enzonic Deploy steps

1. Create a PostgreSQL database for OAE (separate from NSOS/ClinicOS
   databases) and note its connection string for `DATABASE_URL`.
2. Create a Deploy service from this repository
   (`Olori24/oae-core`), branch `main`, build method **Dockerfile**
   (repo root). No custom start command is needed; the Dockerfile
   `CMD` already binds `0.0.0.0:$PORT`.
3. Set the environment variables above in the service settings.
   Generate `API_KEY_PEPPER` and `SECRET_KEY` fresh; never reuse
   values from another system.
4. Deploy, then run migrations once against the production database
   (Enzonic one-off/console command, or locally with `DATABASE_URL`
   pointed at production):

   ```bash
   oae-migrate
   ```

5. Verify on the Enzonic default hostname first (temporarily add it to
   `ALLOWED_HOSTS` if needed): `GET /health` returns `database: postgres`,
   `/` serves the workspace UI, `/docs` loads.
6. Add custom domain `oae.nsos.top` to the service in Enzonic and note
   the CNAME target it displays (expected: `cname.enzonic.dev` — use
   exactly what the panel shows).
7. In Cloudflare DNS for `nsos.top`, add:

   | Type | Name | Target | Proxy |
   | --- | --- | --- | --- |
   | CNAME | `oae` | the target from step 6 | DNS only until Enzonic issues the certificate, then proxy per your usual policy |

   Do not touch the existing `nsos.top` email records (MX/SPF/DKIM/DMARC)
   or other subdomains.
8. Wait for Enzonic to mark the domain Active with HTTPS, remove any
   temporary `ALLOWED_HOSTS` entry, redeploy/restart, and verify:

   ```bash
   curl -fsS https://oae.nsos.top/health
   curl -fsSI https://oae.nsos.top/ | head -5
   ```

## Plain Docker / compose

```bash
docker build -t oae-core .
docker run --rm -p 8000:8000 \
  -e APP_ENV=production \
  -e DATABASE_URL=postgresql://... \
  -e API_KEY_PEPPER=... -e SECRET_KEY=... \
  -e 'ALLOWED_HOSTS=["oae.nsos.top"]' \
  -e 'CORS_ORIGINS=["https://oae.nsos.top"]' \
  oae-core
curl -fsS http://127.0.0.1:8000/health
```

`docker-compose.production.yml` + `Caddyfile` remain the self-hosted
alternative (Caddy terminates TLS for `API_DOMAIN`).

## Rollback

Redeploy the previous image/commit in Enzonic. Migrations are tracked
and forward-only; take a database backup before running `oae-migrate`
against production.

## Durable worker + relay on Enzonic (governance)

Governance (`/v1/worker-authorizations*`) and durable jobs return 503 until
PostgreSQL durable jobs are enabled **and** a worker and relay are running.
Do not run them inside the API function: functions scale to zero.

Recommended shape: **one extra Enzonic Deploy project** `oae-background` from
the same repo/branch (`main`), Dockerfile build, with the start command
overridden to:

```bash
oae-background --poll-seconds 1
```

`oae-background` runs the durable worker and outbox relay in threads and
serves `GET /health` / `GET /ready` on `$PORT`. Listening on a port switches
Enzonic Deploy to server mode (always-on on Business); `/health` is the probe.
Keep **1 replica** initially (leases make more safe later). The standalone
`oae-worker` / `oae-relay` commands remain for compose-style hosts.

### Worker database role

The worker/relay claim jobs across tenants, so they use a separate
PostgreSQL role with `BYPASSRLS`; the API keeps its existing `DATABASE_URL`
role (tenant RLS still applies to it via `FORCE ROW LEVEL SECURITY`).
Create the role once as the database owner (generate the password in the
secret manager; never commit it):

```sql
CREATE ROLE oae_worker LOGIN BYPASSRLS PASSWORD '<generated>';
GRANT CONNECT ON DATABASE main TO oae_worker;
GRANT USAGE ON SCHEMA public TO oae_worker;
GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO oae_worker;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO oae_worker;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO oae_worker;
ALTER DEFAULT PRIVILEGES IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO oae_worker;
```

(Use the actual database name if it is not `main`.) If the managed console
cannot create roles, stop and ask Enzonic support — do not reuse the API URL
with a cosmetic query-string difference; that is not role separation.

### Environment

`oae-background` service (Production scope, secrets sensitive):

```dotenv
APP_ENV=production
DATABASE_URL=<same value as the API service>
OAE_WORKER_DATABASE_URL=postgresql://oae_worker:<generated>@<direct-host>:5432/main
API_KEY_PEPPER=<same value as the API service>
SECRET_KEY=<same value as the API service>
ALLOWED_HOSTS=["oae.nsos.top","oae-background.enzonic.dev"]
CORS_ORIGINS=["https://oae.nsos.top"]
DURABLE_JOBS_ENABLED=true
REALTIME_EVENTS_ENABLED=true
WORKER_AUTHORIZATION_ENFORCEMENT_ENABLED=true
DATABASE_POOL_MIN_SIZE=1
DATABASE_POOL_MAX_SIZE=4
WORKSPACE_ROOT=/app/data/oae-workspaces
```

Use the **direct** (non-pooler) host for the worker URL: leases and
`FOR UPDATE SKIP LOCKED` want a real session. Pool sizes stay small because
the database is the smallest Enzonic size; API + background pools share its
connection budget.

API service (`oae`): add the same `OAE_WORKER_DATABASE_URL`, then set
`DURABLE_JOBS_ENABLED=true`, `REALTIME_EVENTS_ENABLED=true`, and
`WORKER_AUTHORIZATION_ENFORCEMENT_ENABLED=true` (build jobs then require an
approved worker authorization — that is the governance behaviour).

### Activation order

1. Back up the database; run `oae-migrate` once (all migrations applied).
2. Create the `oae_worker` role (above).
3. Deploy `oae-background`; verify its Enzonic URL `GET /health` → 200 with
   `"worker": true, "relay": true`, and logs show
   `durable_worker_registered` with no loop failures.
4. Set the API env flags above and redeploy the API; verify
   `https://oae.nsos.top/health` and `/ready`.
5. Governance smoke: create tenant + operator/approver principal keys,
   request a worker authorization, approve with the *other* principal,
   submit an authorized job, confirm it completes and events replay via
   `GET /v1/events`. Self-approval must be denied.
6. Rollback: set `DURABLE_JOBS_ENABLED=false` on the API and redeploy;
   stop `oae-background`. Queued jobs/outbox rows are preserved.
