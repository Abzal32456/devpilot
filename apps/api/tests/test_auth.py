import time

from sqlalchemy import func, select

from app.models.user import User


def auth(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_me_requires_token(client):
    r = client.get("/api/me")
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


def test_me_rejects_garbage_token(client):
    assert client.get("/api/me", headers=auth("not-a-jwt")).status_code == 401


def test_me_rejects_expired_token(client, make_token):
    token = make_token(iat=int(time.time()) - 600, exp=int(time.time()) - 300)
    assert client.get("/api/me", headers=auth(token)).status_code == 401


def test_me_rejects_wrong_audience_and_issuer(client, make_token):
    assert client.get("/api/me", headers=auth(make_token(aud="someone-else"))).status_code == 401
    assert client.get("/api/me", headers=auth(make_token(iss="evil"))).status_code == 401


def test_me_rejects_token_signed_with_other_secret(client, make_token):
    token = make_token(secret="another-secret-that-is-at-least-32-chars-long")
    assert client.get("/api/me", headers=auth(token)).status_code == 401


def test_me_rejects_non_numeric_subject(client, make_token):
    assert client.get("/api/me", headers=auth(make_token(sub="abc"))).status_code == 401


def test_me_creates_user_on_first_request(client, db, make_token):
    r = client.get("/api/me", headers=auth(make_token()))
    assert r.status_code == 200
    body = r.json()
    assert body["github_id"] == 12345
    assert body["login"] == "octocat"
    assert body["email"] == "octo@example.com"
    assert db.scalar(select(func.count()).select_from(User)) == 1


def test_me_updates_profile_without_duplicating_user(client, db, make_token):
    client.get("/api/me", headers=auth(make_token()))
    r = client.get("/api/me", headers=auth(make_token(login="octocat-renamed")))
    assert r.status_code == 200
    assert r.json()["login"] == "octocat-renamed"
    assert db.scalar(select(func.count()).select_from(User)) == 1
