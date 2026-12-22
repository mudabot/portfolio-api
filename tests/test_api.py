import sqlite3

import pytest
from fastapi.testclient import TestClient

import main


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(main, "SMTP_USER", "")  # never send real email in tests
    monkeypatch.setattr(main, "CACHE_SECONDS", 300)
    main._cache.clear()
    main._hits.clear()
    with TestClient(main.app) as c:
        yield c


def stored(tmp_path_db):
    with sqlite3.connect(tmp_path_db) as conn:
        return conn.execute("SELECT name, email, service, message FROM messages").fetchall()


VALID = {"name": "Ada", "email": "ada@example.com", "service": "Web", "message": "Hello there"}


def test_health(client):
    assert client.get("/health").json() == {"status": "ok"}


def test_contact_saves_message(client):
    r = client.post("/api/contact", json=VALID)
    assert r.status_code == 200 and r.json()["ok"] is True
    assert stored(main.DB_PATH) == [("Ada", "ada@example.com", "Web", "Hello there")]


@pytest.mark.parametrize("bad", [{"email": "not-an-email"}, {"name": ""}, {"message": ""}])
def test_contact_rejects_bad_input(client, bad):
    r = client.post("/api/contact", json={**VALID, **bad})
    assert r.status_code == 422
    assert stored(main.DB_PATH) == []


def test_honeypot_is_ignored_silently(client):
    r = client.post("/api/contact", json={**VALID, "_gotcha": "i am a bot"})
    assert r.status_code == 200
    assert stored(main.DB_PATH) == []


def test_contact_rate_limit(client, monkeypatch):
    monkeypatch.setattr(main, "CONTACT_RATE_LIMIT", 2)
    assert client.post("/api/contact", json=VALID).status_code == 200
    assert client.post("/api/contact", json=VALID).status_code == 200
    r = client.post("/api/contact", json=VALID)
    assert r.status_code == 429 and "Retry-After" in r.headers


def test_header_values_have_no_line_breaks():
    assert main.one_line("Ada\r\nBcc: x@evil.test") == "Ada Bcc: x@evil.test"


def test_drive_needs_a_key(client, monkeypatch):
    monkeypatch.setattr(main, "DRIVE_API_KEY", "")
    assert client.get("/api/certificates").status_code == 503


def test_certificates_follow_pagination(client, monkeypatch):
    monkeypatch.setattr(main, "DRIVE_API_KEY", "k")
    pages = iter([
        {"files": [{"id": "1", "name": "a.pdf", "mimeType": "application/pdf"}], "nextPageToken": "t"},
        {"files": [{"id": "2", "name": "b.pdf", "mimeType": "application/pdf"}]},
    ])

    async def fake(url, params=None, headers=None):
        return next(pages)

    monkeypatch.setattr(main, "get_json", fake)
    files = client.get("/api/certificates").json()["files"]
    assert [f["id"] for f in files] == ["1", "2"]


def test_stale_cache_is_served_when_refresh_fails(client, monkeypatch):
    monkeypatch.setattr(main, "DRIVE_API_KEY", "k")
    calls = {"n": 0}

    async def flaky(url, params=None, headers=None):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"files": [{"id": "1", "name": "a.pdf"}]}
        raise main.HTTPException(status_code=502, detail="down")

    monkeypatch.setattr(main, "get_json", flaky)
    first = client.get("/api/certificates").json()
    monkeypatch.setattr(main, "CACHE_SECONDS", 0)  # force a refresh
    second = client.get("/api/certificates")
    assert second.status_code == 200 and second.json() == first


def test_projects_only_include_portfolio_topic(client, monkeypatch):
    repos = [
        {"name": "my-app", "html_url": "u1", "topics": ["portfolio", "featured", "react"], "language": "JavaScript"},
        {"name": "private-notes", "html_url": "u2", "topics": [], "language": "Python"},
        {"name": "pcb", "html_url": "u3", "topics": ["portfolio", "hardware"], "language": None},
    ]

    async def fake(url, params=None, headers=None):
        return repos

    monkeypatch.setattr(main, "get_json", fake)
    projects = client.get("/api/projects").json()["projects"]
    assert [p["name"] for p in projects] == ["my-app", "pcb"]
    assert projects[0]["featured"] is True and projects[0]["tags"] == ["JavaScript", "React"]
    assert projects[1]["category"] == "hardware"
