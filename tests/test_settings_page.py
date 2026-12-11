"""Settings is a page in the app shell (it was a modal at /admin/panel)."""
from test_ap import _client, _FakeDB, env  # noqa: F401  (env: fixture)


def test_settings_page_sections_by_role(env, monkeypatch):
    from app.routers import admin
    db = _FakeDB()
    db.tables["users"] = [
        {"id": "adm", "email": "adm@x.com", "name": "Admin", "role": "admin", "status": "active", "created_at": "1"},
        {"id": "a2", "email": "arr@x.com", "name": "Arr", "role": "arranger", "status": "invited", "created_at": "2",
         "country_scope": "NP"},
        {"id": "gone", "email": "gone@x.com", "name": "Gone", "role": "preparer", "status": "deleted", "created_at": "3"},
    ]
    monkeypatch.setattr(admin, "get_db", lambda: db)

    page = _client("admin", "adm").get("/settings", headers={"HX-Request": "true"}).text
    assert 'data-st="users"' in page and "Invite user" in page and "arr@x.com" in page
    assert "gone@x.com" not in page and '<option value="NP" selected>' in page
    assert "Master data" in page and "AP approvers" in page
    full = _client("admin", "adm").get("/settings").text
    assert "<html" in full.lower() and "st-layout" in full

    prep = _client("preparer", "p1").get("/settings", headers={"HX-Request": "true"}).text
    assert 'data-st="users"' not in prep and "/admin/consultants" in prep and "AP approvers" in prep
    apl = _client("ap_preparer", "s1").get("/settings", headers={"HX-Request": "true"}).text
    assert "Roles &amp; access" in apl and "/admin/consultants" not in apl and "AP approvers" not in apl
    assert "/admin/client-profiles" not in apl

    old = _client("admin", "adm").get("/admin/panel", follow_redirects=False)
    assert old.status_code == 303 and old.headers["location"] == "/settings"
