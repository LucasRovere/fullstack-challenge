def test_health(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def test_list_users(client):
    r = client.get("/api/users")
    assert r.status_code == 200
    users = r.json()
    assert len(users) == 8
    assert {"id", "name", "role", "region"} <= set(users[0])
    assert "Priya Nair" in [u["name"] for u in users]


def test_me_requires_selection(client):
    assert client.get("/api/me").status_code == 401


def test_select_me_clear_flow(client):
    r = client.post("/api/session", json={"user_id": "U01"})
    assert r.status_code == 200
    assert client.cookies.get("user_id") == "U01"

    me = client.get("/api/me")
    assert me.status_code == 200
    assert me.json()["name"] == "Priya Nair"

    assert client.delete("/api/session").status_code == 204
    assert client.get("/api/me").status_code == 401


def test_select_unknown_user(client):
    assert client.post("/api/session", json={"user_id": "nope"}).status_code == 404
    assert client.get("/api/me").status_code == 401


def test_unknown_cookie_is_ignored(client):
    client.cookies.set("user_id", "ghost")
    assert client.get("/api/me").status_code == 401
