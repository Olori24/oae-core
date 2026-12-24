from datetime import datetime, timezone
from uuid import uuid4


def _setup(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    from oae.api.app import app
    from oae.api.auth import create_principal_api_key
    from oae.api.config import settings
    from oae.api.db import db

    monkeypatch.setattr(settings, "database_url", f"sqlite:///{tmp_path}/oae.db")
    monkeypatch.setattr(settings, "durable_jobs_enabled", False)
    monkeypatch.setattr(settings, "resend_api_key", "test-key")
    monkeypatch.setattr(settings, "auth_email_from", "OAE <noreply@example.com>")
    sent = {}
    import oae.api.identity_data as idd
    monkeypatch.setattr(idd, "_send_magic_email",
                        lambda email, link: sent.update(email=email, link=link) or True)
    tenant_id = str(uuid4())
    with db() as conn:
        conn.execute("INSERT INTO tenants(id,name,created_at) VALUES(?,?,?)",
                     (tenant_id, "Id", datetime.now(timezone.utc).isoformat()))
    key = create_principal_api_key(tenant_id, principal_id="owner-1",
                                   principal_role="owner").api_key
    return TestClient(app, base_url="https://testserver"), {"Authorization": f"Bearer {key}"}, tenant_id, sent


def test_magic_link_claim_verify_single_use_and_session(tmp_path, monkeypatch):
    client, h, tenant_id, sent = _setup(tmp_path, monkeypatch)
    with client:
        r = client.post("/v1/identity/magic-link", headers=h,
                        json={"email": "Owner@Example.com"})
        assert r.status_code == 202, r.text
        token = sent["link"].split("magic=")[1]
        v = client.post("/v1/identity/magic-link/verify", json={"token": token})
        assert v.status_code == 200, v.text
        assert v.json()["tenant_id"] == tenant_id
        # issued key (stored by browser, never pasted) authenticates
        me = client.get("/v1/me", headers={
            "Authorization": f"Bearer {v.json()['api_key']}"})
        assert me.status_code == 200, me.text
        # single use
        again = client.post("/v1/identity/magic-link/verify", json={"token": token})
        assert again.status_code == 401
        status = client.get("/v1/identity", headers=h)
        assert status.json()["emails"] == [
            {"email": "owner@example.com", "verified": True}]


def test_magic_link_honest_503_without_email_config(tmp_path, monkeypatch):
    client, h, _, _ = _setup(tmp_path, monkeypatch)
    from oae.api.config import settings
    monkeypatch.setattr(settings, "resend_api_key", "")
    with client:
        r = client.post("/v1/identity/magic-link", headers=h,
                        json={"email": "a@example.com"})
        assert r.status_code == 503


def test_export_redacts_and_delete_requires_confirmation(tmp_path, monkeypatch):
    client, h, tenant_id, _ = _setup(tmp_path, monkeypatch)
    with client:
        exp = client.get("/v1/workspace/export", headers=h)
        assert exp.status_code == 200, exp.text
        body = exp.text
        assert tenant_id in body
        assert "hmac_sha256" not in body  # key hashes redacted
        bad = client.request("DELETE", "/v1/workspace", headers=h, json={"confirm": "yes"})
        assert bad.status_code == 422
        ok = client.request("DELETE", "/v1/workspace", headers=h,
                            json={"confirm": "DELETE MY WORKSPACE"})
        assert ok.status_code == 200, ok.text
        assert ok.json()["deleted"] is True
        me = client.get("/v1/me", headers=h)
        assert me.status_code == 401


def test_magic_link_recovery_and_enumeration_safe(tmp_path, monkeypatch):
    client, h, tenant_id, sent = _setup(tmp_path, monkeypatch)
    with client:
        # unknown email: same 202, no email sent
        r = client.post("/v1/identity/magic-link",
                        json={"email": "nobody@example.com"})
        assert r.status_code == 202 and "link" not in sent
        # claim + verify, then recovery without auth sends a fresh link
        client.post("/v1/identity/magic-link", headers=h,
                    json={"email": "owner@example.com"})
        token = sent["link"].split("magic=")[1]
        assert client.post("/v1/identity/magic-link/verify",
                           json={"token": token}).status_code == 200
        sent.clear()
        r = client.post("/v1/identity/magic-link",
                        json={"email": "owner@example.com"})
        assert r.status_code == 202 and "link" in sent
        bad = client.post("/v1/identity/magic-link", headers=h,
                          json={"email": "not-an-email"})
        assert bad.status_code == 422


def test_send_magic_email_uses_resend(monkeypatch):
    import oae.api.identity_data as idd
    from oae.api.config import settings
    monkeypatch.setattr(settings, "resend_api_key", "k")
    monkeypatch.setattr(settings, "auth_email_from", "OAE <noreply@example.com>")
    calls = {}

    class Resp:
        status_code = 200
    monkeypatch.setattr(idd.httpx, "post",
                        lambda url, **kw: calls.update(url=url, **kw) or Resp())
    assert idd._send_magic_email("a@example.com", "https://x/?magic=t") is True
    assert calls["json"]["to"] == ["a@example.com"]
    monkeypatch.setattr(idd.httpx, "post",
                        lambda url, **kw: (_ for _ in ()).throw(RuntimeError()))
    assert idd._send_magic_email("a@example.com", "https://x/") is False
