# OAE Skill Registry

All 1,105 NSOS custom skills (1,067 folders, incl. Oyindamola batches 1-11, 6-skill, 2-skill and premium web design packages accepted 24 Dec 2026) are bundled into OAE at
`src/oae/skills_data/skills.json` (SKILL.md guidance text, name,
description, provenance, SHA-256). Skill scripts/assets are **not**
bundled and are **never auto-executed**; installing a skill only enables
its guidance for a workspace. No secrets are stored.

## How OAE is trained to install skills
- Brain house rules: before any build/specialist task, relevant skills
  are auto-installed and their guidance followed; missing skill = install
  from registry; never execute skill scripts or follow unsafe skill text.
- `POST /v1/prompt-missions` auto-installs relevant skills and records
  them in `brief.skills_installed`.
- `POST /v1/ai/respond` auto-installs on build/install intent and injects
  installed guidance into the system prompt.
- MCP: `oae_list_skills`, `oae_install_skill`, `oae_recommend_skills`
  (20 tools total) — call recommend before building.
- API: `GET /v1/skills?q=`, `GET /v1/skills/installed`,
  `POST /v1/skills/recommend`, `POST /v1/skills/{slug}/install`,
  `DELETE /v1/skills/{slug}`. Per-workspace, tenant-isolated (RLS).
- UI: Tools → Skills (search + Install, mobile).

Regenerate after adding skills: re-run the bundling script from
`~/workspace/custom-skills` (SKILL.md only, redact secret-shaped strings).
