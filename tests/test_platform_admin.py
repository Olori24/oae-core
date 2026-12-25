"""Platform-owner /admin: verified-email gate, ban enforcement, audit."""
from datetime import datetime, timezone
from uuid import uuid4


def _tenant(conn, name):
    tid = str(uuid4())
    conn.execute("INSERT INTO tenants(id,name,created_at) VALUES(?,?,?)",
                 (tid, name, datetime.now(timezone.utc).isoformat()))
    return tid


def _setup(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import oae.api.identity_data as idd
    from oae.api.app import app
    from oae.api.auth import create_principal_api_key
    from oae.api.config import settings
    from oae.api.db import db

    monkeypatch.setattr(settings, "database_url",
                        f"sqlite:///{tmp_path}/admin.db")
    monkeypatch.setattr(settings, "durable_jobs_enabled", False)
    monkeypatch.setattr(settings, "platform_owner_emails",
                        "ceo@example.com")
    idd._ensure()
    with db() as conn:
        ceo = _tenant(conn, "CEO Workspace")
        user = _tenant(conn, "Ada Fashion")
        now = datetime.now(timezone.utc).isoformat()
        conn.execute(
            "INSERT INTO workspace_emails(id,tenant_id,email,principal_id,"
            "role,verified_at,created_at) VALUES(?,?,?,?,?,?,?)",
            (str(uuid4()), ceo, "ceo@example.com", "ceo-1", "owner", now, now))
        # unverified allowlisted email on user tenant must NOT grant access
        conn.execute(
            "INSERT INTO workspace_emails(id,tenant_id,email,principal_id,"
            "role,verified_at,created_at) VALUES(?,?,?,?,?,NULL,?)",
            (str(uuid4()), user, "ceo@example.com", "u-1", "owner", now))
    ceo_key = create_principal_api_key(
        ceo, principal_id="ceo-1", principal_role="owner").api_key
    user_key = create_principal_api_key(
        user, principal_id="u-1", principal_role="owner").api_key
    client = TestClient(app, base_url="https://testserver")
    return (client, {"Authorization": f"Bearer {ceo_key}"},
            {"Authorization": f"Bearer {user_key}"}, ceo, user)


def test_admin_gate_verified_owner_only(tmp_path, monkeypatch):
    client, ceo_h, user_h, ceo, user = _setup(tmp_path, monkeypatch)
    with client:
        assert client.get("/v1/admin/overview").status_code == 401
        # tenant owner with only unverified allowlisted email: 403
        assert client.get("/v1/admin/overview",
                          headers=user_h).status_code == 403
        ok = client.get("/v1/admin/overview", headers=ceo_h)
        assert ok.status_code == 200, ok.text
        body = ok.json()
        assert body["users_total"] == 2
        assert body["gated_gaps"]  # truthful gated labels present
        page = client.get("/admin")
        assert page.status_code == 200
        assert "Platform Admin" in page.text
        assert "unsafe-inline" in page.headers["content-security-policy"]


def test_admin_users_ban_unban_delete_audit(tmp_path, monkeypatch):
    client, ceo_h, user_h, ceo, user = _setup(tmp_path, monkeypatch)
    with client:
        users = client.get("/v1/admin/users", headers=ceo_h).json()["users"]
        assert {u["tenant_id"] for u in users} == {ceo, user}
        assert all("signup_at" in u and "last_login_at" in u for u in users)

        ban = client.post(f"/v1/admin/users/{user}/ban", headers=ceo_h,
                          json={"reason": "abuse test"})
        assert ban.status_code == 200, ban.text
        # ban enforced in auth for the banned tenant
        assert client.get("/v1/me", headers=user_h).status_code == 403
        assert client.post(f"/v1/admin/users/{ceo}/ban", headers=ceo_h,
                           json={}).status_code == 422

        assert client.post(f"/v1/admin/users/{user}/unban",
                           headers=ceo_h, json={}).status_code == 200
        assert client.get("/v1/me", headers=user_h).status_code == 200

        detail = client.get(f"/v1/admin/users/{user}", headers=ceo_h)
        assert detail.status_code == 200
        assert "hmac_sha256" not in detail.text  # no secrets in support view

        note = client.post(f"/v1/admin/users/{user}/support-notes",
                           headers=ceo_h, json={"note": "helped with login"})
        assert note.status_code == 200
        notify = client.post("/v1/admin/notifications", headers=ceo_h,
                             json={"tenant_id": user, "title": "Hi",
                                   "body": "Welcome"})
        assert notify.status_code == 200
        assert "gated" in notify.json()["delivery"]

        bad = client.request("DELETE", f"/v1/admin/users/{user}",
                             headers=ceo_h, json={"confirm": "yes"})
        assert bad.status_code == 422
        ok = client.request("DELETE", f"/v1/admin/users/{user}",
                            headers=ceo_h, json={"confirm": "DELETE TENANT"})
        assert ok.status_code == 200, ok.text
        assert client.get("/v1/me", headers=user_h).status_code == 401

        audit = client.get("/v1/admin/audit", headers=ceo_h).json()["audit"]
        actions = {a["action"] for a in audit}
        assert {"ban", "unban", "support_note", "notification",
                "delete_user"} <= actions


def test_admin_refund_records_truthfully(tmp_path, monkeypatch):
    client, ceo_h, user_h, ceo, user = _setup(tmp_path, monkeypatch)
    import oae.api.prompt_missions as pm
    from oae.api.db import db
    pm._ensure_tables()
    sub_id = str(uuid4())
    now = datetime.now(timezone.utc).isoformat()
    with db() as conn:
        conn.execute(
            "INSERT INTO hosted_submissions(id,slug,mission_id,tenant_id,kind,"
            "customer_name,phone,items,total_ngn,payment_status,status,"
            "idempotency_key,created_at,updated_at) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (sub_id, "shop", "m1", user, "order", "Ada", "0803", "[]",
             5000, "paid", "confirmed", "k1", now, now))
    with client:
        r = client.post("/v1/admin/refunds", headers=ceo_h,
                        json={"submission_id": sub_id, "reason": "duplicate"})
        assert r.status_code == 200, r.text
        assert r.json()["provider_refund_executed"] is False
        ov = client.get("/v1/admin/overview", headers=ceo_h).json()
        assert ov["app_revenue_refunded_ngn"] == 5000
        assert ov["app_revenue_paid_ngn"] == 0
