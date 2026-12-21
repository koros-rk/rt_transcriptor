"""MCP login (docs/design/mcp.md M3, oauth.py): an agent registers, the person logs in on the
server's page with the account from the bot, the agent gets tokens and works on /mcp/ as that
person. Requests come as on Railway: through the proxy, with the client's address in x-real-ip."""
import asyncio
import base64
import hashlib
import secrets
import uuid
from urllib.parse import parse_qs, urlsplit

import httpx
import httpx2
import pytest
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from rt_server import api, mcp_tools
from rt_server.config import settings

PUBLIC = "https://rt.example"
PW = "correct horse battery"
CB = "http://127.0.0.1:33418/callback"


@pytest.fixture
def srv(tmp_path, monkeypatch):
    from rt_server.housekeeping import Housekeeper
    from rt_server.jobs import JobStore, Worker
    from rt_server.recordings import RecordingStore
    from rt_server.users import UserStore
    for k, v in {"data_dir": tmp_path / "data", "allowed_dirs": [tmp_path], "api_key": None, "public_url": PUBLIC,
                 "extra_hosts": ["rt.example"], "client_ip_header": "x-real-ip"}.items():
        monkeypatch.setattr(settings, k, v)
    jobs = JobStore(settings.db_path)
    recs = RecordingStore(settings.db_path, settings.recordings_dir)
    users = UserStore(settings.users_db_path)
    worker = Worker(jobs)
    for k, v in {"store": jobs, "recs": recs, "users": users, "worker": worker,
                 "housekeeper": Housekeeper(jobs, worker, recs, users)}.items():
        monkeypatch.setattr(api, k, v)
    monkeypatch.setattr(api, "_registrations", {})
    app = api.create_app(mount_mcp=True)
    name = f"ann{uuid.uuid4().hex[:6]}@example.com"
    users.add(name, PW)
    return app, users, name


def http(app, ip="203.0.113.9", **kw):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=(ip, 1)), base_url=PUBLIC,
                             headers={"x-real-ip": ip}, **kw)


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


async def connect(app, name, password=PW, redirect=CB):
    """The whole browser part: register, authorize, log in -> (client, token response)."""
    async with http(app) as c:
        reg = await c.post("/register", json={"client_name": "Claude Code", "redirect_uris": [redirect],
                                              "token_endpoint_auth_method": "none",
                                              "grant_types": ["authorization_code", "refresh_token"]})
        assert reg.status_code == 201, reg.text
        cid = reg.json()["client_id"]
        verifier, challenge = pkce()
        a = await c.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": redirect,
                                              "code_challenge": challenge, "code_challenge_method": "S256",
                                              "state": "st8", "scope": "rt"})
        assert a.status_code == 302, a.text
        login = a.headers["location"]
        assert login.startswith(f"{PUBLIC}/oauth/login?req=")
        req = parse_qs(urlsplit(login).query)["req"][0]
        page = await c.get("/oauth/login", params={"req": req})
        assert page.status_code == 200 and "Claude Code" in page.text and "type='password'" in page.text
        assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
        # a browser sends the form with "Origin: null" under no-referrer, and the Guard refuses that
        assert page.headers["referrer-policy"] == "same-origin"
        r = await c.post("/oauth/login", data={"req": req, "email": name, "password": password, "action": "allow"},
                         headers={"Origin": PUBLIC})
        if r.status_code != 303:
            return cid, r
        back = urlsplit(r.headers["location"])
        q = parse_qs(back.query)
        assert f"{back.scheme}://{back.netloc}{back.path}" == redirect and q["state"] == ["st8"]
        tok = await c.post("/token", data={"grant_type": "authorization_code", "code": q["code"][0],
                                           "redirect_uri": redirect, "client_id": cid, "code_verifier": verifier})
        assert tok.status_code == 200, tok.text
        connect.last = {"code": q["code"][0], "redirect_uri": redirect, "client_id": cid, "code_verifier": verifier}
        return cid, tok.json()


async def call(app, token, tool, args=None):
    h = httpx2.AsyncClient(transport=httpx2.ASGITransport(app=app, client=("203.0.113.9", 1)),
                           headers={"Authorization": f"Bearer {token}", "x-real-ip": "203.0.113.9"}, timeout=30)
    async with Client(streamable_http_client(f"{PUBLIC}/mcp", http_client=h)) as c:  # as Claude Code: no slash
        r = await c.call_tool(tool, args or {})
    text = "".join(getattr(x, "text", "") for x in r.content)
    return (False, text) if r.is_error else (True, r.structured_content)


def run(app, coro_fn):
    async def go():
        async with mcp_tools.mcp.session_manager.run():
            return await coro_fn()
    return asyncio.run(go())


def test_discovery_and_401_without_login(srv):
    app, *_ = srv

    async def go():
        async with http(app) as c:
            meta = (await c.get("/.well-known/oauth-authorization-server")).json()
            res = (await c.get("/.well-known/oauth-protected-resource/mcp/")).json()
            r = await c.post("/mcp/", json={"jsonrpc": "2.0", "id": 1, "method": "initialize"})
            jobs = await c.get("/jobs")
            return meta, res, r, jobs
    meta, res, r, jobs = run(app, go)
    assert meta["issuer"].rstrip("/") == PUBLIC and meta["authorization_endpoint"] == f"{PUBLIC}/authorize"
    assert "S256" in meta["code_challenge_methods_supported"] and meta["registration_endpoint"] == f"{PUBLIC}/register"
    assert res["resource"] == f"{PUBLIC}/mcp/" and res["authorization_servers"][0].rstrip("/") == PUBLIC
    assert r.status_code == 401
    assert f'resource_metadata="{PUBLIC}/.well-known/oauth-protected-resource/mcp/"' in r.headers["www-authenticate"]
    assert jobs.status_code == 404  # the admin routes stay private


def test_agent_works_as_the_person(srv):
    app, users, name = srv

    async def go():
        cid, tok = await connect(app, name)
        me = await call(app, tok["access_token"], "whoami")
        jobs = await call(app, tok["access_token"], "list_jobs")  # gone: no /jobs tools in MCP
        health = await call(app, tok["access_token"], "platform_info")
        return cid, tok, me, jobs, health
    cid, tok, me, jobs, health = run(app, go)
    assert tok["token_type"].lower() == "bearer" and tok["expires_in"] == 1800 and tok["refresh_token"]
    assert me[0] and (me[1]["user"], me[1]["role"]) == (name, "user")
    assert jobs[0] is False and "list_jobs" in jobs[1]
    assert health == (True, {"status": "ok", "version": api.__version__})  # no server details
    [agent] = users.agents(name)
    assert agent["client"] == "Claude Code" and agent["used"]


def test_wrong_password_and_lockout_on_the_page(srv):
    app, users, name = srv
    _, r = run(app, lambda: connect(app, name, password="nope nope nope"))
    assert r.status_code == 200 and "Неправильний логін або пароль" in r.text
    assert users.agents(name) == []


def test_refresh_rotates_and_tokens_do_not_cross(srv):
    app, users, name = srv

    async def go2():
        cid, tok = await connect(app, name)
        async with http(app) as c:
            new = await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                               "client_id": cid})
            app_tok = (await c.post("/auth/login", json={"user": name, "password": PW})).json()
            me_with_mcp = await c.get("/me", headers={"Authorization": f"Bearer {new.json()['access_token']}"})
            app_refresh = await c.post("/token", data={"grant_type": "refresh_token", "client_id": cid,
                                                       "refresh_token": app_tok["refresh_token"]})
            mcp_refresh_in_app = await c.post("/auth/refresh", json={"refresh_token": new.json()["refresh_token"]})
            app_on_mcp = await c.post("/mcp/", json={}, headers={"Authorization": f"Bearer {app_tok['access_token']}"})
        works = await call(app, new.json()["access_token"], "whoami")
        return new, me_with_mcp, app_refresh, mcp_refresh_in_app, app_on_mcp, works
    new, me_with_mcp, app_refresh, mcp_refresh_in_app, app_on_mcp, works = run(app, go2)
    assert new.status_code == 200 and new.json()["refresh_token"]
    assert me_with_mcp.status_code == 401  # an agent's token is for /mcp/ only
    assert app_refresh.status_code == 400 and mcp_refresh_in_app.status_code == 401
    assert app_on_mcp.status_code == 401 and 'error="invalid_token"' in app_on_mcp.headers["www-authenticate"]
    assert works[0] and works[1]["user"] == name


def test_disconnect_password_and_revoke_end_the_agent(srv):
    app, users, name = srv

    async def go():
        out = []
        _, a = await connect(app, name)
        _, b = await connect(app, name)
        assert len(users.agents(name)) == 2
        users.disconnect_agent(name, users.agents(name)[0]["id"])  # the newest: b
        out.append(await call(app, a["access_token"], "whoami"))
        cid, c_ = await connect(app, name)
        async with http(app) as h:
            rv = await h.post("/revoke", data={"token": c_["refresh_token"], "client_id": cid})  # a public client
            assert rv.status_code == 200, rv.text
        out.append(users.authenticate(c_["access_token"], "mcp"))
        users.set_password(name, PW + "!")
        out.append(users.authenticate(a["access_token"], "mcp"))
        out.append(users.authenticate(b["access_token"], "mcp"))
        return out
    a_ok, c_after_revoke, a_after_pw, b_after = run(app, go)
    assert a_ok[0] and c_after_revoke is None and a_after_pw is None and b_after is None
    assert users.agents(name) == []


def test_redirect_uris_and_registration_limit(srv, monkeypatch):
    app, *_ = srv
    monkeypatch.setattr(api, "REGISTER_PER_HOUR", 3)

    async def go():
        async with http(app, ip="198.51.100.4") as c:
            res = []
            for uri in ("https://evil.example/cb", "http://localhost:9/cb", "https://claude.ai/api/mcp/auth_callback",
                        "http://user:pw@127.0.0.1/cb"):
                r = await c.post("/register", json={"redirect_uris": [uri], "token_endpoint_auth_method": "none"})
                res.append(r.status_code)
            return res
    assert run(app, go) == [400, 201, 201, 429]


def test_stale_and_foreign_requests(srv):
    app, users, name = srv

    async def go():
        async with http(app) as c:
            stale = await c.get("/oauth/login", params={"req": "x" * 32})
            post = await c.post("/oauth/login", data={"req": "x" * 32, "email": name, "password": PW},
                                headers={"Origin": PUBLIC})
            foreign = await c.post("/oauth/login", data={"req": "x" * 32, "email": name, "password": PW},
                                   headers={"Origin": "https://evil.example"})
            return stale, post, foreign
    stale, post, foreign = run(app, go)
    assert stale.status_code == 400 and "Запит застарів" in stale.text
    assert post.status_code == 400 and foreign.status_code == 403


def test_deny_sends_access_denied(srv):
    app, users, name = srv

    async def go():
        async with http(app) as c:
            cid = (await c.post("/register", json={"redirect_uris": [CB], "token_endpoint_auth_method": "none"})).json()["client_id"]
            _, ch = pkce()
            a = await c.get("/authorize", params={"response_type": "code", "client_id": cid, "redirect_uri": CB,
                                                  "code_challenge": ch, "code_challenge_method": "S256", "state": "s"})
            req = parse_qs(urlsplit(a.headers["location"]).query)["req"][0]
            return await c.post("/oauth/login", data={"req": req, "action": "deny"}, headers={"Origin": PUBLIC})
    r = run(app, go)
    assert r.status_code == 303 and "error=access_denied" in r.headers["location"] and "state=s" in r.headers["location"]


def test_without_public_url_nothing_opens(tmp_path, monkeypatch):
    for k, v in {"data_dir": tmp_path / "d", "public_url": "", "client_ip_header": "x-real-ip",
                 "extra_hosts": ["rt.example"]}.items():
        monkeypatch.setattr(settings, k, v)
    app = api.create_app(mount_mcp=True)

    async def go():
        async with http(app) as c:
            return [(await c.request(m, p)).status_code for m, p in
                    (("POST", "/mcp/"), ("GET", "/authorize"), ("POST", "/register"),
                     ("GET", "/.well-known/oauth-authorization-server"), ("GET", "/oauth/login"))]
    assert asyncio.run(go()) == [404] * 5  # no MCP is mounted at all


def test_bot_lists_and_disconnects_agents(srv, monkeypatch):
    app, users, name = srv
    run(app, lambda: connect(app, name))
    tg = 777001
    with users._conn() as c:
        c.execute("update users set tg_id=? where name=?", (tg, name))
    monkeypatch.setattr(settings, "bot_key", "b" * 32)
    bot = api.create_app(mount_mcp=False)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=bot, client=("127.0.0.1", 1)),
                                     base_url="http://127.0.0.1",
                                     headers={"X-RT-Bot-Key": "b" * 32, "X-RT-Telegram": str(tg)}) as c:
            got = (await c.get("/bot/agents")).json()
            gone = await c.delete(f"/bot/agents/{got['agents'][0]['id']}")
            again = await c.delete(f"/bot/agents/{got['agents'][0]['id']}")
            return got, gone, again, (await c.get("/bot/agents")).json()
    got, gone, again, after = asyncio.run(go())
    assert got["mcp_url"] == f"{PUBLIC}/mcp/" and got["agents"][0]["client"] == "Claude Code"
    assert gone.status_code == 200 and again.status_code == 404 and after["agents"] == []


def test_no_local_mcp(srv, monkeypatch):
    """From this machine too, /mcp/ wants a person's login: no API key, no keyless local admin."""
    app, *_ = srv
    monkeypatch.setattr(settings, "client_ip_header", "")
    monkeypatch.setattr(settings, "api_key", "k" * 40)

    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=("127.0.0.1", 1)),
                                     base_url="http://127.0.0.1") as c:
            return [(await c.post("/mcp/", json={}, headers=h)).status_code
                    for h in ({}, {"Authorization": "Bearer " + "k" * 40})]
    assert run(app, go) == [401, 401]


def test_agent_finds_a_recording_by_its_code(srv):
    app, users, name = srv
    rec = api.recs.create_upload(name, "Планування")
    other = api.recs.create_upload("bob@example.com", "чужий")

    async def go():
        _, tok = await connect(app, name)
        return [await call(app, tok["access_token"], "get_recording", {"code": c})
                for c in ("#" + rec["code"].lower(), other["code"])]
    mine, theirs = run(app, go)
    assert mine[0] and mine[1]["code"] == rec["code"] and mine[1]["title"] == "Планування"
    assert mine[1]["status"] == "uploading" and mine[1]["origin"] == "upload"
    assert theirs[0] is False and "HTTP 404" in theirs[1]  # another person's recording: not found


def test_a_used_code_coming_back_ends_its_login(srv):
    """RFC 6749 4.1.2: the code works once; when it comes again, the tokens it gave are revoked."""
    app, users, name = srv

    async def go():
        _, tok = await connect(app, name)
        before = users.authenticate(tok["access_token"], "mcp")
        async with http(app) as c:
            again = await c.post("/token", data={"grant_type": "authorization_code", **connect.last})
        return before, again, users.authenticate(tok["access_token"], "mcp")
    before, again, after = run(app, go)
    assert before is not None and again.status_code == 400 and after is None


def test_revoke_needs_the_right_client(srv):
    app, users, name = srv

    async def go():
        cid, tok = await connect(app, name)
        async with http(app) as c:
            other = (await c.post("/register", json={"redirect_uris": [CB], "token_endpoint_auth_method": "none"})).json()
            wrong = await c.post("/revoke", data={"token": tok["access_token"], "client_id": other["client_id"]})
            alive = users.authenticate(tok["access_token"], "mcp")
            unknown = await c.post("/revoke", data={"token": tok["access_token"], "client_id": "nope"})
            right = await c.post("/revoke", data={"token": tok["access_token"], "client_id": cid})
        return wrong, alive, unknown, right, users.authenticate(tok["access_token"], "mcp")
    wrong, alive, unknown, right, after = run(app, go)
    assert wrong.status_code == 200 and alive is not None  # not its token: nothing happens (RFC 7009)
    assert unknown.status_code == 401 and right.status_code == 200 and after is None


def test_an_mcp_session_is_its_persons(srv):
    """Bob cannot speak in the MCP session Ann's agent opened, even with a valid token of his own."""
    app, users, name = srv
    users.add("bob@example.com", PW)
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
    accept = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}

    async def go():
        _, a = await connect(app, name)
        _, b = await connect(app, "bob@example.com")
        async with http(app) as c:
            r = await c.post("/mcp/", json=init, headers={**accept, "Authorization": f"Bearer {a['access_token']}"})
            sid = r.headers.get("mcp-session-id")
            ping = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
            bob = await c.post("/mcp/", json=ping, headers={**accept, "mcp-session-id": sid,
                                                            "Authorization": f"Bearer {b['access_token']}"})
            ann = await c.post("/mcp/", json=ping, headers={**accept, "mcp-session-id": sid,
                                                            "Authorization": f"Bearer {a['access_token']}"})
        return r, sid, bob, ann
    r, sid, bob, ann = run(app, go)
    assert r.status_code == 200 and sid
    assert bob.status_code == 404 and ann.status_code == 200


def test_one_time_secrets_stay_out_of_the_access_log():
    import logging
    from rt_server.main import _HideSecrets
    fmt = '%s - "%s %s HTTP/%s" %d'
    for path, shown in (("/uploads/AbC_12-x", "/uploads/…"), ("/oauth/login?req=S3cr3t&x=1", "/oauth/login?req=…&x=1"),
                        ("/cb?code=abc&state=xyz", "/cb?code=…&state=…"), ("/health", "/health")):
        r = logging.LogRecord("uvicorn.access", 20, "", 0, fmt, ("1.2.3.4", "GET", path, "1.1", 200), None)
        _HideSecrets().filter(r)
        assert shown in r.getMessage() and ("S3cr3t" not in r.getMessage())


def test_mcp_without_the_slash_is_not_redirected(srv):
    """Claude Code and claude.ai call /mcp; a 307 to /mcp/ would point at http:// behind the proxy."""
    app, users, name = srv
    init = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
            "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}

    async def go():
        _, a = await connect(app, name)
        async with http(app) as c:
            return await c.post("/mcp", json=init, headers={"Accept": "application/json, text/event-stream",
                                                            "Authorization": f"Bearer {a['access_token']}"})
    r = run(app, go)
    assert r.status_code == 200 and r.headers.get("mcp-session-id")


def test_an_agent_stays_logged_in_past_the_access_token(srv):
    """The access token lives 30 min; the client refreshes it (as Claude Code / claude.ai do, with
    `resource`) and goes on without a new login, also several times in a row."""
    app, users, name = srv

    async def go():
        cid, tok = await connect(app, name)
        codes = []
        async with http(app) as c:
            for _ in range(3):
                with users._conn() as cc:
                    cc.execute("update sessions set access_exp=1 where kind='mcp'")  # the access token ran out
                assert users.authenticate(tok["access_token"], "mcp") is None
                r = await c.post("/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
                                                 "client_id": cid, "resource": f"{PUBLIC}/mcp/"})
                codes.append(r.status_code)
                tok = r.json()
        me = await call(app, tok["access_token"], "whoami")
        return codes, me, users.agents(name)
    codes, me, agents = run(app, go)
    assert codes == [200, 200, 200] and me[0] and len(agents) == 1  # one login, still one agent


def test_a_new_login_of_the_same_app_replaces_the_old_one(srv):
    """claude.ai logs in again (new client, same name and callback): one agent in the bot, not two.
    Local agents (loopback callback, a new port each time) stay apart: two machines are two agents."""
    app, users, name = srv
    web = "https://claude.ai/api/mcp/auth_callback"

    async def go():
        _, a = await connect(app, name, redirect=web)
        _, b = await connect(app, name, redirect=web)
        _, c1 = await connect(app, name, redirect="http://127.0.0.1:40001/callback")
        _, c2 = await connect(app, name, redirect="http://127.0.0.1:40002/callback")
        return [users.authenticate(t["access_token"], "mcp") is not None for t in (a, b, c1, c2)]
    assert run(app, go) == [False, True, True, True]
    assert len(users.agents(name)) == 3


def test_registration_takes_unknown_scopes(srv):
    app, *_ = srv

    async def go():
        async with http(app) as c:
            return await c.post("/register", json={"redirect_uris": [CB], "token_endpoint_auth_method": "none",
                                                   "scope": "rt offline_access"})
    r = run(app, go)
    assert r.status_code == 201


def test_an_agents_old_refresh_token_ends_only_that_agent(srv, monkeypatch):
    """Two processes of one agent share its token; the late one must not log the person out of the
    extension and the other agents."""
    from rt_server import users as users_mod
    monkeypatch.setattr(users_mod, "REUSE_GRACE", 0.0)
    app, users, name = srv

    async def go():
        cid, a = await connect(app, name)
        _, b = await connect(app, name)
        ext = users.login(name, PW, "1.1.1.1")
        async with http(app) as c:
            form = {"grant_type": "refresh_token", "refresh_token": a["refresh_token"], "client_id": cid}
            first, again = await c.post("/token", data=form), await c.post("/token", data=form)
        return (first.status_code, again.status_code, users.authenticate(first.json()["access_token"], "mcp"),
                users.authenticate(b["access_token"], "mcp"), users.authenticate(ext["access_token"]))
    first, again, mine, other, ext = run(app, go)
    assert (first, again) == (200, 400) and mine is None
    assert other is not None and ext is not None
