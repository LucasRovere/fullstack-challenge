def test_index_lists_users_when_not_logged_in(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "Choose a user" in r.text
    assert "Priya Nair" in r.text and "regional_manager" in r.text


def test_login_home_and_switch(client):
    r = client.post("/login", data={"user_id": "S01"}, follow_redirects=False)
    assert r.status_code == 303

    home = client.get("/")
    assert "Logged in as Maria Lopez (quote_specialist)" in home.text
    assert 'href="/switch"' in home.text

    r = client.get("/switch", follow_redirects=True)
    assert "Choose a user" in r.text
