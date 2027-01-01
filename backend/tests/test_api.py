"""
Smoke tests for the Clippy HTTP API.

These don't cover the WebSocket path — they verify the contract on the simple
HTTP surface so refactors don't regress it, plus the authorization boundary
between "public identity" and "secret credential".
"""


def _create_session(client):
    r = client.post("/api/v2/session/create", json={"user_name": "Alice"})
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _join(client, cid, name="Bob"):
    r = client.post("/api/v2/session/join", json={"connection_id": cid, "user_name": name})
    assert r.status_code == 200, r.text
    return r.json()["data"]


def _auth(member):
    return {"Authorization": f"Bearer {member['user_id']}"}


def test_create_session_returns_unique_id(client):
    a = _create_session(client)
    b = _create_session(client)
    assert a["connection_id"] != b["connection_id"]
    assert a["is_host"] is True
    assert a["user_name"] == "Alice"
    # The credential and the public identity must be different values.
    assert a["user_id"] != a["public_id"]


def test_generated_ids_avoid_confusable_characters(client):
    """i/o/e/0/1 must never be *generated* — they are the ones users misread."""
    for _ in range(30):
        cid = _create_session(client)["connection_id"]
        assert not set(cid) & set("ioe01"), cid


def test_custom_connection_id_is_honoured_and_validated(client):
    import app as app_module

    good = "z" * app_module.CONNECTION_ID_LENGTH
    r = client.post("/api/v2/session/create", json={"connection_id": good.upper()})
    assert r.status_code == 200, r.text
    assert r.json()["data"]["connection_id"] == good

    # Taken.
    r = client.post("/api/v2/session/create", json={"connection_id": good})
    assert r.status_code == 409

    # A confusable character is the caller's business when they name it.
    r = client.post("/api/v2/session/create", json={"connection_id": "e" + good[1:]})
    assert r.status_code == 200
    assert r.json()["data"]["connection_id"] == "e" + good[1:]

    # Wrong length.
    r = client.post("/api/v2/session/create", json={"connection_id": good[:-1]})
    assert r.status_code == 400

    # Path traversal via the id would land in the uploads dir.
    r = client.post("/api/v2/session/create", json={"connection_id": "../abc"})
    assert r.status_code == 400

    # "lobby" is a live WebSocket route, so a session named after it would never
    # receive an event.
    app_module.CONNECTION_ID_LENGTH = 5
    try:
        r = client.post("/api/v2/session/create", json={"connection_id": "lobby"})
        assert r.status_code == 400
    finally:
        app_module.CONNECTION_ID_LENGTH = len(good)


def _enter(client, cid=None, name="Carol"):
    return client.post("/api/v2/session/enter", json={"connection_id": cid, "user_name": name})


def test_enter_joins_a_live_id_and_creates_a_free_one(client):
    import app as app_module

    created = _enter(client)
    assert created.status_code == 200, created.text
    host = created.json()["data"]
    assert host["is_host"] is True

    joined = _enter(client, host["connection_id"].upper(), name="Dave")
    assert joined.status_code == 200, joined.text
    guest = joined.json()["data"]
    assert guest["connection_id"] == host["connection_id"]
    assert guest["is_host"] is False
    # Whose room it was, for the form to say so.
    assert guest["session_name"] == "Carol"

    free = "q" * app_module.CONNECTION_ID_LENGTH
    named = _enter(client, free).json()["data"]
    assert named["connection_id"] == free
    assert named["is_host"] is True

    # A free ID still has to be one the server would hand out a directory for.
    assert _enter(client, "../abc").status_code == 400


def test_creation_is_rate_limited_per_address_but_joining_is_not(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "CREATE_RATE_LIMIT", 3)
    monkeypatch.setattr(app_module, "CREATE_RATE_WINDOW_SECONDS", 15)

    hosts = [_create_session(client) for _ in range(3)]
    r = client.post("/api/v2/session/create", json={})
    assert r.status_code == 429
    assert 0 < int(r.headers["retry-after"]) <= 15
    # The entry form reaches the same create path, so it is held back too...
    assert _enter(client).status_code == 429
    # ...but only when it would create: joining is never counted.
    assert _enter(client, hosts[0]["connection_id"]).status_code == 200
    _join(client, hosts[1]["connection_id"])

    # Once the oldest creation leaves the window there is room for exactly one.
    (address,) = app_module.creation_log
    app_module.creation_log[address][0] -= 15
    assert _enter(client).status_code == 200
    assert _enter(client).status_code == 429


def test_forwarded_address_is_believed_only_from_the_proxy(monkeypatch):
    import ipaddress

    from starlette.requests import Request

    import app as app_module

    def address(peer):
        return app_module.client_address(Request({
            "type": "http",
            "client": (peer, 40000),
            "headers": [(b"x-real-ip", b"203.0.113.9")],
        }))

    assert address("127.0.0.1") == "203.0.113.9"  # nginx in the same container
    assert address("::ffff:127.0.0.1") == "203.0.113.9"  # the same, through a dual-stack socket
    # Anything else is the caller's own claim, a neighbour on the network included.
    assert address("172.18.0.3") == "172.18.0.3"
    assert address("8.8.8.8") == "8.8.8.8"

    # A proxy in a container of its own has to be named.
    monkeypatch.setattr(app_module, "TRUSTED_PROXIES", (ipaddress.ip_network("172.16.0.0/12"),))
    assert address("172.18.0.3") == "203.0.113.9"
    assert address("127.0.0.1") == "127.0.0.1"


def test_creations_count_per_ipv6_subscriber_not_per_address(client):
    import app as app_module

    key = app_module.rate_key
    # One subscriber's /64 is a single bucket; the next /64 is someone else.
    assert key("2001:db8:1:2:3:4:5:6") == key("2001:db8:1:2:ffff::1") == "2001:db8:1:2::/64"
    assert key("2001:db8:1:3::1") != key("2001:db8:1:2::1")
    # An IPv4 caller on a dual-stack socket keeps a bucket of its own.
    assert key("::ffff:203.0.113.9") == key("203.0.113.9") == "203.0.113.9"
    assert key("::ffff:203.0.113.9") != key("::ffff:198.51.100.1")
    assert key("testclient") == "testclient"

    # With the limit off nothing is kept to trim later.
    assert app_module.CREATE_RATE_LIMIT == 0
    _create_session(client)
    _create_session(client)
    assert app_module.creation_log == {}


def _rename(client, member, name):
    r = client.post("/api/v2/session/rename", json={
        "connection_id": member["connection_id"], "user_id": member["user_id"], "user_name": name,
    })
    assert r.status_code == 200, r.text
    return r.json()["data"]["user_name"]


def test_members_rename_themselves_and_everyone_hears_it(client):
    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid, name="Bob")

    with client.websocket_connect(f"/ws/{cid}", subprotocols=[host["user_id"]]) as ws:
        assert _rename(client, guest, "  Robert  ") == "Robert"
        assert ws.receive_json() == {"type": "user_renamed", "user_id": guest["public_id"], "name": "Robert"}

    # Blank means "never mind", not "make one up".
    assert _rename(client, guest, "   ") == "Robert"
    # Taking someone else's name is suffixed like a join; keeping your own is not.
    assert _rename(client, guest, "Alice") == "Alice(2)"
    assert _rename(client, guest, "Alice") == "Alice(2)"

    users = client.get(f"/api/v2/session/{cid}", headers=_auth(host)).json()["data"]["users"]
    assert {u["name"] for u in users} == {"Alice", "Alice(2)"}

    r = client.post("/api/v2/session/rename", json={
        "connection_id": cid, "user_id": guest["public_id"], "user_name": "Mallory",
    })
    assert r.status_code == 403  # the public id is not a credential


def test_name_suffixes_stay_within_the_length_cap(client):
    import app as app_module

    long_name = "x" * app_module.MAX_USER_NAME_LENGTH
    host = client.post("/api/v2/session/create", json={"user_name": long_name}).json()["data"]
    cid = host["connection_id"]
    second = _join(client, cid, name=long_name)["user_name"]
    third = _join(client, cid, name=long_name)["user_name"]
    assert second == "x" * 61 + "(2)"
    assert third == "x" * 61 + "(3)"
    assert {len(n) for n in (second, third)} == {app_module.MAX_USER_NAME_LENGTH}
    assert _join(client, cid, name="Sam")["user_name"] == "Sam"
    assert _join(client, cid, name="Sam")["user_name"] == "Sam(2)"


def test_blank_names_do_not_reach_the_lobby(client):
    r = client.post("/api/v2/session/create", json={"user_name": "   "})
    assert r.status_code == 200
    member = r.json()["data"]
    assert member["user_name"].strip()
    _publish(client, member)
    assert _public(client)[0]["name"].strip()


def test_toggling_visibility_to_its_current_value_is_a_no_op(client):
    host = _create_session(client)
    _publish(client, host)
    listed = _public(client)
    # Repeating it must not fan out again — it is an unauthenticated broadcast.
    _publish(client, host)
    assert _public(client) == listed


def test_join_then_get_session_requires_membership(client):
    host = _create_session(client)
    cid = host["connection_id"]

    r = client.get(f"/api/v2/session/{cid}", headers={"Authorization": "Bearer nope"})
    assert r.status_code == 403

    r = client.get(f"/api/v2/session/{cid}", headers=_auth(host))
    assert r.status_code == 200
    assert r.json()["data"]["host_id"] == host["public_id"]


def test_session_view_never_leaks_member_tokens(client):
    """The bug this guards: user_id was both credential and broadcast identity,
    so any member could read the host's token and take over the session."""
    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)

    body = client.get(f"/api/v2/session/{cid}", headers=_auth(guest)).text
    assert host["user_id"] not in body
    assert guest["user_id"] not in body
    assert host["public_id"] in body


def test_guest_cannot_seize_host(client):
    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)

    # Everything a guest can legitimately see about the host.
    users = client.get(f"/api/v2/session/{cid}", headers=_auth(guest)).json()["data"]["users"]
    host_public = next(u["id"] for u in users if u["is_host"])

    r = client.post("/api/v2/session/transfer_host", json={
        "connection_id": cid,
        "current_host_id": host_public,       # public id is not a credential
        "new_host_id": guest["public_id"],
    })
    assert r.status_code == 403

    r = client.post("/api/v2/session/destroy", json={
        "connection_id": cid, "user_id": guest["user_id"],
    })
    assert r.status_code == 403

    # The real host still holds it.
    assert client.post("/api/v2/session/transfer_host", json={
        "connection_id": cid,
        "current_host_id": host["user_id"],
        "new_host_id": guest["public_id"],
    }).status_code == 200


def _public(client):
    r = client.get("/api/v2/sessions/public")
    assert r.status_code == 200, r.text
    return r.json()["data"]["sessions"]


def test_sessions_are_private_until_the_host_publishes_them(client):
    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)

    assert _public(client) == []

    # A guest must not be able to publish someone else's session.
    _publish(client, guest, expect=403)
    assert _public(client) == []

    _publish(client, host)
    listed = _public(client)
    assert [e["connection_id"] for e in listed] == [cid]
    assert listed[0]["name"] == "Alice"
    assert listed[0]["created_at"] and listed[0]["last_activity"]
    assert client.get(f"/api/v2/session/{cid}", headers=_auth(host)).json()["data"]["is_public"] is True

    # A guest cannot take it down either.
    _publish(client, guest, False, expect=403)
    _publish(client, host, False)
    assert _public(client) == []


def _publish(client, member, is_public=True, expect=200):
    """The padlock: list the room in the lobby, or take it down."""
    r = client.post("/api/v2/session/toggle_public", json={
        "connection_id": member["connection_id"], "user_id": member["user_id"], "is_public": is_public,
    })
    assert r.status_code == expect, r.text


def _allow_edit(client, member, allow_edit=True, expect=200):
    """The pencil: let every member edit, or keep it to the host."""
    r = client.post("/api/v2/session/toggle_edit", json={
        "connection_id": member["connection_id"], "user_id": member["user_id"], "allow_edit": allow_edit,
    })
    assert r.status_code == expect, r.text


def test_publishing_is_revoked_when_the_host_seat_moves(client, monkeypatch):
    """The bug this guards: a 10s network blip handed the host seat to whoever
    joined from the lobby, and the original host could no longer unpublish or
    destroy the room that still carried her name."""
    import asyncio

    import app as app_module

    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid, name="Mallory")
    _allow_edit(client, host)
    _publish(client, host)
    assert [e["connection_id"] for e in _public(client)] == [cid]

    # Exactly what a dropped socket triggers, without waiting out the grace period.
    monkeypatch.setattr(app_module, "DISCONNECT_GRACE_SECONDS", 0)
    asyncio.run(app_module._remove_user_after_grace(cid, host["public_id"]))

    session = app_module.sessions[cid]
    assert session.users[guest["public_id"]].is_host is True
    assert session.is_public is False
    assert _public(client) == []


def test_publishing_is_revoked_when_the_last_member_leaves(client, monkeypatch):
    """An abandoned public room had no host token left in existence, so nobody
    could ever unpublish or destroy it — it just sat in the lobby, readable."""
    import asyncio

    import app as app_module

    host = _create_session(client)
    cid = host["connection_id"]
    _allow_edit(client, host)
    _publish(client, host)

    monkeypatch.setattr(app_module, "DISCONNECT_GRACE_SECONDS", 0)
    asyncio.run(app_module._remove_user_after_grace(cid, host["public_id"]))

    assert app_module.sessions[cid].users == {}
    assert app_module.sessions[cid].is_public is False
    assert _public(client) == []


def test_a_read_only_room_keeps_its_seat_for_an_absent_host(client, monkeypatch):
    """Handing the seat on gave the first reader — in a listed room, whoever
    came in from the lobby — the whole room."""
    import asyncio

    import app as app_module

    monkeypatch.setattr(app_module, "DISCONNECT_GRACE_SECONDS", 0)
    for listed in (True, False):
        host = _create_session(client)
        cid = host["connection_id"]
        reader = _join(client, cid, name="Mallory")
        _publish(client, host, listed)

        asyncio.run(app_module._remove_user_after_grace(cid, host["public_id"]))

        session = app_module.sessions[cid]
        assert session.users[host["public_id"]].is_host is True
        assert session.users[reader["public_id"]].is_host is False
        assert (session.is_public, session.allow_edit) == (listed, False)
        # The host's own token still opens it, and the reader still only reads.
        assert client.get(f"/api/v2/session/{cid}", headers=_auth(host)).status_code == 200
        assert set(_writes(client, reader, "-", "-").values()) == {403}

        # Alone in the room makes no difference.
        asyncio.run(app_module._remove_user_after_grace(cid, reader["public_id"]))
        asyncio.run(app_module._remove_user_after_grace(cid, host["public_id"]))
        assert list(session.users) == [host["public_id"]]
        assert session.is_public is listed


def test_a_seat_handed_to_an_absent_member_comes_back(client, monkeypatch):
    """The seat stayed with whoever it was handed to after they had gone, and
    a room kept to its host was locked on someone who was not there."""
    import asyncio

    import app as app_module

    monkeypatch.setattr(app_module, "DISCONNECT_GRACE_SECONDS", 0)
    alice = _create_session(client)
    cid = alice["connection_id"]
    bob = _join(client, cid, name="Bob")
    session = app_module.sessions[cid]

    # Bob's socket dropped while he was a plain member; then Alice handed him
    # the seat.
    assert client.post("/api/v2/session/transfer_host", json={
        "connection_id": cid, "current_host_id": alice["user_id"], "new_host_id": bob["public_id"],
    }).status_code == 200
    asyncio.run(app_module._remove_user_after_grace(cid, bob["public_id"], dropped_as_host=False))
    assert bob["public_id"] not in session.users
    assert session.users[alice["public_id"]].is_host is True

    # A host who drops holding the seat still keeps it.
    asyncio.run(app_module._remove_user_after_grace(cid, alice["public_id"], dropped_as_host=True))
    assert session.users[alice["public_id"]].is_host is True


def test_leaving_hands_the_seat_on_even_in_a_room_kept_to_its_host(client):
    """Leave used to be a dropped socket like any other, so a host leaving a
    room kept to them held the seat until the room idled out."""
    import app as app_module

    def leave(member):
        return client.post("/api/v2/session/leave", json={
            "connection_id": member["connection_id"], "user_id": member["user_id"]})

    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid, name="Bob")
    other = _join(client, cid, name="Carol")
    _publish(client, host)
    session = app_module.sessions[cid]

    with client.websocket_connect(f"/ws/{cid}", subprotocols=[guest["user_id"]]) as ws:
        assert leave(host).status_code == 200
        assert ws.receive_json() == {"type": "user_left", "user_id": host["public_id"]}
        assert ws.receive_json() == {"type": "host_transferred", "new_host_id": guest["public_id"]}
        assert ws.receive_json() == {"type": "public_changed", "is_public": False}
    assert session.users[guest["public_id"]].is_host is True
    assert _public(client) == []
    # Gone for good: the old token opens nothing.
    assert client.get(f"/api/v2/session/{cid}", headers=_auth(host)).status_code == 403
    assert leave(host).status_code == 403

    # A member leaving changes nobody's seat.
    assert leave(other).status_code == 200
    assert list(session.users) == [guest["public_id"]]
    # The last one out leaves an empty room behind.
    assert leave(guest).status_code == 200
    assert session.users == {}


def test_explicit_host_transfer_also_unpublishes(client):
    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)
    _publish(client, host)

    r = client.post("/api/v2/session/transfer_host", json={
        "connection_id": cid,
        "current_host_id": host["user_id"],
        "new_host_id": guest["public_id"],
    })
    assert r.status_code == 200
    assert _public(client) == []
    # The new host can put it back up under their own say-so.
    _publish(client, guest)
    assert [e["connection_id"] for e in _public(client)] == [cid]


def test_lobby_socket_pushes_appearances_and_disappearances(client):
    host = _create_session(client)
    cid = host["connection_id"]

    with client.websocket_connect("/ws/lobby") as ws:
        assert ws.receive_json() == {"type": "public_sessions", "sessions": []}

        _publish(client, host)
        appeared = ws.receive_json()
        assert [e["connection_id"] for e in appeared["sessions"]] == [cid]

        _publish(client, host, False)
        assert ws.receive_json()["sessions"] == []


def test_public_listing_is_capped_and_newest_first(client):
    import app as app_module

    created = []
    for _ in range(app_module.MAX_PUBLIC_SESSIONS + 2):
        host = _create_session(client)
        _publish(client, host)
        created.append(host["connection_id"])

    listed = [e["connection_id"] for e in _public(client)]
    assert len(listed) == app_module.MAX_PUBLIC_SESSIONS
    assert set(listed) <= set(created)
    # Newest first, so the two oldest fell off the end.
    assert created[-1] in listed
    assert created[0] not in listed


def test_destroying_a_public_session_removes_it_from_the_lobby(client):
    host = _create_session(client)
    cid = host["connection_id"]
    _publish(client, host)
    assert _public(client)

    r = client.post("/api/v2/session/destroy", json={
        "connection_id": cid, "user_id": host["user_id"],
    })
    assert r.status_code == 200
    assert _public(client) == []


def test_text_block_length_limit_enforced(client):
    host = _create_session(client)
    payload = {
        "connection_id": host["connection_id"],
        "user_id": host["user_id"],
        "type": "text",
        "content": "x" * 200,  # exceeds MAX_TEXT_BLOCK_LENGTH=128 from conftest
    }
    r = client.post("/api/v2/block/create", json=payload)
    assert r.status_code == 422  # pydantic validation error


def test_file_type_rejected_on_text_endpoint(client):
    """A "file" block with no upload has no filename and can never be fetched."""
    host = _create_session(client)
    r = client.post("/api/v2/block/create", json={
        "connection_id": host["connection_id"],
        "user_id": host["user_id"],
        "type": "file",
        "content": "x",
    })
    assert r.status_code == 422


def test_block_quota_enforced(client):
    host = _create_session(client)
    cid, uid = host["connection_id"], host["user_id"]

    for i in range(3):
        r = client.post("/api/v2/block/create", json={
            "connection_id": cid,
            "user_id": uid,
            "type": "text",
            "content": f"hello {i}",
        })
        assert r.status_code == 200, r.text

    # Fourth one should hit the per-session block cap (=3).
    r = client.post("/api/v2/block/create", json={
        "connection_id": cid,
        "user_id": uid,
        "type": "text",
        "content": "overflow",
    })
    assert r.status_code == 413


def test_download_requires_membership(client):
    host = _create_session(client)
    cid, uid = host["connection_id"], host["user_id"]

    r = client.post("/api/v2/block/create", json={
        "connection_id": cid,
        "user_id": uid,
        "type": "text",
        "content": "secret",
    })
    block_id = r.json()["data"]["block_id"]

    url = f"/api/v2/block/download/{cid}/{block_id}"
    assert client.get(url, headers={"Authorization": "Bearer outsider"}).status_code == 403

    r = client.get(url, headers=_auth(host))
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/octet-stream"


def test_deleting_block_revokes_its_raw_link(client):
    """A raw link serves decrypted plaintext; it must not outlive its block."""
    host = _create_session(client)
    cid, uid = host["connection_id"], host["user_id"]

    block_id = client.post("/api/v2/block/create", json={
        "connection_id": cid, "user_id": uid, "type": "text", "content": "ct",
    }).json()["data"]["block_id"]

    code = client.post("/api/v2/raw/text", json={
        "connection_id": cid, "user_id": uid, "block_id": block_id, "content": "plaintext",
    }).json()["data"]["code"]

    assert client.get(f"/r/{cid}/{code}").status_code == 200

    r = client.request("DELETE", "/api/v2/block/delete", json={
        "connection_id": cid, "user_id": uid, "block_id": block_id,
    })
    assert r.status_code == 200
    assert client.get(f"/r/{cid}/{code}").status_code == 404


def test_curl_upload_rejects_oversized_body(client):
    host = _create_session(client)
    cid, uid = host["connection_id"], host["user_id"]
    _allow_edit(client, host)
    assert client.post("/api/v2/session/toggle_curl", json={
        "connection_id": cid, "user_id": uid, "allow_curl_upload": True,
    }).status_code == 200

    import app as app_module
    oversized = b"x" * (app_module.MAX_CURL_UPLOAD_BYTES + 1)
    r = client.post(f"/u/{cid}", content=oversized)
    assert r.status_code == 413


def test_curl_is_on_only_while_everyone_may_edit(client, monkeypatch):
    """curl carries no member token, so it cannot be the host writing: it may
    be switched on only while everyone may edit, and goes off with editing."""
    import app as app_module

    monkeypatch.setattr(app_module, "MAX_BLOCKS_PER_SESSION", 50)
    host = _create_session(client)
    cid = host["connection_id"]
    session = app_module.sessions[cid]

    def curl_switch(on):
        return client.post("/api/v2/session/toggle_curl", json={
            "connection_id": cid, "user_id": host["user_id"], "allow_curl_upload": on})

    uploads = ({"content": b"hello"}, {"files": {"f": ("a.txt", b"hello")}})

    # A new room keeps editing to its host, so curl will not go on.
    r = curl_switch(True)
    assert r.status_code == 409
    assert r.json()["message"] == "Curl upload needs everyone to be able to edit"
    assert session.allow_curl_upload is False
    assert client.post(f"/u/{cid}", content=b"hello").status_code == 403

    # With editing open it does, listed or not.
    _allow_edit(client, host)
    assert curl_switch(True).status_code == 200
    for listed in (False, True):
        _publish(client, host, listed)
        for upload in uploads:
            assert client.post(f"/u/{cid}", **upload).status_code == 200, listed

    # Closing editing closes curl, and everyone hears both.
    with client.websocket_connect(f"/ws/{cid}", subprotocols=[host["user_id"]]) as ws:
        _allow_edit(client, host, False)
        assert ws.receive_json() == {"type": "edit_permission_changed", "allow_edit": False}
        assert ws.receive_json() == {"type": "curl_permission_changed", "allow_curl_upload": False}
    assert session.allow_curl_upload is False
    for upload in uploads:
        r = client.post(f"/u/{cid}", **upload)
        assert (r.status_code, r.json()["error"]) == (403, "Curl upload is not enabled")
    # Opening editing again leaves curl off until it is asked for.
    _allow_edit(client, host)
    assert session.allow_curl_upload is False

    # A room saved with curl on and editing kept to the host loads with curl off.
    snapshot = {"connection_id": "curlsnap", "users": {}, "last_activity": "2026-10-12T10:00:00",
                "allow_curl_upload": True, "allow_edit": False}
    assert app_module.Session.from_dict(snapshot).allow_curl_upload is False


def _writes(client, member, block_id, file_block_id):
    """Status of every content-writing call, made as ``member``."""
    cid, uid = member["connection_id"], member["user_id"]
    return {
        "create": client.post("/api/v2/block/create", json={
            "connection_id": cid, "user_id": uid, "type": "text", "content": "c"}).status_code,
        "update": client.patch("/api/v2/block/update", json={
            "connection_id": cid, "user_id": uid, "block_id": block_id, "content": "u"}).status_code,
        "upload": client.post("/api/v2/block/upload", data={"connection_id": cid, "user_id": uid},
                              files={"file": ("a.bin", b"x")}).status_code,
        "replace": client.post("/api/v2/block/replace",
                               data={"connection_id": cid, "user_id": uid, "block_id": file_block_id},
                               files={"file": ("b.bin", b"y")}).status_code,
        "raw_text": client.post("/api/v2/raw/text", json={
            "connection_id": cid, "user_id": uid, "block_id": block_id, "content": "p"}).status_code,
        "raw_file": client.post("/api/v2/raw/file",
                                data={"connection_id": cid, "user_id": uid, "block_id": file_block_id},
                                files={"file": ("c.bin", b"z")}).status_code,
    }


def test_only_the_host_writes_until_editing_is_handed_out(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "MAX_BLOCKS_PER_SESSION", 50)
    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)
    block_id = client.post("/api/v2/block/create", json={
        "connection_id": cid, "user_id": host["user_id"], "type": "text", "content": "t",
    }).json()["data"]["block_id"]
    file_block_id = client.post("/api/v2/block/upload", data={"connection_id": cid, "user_id": host["user_id"]},
                                files={"file": ("f.bin", b"f")}).json()["data"]["block_id"]

    # A new room, private or listed, is the host's to write in.
    for listed in (False, True):
        _publish(client, host, listed)
        assert set(_writes(client, guest, block_id, file_block_id).values()) == {403}, listed
    r = client.request("DELETE", "/api/v2/block/delete", json={
        "connection_id": cid, "user_id": guest["user_id"], "block_id": block_id})
    assert r.status_code == 403
    # Reading, and renaming yourself, are not writes to the room.
    assert client.get(f"/api/v2/block/download/{cid}/{block_id}", headers=_auth(guest)).status_code == 200
    assert _rename(client, guest, "Watcher") == "Watcher"
    assert set(_writes(client, host, block_id, file_block_id).values()) == {200}

    # Only the host hands editing out, and the room may be listed or not.
    _allow_edit(client, guest, expect=403)
    _allow_edit(client, host)
    for listed in (True, False):
        _publish(client, host, listed)
        assert set(_writes(client, guest, block_id, file_block_id).values()) == {200}, listed
    info = client.get(f"/api/v2/session/{cid}", headers=_auth(guest)).json()["data"]
    assert (info["is_public"], info["allow_edit"]) == (False, True)

    _allow_edit(client, host, False)
    assert set(_writes(client, guest, block_id, file_block_id).values()) == {403}


def test_writes_that_lose_permission_mid_write_leave_nothing_behind(client, monkeypatch):
    """Permission was checked only before the bytes went to disk, so a room
    turned read-only during a slow upload still took the block."""
    import aiofiles

    import app as app_module

    monkeypatch.setattr(app_module, "MAX_BLOCKS_PER_SESSION", 50)
    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)
    block_id = client.post("/api/v2/block/create", json={
        "connection_id": cid, "user_id": host["user_id"], "type": "text", "content": "t",
    }).json()["data"]["block_id"]
    file_block_id = client.post("/api/v2/block/upload", data={"connection_id": cid, "user_id": host["user_id"]},
                                files={"file": ("f.bin", b"f")}).json()["data"]["block_id"]
    _allow_edit(client, host)  # curl goes on only with editing open
    assert client.post("/api/v2/session/toggle_curl", json={
        "connection_id": cid, "user_id": host["user_id"], "allow_curl_upload": True,
    }).status_code == 200
    session = app_module.sessions[cid]

    def state():
        raw_dir = app_module.RAW_DIR / cid
        return (list(session.blocks), dict(session.block_bytes), session.total_bytes,
                sorted(p.name for p in session.session_dir.iterdir()),
                sorted(p.name for p in raw_dir.iterdir()) if raw_dir.exists() else [],
                dict(app_module.raw_links.get(cid, {})))

    before = state()

    # The host locks the room the moment a write starts.
    real_open = aiofiles.open

    def open_then_lock(*args, **kwargs):
        session.allow_edit = False
        return real_open(*args, **kwargs)

    monkeypatch.setattr(aiofiles, "open", open_then_lock)
    uid = guest["user_id"]
    writes = {
        "create": lambda: client.post("/api/v2/block/create", json={
            "connection_id": cid, "user_id": uid, "type": "text", "content": "c"}),
        "upload": lambda: client.post("/api/v2/block/upload", data={"connection_id": cid, "user_id": uid},
                                      files={"file": ("a.bin", b"x")}),
        "replace": lambda: client.post("/api/v2/block/replace",
                                       data={"connection_id": cid, "user_id": uid, "block_id": file_block_id},
                                       files={"file": ("b.bin", b"y")}),
        "raw_text": lambda: client.post("/api/v2/raw/text", json={
            "connection_id": cid, "user_id": uid, "block_id": block_id, "content": "p"}),
        "raw_file": lambda: client.post("/api/v2/raw/file",
                                        data={"connection_id": cid, "user_id": uid, "block_id": file_block_id},
                                        files={"file": ("c.bin", b"z")}),
        "curl_text": lambda: client.post(f"/u/{cid}", content=b"late"),
        "curl_file": lambda: client.post(f"/u/{cid}", files={"f": ("late.txt", b"late")}),
    }
    for name, write in writes.items():
        session.allow_edit = True
        assert write().status_code == 403, name
    assert state() == before


def test_writes_racing_a_delete_leave_nothing_behind(client, monkeypatch):
    """A raw link finished after its block was deleted kept serving the deleted
    content; a replace finished after it wrote into the trashed block."""
    import aiofiles

    import app as app_module

    monkeypatch.setattr(app_module, "MAX_BLOCKS_PER_SESSION", 50)
    host = _create_session(client)
    cid, uid = host["connection_id"], host["user_id"]
    session = app_module.sessions[cid]

    def new_block(kind):
        if kind == "text":
            return client.post("/api/v2/block/create", json={
                "connection_id": cid, "user_id": uid, "type": "text", "content": "t"}).json()["data"]["block_id"]
        return client.post("/api/v2/block/upload", data={"connection_id": cid, "user_id": uid},
                           files={"file": ("f.bin", b"f")}).json()["data"]["block_id"]

    real_open = aiofiles.open
    victim = {}

    def open_then_delete(*args, **kwargs):
        if victim.get("id") in session.blocks:
            session.delete_block(victim["id"])
        return real_open(*args, **kwargs)

    monkeypatch.setattr(aiofiles, "open", open_then_delete)
    writes = {
        "raw_text": ("text", lambda b: client.post("/api/v2/raw/text", json={
            "connection_id": cid, "user_id": uid, "block_id": b, "content": "p"})),
        "raw_file": ("file", lambda b: client.post("/api/v2/raw/file",
                                                   data={"connection_id": cid, "user_id": uid, "block_id": b},
                                                   files={"file": ("c.bin", b"z")})),
        "replace": ("file", lambda b: client.post("/api/v2/block/replace",
                                                  data={"connection_id": cid, "user_id": uid, "block_id": b},
                                                  files={"file": ("big.bin", b"y" * 1000)})),
    }
    for name, (kind, write) in writes.items():
        monkeypatch.setattr(aiofiles, "open", real_open)
        block_id = new_block(kind)
        size = session.block_bytes[block_id]
        monkeypatch.setattr(aiofiles, "open", open_then_delete)
        victim["id"] = block_id
        assert write(block_id).status_code == 404, name
        assert block_id in session.trash and session.trash[block_id][1] == size, name
    assert app_module.raw_links.get(cid, {}) == {}
    assert not list(session.session_dir.glob("*.new"))


def test_switches_reach_members_and_only_listing_reaches_the_lobby(client):
    host = _create_session(client)
    cid = host["connection_id"]

    with client.websocket_connect(f"/ws/{cid}", subprotocols=[host["user_id"]]) as ws, \
            client.websocket_connect("/ws/lobby") as lobby:
        assert lobby.receive_json()["sessions"] == []

        _publish(client, host)
        assert ws.receive_json() == {"type": "public_changed", "is_public": True}
        assert [e["connection_id"] for e in lobby.receive_json()["sessions"]] == [cid]

        # Who may edit is not part of a lobby entry, so the lobby hears
        # nothing; its next frame is the room going away.
        _allow_edit(client, host)
        assert ws.receive_json() == {"type": "edit_permission_changed", "allow_edit": True}
        _publish(client, host, False)
        assert ws.receive_json() == {"type": "public_changed", "is_public": False}
        assert lobby.receive_json()["sessions"] == []


def test_snapshots_from_before_the_edit_switch_load_as_they_behaved():
    import app as app_module

    def restored(**extra):
        snapshot = {
            "connection_id": "legacy",
            "users": {},
            "last_activity": "2026-08-12T10:00:00",
            **extra,
        }
        session = app_module.Session.from_dict(snapshot)
        return session.is_public, session.allow_edit

    # Every member could edit then, listed or not.
    assert restored(is_public=True) == (True, True)
    assert restored(is_public=False) == (False, True)
    assert restored() == (False, True)
    # Dev builds saved one three-way field; listed read-only must stay so.
    assert restored(visibility="public_read") == (True, False)
    assert restored(visibility="public_edit") == (True, True)
    assert restored(visibility="private") == (False, True)
    # Saved since, both switches come back as they were.
    fresh = app_module.Session("fresh1", "tok", "uid", "Host")
    assert (fresh.is_public, fresh.allow_edit) == (False, False)
    back = app_module.Session.from_dict(json_roundtrip(fresh.to_dict()))
    assert (back.is_public, back.allow_edit) == (False, False)


def test_blocks_move_after_an_anchor_and_the_order_sticks(client):
    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)
    ids = [client.post("/api/v2/block/create", json={
        "connection_id": cid, "user_id": host["user_id"], "type": "text", "content": c,
    }).json()["data"]["block_id"] for c in ("a", "b", "c")]
    a, b, c = ids

    def move(member, block_id, after_id):
        return client.post("/api/v2/block/move", json={
            "connection_id": cid, "user_id": member["user_id"], "block_id": block_id, "after_id": after_id,
        })

    def order():
        blocks = client.get(f"/api/v2/session/{cid}", headers=_auth(host)).json()["data"]["blocks"]
        return [blk["id"] for blk in blocks]

    _allow_edit(client, host)
    with client.websocket_connect(f"/ws/{cid}", subprotocols=[guest["user_id"]]) as ws:
        assert move(host, c, None).json()["data"] == {"order": [c, a, b], "version": 1}
        assert ws.receive_json() == {"type": "blocks_reordered", "order": [c, a, b], "version": 1}
    assert move(guest, c, b).json()["data"]["version"] == 2
    assert order() == [a, b, c]
    # A client reading the session afresh learns where the count stands.
    assert client.get(f"/api/v2/session/{cid}", headers=_auth(host)).json()["data"]["order_version"] == 2

    # Bad anchors are refused rather than guessed at.
    assert move(host, a, a).status_code == 404
    assert move(host, a, "missing").status_code == 404
    assert move(host, "missing", None).status_code == 404

    # Reordering is a write: a room kept to its host keeps it to the host.
    _allow_edit(client, host, False)
    assert move(guest, a, c).status_code == 403
    assert move(host, a, c).status_code == 200
    assert order() == [b, c, a]


def test_a_deleted_block_can_be_restored_in_place_until_the_trash_lets_go(client, monkeypatch):
    import app as app_module

    monkeypatch.setattr(app_module, "MAX_BLOCKS_PER_SESSION", 50)
    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)
    ids = [client.post("/api/v2/block/create", json={
        "connection_id": cid, "user_id": host["user_id"], "type": "text", "content": c,
    }).json()["data"]["block_id"] for c in ("a", "b", "c")]
    a, b, c = ids
    session = app_module.sessions[cid]
    text_file = session.session_dir / f"text_block_{b}.txt"

    def delete(block_id):
        return client.request("DELETE", "/api/v2/block/delete", json={
            "connection_id": cid, "user_id": host["user_id"], "block_id": block_id})

    def restore(member, block_id):
        return client.post("/api/v2/block/restore", json={
            "connection_id": cid, "user_id": member["user_id"], "block_id": block_id})

    def order():
        blocks = client.get(f"/api/v2/session/{cid}", headers=_auth(host)).json()["data"]["blocks"]
        return [blk["id"] for blk in blocks]

    assert delete(b).status_code == 200
    assert order() == [a, c] and text_file.exists()
    # Restoring is a write, kept to writers like deleting.
    assert restore(guest, b).status_code == 403
    with client.websocket_connect(f"/ws/{cid}", subprotocols=[guest["user_id"]]) as ws:
        r = restore(host, b)
        assert r.status_code == 200
        assert r.json()["data"]["order"] == [a, b, c]
        message = ws.receive_json()
        assert (message["type"], message["block"]["id"], message["order"]) == ("block_restored", b, [a, b, c])
    assert order() == [a, b, c]
    assert restore(host, b).status_code == 404  # once only

    # With the block it sat after gone as well, it comes back first.
    assert delete(b).status_code == 200
    assert delete(a).status_code == 200
    assert restore(host, b).json()["data"]["order"] == [b, c]

    # Past the window the trash lets go: files deleted, bytes released.
    bytes_before = session.total_bytes
    assert delete(c).status_code == 200
    assert session.total_bytes == bytes_before
    session.purge_trash(older_than=0)
    assert not (session.session_dir / f"text_block_{c}.txt").exists()
    assert session.total_bytes < bytes_before
    assert restore(host, c).status_code == 404 and restore(host, a).status_code == 404


def test_restoring_respects_the_block_cap(client, monkeypatch):
    import app as app_module

    host = _create_session(client)
    cid = host["connection_id"]
    first = client.post("/api/v2/block/create", json={
        "connection_id": cid, "user_id": host["user_id"], "type": "text", "content": "x",
    }).json()["data"]["block_id"]
    client.request("DELETE", "/api/v2/block/delete", json={
        "connection_id": cid, "user_id": host["user_id"], "block_id": first})
    for _ in range(app_module.MAX_BLOCKS_PER_SESSION):
        client.post("/api/v2/block/create", json={
            "connection_id": cid, "user_id": host["user_id"], "type": "text", "content": "y"})
    r = client.post("/api/v2/block/restore", json={
        "connection_id": cid, "user_id": host["user_id"], "block_id": first})
    assert r.status_code == 413


def test_a_new_block_names_the_save_it_came_from(client):
    """The page that saved holds its own new block back until its composer has
    folded, and needs to tell that block from any other it creates meanwhile."""
    host = _create_session(client)
    cid, uid = host["connection_id"], host["user_id"]
    with client.websocket_connect(f"/ws/{cid}", subprotocols=[uid]) as ws:
        client.post("/api/v2/block/create", json={
            "connection_id": cid, "user_id": uid, "type": "text", "content": "t", "client_ref": "save-1"})
        assert ws.receive_json()["client_ref"] == "save-1"
        client.post("/api/v2/block/upload", data={"connection_id": cid, "user_id": uid, "client_ref": "save-2"},
                    files={"file": ("f.bin", b"f")})
        assert ws.receive_json()["client_ref"] == "save-2"
        client.post("/api/v2/block/create", json={"connection_id": cid, "user_id": uid, "type": "text", "content": "u"})
        assert ws.receive_json()["client_ref"] is None
    long_ref = client.post("/api/v2/block/create", json={
        "connection_id": cid, "user_id": uid, "type": "text", "content": "v", "client_ref": "x" * 65})
    assert long_ref.status_code == 422


def test_block_order_survives_a_restart():
    import app as app_module

    session = app_module.Session("orderx", "tok", "uid", "Host")
    for bid in ("x", "y", "z"):
        session.add_block(app_module.Block(id=bid, type="text", created_by="uid", created_at="t"))
    session.move_block("z", None)
    restored = app_module.Session.from_dict(json_roundtrip(session.to_dict()))
    assert list(restored.blocks) == ["z", "x", "y"]
    # A restored room keeps moving and deleting; it once had no move count, and
    # every read or move of it failed.
    restored.move_block("y", None)
    assert (list(restored.blocks), restored.order_version) == (["y", "z", "x"], 1)
    restored.delete_block("z")
    assert list(restored.blocks) == ["y", "x"] and "z" in restored.trash


def _text_block(client, member, content="t"):
    r = client.post("/api/v2/block/create", json={
        "connection_id": member["connection_id"], "user_id": member["user_id"], "content": content})
    assert r.status_code == 200, r.text
    return r.json()["data"]["block_id"]


def _file_block(client, member, body=b"f", name="f.bin"):
    r = client.post("/api/v2/block/upload",
                    data={"connection_id": member["connection_id"], "user_id": member["user_id"]},
                    files={"file": (name, body)})
    assert r.status_code == 200, r.text
    return r.json()["data"]["block_id"]


def _raw_text(client, member, block_id, content="p"):
    return client.post("/api/v2/raw/text", json={
        "connection_id": member["connection_id"], "user_id": member["user_id"],
        "block_id": block_id, "content": content})


def _restart(app_module):
    """What a stop and a start do to the in-memory state."""
    import asyncio

    asyncio.run(app_module.save_sessions())
    asyncio.run(app_module.save_raw_links())
    app_module.sessions.clear()
    app_module.raw_links.clear()
    app_module.load_sessions_sync()
    app_module.load_raw_links_sync()


def test_a_block_can_grow_while_the_session_is_at_its_block_cap(client):
    """An edit adds no block, but growing one was refused as if it did."""
    host = _create_session(client)
    block_id = [_text_block(client, host) for _ in range(3)][0]
    r = client.patch("/api/v2/block/update", json={
        "connection_id": host["connection_id"], "user_id": host["user_id"],
        "block_id": block_id, "content": "longer than it was"})
    assert r.status_code == 200, r.text


def test_timestamps_carry_the_servers_offset(client):
    """Without one a browser reads them as its own local time, so a UTC
    container labelled a UTC+8 reader's new block eight hours early."""
    from datetime import datetime

    host = _create_session(client)
    _allow_edit(client, host)
    assert client.post("/api/v2/session/toggle_curl", json={
        "connection_id": host["connection_id"], "user_id": host["user_id"], "allow_curl_upload": True,
    }).status_code == 200
    text_id = _text_block(client, host)
    _file_block(client, host)
    assert client.post(f"/u/{host['connection_id']}", content=b"hi").status_code == 200

    session = client.get(f"/api/v2/session/{host['connection_id']}", headers=_auth(host)).json()["data"]
    stamps = [b["created_at"] for b in session["blocks"]]
    stamps.append(_raw_text(client, host, text_id).json()["data"]["expires_at"])
    assert len(stamps) == 4
    assert all(datetime.fromisoformat(s).tzinfo is not None for s in stamps), stamps


def test_raw_links_saved_without_an_offset_still_expire(client):
    from datetime import datetime, timedelta

    import app as app_module

    host = _create_session(client)
    code = _raw_text(client, host, _text_block(client, host)).json()["data"]["code"]
    link = app_module.raw_links[host["connection_id"]][code]
    url = f"/r/{host['connection_id']}/{code}"
    link.expires_at = (datetime.now() + timedelta(seconds=60)).isoformat()
    assert client.get(url).status_code == 200
    link.expires_at = (datetime.now() - timedelta(seconds=1)).isoformat()
    assert client.get(url).status_code == 410


def _post_pieces(app, path, pieces, headers=()):
    """POST a body piece by piece, as a server hands it to the app; the test
    client reads the whole of it first. ``pieces`` may never end. Returns the
    status, the reply and how many pieces were taken."""
    import asyncio

    taken, sent, left = 0, [], iter(pieces)
    ahead = next(left, None)

    async def receive():
        nonlocal taken, ahead
        piece, ahead = ahead, next(left, None)
        taken += 1
        return {"type": "http.request", "body": piece or b"", "more_body": ahead is not None}

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http", "method": "POST", "path": path, "raw_path": path.encode(), "query_string": b"",
        "root_path": "", "scheme": "http", "http_version": "1.1", "client": ("127.0.0.1", 1),
        "server": ("test", 80), "headers": [(b"host", b"test"), *headers],
    }
    asyncio.run(app(scope, receive, send))
    return sent[0]["status"], b"".join(m.get("body", b"") for m in sent[1:]), taken


def _form(fields, file=None):
    """A multipart body, its parts in the order given; ``file`` goes last."""
    parts = [b'--b\r\nContent-Disposition: form-data; name="%s"\r\n\r\n%s\r\n' % (k.encode(), v.encode())
             for k, v in fields.items()]
    if file is not None:
        parts.append(b'--b\r\nContent-Disposition: form-data; name="file"; filename="a.bin"\r\n\r\n%s\r\n' % file)
    return b"".join(parts) + b"--b--\r\n"


JSON = (b"content-type", b"application/json")
MULTIPART = (b"content-type", b"multipart/form-data; boundary=b")
URLENCODED = (b"content-type", b"application/x-www-form-urlencoded")
UPLOADS = ("/api/v2/block/upload", "/api/v2/block/replace", "/api/v2/raw/file")
PIECE = b"x" * 65536


def test_request_bodies_are_bounded_before_anyone_is_asked_who_they_are(client, monkeypatch):
    """FastAPI reads the whole body before a handler can refuse it, so a
    stranger could fill memory with JSON, or the temp disk with a file."""
    import itertools

    import app as app_module

    monkeypatch.setattr(app_module, "DRAIN_BYTES", 1024 * 1024)
    field = b'--b\r\nContent-Disposition: form-data; name="n"\r\n\r\n' + PIECE + b"\r\n"
    endless = {
        ("/api/v2/session/create", JSON): (413, PIECE),
        ("/u/nobody", MULTIPART): (404, PIECE),
        # An upload's larger allowance is for its file. Fields, and a form that
        # is not multipart at all, are held in memory.
        ("/api/v2/block/upload", MULTIPART): (413, field),
        ("/api/v2/block/upload", URLENCODED): (413, PIECE),
    }
    for (path, kind), (expected, piece) in endless.items():
        status, _, taken = _post_pieces(app_module.app, path, itertools.repeat(piece), [kind])
        assert status == expected and taken < 64, (path, kind)


def test_a_refused_body_is_read_to_its_end(client):
    """Hanging up on a body still arriving lost the refusal with it: nginx
    found its connection reset and told the user 502 instead."""
    import app as app_module

    for length in ((), ((b"content-length", str(64 * len(PIECE)).encode()),)):
        status, _, taken = _post_pieces(app_module.app, "/api/v2/session/create", [PIECE] * 64, [JSON, *length])
        assert (status, taken) == (413, 64)


def _spooled(monkeypatch):
    """Records the bytes of every uploaded file put aside for a handler."""
    from tempfile import SpooledTemporaryFile

    import starlette.formparsers

    written = []

    class Recorder(SpooledTemporaryFile):
        def write(self, data):
            written.append(len(data))
            return super().write(data)

    monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", Recorder)
    return written


def test_an_upload_is_checked_before_its_file_is_taken(client, monkeypatch):
    """Anyone could have a whole file put on the temp disk, for a room that did
    not even exist, and only then be refused."""
    import json

    import app as app_module

    written = _spooled(monkeypatch)
    host = _create_session(client)
    cid = host["connection_id"]
    reader = _join(client, cid)
    refused = {
        ("nobody", "x"): (404, "Session not found"),
        (cid, "x"): (403, "User not in session"),
        (cid, reader["user_id"]): (403, "This connection is read-only"),
    }
    for path in UPLOADS:
        for (connection_id, user_id), (expected, message) in refused.items():
            form = _form({"connection_id": connection_id, "user_id": user_id, "block_id": "x"}, PIECE * 8)
            pieces = [form[i:i + 50_000] for i in range(0, len(form), 50_000)]
            status, body, taken = _post_pieces(app_module.app, path, pieces, [MULTIPART])
            assert (status, json.loads(body)["message"]) == (expected, message), path
            assert (sum(written), taken) == (0, len(pieces)), path

    # The host's goes through, however the pieces happen to fall.
    form = _form({"connection_id": cid.upper(), "user_id": host["user_id"]}, b"y" * 500)
    for size in (1, 7, len(form)):
        pieces = [form[i:i + size] for i in range(0, len(form), size)]
        assert _post_pieces(app_module.app, UPLOADS[0], pieces, [MULTIPART])[0] == 200, size
    assert sum(written) == 3 * 500


def test_an_upload_may_be_larger_than_any_other_request(client, monkeypatch):
    import app as app_module

    host = _create_session(client)
    monkeypatch.setattr(app_module, "MAX_FILE_SIZE", 2 * 1024 * 1024)
    ids = {"connection_id": host["connection_id"], "user_id": host["user_id"]}

    def upload(size):
        return client.post(UPLOADS[0], data=ids, files={"file": ("big.bin", b"x" * size)}).status_code

    assert upload(2 * 1024 * 1024) == 200
    assert upload(2 * 1024 * 1024 + 1) == 413
    assert upload(4 * 1024 * 1024) == 413


def test_a_file_sent_ahead_of_its_fields_says_what_is_wrong(client):
    import json

    import app as app_module

    host = _create_session(client)
    last = _form({"connection_id": host["connection_id"], "user_id": host["user_id"]})
    form = _form({}, b"y").removesuffix(b"--b--\r\n") + last
    status, body, _ = _post_pieces(app_module.app, UPLOADS[0], [form], [MULTIPART])
    assert status == 400 and "before the file" in json.loads(body)["message"]


def test_uploads_reserve_their_own_size_not_the_whole_allowance(client, monkeypatch):
    """Each upload held back the most it could have been, so two small ones at
    once were refused as over quota in a session with room for both."""
    import asyncio
    import io

    from starlette.datastructures import UploadFile

    import app as app_module

    monkeypatch.setattr(app_module, "MAX_SESSION_BYTES", 1000)
    host = _create_session(client)
    cid, uid = host["connection_id"], host["user_id"]

    class SlowFile(UploadFile):
        async def read(self, size=-1):
            await asyncio.sleep(0.01)
            return await super().read(size)

    async def upload_together():
        return await asyncio.gather(*(
            app_module.upload_file_block(cid, uid, SlowFile(io.BytesIO(b"x" * 10), size=10, filename="a.bin"), None)
            for _ in range(3)))

    assert [r.status_code for r in asyncio.run(upload_together())] == [200, 200, 200]
    session = app_module.sessions[cid]
    assert (session.total_bytes, session.reserved_bytes) == (30, 0)
    # The quota itself still holds.
    session.delete_block(next(iter(session.blocks)))
    r = client.post("/api/v2/block/upload", data={"connection_id": cid, "user_id": uid},
                    files={"file": ("big.bin", b"x" * 971)})
    assert r.status_code == 413
    assert len(list(session.session_dir.iterdir())) == 3


def test_replacing_one_file_twice_at_once_keeps_disk_and_accounts_straight(client):
    """Both uploads shared one temp file and one stale idea of the old size:
    one request failed with a 500, or a file was left behind uncounted."""
    import asyncio
    import io

    from starlette.datastructures import UploadFile

    import app as app_module

    class SlowFile(UploadFile):
        async def read(self, size=-1):
            await asyncio.sleep(0.01)
            return await super().read(size)

    for names in (("a.bin", "b.bin"), ("a.bin", "b.txt")):
        host = _create_session(client)
        cid, uid = host["connection_id"], host["user_id"]
        block_id = _file_block(client, host, b"x" * 10)

        async def replace_together(names=names, cid=cid, uid=uid, block_id=block_id):
            return await asyncio.gather(*(
                app_module.replace_file_block(
                    cid, uid, block_id, SlowFile(io.BytesIO(b"y" * size), size=size, filename=name))
                for name, size in zip(names, (100, 200), strict=True)))

        assert [r.status_code for r in asyncio.run(replace_together())] == [200, 200]
        session = app_module.sessions[cid]
        block = session.blocks[block_id]
        on_disk = {p.name: p.stat().st_size for p in session.session_dir.iterdir()}
        assert on_disk == {block.filename: block.size}, names
        assert session.total_bytes == session.block_bytes[block_id] == block.size, names


def test_raw_links_still_count_after_a_restart(client):
    """They were left out of the total on load but taken off it on expiry, so
    a restarted session could store that much past its quota."""
    import app as app_module

    host = _create_session(client)
    cid = host["connection_id"]
    block_id = _text_block(client, host, "abc")
    assert _raw_text(client, host, block_id, "x" * 100).status_code == 200
    assert app_module.sessions[cid].total_bytes == 103

    _restart(app_module)
    session = app_module.sessions[cid]
    assert session.total_bytes == 103
    app_module.purge_raw_links_for_block(cid, block_id)
    assert session.total_bytes == 3


def test_members_who_do_not_come_back_after_a_restart_are_let_go(client, monkeypatch):
    """Eviction was only ever set off by a socket closing. Nobody restored from
    disk has one, so an absent host held the seat until the room idled out."""
    from fastapi.testclient import TestClient

    import app as app_module

    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)
    _allow_edit(client, host)
    _restart(app_module)

    monkeypatch.setattr(app_module, "RESTART_GRACE_SECONDS", 0.3, raising=False)
    import asyncio
    asyncio.run(app_module.save_sessions())
    app_module.sessions.clear()
    with TestClient(app_module.app) as restarted:
        session = app_module.sessions[cid]
        assert set(session.pending_disconnects) == {host["public_id"], guest["public_id"]}
        with restarted.websocket_connect(f"/ws/{cid}", subprotocols=[guest["user_id"]]) as ws:
            assert ws.receive_json() == {"type": "user_left", "user_id": host["public_id"]}
            assert ws.receive_json() == {"type": "host_transferred", "new_host_id": guest["public_id"]}
        assert list(session.users) == [guest["public_id"]]


def test_a_session_that_expired_while_the_server_was_down_stays_expired(client):
    """Letting its absent members go counted as activity, and came just ahead
    of the first cleanup: the room had another whole timeout to live."""
    import asyncio
    from datetime import timedelta

    from fastapi.testclient import TestClient

    import app as app_module

    old, fresh = _create_session(client), _create_session(client)
    block_id = _text_block(client, old)
    assert _raw_text(client, old, block_id).status_code == 200
    app_module.sessions[old["connection_id"]].last_activity -= app_module.SESSION_TIMEOUT + timedelta(seconds=1)
    asyncio.run(app_module.save_sessions())
    asyncio.run(app_module.save_raw_links())
    app_module.sessions.clear()
    app_module.raw_links.clear()
    with TestClient(app_module.app):
        assert set(app_module.sessions) == {fresh["connection_id"]}
        assert app_module.raw_links == {}
        assert not (app_module.UPLOAD_DIR / old["connection_id"]).exists()


class _WaitingSocket:
    """A socket whose sends really suspend, as one to a slow reader does."""

    def __init__(self):
        self.sent = []

    async def send_json(self, message):
        import asyncio

        await asyncio.sleep(0.01)
        self.sent.append(message)

    async def close(self, *args, **kwargs):
        pass


def test_a_dropped_hosts_seat_moves_even_when_a_send_has_to_wait(client, monkeypatch):
    """The eviction task cancelled itself on the way: it died at the first send
    that suspended, after the host was gone and before the seat had moved."""
    import asyncio

    import app as app_module

    monkeypatch.setattr(app_module, "DISCONNECT_GRACE_SECONDS", 0)
    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)
    _allow_edit(client, host)
    session = app_module.sessions[cid]
    socket = _WaitingSocket()

    async def drop():
        session.websockets[guest["public_id"]] = {socket}
        task = asyncio.create_task(app_module._remove_user_after_grace(cid, host["public_id"], True))
        session.pending_disconnects[host["public_id"]] = task
        await asyncio.wait([task])
        return task.cancelled()

    assert asyncio.run(drop()) is False
    assert session.users[guest["public_id"]].is_host is True
    assert [m["type"] for m in socket.sent] == ["user_left", "host_transferred"]


def test_the_seat_goes_to_a_member_who_is_there(client):
    """It went to whoever came first, here or not — and a member who never
    opened a socket is never evicted, so the seat stayed with them."""
    import app as app_module

    host = _create_session(client)
    cid = host["connection_id"]
    _join(client, cid, name="Ghost")
    guest = _join(client, cid, name="Here")
    with client.websocket_connect(f"/ws/{cid}", subprotocols=[guest["user_id"]]) as ws:
        assert client.post("/api/v2/session/leave", json={
            "connection_id": cid, "user_id": host["user_id"]}).status_code == 200
        assert ws.receive_json()["type"] == "user_left"
        assert ws.receive_json() == {"type": "host_transferred", "new_host_id": guest["public_id"]}
    assert app_module.sessions[cid].users[guest["public_id"]].is_host is True


def test_leaving_closes_the_members_other_sockets(client):
    """Two tabs share one member. Leaving in one left the other saying Live
    while it heard nothing and could write nothing."""
    import pytest
    from starlette.websockets import WebSocketDisconnect

    host = _create_session(client)
    cid = host["connection_id"]
    guest = _join(client, cid)
    with client.websocket_connect(f"/ws/{cid}", subprotocols=[guest["user_id"]]) as ws:
        assert client.post("/api/v2/session/leave", json={
            "connection_id": cid, "user_id": guest["user_id"]}).status_code == 200
        ws.send_json({"type": "ping"})
        # Told why first: turned away without a word, the other tab took it for
        # a dropped connection and joined the room again.
        assert ws.receive_json() == {"type": "left"}
        with pytest.raises(WebSocketDisconnect) as closed:
            ws.receive_json()
        assert closed.value.code == 1008


def test_tearing_a_session_down_spares_one_that_reuses_its_id(client):
    """The ID was free before the files were gone, so a room made under it
    while a slow member was still being told lost its directory."""
    import asyncio

    import app as app_module

    host = _create_session(client)
    cid = host["connection_id"]
    app_module.sessions[cid].websockets["x"] = {_WaitingSocket()}

    async def destroy_and_recreate():
        teardown = asyncio.create_task(app_module._teardown_session(cid, "host_action"))
        await asyncio.sleep(0)
        assert cid not in app_module.sessions
        app_module.sessions[cid] = fresh = app_module.Session(cid, "tok", "uid", "New")
        await teardown
        return fresh

    assert asyncio.run(destroy_and_recreate()).session_dir.is_dir()


def test_writes_racing_a_destroy_are_refused(client, monkeypatch):
    """A destroyed session still knew its members, so a write already under way
    reported success — and a raw link came to exist for a room that did not."""
    import aiofiles

    import app as app_module

    real_open = aiofiles.open

    def destroying(cid):
        class Destroying:
            def __init__(self, *args, **kwargs):
                self.file = real_open(*args, **kwargs)

            async def __aenter__(self):
                return await self.file.__aenter__()

            async def __aexit__(self, *exc):
                await self.file.__aexit__(*exc)
                await app_module._teardown_session(cid, "host_action")

        return Destroying

    writes = {
        "create": lambda h, b: client.post("/api/v2/block/create", json={
            "connection_id": h["connection_id"], "user_id": h["user_id"], "content": "c"}),
        "upload": lambda h, b: client.post("/api/v2/block/upload", data={
            "connection_id": h["connection_id"], "user_id": h["user_id"]}, files={"file": ("a.bin", b"x")}),
        "raw_text": lambda h, b: _raw_text(client, h, b),
        "raw_file": lambda h, b: client.post("/api/v2/raw/file", data={
            "connection_id": h["connection_id"], "user_id": h["user_id"], "block_id": b},
            files={"file": ("c.bin", b"z")}),
        "curl": lambda h, b: client.post(f"/u/{h['connection_id']}", content=b"late"),
    }
    for name, write in writes.items():
        monkeypatch.setattr(aiofiles, "open", real_open)
        host = _create_session(client)
        block_id = _text_block(client, host)
        app_module.sessions[host["connection_id"]].allow_edit = True
        app_module.sessions[host["connection_id"]].allow_curl_upload = True
        monkeypatch.setattr(aiofiles, "open", destroying(host["connection_id"]))
        assert write(host, block_id).status_code == 404, name
        assert host["connection_id"] not in app_module.raw_links, name


def test_a_raw_link_racing_an_edit_does_not_serve_the_old_content(client, monkeypatch):
    """Editing revokes a block's links, but one still being written was not
    registered yet, so it went on to serve what the edit had replaced."""
    import aiofiles

    import app as app_module

    host = _create_session(client)
    cid = host["connection_id"]
    block_id = _text_block(client, host, "old")
    real_open = aiofiles.open

    block = app_module.sessions[cid].blocks[block_id]
    assert block.revision == 0

    # The edit, as its handler makes it, without re-entering the test client.
    def open_then_touch(path, *args, **kwargs):
        if str(app_module.RAW_DIR) in str(path):
            block.revision += 1
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr(aiofiles, "open", open_then_touch)
    assert _raw_text(client, host, block_id, "old").status_code == 409
    assert app_module.raw_links.get(cid, {}) == {}
    assert list((app_module.RAW_DIR / cid).iterdir()) == []


def test_edits_and_replacements_count_up_a_blocks_revision(client):
    host = _create_session(client)
    ids = {"connection_id": host["connection_id"], "user_id": host["user_id"]}
    text_id, file_id = _text_block(client, host), _file_block(client, host)
    edited = client.patch("/api/v2/block/update", json={**ids, "block_id": text_id, "content": "u"})
    replaced = client.post("/api/v2/block/replace", data={**ids, "block_id": file_id},
                           files={"file": ("f.bin", b"g")})
    assert edited.json()["data"]["block"]["revision"] == 1
    assert replaced.json()["data"]["block"]["revision"] == 1


def test_dropping_the_last_raw_link_spares_one_being_written(client, monkeypatch):
    """Losing its last registered link took the session's whole raw directory,
    with the file of a link still on its way: a 200, then a dead link."""
    import aiofiles

    import app as app_module

    host = _create_session(client)
    cid = host["connection_id"]
    first, second = _text_block(client, host), _text_block(client, host)
    assert _raw_text(client, host, first).status_code == 200
    real_open = aiofiles.open

    class RevokesOnClose:
        def __init__(self, *args, **kwargs):
            self.file = real_open(*args, **kwargs)

        async def __aenter__(self):
            return await self.file.__aenter__()

        async def __aexit__(self, *exc):
            await self.file.__aexit__(*exc)
            app_module.purge_raw_links_for_block(cid, first)

    monkeypatch.setattr(aiofiles, "open", RevokesOnClose)
    r = _raw_text(client, host, second, "still here")
    assert r.status_code == 200
    assert client.get(f"/r/{cid}/{r.json()['data']['code']}").text == "still here"


def test_a_frame_that_is_not_an_object_is_ignored(client):
    host = _create_session(client)
    for path, protocols in ((f"/ws/{host['connection_id']}", [host["user_id"]]), ("/ws/lobby", None)):
        with client.websocket_connect(path, subprotocols=protocols) as ws:
            if protocols is None:
                ws.receive_json()  # the lobby's opening list
            for frame in ("[]", "1", "null", '"ping"'):
                ws.send_text(frame)
            ws.send_json({"type": "ping"})
            assert ws.receive_json() == {"type": "pong"}


def test_one_failed_cleanup_does_not_end_the_cleaning(client, monkeypatch):
    """An error ended the loop for good, and nothing expired again until the
    next restart."""
    import asyncio

    import app as app_module

    monkeypatch.setattr(app_module, "CLEANUP_INTERVAL_SECONDS", 0.01, raising=False)
    host = _create_session(client)
    session = app_module.sessions[host["connection_id"]]
    calls = []

    def purge_trash():
        calls.append(1)
        raise PermissionError("busy")

    monkeypatch.setattr(session, "purge_trash", purge_trash)

    async def run_a_while():
        task = asyncio.create_task(app_module.cleanup_expired_sessions())
        await asyncio.sleep(0.2)
        alive = not task.done()
        task.cancel()
        await asyncio.wait([task])
        return alive

    assert asyncio.run(run_a_while()) is True
    assert len(calls) > 1


def json_roundtrip(data):
    import json

    return json.loads(json.dumps(data))
