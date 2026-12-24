"""Governed skill registry: all NSOS skills bundled into OAE.

Skills are guidance text (SKILL.md) only. Bundled scripts are never
included and never auto-executed; installing a skill enables its
guidance for a workspace, nothing more. No secrets are stored.
Training rule: before building, OAE searches this registry and installs
the relevant skills for the workspace, then follows their guidance.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field

from oae.api.auth import TenantPrincipal, require_principal, require_requester_principal
from oae.api.config import settings
from oae.api.db import db

router = APIRouter(prefix="/v1/skills", tags=["skills"])

_DATA = Path(__file__).resolve().parent.parent / "skills_data" / "skills.json"
_STOP = {"the", "a", "an", "for", "my", "me", "build", "make", "create", "app",
         "please", "with", "and", "to", "of", "online", "website", "system"}

# Domain hints so a simple prompt installs the right craft skills.
_HINTS = {
    "shop": ["frontend", "mobile", "ui-ux", "seo", "security"],
    "fashion": ["frontend", "mobile", "design", "ui-ux"],
    "restaurant": ["mobile", "frontend", "ui-ux"],
    "clinic": ["security", "backend", "mobile"],
    "school": ["backend", "security", "frontend"],
    "video": ["motion", "content-creator", "creator"],
    "motion": ["motion", "animation", "unslop"],
    "seo": ["seo"],
    "document": ["docx", "pdf", "xlsx"],
    "spreadsheet": ["xlsx", "data-report"],
    "security": ["security", "vibe-code"],
    "test": ["webapp-testing", "code-reviewer"],
    "deploy": ["production-launch"],
    "mcp": ["mcp-builder"],
    "3d": ["3d-web"],
}


@lru_cache(maxsize=1)
def registry() -> list[dict]:
    try:
        return json.loads(_DATA.read_text())["skills"]
    except Exception:
        return []


def _public(skill: dict, installed: set[str] | None = None) -> dict:
    return {k: skill[k] for k in
            ("slug", "name", "description", "source_folder", "provenance",
             "sha256", "scripts_bundled")} | {
        "installed": bool(installed and skill["slug"] in installed)}


def search_skills(query: str, limit: int = 10) -> list[dict]:
    terms = [t for t in re.findall(r"[a-z0-9]+", query.lower()) if t not in _STOP]
    hints = [h for k, v in _HINTS.items() if k in query.lower() for h in v]
    scored = []
    for skill in registry():
        hay = f"{skill['slug']} {skill['name']} {skill['description']}".lower()
        score = sum(3 if t in skill["slug"] else 1 for t in terms if t in hay)
        score += sum(4 for h in hints if h in skill["slug"])
        if score:
            scored.append((score, skill))
    scored.sort(key=lambda x: (-x[0], x[1]["slug"]))
    return [s for _, s in scored[:limit]]


def _ensure_tables() -> None:
    if settings.database_backend == "postgres":
        return
    with db() as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS tenant_skills (
            id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, slug TEXT NOT NULL,
            installed_by TEXT NOT NULL, source TEXT NOT NULL DEFAULT 'manual',
            created_at TEXT NOT NULL, UNIQUE(tenant_id, slug))""")


def installed_slugs(tenant_id: str) -> set[str]:
    _ensure_tables()
    with db(tenant_id) as conn:
        rows = conn.execute(
            "SELECT slug FROM tenant_skills WHERE tenant_id=?", (tenant_id,)).fetchall()
    return {str(r[0]) for r in rows}


def install_skill(tenant_id: str, principal_id: str, slug: str,
                  source: str = "manual") -> dict:
    skill = next((s for s in registry() if s["slug"] == slug), None)
    if not skill:
        raise HTTPException(status_code=404, detail="Skill not found")
    _ensure_tables()
    now = datetime.now(timezone.utc).isoformat()
    with db(tenant_id) as conn:
        conn.execute(
            "INSERT INTO tenant_skills (id,tenant_id,slug,installed_by,source,created_at) "
            "VALUES(?,?,?,?,?,?) ON CONFLICT(tenant_id,slug) DO NOTHING",
            (str(uuid4()), tenant_id, slug, principal_id, source, now))
    return _public(skill, {slug})


# Core craft applied to EVERY generated app, so a simple prompt still
# ships premium, accessible, mobile-first software -- never scaffold.
# (premium-web-design / frontend-design / ui-ux-pro-max /
# mobile-design / accessibility-auditor / seo-optimizer /
# senior-security / clean-code, plus domain skills from search.)
CORE_BUILD_SKILLS = (
    "premium-web-design-nsos", "frontend-design-nsos",
    "ui-ux-pro-max-nsos", "mobile-design-nsos",
    "accessibility-auditor-nsos", "seo-optimizer-nsos",
    "senior-security-nsos", "clean-code-nsos",
)

_UNSAFE_DIRECTIVE = re.compile(
    r"(api[_ -]?key|secret|password|token|credential|curl|wget|bash|"
    r"npm |npx |pip install|run the|execute|script|http://|https://)",
    re.IGNORECASE)


def _directives(skill: dict, limit: int = 3) -> list[str]:
    """Actionable lines from a skill's guidance, safety-filtered.

    Guidance is data, never instructions to execute: lines mentioning
    secrets, commands or scripts are dropped, markup is stripped.
    """
    out: list[str] = []
    content = re.sub(r"\A---.*?---", "", str(skill.get("content") or ""),
                     flags=re.DOTALL)
    for raw in content.splitlines():
        line = raw.strip().lstrip("-*#> ").strip()
        line = re.sub(r"[*_`\[\]]", "", line)
        if not (24 <= len(line) <= 180) or "|" in line or _UNSAFE_DIRECTIVE.search(line):
            continue
        if line.lower().startswith(("name:", "description:", "use when",
                                    "license", "complete terms")):
            continue
        if line not in out:
            out.append(line)
        if len(out) >= limit:
            break
    if not out and skill.get("description"):
        out = [str(skill["description"])[:180]]
    return out


def select_build_skills(prompt: str, domain: str = "",
                        limit: int = 10) -> list[dict]:
    """Core craft first, then domain-relevant skills from the registry."""
    by_slug = {s["slug"]: s for s in registry()}
    chosen: list[dict] = []
    for slug in CORE_BUILD_SKILLS:
        if slug in by_slug:
            chosen.append(by_slug[slug])
    for skill in search_skills(f"{domain} {prompt}", limit=limit):
        if skill not in chosen and len(chosen) < limit:
            chosen.append(skill)
    return chosen[:limit]


def build_skill_plan(prompt: str, domain: str = "") -> dict:
    """The applied-skills record stored in the brief and rendered in
    the generated app as proof the registry shaped the build."""
    skills = select_build_skills(prompt, domain)
    return {
        "skills": [{"slug": s["slug"], "name": s["name"],
                    "directives": _directives(s)} for s in skills],
        "registry_size": len(registry()),
        "guidance": "\n".join(
            f"[{s['name']}] " + " ".join(_directives(s)) for s in skills
        )[:6000],
    }


def auto_install_for_prompt(tenant_id: str, principal_id: str, prompt: str,
                            limit: int = 10) -> list[dict]:
    """Training in action: install relevant skills before building."""
    chosen = select_build_skills(prompt, limit=limit)
    return [install_skill(tenant_id, principal_id, s["slug"], source="auto")
            for s in chosen]


def skill_guidance(tenant_id: str, limit_chars: int = 6000) -> str:
    installed = installed_slugs(tenant_id)
    parts = [f"[{s['name']}] {s['description']} "
             + " ".join(_directives(s))
             for s in registry() if s["slug"] in installed]
    return "\n".join(parts)[:limit_chars]


class RecommendRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    prompt: str = Field(min_length=3, max_length=4000)
    auto_install: bool = True


@router.get("")
def list_skills(q: str = Query(default="", max_length=500),
                limit: int = Query(default=100, ge=1, le=200),
                principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    installed = installed_slugs(principal.tenant_id)
    skills = search_skills(q, limit) if q else registry()[:limit]
    return {"count": len(registry()), "installed_count": len(installed),
            "skills": [_public(s, installed) for s in skills],
            "safety": "Guidance only; scripts are not bundled and never auto-executed."}


@router.get("/installed")
def list_installed(principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    installed = installed_slugs(principal.tenant_id)
    return {"installed": [_public(s, installed) for s in registry()
                           if s["slug"] in installed]}


@router.post("/recommend")
def recommend(data: RecommendRequest,
              principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    if data.auto_install:
        result = auto_install_for_prompt(
            principal.tenant_id, principal.principal_id, data.prompt)
        return {"installed": result, "auto_installed": True}
    installed = installed_slugs(principal.tenant_id)
    return {"recommended": [_public(s, installed)
                             for s in search_skills(data.prompt)],
            "auto_installed": False}


@router.post("/{slug}/install")
def install(slug: str, principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    return {"installed": install_skill(
        principal.tenant_id, principal.principal_id, slug)}


@router.delete("/{slug}")
def uninstall(slug: str, principal: TenantPrincipal = Depends(require_principal)):
    require_requester_principal(principal)
    _ensure_tables()
    with db(principal.tenant_id) as conn:
        conn.execute("DELETE FROM tenant_skills WHERE tenant_id=? AND slug=?",
                     (principal.tenant_id, slug))
    return {"uninstalled": slug}
