"""MCP login with the accounts of the Telegram bot: OAuth 2.1 (authorization code + PKCE, dynamic
client registration, refresh with rotation, revocation). Design: docs/design/mcp.md, section 4.

rt-server is both the authorization server and the protected resource (/mcp/). The MCP SDK serves
the protocol routes (/.well-known/oauth-authorization-server, /authorize, /token, /register,
/revoke, /.well-known/oauth-protected-resource/mcp/); this module keeps their state in
users.sqlite and serves the login page /oauth/login, where the person types the email and the
password from the bot. The agent never sees the password: it gets tokens.

Tokens are sessions of users.py with kind "mcp" (30 min access, 30 days refresh, rotated; a new
password, a disabled or deleted account ends them). They work only on /mcp/, and app tokens of the
extension and the bot do not work there. On only when RT_PUBLIC_URL is set."""

from __future__ import annotations

import base64
import hmac
import html
import secrets
import time
from urllib.parse import unquote, urlsplit

from fastapi import FastAPI, Form, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError,
                                      RefreshToken, RegistrationError, TokenError, construct_redirect_uri)
from mcp.server.auth.routes import create_auth_routes, create_protected_resource_routes
from mcp.server.auth.settings import ClientRegistrationOptions, RevocationOptions
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken
from pydantic import AnyHttpUrl

from .config import settings
from .users import ACCESS_TTL, AuthError, UserStore, _h, norm_email

SCOPE = "rt"
PENDING_TTL = 10 * 60  # s from the agent's /authorize to the person's answer on the login page
CODE_TTL = 5 * 60
MAX_CLIENTS = 1000  # registered agents; the ones that never log in are removed after a day
LOOPBACK = ("localhost", "127.0.0.1", "[::1]", "::1")
# Referrer-Policy: not no-referrer: with it the browser sends the form with "Origin: null", which the
# Guard refuses as a cross-site request; same-origin keeps the address (with req=) on this server
PAGE_HEADERS = {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; "
                                           "base-uri 'none'",
                "X-Frame-Options": "DENY", "Cache-Control": "no-store", "Referrer-Policy": "same-origin",
                "X-Content-Type-Options": "nosniff"}


def enabled() -> bool:
    return bool(settings.public_url)


def resource_url() -> str:
    return settings.public_url + "/mcp/"


def resource_metadata_url() -> str:
    return settings.public_url + "/.well-known/oauth-protected-resource/mcp/"


def redirect_ok(uri: str) -> bool:
    """Where an agent may send the person back: its own loopback port (Claude Code and other local
    agents) or a known hosted callback (claude.ai)."""
    if uri in settings.oauth_redirects:
        return True
    u = urlsplit(uri)
    return u.scheme == "http" and (u.hostname or "") in LOOPBACK and not u.username and not u.password


class Provider:
    """OAuthAuthorizationServerProvider of the MCP SDK, on users.sqlite."""

    def __init__(self, users: UserStore):
        self.users = users

    # ---------------------------------------------------------------- clients
    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        with self.users._conn() as c:
            r = c.execute("select info from oauth_clients where id=?", (client_id,)).fetchone()
        return OAuthClientInformationFull.model_validate_json(r["info"]) if r else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        for uri in client_info.redirect_uris or []:
            if not redirect_ok(str(uri)):
                raise RegistrationError("invalid_redirect_uri",
                                        f"redirect_uri not allowed here: {uri} (loopback http or a known agent)")
        name = (client_info.client_name or "")[:80] or None
        with self.users._tx() as c:
            if c.execute("select count(*) from oauth_clients").fetchone()[0] >= MAX_CLIENTS:
                raise RegistrationError("invalid_client_metadata", "too many registered clients, try later")
            c.execute("insert into oauth_clients(id, name, info, created) values(?,?,?,?)",
                      (client_info.client_id, name, client_info.model_dump_json(), time.time()))

    # ---------------------------------------------------------------- authorization
    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        """The login page for this request (the SDK has checked the client and its redirect_uri)."""
        if not redirect_ok(str(params.redirect_uri)):
            raise AuthorizeError("invalid_request", "redirect_uri not allowed")
        req = secrets.token_urlsafe(24)
        with self.users._tx() as c:
            c.execute("insert into oauth_pending values(?,?,?,?)",
                      (_h(req), client.client_id, params.model_dump_json(), time.time() + PENDING_TTL))
        return f"{settings.public_url}/oauth/login?req={req}"

    def pending(self, req: str, take: bool = False) -> tuple[str, AuthorizationParams] | None:
        """(client_id, params) of a live login request; take=True removes it (single use)."""
        with self.users._tx() as c:
            r = c.execute("select * from oauth_pending where hash=? and exp>?", (_h(req), time.time())).fetchone()
            if r and take:
                c.execute("delete from oauth_pending where hash=?", (r["hash"],))
        return (r["client"], AuthorizationParams.model_validate_json(r["params"])) if r else None

    def new_code(self, client_id: str, user: str, params: AuthorizationParams) -> str:
        code = secrets.token_urlsafe(32)
        with self.users._tx() as c:
            c.execute("insert into oauth_codes(hash, client, user, data, exp) values(?,?,?,?,?)",
                      (_h(code), client_id, user, params.model_dump_json(), time.time() + CODE_TTL))
        return code

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        with self.users._tx() as c:
            r = c.execute("select * from oauth_codes where hash=? and client=?",
                          (_h(authorization_code), client.client_id)).fetchone()
            if r is not None and r["family"]:
                # a used code came back: whoever has it may also have the tokens it gave (RFC 6749, 4.1.2)
                c.execute("update sessions set revoked=1 where family=?", (r["family"],))
                print("rt-server: a used MCP authorization code came back; its login was revoked", flush=True)
                r = None
        if r is None:
            return None
        p = AuthorizationParams.model_validate_json(r["data"])
        return AuthorizationCode(code=authorization_code, scopes=p.scopes or [SCOPE], expires_at=r["exp"],
                                 client_id=client.client_id, code_challenge=p.code_challenge,
                                 redirect_uri=p.redirect_uri,
                                 redirect_uri_provided_explicitly=p.redirect_uri_provided_explicitly,
                                 resource=p.resource, subject=r["user"])

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        with self.users._tx() as c:
            r = c.execute("select user, family from oauth_codes where hash=? and client=?",
                          (_h(authorization_code.code), client.client_id)).fetchone()
            ok = r is not None and not r["family"] and c.execute(
                "select 1 from users where name=? and disabled=0", (r["user"],)).fetchone() is not None
            family = secrets.token_hex(8)
            tok = self.users._new_session(c, r["user"], family, "mcp", client.client_id) if ok else None
            if ok:  # single use; kept for a day to notice a replay
                c.execute("update oauth_codes set family=?, exp=? where hash=?",
                          (family, time.time() + 24 * 3600, _h(authorization_code.code)))
                self._replace_older(c, r["user"], client, family)
        if tok is None:
            raise TokenError("invalid_grant", "authorization code is not valid")
        return _token(tok, authorization_code.scopes)

    @staticmethod
    def _replace_older(c, user: str, client: OAuthClientInformationFull, family: str) -> None:
        """A new login of the same app replaces the person's older one: the same client name and the
        same fixed (not loopback) redirect URIs, as claude.ai has. Local agents pick a new port each
        time, so two machines with Claude Code stay two agents."""
        uris = sorted(str(u) for u in client.redirect_uris or [])
        if not uris or any(urlsplit(u).hostname in LOOPBACK for u in uris):
            return
        for row in c.execute("select distinct s.family, o.info from sessions s join oauth_clients o on o.id=s.client "
                             "where s.user=? and s.kind='mcp' and s.revoked=0 and s.family!=?", (user, family)).fetchall():
            other = OAuthClientInformationFull.model_validate_json(row["info"])
            if other.client_name == client.client_name and sorted(str(u) for u in other.redirect_uris or []) == uris:
                c.execute("update sessions set revoked=1 where family=?", (row["family"],))

    # ---------------------------------------------------------------- refresh, access, revocation
    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str) -> RefreshToken | None:
        # users.refresh decides (rotation, reuse = theft); unknown tokens fail there as invalid_grant
        if not refresh_token or len(refresh_token) > 200:
            return None
        return RefreshToken(token=refresh_token, client_id=client.client_id, scopes=[SCOPE])

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        try:
            tok = await run_in_threadpool(self.users.refresh, refresh_token.token, "mcp", client.client_id)
        except AuthError as e:
            raise TokenError("invalid_grant", e.detail) from None
        return _token(tok, scopes or [SCOPE])

    async def load_access_token(self, token: str) -> AccessToken | None:
        with self.users._conn() as c:
            r = c.execute("select user, client, access_exp, revoked from sessions where access_hash=? and kind='mcp'",
                          (_h(token),)).fetchone()
        if r is None or r["revoked"] or r["access_exp"] < time.time():
            return None
        return AccessToken(token=token, client_id=r["client"] or "", scopes=[SCOPE], expires_at=int(r["access_exp"]),
                           resource=resource_url(), subject=r["user"])

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        await run_in_threadpool(self.users.revoke_family_of, token.token)


def _token(tok: dict, scopes: list[str]) -> OAuthToken:
    return OAuthToken(access_token=tok["access_token"], token_type="Bearer", expires_in=ACCESS_TTL,
                      refresh_token=tok["refresh_token"], scope=" ".join(scopes))


# -------------------------------------------------------------------- the login page
def _page(body: str, status: int = 200) -> HTMLResponse:
    doc = ("<!doctype html><html lang='uk'><head><meta charset='utf-8'><meta name='viewport' "
           "content='width=device-width,initial-scale=1'><title>rt-transcriptor: вхід агента</title><style>"
           "body{font:16px system-ui,sans-serif;max-width:26rem;margin:3rem auto;padding:0 1rem;color:#222}"
           "input{display:block;width:100%;box-sizing:border-box;padding:.5rem;margin:.25rem 0 1rem;font:inherit}"
           "button{padding:.55rem 1rem;font:inherit;margin-right:.5rem}.err{color:#b00020}.muted{color:#666}"
           "</style></head><body>" + body + "</body></html>")
    return HTMLResponse(doc, status_code=status, headers=PAGE_HEADERS)


def _form(req: str, client: str, redirect: str, error: str = "", email: str = "") -> HTMLResponse:
    e = html.escape
    return _page(
        f"<h1>Підключення агента</h1><p><b>{e(client)}</b> просить доступ до твоїх записів у rt-transcriptor "
        "від твого імені: читати записи й транскрипти, запускати транскрипцію.</p>"
        f"<p class='muted'>Після входу браузер повернеться на {e(redirect)}</p>"
        + (f"<p class='err'>{e(error)}</p>" if error else "") +
        "<form method='post' action='/oauth/login'>"
        f"<input type='hidden' name='req' value='{e(req)}'>"
        f"<label>Логін (пошта з бота)<input name='email' type='email' autocomplete='username' required value='{e(email)}'></label>"
        "<label>Пароль з бота<input name='password' type='password' autocomplete='current-password' required></label>"
        "<button name='action' value='allow' type='submit'>Дозволити доступ</button>"
        "<button name='action' value='deny' type='submit' formnovalidate>Скасувати</button></form>"
        "<p class='muted'>Пароль вводиться лише тут, агент його не бачить. Відключити агента можна в боті: "
        "«Підключені агенти».</p>")


STALE = ("<h1>Запит застарів</h1><p>Почни підключення в агенті ще раз: посилання на вхід діє 10 хвилин "
         "і лише один раз.</p>")


def mount(app: FastAPI, users: UserStore, client_ip) -> Provider:
    provider = Provider(users)
    issuer = AnyHttpUrl(settings.public_url)
    for r in create_auth_routes(provider, issuer_url=issuer,
                                client_registration_options=ClientRegistrationOptions(
                                    # any scope a client asks for is accepted (Claude Code first asks for
                                    # others and retries); what it gets is always "rt"
                                    enabled=True, valid_scopes=None, default_scopes=[SCOPE]),
                                revocation_options=RevocationOptions(enabled=True)):
        if getattr(r, "path", None) != "/revoke":  # ours below: the SDK's wants a client_secret field from all
            app.router.routes.append(r)

    @app.post("/revoke", include_in_schema=False)
    async def revoke(request: Request):
        """RFC 7009: the client (with its secret, if it has one) ends a login it was given."""
        form = await request.form()
        token, cid = str(form.get("token") or ""), str(form.get("client_id") or "")
        secret = form.get("client_secret")
        scheme, _, cred = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "basic" and cred:
            try:
                cid, _, secret = base64.b64decode(cred).decode().partition(":")
                cid, secret = unquote(cid), unquote(secret)
            except ValueError:
                return JSONResponse({"error": "invalid_client"}, status_code=401)
        client = await provider.get_client(cid) if cid else None
        needs = client is not None and client.token_endpoint_auth_method not in (None, "none")
        if client is None or (needs and not hmac.compare_digest(str(secret or "").encode(),
                                                                 (client.client_secret or "").encode())):
            return JSONResponse({"error": "invalid_client"}, status_code=401)
        if token:
            await run_in_threadpool(users.revoke_family_of, token, cid)
        return JSONResponse({})  # also for an unknown token (RFC 7009, 2.2)
    for url in (resource_url(), settings.public_url + "/mcp", settings.public_url):
        for r in create_protected_resource_routes(AnyHttpUrl(url), [issuer], scopes_supported=[SCOPE],
                                                  resource_name="rt-transcriptor"):
            if not any(getattr(x, "path", None) == r.path for x in app.router.routes):
                app.router.routes.append(r)

    def client_of(client_id: str) -> tuple[str, str]:
        with users._conn() as c:
            r = c.execute("select name, info from oauth_clients where id=?", (client_id,)).fetchone()
        return (r["name"] or "MCP-клієнт") if r else "MCP-клієнт", client_id

    def back_host(params: AuthorizationParams) -> str:
        u = urlsplit(str(params.redirect_uri))
        return f"{u.scheme}://{u.netloc}"

    @app.get("/oauth/login", include_in_schema=False)
    def login_page(req: str = ""):
        got = provider.pending(req)
        if got is None:
            return _page(STALE, 400)
        name, _ = client_of(got[0])
        return _form(req, name, back_host(got[1]))

    @app.post("/oauth/login", include_in_schema=False)
    def login_submit(request: Request, req: str = Form(""), email: str = Form(""), password: str = Form(""),
                     action: str = Form("allow")):
        got = provider.pending(req)
        if got is None:
            return _page(STALE, 400)
        client_id, params = got
        if action == "deny":
            if provider.pending(req, take=True) is None:
                return _page(STALE, 400)
            return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), error="access_denied",
                                                           state=params.state), status_code=303)
        name = norm_email(email) or email.strip()[:64]
        cname, _ = client_of(client_id)
        try:
            if len(password) > 256:
                raise AuthError(401, "wrong user or password")
            users.login(name, password, client_ip(request), issue=False)
        except AuthError as e:
            msg = {429: "Забагато невдалих спроб. Спробуй пізніше.", 503: "Сервер зайнятий, спробуй ще раз."}.get(
                e.status, "Неправильний логін або пароль.")
            print(f"rt-server: MCP login refused ({e.status}) from {client_ip(request)}", flush=True)
            return _form(req, cname, back_host(params), msg, email)
        if provider.pending(req, take=True) is None:  # used meanwhile (a double submit)
            return _page(STALE, 400)
        code = provider.new_code(client_id, name, params)
        print(f"rt-server: MCP agent connected for a user (client {cname!r})", flush=True)
        return RedirectResponse(construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state),
                                status_code=303)

    return provider

