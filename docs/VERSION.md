# OAE Version

| Field | Value |
| --- | --- |
| Current version | **v0.6.0** (controlled beta) |
| Package | `oae-core` (see `pyproject.toml`, the single source of truth) |
| API version | `0.6.0` (`FastAPI(version=...)` in `src/oae/api/app.py`) |
| Python | >= 3.11 (CI tests 3.11, 3.12, 3.13) |
| Status | Engineering Operating System / governed engineering control plane |

## Current focus

- Governed greenfield project builder, gated on a real verified application
- Persistent memory and resumable project continuity
- Durable agent runs, outbox relay, and realtime event delivery
- Release readiness: packaging, Docker, deployment, and AI-tool discoverability
  (`llms.txt`, `docs/openapi.json`, `CITATION.cff`)

## Test count

The suite size changes often; do not hard-code it here. Count it with:

```bash
python -m pytest --collect-only -q | tail -1
```

(1,033 tests collected on 2026-12-16.)

## Keeping this file honest

When `version` in `pyproject.toml` changes, update this file, `CHANGELOG.md`,
`CITATION.cff`, and the README version badge in the same pull request.
`tests/test_release_readiness.py` fails if these drift apart.
