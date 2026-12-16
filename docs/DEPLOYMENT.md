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
