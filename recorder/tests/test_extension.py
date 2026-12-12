"""The whole extension in a real browser against a stub of rt-server's public API.

The stub treats refresh tokens as rt-server does: single use, and a reused one ends every
session. The "meeting" is a page served at https://meet.google.com/abc-defg-hij by request
interception (nothing reaches Google) with a WebRTC call that carries a tone.

Run:  uv run --no-project --with playwright==1.66.0 --with pytest pytest -q recorder/tests
Needs Playwright's own browsers: `playwright install chromium firefox` (skipped otherwise).
"""

import json
import re
import secrets
import shutil
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from playwright.sync_api import sync_playwright

from test_hook import PAGE

ROOT = Path(__file__).resolve().parents[1]
MEET = "https://meet.google.com/abc-defg-hij"
PASSWORD = "stub-only-password"
BUTTON = "[data-rt-recorder] button"


class Stub:
    """In-memory public API."""

    def __init__(self):
        self.lock = threading.Lock()
        self.access, self.refresh, self.spent = {}, {}, set()
        self.reused = self.refreshes = 0
        self.recs: dict[str, dict] = {}
        self.down = False          # 502 for everything, like a proxy in front of a stopped server
        self.proxy_404 = False     # a 404 that is not rt-server's
        stub = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _go(self):
                body = self.rfile.read(int(self.headers.get("content-length") or 0))
                code, out = stub.answer(self.command, self.path.split("?")[0], body,
                                        self.headers.get("authorization", "")[7:])
                data = b"" if out is None else json.dumps(out).encode()
                self.send_response(code)
                if code != 204:
                    self.send_header("content-type", "application/json")
                    self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_POST = do_PUT = do_DELETE = _go

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        threading.Thread(target=self.http.serve_forever, daemon=True).start()

    def session(self, user):
        a, r = secrets.token_hex(8), secrets.token_hex(8)
        self.access[a], self.refresh[r] = user, (user, a)
        return 200, {"access_token": a, "refresh_token": r, "expires_in": 1800, "user": user}

    def answer(self, method, path, body, tok):
        if self.down:
            return 502, None
        if path == "/auth/refresh":
            time.sleep(0.2)  # wide window for a second refresh
        with self.lock:
            if path == "/auth/login":
                b = json.loads(body)
                return self.session(b["user"]) if b["password"] == PASSWORD else (401, {"detail": "wrong user or password"})
            if path == "/auth/refresh":
                r = json.loads(body)["refresh_token"]
                self.refreshes += 1
                if r in self.spent:
                    self.reused += 1
                    self.access.clear(), self.refresh.clear()
                if r not in self.refresh:
                    return 401, {"detail": "invalid refresh token"}
                user, old = self.refresh.pop(r)
                self.access.pop(old, None)
                self.spent.add(r)
                return self.session(user)
            user = self.access.get(tok)
            if not user:
                return 401, {"detail": "log in first"}
            if path == "/auth/logout":
                self.access.pop(tok)
                self.refresh = {k: v for k, v in self.refresh.items() if v[1] != tok}
                return 200, {"ok": True}
            if path == "/recordings" and method == "GET":
                return 200, []
            if path == "/recordings":
                rid = secrets.token_hex(16)
                self.recs[rid] = {"user": user, "chunks": {}, "finish": None, "reason": None}
                return 201, {"id": rid}
            if self.proxy_404:
                return 404, None
            m = re.match(r"/recordings/(\w+)(?:/(finish|chunks/(\d+)))?$", path)
            rec = m and self.recs.get(m[1])
            if not rec or rec["user"] != user:
                return 404, {"detail": "recording not found"}
            if method == "DELETE":
                del self.recs[m[1]]
                return 200, {"deleted": True}
            if m[2] == "finish":
                n = json.loads(body)["chunks"]
                if n < 1:
                    return 422, {"detail": [{"msg": "chunks >= 1"}]}
                if rec["finish"] is not None:
                    return 409, {"detail": "recording is assembling"}
                rec["finish"], rec["reason"] = n, json.loads(body).get("reason")
                return 202, {}
            if rec["finish"] is not None:
                return 409, {"detail": "recording is queued"}
            rec["chunks"][int(m[3])] = body
            return 204, None


class FirefoxAddon:
    """Installs the extension over Firefox's remote debugging protocol (as web-ext does) and
    evaluates code in its background page: Playwright cannot open moz-extension:// pages."""

    def __init__(self, port, path):
        for _ in range(50):
            try:
                self.s = socket.create_connection(("127.0.0.1", port), timeout=20)
                break
            except OSError:
                time.sleep(0.2)
        self.f = self.s.makefile("rb")
        self._read()  # greeting
        root = self._ask({"to": "root", "type": "getRoot"})
        r = self._ask({"to": root["addonsActor"], "type": "installTemporaryAddon", "addonPath": str(path)})
        assert "addon" in r, r
        self.n, self.targets = 0, {}
        addons = self._ask({"to": "root", "type": "listAddons"})["addons"]
        actor = next(a["actor"] for a in addons if a["id"] == r["addon"]["id"])
        watcher = self._ask({"to": actor, "type": "getWatcher", "isServerTargetSwitchingEnabled": True})["actor"]
        self._ask({"to": watcher, "type": "watchTargets", "targetType": "frame"})

    def _read(self):
        n = b""
        while (c := self.f.read(1)) != b":":
            n += c
        m = json.loads(self.f.read(int(n)))
        if "error" in m:
            raise AssertionError(m)
        if m.get("type") == "target-available-form":  # the background page comes and goes
            self.targets[m["target"]["actor"]] = m["target"]
        elif m.get("type") == "target-destroyed-form":
            self.targets.pop(m["target"]["actor"], None)
        return m

    def _send(self, msg):
        raw = json.dumps(msg).encode()
        self.s.sendall(str(len(raw)).encode() + b":" + raw)

    def _ask(self, msg):
        self._send(msg)
        while (r := self._read()).get("from") != msg["to"] or r.get("type"):
            pass  # events
        return r

    def _eval(self, code):
        bg = [t for t in self.targets.values() if "background" in t.get("url", "")]
        console = bg[-1]["consoleActor"]
        rid = self._ask({"to": console, "type": "evaluateJSAsync", "text": code})["resultID"]
        while (r := self._read()).get("resultID") != rid:
            pass
        assert not r.get("exceptionMessage"), r
        return r["result"]

    def run(self, code):
        """Awaits a promise expression in the background and returns its JSON value."""
        self.n += 1
        self._eval(f"globalThis.__t{self.n} = ''; ({code}).then(v => {{ __t{self.n} = JSON.stringify({{v}}); }}, "
                   f"e => {{ __t{self.n} = JSON.stringify({{e: String(e)}}); }}); 0")
        out = until(lambda: self._eval(f"__t{self.n}"))
        out = json.loads(out)
        assert "e" not in out, out
        return out.get("v")


class Env:
    def __init__(self, ctx, base=None, addon=None):
        self.ctx, self.base, self.addon = ctx, base, addon
        self.stub = None
        ctx.route("https://meet.google.com/**", lambda r: r.fulfill(body=PAGE, content_type="text/html"))
        self.opts = ctx.new_page()

    def fresh(self):
        """A new stub and a login."""
        for p in self.ctx.pages:
            if p is not self.opts:
                p.close()
        self.stub = Stub()
        self.login()
        return self.stub

    def login(self, user="tester"):
        if self.addon:
            r = self.bg({"type": "login", "server": self.stub.url, "user": user, "password": PASSWORD})[0]
            assert r["ok"], r
            return
        o = self.opts
        o.goto(self.base + "options/options.html")
        until(lambda: o.inner_text("#state") != "…", page=o)  # polled: extension pages forbid eval
        o.fill("#server", self.stub.url)
        o.fill("#user", user)
        o.fill("#password", PASSWORD)
        o.click("button[type=submit]")
        until(lambda: o.inner_text("#msg") == "Logged in.", page=o)

    def js(self, code):
        """A promise expression in an extension context (settings page / Firefox background)."""
        return self.addon.run(code) if self.addon else self.opts.evaluate(f"() => ({code})")

    def bg(self, *msgs):
        """Sends messages to the background at the same time; returns the replies."""
        if self.addon:
            return self.js("Promise.all(%s.map(m => handle(m).then(result => ({ok: true, result}), "
                           "e => ({ok: false, error: e.message}))))" % json.dumps(msgs))
        return self.js("Promise.all(%s.map(m => chrome.runtime.sendMessage(m)))" % json.dumps(msgs))

    def expire_access(self):
        self.js("(globalThis.browser || chrome).storage.local.set({accessExp: 0})")

    def meeting(self):
        p = self.ctx.new_page()
        p.goto(MEET)
        p.evaluate("call()")
        p.wait_for_function("() => got.tracks.includes('remote')", timeout=15000)
        p.wait_for_selector(BUTTON)
        return p


@pytest.fixture(scope="module", params=["chromium", "firefox"])
def env(request, tmp_path_factory):
    subprocess.run([str(ROOT / "build.sh")], check=True, capture_output=True)
    prof = tmp_path_factory.mktemp("profile")
    with sync_playwright() as p:
        browser = getattr(p, request.param)
        if not Path(browser.executable_path).exists():
            pytest.skip(f"{request.param} not installed")
        if request.param == "chromium":
            ext = ROOT / "dist" / "chrome"
            ctx = browser.launch_persistent_context(prof, channel="chromium", headless=True, args=[
                f"--disable-extensions-except={ext}", f"--load-extension={ext}",
                "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                "--autoplay-policy=no-user-gesture-required", "--mute-audio"])
            sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker")
            e = Env(ctx, base=sw.url.split("background/")[0])
        else:
            with socket.socket() as s:
                s.bind(("127.0.0.1", 0))
                port = s.getsockname()[1]
            ctx = browser.launch_persistent_context(
                prof, headless=True, args=["-start-debugger-server", str(port)], firefox_user_prefs={
                    "devtools.debugger.remote-enabled": True, "devtools.debugger.prompt-connection": False,
                    "media.navigator.streams.fake": True, "media.navigator.permission.disabled": True,
                    "media.volume_scale": "0.0",  # see test_hook.py
                    "media.autoplay.default": 0, "media.autoplay.blocking_policy": 0})
            e = Env(ctx, addon=FirefoxAddon(port, ROOT / "dist" / "firefox"))
        e.p = p
        yield e
        ctx.close()


def until(fn, timeout=20, page=None):
    end = time.time() + timeout
    while time.time() < end:
        if v := fn():
            return v
        page.wait_for_timeout(100) if page else time.sleep(0.1)
    raise AssertionError("timed out waiting")


def seconds_of(rec, tmp_path):
    """Decodes the joined packets strictly; returns the duration."""
    n = rec["finish"]
    assert sorted(rec["chunks"]) == list(range(n)), (sorted(rec["chunks"]), n)
    data = b"".join(rec["chunks"][i] for i in range(n))
    assert data[:4] == b"\x1a\x45\xdf\xa3", "no WebM header in packet 0"
    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg not installed")
    f = tmp_path / "r.webm"
    f.write_bytes(data)
    r = subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", str(f), "-f", "s16le", "-ac", "1", "-ar", "8000", "-"],
                       capture_output=True)
    assert r.returncode == 0, r.stderr[-400:]
    return len(r.stdout) / 16000


def test_parallel_requests_refresh_once(env):
    stub = env.fresh()
    env.expire_access()
    rs = env.bg(*[{"type": "recordings"}] * 8)
    assert all(r["ok"] for r in rs), rs
    assert (stub.refreshes, stub.reused) == (1, 0)
    # the server no longer knows the access token although it looks valid here
    stub.access.clear()
    rs = env.bg(*[{"type": "recordings"}] * 8)
    assert all(r["ok"] for r in rs), rs
    assert (stub.refreshes, stub.reused) == (2, 0)


def test_logout_during_refresh_stays_logged_out(env):
    env.fresh()
    env.expire_access()
    env.bg({"type": "recordings"}, {"type": "logout"})
    assert env.bg({"type": "status"})[0]["result"]["loggedIn"] is False
    assert not env.stub.refresh


def test_record_stop_and_record_again_on_the_same_page(env, tmp_path):
    stub = env.fresh()
    page = env.meeting()
    for want, secs in ((1, 13), (2, 4)):
        page.click(BUTTON)
        page.wait_for_timeout(secs * 1000)
        page.click(BUTTON)
        until(lambda: sum(r["finish"] is not None for r in stub.recs.values()) == want, page=page)
        rec = list(stub.recs.values())[-1]
        assert abs(seconds_of(rec, tmp_path) - secs) < 2.5
        assert len(rec["chunks"]) == (2 if secs > 10 else 1)
    page.wait_for_function("() => document.querySelector('[data-rt-recorder]').innerText.includes('sent to server')", timeout=15000)


def test_server_down_then_back(env, tmp_path):
    stub = env.fresh()
    page = env.meeting()
    page.click(BUTTON)
    page.wait_for_timeout(2000)
    stub.down = True
    page.wait_for_timeout(10000)
    stub.down, stub.proxy_404 = False, True  # a foreign 404 must not discard audio either
    page.wait_for_timeout(1000)
    page.click(BUTTON)
    page.wait_for_timeout(2500)
    rec = next(iter(stub.recs.values()))
    assert not rec["chunks"] and rec["finish"] is None
    stub.proxy_404 = False
    until(lambda: rec["finish"], timeout=50, page=page)  # the 30-s alarm
    assert seconds_of(rec, tmp_path) > 10


def test_closing_the_tab_finishes(env, tmp_path):
    stub = env.fresh()
    page = env.meeting()
    page.click(BUTTON)
    page.wait_for_timeout(5500)
    page.close()
    rec = next(iter(stub.recs.values()))
    until(lambda: rec["finish"], timeout=15, page=env.opts)
    assert seconds_of(rec, tmp_path) > 2


def test_packets_wait_for_their_own_account(env):
    stub = env.fresh()
    page = env.meeting()
    page.click(BUTTON)
    page.wait_for_timeout(3000)
    env.bg({"type": "logout"})
    page.click(BUTTON)
    page.wait_for_timeout(1500)
    rec = next(iter(stub.recs.values()))
    env.login("somebody-else")
    page.wait_for_timeout(1500)
    st = env.bg({"type": "status"})[0]["result"]
    assert st["queue"]["packets"] == 1 and st["queue"]["otherAccount"] is True
    assert not rec["chunks"]
    env.login("tester")
    until(lambda: rec["finish"], page=page)


def test_recording_deleted_on_the_server_stops(env):
    stub = env.fresh()
    page = env.meeting()
    page.click(BUTTON)
    page.wait_for_timeout(3000)
    rid = next(iter(stub.recs))
    assert env.bg({"type": "delete", "rid": rid})[0]["ok"]
    page.wait_for_function("() => document.querySelector('[data-rt-recorder] button').innerText.includes('Record')", timeout=20000)
    assert env.bg({"type": "status"})[0]["result"]["queue"]["packets"] == 0


def test_page_cannot_start_or_forge(env, tmp_path):
    stub = env.fresh()
    page = env.meeting()
    page.evaluate(f"() => document.querySelector('{BUTTON}').click()")
    page.evaluate("() => window.postMessage({__rtCmd: 'start', session: 'page'}, '*')")
    page.wait_for_timeout(2500)
    assert not stub.recs
    page.click(BUTTON)  # while the page's own recorder is still running: must start a clean stream
    page.wait_for_timeout(1500)
    page.evaluate("""() => {
      for (const d of [{}, {data: 1, seq: 0}, {data: new ArrayBuffer(9), seq: 0}, {data: new ArrayBuffer(9), seq: 1, session: 'page'}])
        window.postMessage({__rt: 'chunk', ...d}, '*');
      window.postMessage({__rt: 'level', counts: 5}, '*');
      window.postMessage({__rt: 'state', state: 'stopped'}, '*');
    }""")
    page.wait_for_timeout(2500)
    page.click(BUTTON)
    rec = until(lambda: next(iter(stub.recs.values()), None), page=page)
    until(lambda: rec["finish"], page=page)
    assert seconds_of(rec, tmp_path) > 2


def test_not_logged_in_saves_a_file(env):
    stub = env.fresh()
    env.bg({"type": "logout"})
    page = env.meeting()
    page.wait_for_function("() => document.querySelector('[data-rt-recorder]').innerText.includes('not logged in')")
    page.click(BUTTON)
    page.wait_for_timeout(3000)
    with page.expect_download() as d:
        page.click(BUTTON)
    assert d.value.suggested_filename.endswith(".webm")
    assert not stub.recs


def test_popup_opens(env):
    if env.addon:
        pytest.skip("Playwright cannot open extension pages in Firefox")
    env.fresh()
    p = env.ctx.new_page()
    errors = []
    p.on("pageerror", lambda e: errors.append(str(e)))
    p.goto(env.base + "popup/popup.html")
    until(lambda: p.inner_text("#who") == "tester", page=p)
    assert not errors


def test_abandoned_recording_is_finished(env):
    """The page vanished without a word (browser crash): the background closes the recording."""
    stub = env.fresh()
    rid = env.bg({"type": "create", "platform": "meet", "meetingId": None})[0]["result"]["id"]
    assert env.bg({"type": "packet", "rid": rid, "seq": 0, "data": "GkXfow=="})[0]["ok"]
    until(lambda: stub.recs[rid]["chunks"], page=env.opts)
    assert stub.recs[rid]["finish"] is None
    env.js("""new Promise((ok, bad) => {
      const o = indexedDB.open('rt-recorder');
      o.onerror = () => bad(o.error);
      o.onsuccess = () => {
        const t = o.result.transaction('recs', 'readwrite'), s = t.objectStore('recs'), g = s.get('%s');
        g.onsuccess = () => s.put({...g.result, at: Date.now() - 100000});
        t.oncomplete = () => { o.result.close(); ok(); };
      };
    })""" % rid)
    env.js("(globalThis.browser || chrome).alarms.create('rt-pump', {when: Date.now(), periodInMinutes: 0.5})"
           ".then(() => 0)" if not env.addon else "Promise.resolve(tick())")
    until(lambda: stub.recs[rid]["finish"] == 1, timeout=45, page=env.opts)


def test_service_worker_stopped_while_recording(env, tmp_path):
    if env.addon:
        pytest.skip("Chrome only")
    stub = env.fresh()
    page = env.meeting()
    page.click(BUTTON)
    page.wait_for_timeout(3000)
    cdp = env.ctx.new_cdp_session(env.opts)
    cdp.send("ServiceWorker.enable")
    cdp.send("ServiceWorker.stopAllWorkers")
    page.wait_for_timeout(9000)  # the first packet has to wake it
    cdp.send("ServiceWorker.stopAllWorkers")
    page.wait_for_timeout(1000)
    page.click(BUTTON)
    rec = next(iter(stub.recs.values()))
    until(lambda: rec["finish"], page=page)
    assert seconds_of(rec, tmp_path) > 11
    assert stub.reused == 0


BANNER = "[data-rt-ended]"
HANG_UP = "() => { a.close(); b.close(); }"


def _recording(env):
    stub = env.fresh()
    page = env.meeting()
    page.click(BUTTON)
    page.wait_for_function("() => document.querySelector('[data-rt-recorder]').innerText.includes('REC 0:0')", timeout=10000)
    page.wait_for_timeout(4000)
    return stub, page


def test_call_end_is_noticed_and_the_recording_stops_by_itself(env, tmp_path):
    stub, page = _recording(env)
    assert page.locator(BANNER).count() == 0
    page.evaluate(HANG_UP)
    page.wait_for_selector(BANNER, timeout=15000)
    assert "Stop recording" in page.inner_text(BANNER)
    rec = list(stub.recs.values())[0]
    assert rec["finish"] is None  # still recording during the countdown
    until(lambda: rec["finish"], timeout=30, page=page)
    assert rec["reason"] == "call_end" and page.locator(BANNER).count() == 0
    assert seconds_of(rec, tmp_path) > 25


def test_final_screen_buttons(env):
    stub, page = _recording(env)
    # the platform's own final screen, in Ukrainian, while the connection lingers
    page.evaluate("() => document.body.insertAdjacentHTML('beforeend', '<h1 id=fin>Ви вийшли із зустрічі</h1>')")
    page.wait_for_selector(BANNER, timeout=15000)
    # scripts of the page cannot press the buttons
    page.evaluate("() => document.querySelectorAll('[data-rt-ended] button').forEach(b => b.click())")
    page.wait_for_timeout(500)
    rec = list(stub.recs.values())[0]
    assert page.locator(BANNER).count() == 1 and rec["finish"] is None
    page.click(BANNER + " >> text=Keep recording")
    page.wait_for_timeout(23000)  # longer than the countdown
    assert page.locator(BANNER).count() == 0 and rec["finish"] is None
    # back in the call, and out again: asked again
    page.evaluate("() => fin.remove()")
    page.wait_for_timeout(2500)
    page.evaluate(HANG_UP)
    page.wait_for_selector(BANNER, timeout=15000)
    page.click(BANNER + " >> text=Stop recording")
    until(lambda: rec["finish"], page=page)
    assert rec["reason"] == "call_end"


def test_still_in_the_call_is_not_an_end(env):
    stub, page = _recording(env)
    # Meet's Leave button is there: connections being replaced do not mean the end
    page.evaluate("() => document.body.insertAdjacentHTML('beforeend', '<i class=google-symbols>call_end</i>')")
    page.evaluate(HANG_UP)
    page.wait_for_timeout(12000)
    assert page.locator(BANNER).count() == 0
    page.click(BUTTON)
    rec = list(stub.recs.values())[0]
    until(lambda: rec["finish"], page=page)
    assert rec["reason"] == "user"


def test_time_limit(env, tmp_path):
    """A build with a 12-s limit instead of 2 hours (Chromium only: the code is the same)."""
    if env.addon:
        pytest.skip("same code as in Chromium")
    ext = tmp_path / "ext"
    shutil.copytree(ROOT / "dist" / "chrome", ext)
    js = ext / "content" / "bridge.js"
    src = js.read_text()
    assert "const MAX_SECONDS = 2 * 3600;" in src
    js.write_text(src.replace("const MAX_SECONDS = 2 * 3600;", "const MAX_SECONDS = 12;"))
    ctx = env.p.chromium.launch_persistent_context(tmp_path / "prof", channel="chromium", headless=True, args=[
        f"--disable-extensions-except={ext}", f"--load-extension={ext}", "--use-fake-ui-for-media-stream",
        "--use-fake-device-for-media-stream", "--autoplay-policy=no-user-gesture-required", "--mute-audio"])
    sw = ctx.service_workers[0] if ctx.service_workers else ctx.wait_for_event("serviceworker")
    e = Env(ctx, base=sw.url.split("background/")[0])
    stub = e.fresh()
    page = e.meeting()
    page.click(BUTTON)
    until(lambda: any(r["finish"] for r in stub.recs.values()), timeout=25, page=page)
    rec = list(stub.recs.values())[0]
    assert rec["reason"] == "limit" and 10 < seconds_of(rec, tmp_path) < 15
    ctx.close()
