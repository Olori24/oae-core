"""Generated apps must be premium + functional, shaped by applied skills."""
from oae.api.prompt_missions import _catalog_items, _submission_catalog, render_preview_html
from oae.api.skills import build_skill_plan, select_build_skills
from oae.core.product_builder import detect_domain


def _mission(prompt, domain):
    plan = build_skill_plan(prompt, domain)
    return {"prompt": prompt, "name": "Test Business",
            "brief": {"skills_applied": plan["skills"],
                      "skills_registry_size": plan["registry_size"]}}


def test_core_craft_skills_always_applied():
    slugs = [s["slug"] for s in select_build_skills("build a clinic app", "clinic")]
    for core in ("premium-web-design-nsos", "frontend-design-nsos",
                 "mobile-design-nsos", "accessibility-auditor-nsos"):
        assert core in slugs
    plan = build_skill_plan("build a clinic app", "clinic")
    assert plan["registry_size"] >= 1105
    assert plan["guidance"] and "secret" not in plan["guidance"].lower()


def test_fashion_app_is_rich_and_functional():
    mission = _mission("Build an online shop for my fashion business", "fashion")
    page = render_preview_html(mission, {"file_count": 3, "generation": {
        "readiness_score": 90, "status": "ok"}, "manifest_sha256": "x"})
    assert page.count('class="item-card"') >= 8
    for marker in ("catalogSearch", "catalogCategory", "catalogSort",
                   "What customers say", "Frequently asked questions",
                   "Opening hours", "Built with applied skills",
                   "data-inc", "data-dec", "ORD-", "reviews"):
        assert marker in page, marker
    # submission pricing covers every rendered item
    catalog = _submission_catalog(mission)
    assert len(catalog) >= 8 and catalog["Ankara two-piece set"] == 32000


def test_clinic_booking_has_slots_status_and_trust():
    mission = _mission("Build a clinic appointment app", "clinic")
    page = render_preview_html(mission, {"file_count": 3, "generation": {
        "readiness_score": 90, "status": "ok"}, "manifest_sha256": "x"})
    assert page.count('class="item-card"') >= 8
    for marker in ("custTime", "custNotes", "BK-", "confirmed",
                   "Physiotherapy session", "Built with applied skills"):
        assert marker in page, marker
    spec = detect_domain("clinic")
    assert len(_catalog_items(mission, spec)) >= 8
