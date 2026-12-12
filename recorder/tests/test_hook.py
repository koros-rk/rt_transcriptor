"""The page hook (src/page/capture.js) in a real browser, without Meet or the network.

One page holds a WebRTC call between two RTCPeerConnections (a 440 Hz tone goes from one to
the other) and takes the microphone with getUserMedia (the browser's fake device). The hook
must record the received tone and see the mic track; muting the mic track must not break it.

Run:  uv run --with playwright --with pytest pytest -q recorder/tests
Chrome: system Google Chrome. Firefox: `playwright install firefox` first (skipped otherwise).
"""

import asyncio
from pathlib import Path

import pytest
from playwright.async_api import async_playwright

HOOK = Path(__file__).resolve().parents[1] / "src" / "page" / "capture.js"

PAGE = """<!doctype html><html><body><script>
window.got = {chunks: 0, bytes: 0, levels: [], states: [], tracks: []};
window.addEventListener('message', e => {
  const d = e.data || {};
  if (d.__rt === 'chunk') { got.chunks++; got.bytes += d.data.byteLength; }
  if (d.__rt === 'level') got.levels.push(d.db);
  if (d.__rt === 'state') got.states.push(d.state);
  if (d.__rt === 'track') got.tracks.push(d.kind);
});
async function call() {
  const mic = await navigator.mediaDevices.getUserMedia({audio: true});
  window.micTrack = mic.getAudioTracks()[0];
  const a = window.a = new RTCPeerConnection(), b = window.b = new RTCPeerConnection();
  a.onicecandidate = e => e.candidate && b.addIceCandidate(e.candidate);
  b.onicecandidate = e => e.candidate && a.addIceCandidate(e.candidate);
  const ctx = new AudioContext(); const osc = ctx.createOscillator(); osc.frequency.value = 440;
  const d = ctx.createMediaStreamDestination(); osc.connect(d); osc.start();
  b.ontrack = e => { window.remoteTrack = e.track; const el = new Audio(); el.srcObject = new MediaStream([e.track]); el.play(); };
  d.stream.getTracks().forEach(t => a.addTrack(t, d.stream));
  const o = await a.createOffer(); await a.setLocalDescription(o); await b.setRemoteDescription(o);
  const ans = await b.createAnswer(); await b.setLocalDescription(ans); await a.setRemoteDescription(ans);
}
</script></body></html>"""


# the meeting runs in a same-origin iframe (Zoom): its tracks must reach the top page's hook
FRAMED = """<!doctype html><html><body><iframe id=f src="/" allow="microphone"></iframe><script>
window.got = {chunks: 0, bytes: 0, levels: [], states: [], tracks: [], counts: null};
window.addEventListener('message', e => {
  const d = e.data || {};
  if (d.__rt === 'chunk') { got.chunks++; got.bytes += d.data.byteLength; }
  if (d.__rt === 'level') got.levels.push(d.db);
  if (d.__rt === 'state') got.states.push(d.state);
  if (d.__rt === 'track') { got.tracks.push(d.kind); got.counts = d.counts; }
});
async function call() { await f.contentWindow.call(); window.micTrack = f.contentWindow.micTrack; }
</script></body></html>"""


async def _run(browser_type, url="https://rt.test/", **launch):
    async with async_playwright() as p:
        bt = getattr(p, browser_type)
        try:
            browser = await bt.launch(**launch)
        except Exception as e:
            pytest.skip(f"{browser_type} not available: {e}")
        ctx = await browser.new_context(permissions=["microphone"] if browser_type == "chromium" else [])
        await ctx.add_init_script(path=str(HOOK))
        page = await ctx.new_page()
        await page.route("https://rt.test/", lambda r: r.fulfill(body=PAGE, content_type="text/html"))
        await page.route("https://rt.test/framed", lambda r: r.fulfill(body=FRAMED, content_type="text/html"))
        await page.goto(url)
        await page.evaluate("call()")
        await page.wait_for_function("() => got.tracks.includes('remote')", timeout=15000)
        # WebRTC announces a track again after a renegotiation: it must not be mixed in twice
        await page.evaluate("""() => {
          const w = window.f ? f.contentWindow : window;
          w.b.dispatchEvent(new w.RTCTrackEvent('track', {track: w.remoteTrack, receiver: w.b.getReceivers()[0],
            transceiver: w.b.getTransceivers()[0], streams: []}));
        }""")
        await page.evaluate("() => window.postMessage({__rtCmd: 'start', session: 's1'}, '*')")
        await asyncio.sleep(5)
        await page.evaluate("() => { micTrack.enabled = false; }")  # user mutes
        await asyncio.sleep(2)
        await page.evaluate("() => window.postMessage({__rtCmd: 'stop', session: 's1'}, '*')")
        await asyncio.sleep(1)
        got = await page.evaluate("() => got")
        await browser.close()
        return got


def _check(got):
    assert "mic" in got["tracks"], got["tracks"]
    assert got["tracks"].count("remote") == 1, got["tracks"]
    assert got["states"][:1] == ["recording"] and got["states"][-1] == "stopped", got["states"]
    assert got["chunks"] >= 5 and got["bytes"] > 5000, got
    assert max(got["levels"]) > -40, got["levels"]  # the tone, not silence


CHROME = dict(channel="chrome", headless=True, args=[
    "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
    "--autoplay-policy=no-user-gesture-required", "--mute-audio"])
FIREFOX = dict(headless=True, firefox_user_prefs={
    "media.navigator.streams.fake": True, "media.navigator.permission.disabled": True,
    "media.volume_scale": "0.0",  # meant to silence the speakers only; NOT yet proven, see the design doc
    "media.autoplay.default": 0, "media.autoplay.blocking_policy": 0})


@pytest.mark.parametrize("path", ["", "framed"])
@pytest.mark.parametrize("browser,launch", [("chromium", CHROME), ("firefox", FIREFOX)])
def test_hook(browser, launch, path):
    _check(asyncio.run(_run(browser, "https://rt.test/" + path, **launch)))


MUTE = """async () => {
  const mic = await navigator.mediaDevices.getUserMedia({audio: true});
  const track = mic.getAudioTracks()[0];
  const levels = [];
  window.addEventListener('message', e => { if (e.data && e.data.__rt === 'level') levels.push(e.data.db); });
  const wait = ms => new Promise(r => setTimeout(r, ms));
  window.postMessage({__rtCmd: 'start', session: 'm'}, '*');
  await wait(4500);
  const open = Math.max(...levels);
  track.enabled = false;
  await wait(1000); levels.length = 0; await wait(4500);
  return {open, muted: Math.max(...levels)};
}"""


@pytest.mark.parametrize("browser,launch", [("chromium", CHROME), ("firefox", FIREFOX)])
def test_muted_mic_is_silence(browser, launch):
    async def go():
        async with async_playwright() as p:
            try:
                b = await getattr(p, browser).launch(**launch)
            except Exception as e:
                pytest.skip(f"{browser} not available: {e}")
            page = await b.new_page()
            await page.add_init_script(path=str(HOOK))
            await page.route("https://rt.test/", lambda r: r.fulfill(body=PAGE, content_type="text/html"))
            await page.goto("https://rt.test/")
            r = await page.evaluate(MUTE)
            await b.close()
            return r
    r = asyncio.run(go())
    if browser == "firefox":  # its fake microphone is a steady tone; Chrome's only beeps
        assert r["open"] > -60, r
    assert r["muted"] <= -100, r


TAP = """async () => {
  const ctx = new AudioContext(), osc = ctx.createOscillator();
  osc.connect(ctx.destination); osc.start(); await ctx.resume();
  const levels = [];
  window.addEventListener('message', e => { if (e.data && e.data.__rt === 'level') levels.push(e.data.db); });
  const wait = ms => new Promise(r => setTimeout(r, ms));
  window.postMessage({__rtCmd: 'start', session: 'z'}, '*');
  await wait(4500);
  const playing = Math.max(...levels);
  osc.disconnect(ctx.destination);
  await wait(1000); levels.length = 0; await wait(4500);
  return {playing, after: Math.max(-999, ...levels)};
}"""


@pytest.mark.parametrize("browser,launch", [("chromium", CHROME), ("firefox", FIREFOX)])
@pytest.mark.parametrize("host,taps", [("app.zoom.us", True), ("meet.google.com", False)])
def test_webaudio_is_tapped_on_zoom_only(browser, launch, host, taps):
    async def go():
        async with async_playwright() as p:
            try:
                b = await getattr(p, browser).launch(**launch)
            except Exception as e:
                pytest.skip(f"{browser} not available: {e}")
            page = await b.new_page()
            await page.add_init_script(path=str(HOOK))
            await page.route(f"https://{host}/", lambda r: r.fulfill(body=PAGE, content_type="text/html"))
            await page.goto(f"https://{host}/")
            r = await page.evaluate(TAP)
            await b.close()
            return r
    r = asyncio.run(go())
    assert (r["playing"] > -20) == taps, r
    assert r["after"] <= -100, r


# Zoom in Firefox: WebAudio -> MediaStreamDestination -> a detached <audio>, no context destination
ELEMENT = """async () => {
  const levels = [], kinds = [];
  addEventListener('message', e => {
    if (e.data.__rt === 'level') levels.push(e.data.db);
    if (e.data.__rt === 'track') kinds.push(e.data.kind);
  });
  const ctx = new AudioContext(), osc = ctx.createOscillator(), d = ctx.createMediaStreamDestination();
  osc.connect(d); osc.start();
  const preview = new Audio(); preview.muted = true;          // e.g. a muted preview: not heard
  const d2 = ctx.createMediaStreamDestination(); preview.srcObject = d2.stream; await preview.play();
  const before = kinds.length;
  const el = new Audio(); el.srcObject = d.stream; await el.play();
  await new Promise(r => setTimeout(r, 300));
  el.pause(); await el.play();                                // played again: not mixed in twice
  const same = el.srcObject === d.stream;
  postMessage({__rtCmd: 'start', session: 'el'}, '*');
  await new Promise(r => setTimeout(r, 4500));
  return {before, kinds, same, db: Math.max(...levels)};
}"""


@pytest.mark.parametrize("browser,launch", [("chromium", CHROME), ("firefox", FIREFOX)])
@pytest.mark.parametrize("host,taps", [("app.zoom.us", True), ("meet.google.com", False)])
def test_stream_played_by_a_media_element_is_recorded_on_zoom(browser, launch, host, taps):
    async def go():
        async with async_playwright() as p:
            try:
                b = await getattr(p, browser).launch(**launch)
            except Exception as e:
                pytest.skip(f"{browser} not available: {e}")
            page = await b.new_page()
            await page.add_init_script(path=str(HOOK))
            await page.route(f"https://{host}/", lambda r: r.fulfill(body=PAGE, content_type="text/html"))
            await page.goto(f"https://{host}/")
            r = await page.evaluate(ELEMENT)
            await b.close()
            return r
    r = asyncio.run(go())
    assert r["before"] == 0 and r["same"], r
    assert r["kinds"] == (["webaudio"] if taps else []), r
    assert (r["db"] > -20) == taps, r


# Zoom keeps the microphone track live while muted; its button is in the client's iframe or page
ZOOM_MUTE = """async (framed) => {
  const levels = [], muted = [];
  addEventListener('message', e => { if (e.data.__rt === 'level') { levels.push(e.data.db); muted.push(e.data.micMuted); } });
  let doc = document;
  if (framed) { const f = document.createElement('iframe'); f.src = '/client'; document.body.append(f);
    await new Promise(r => f.onload = r); doc = f.contentDocument; }
  doc.body.insertAdjacentHTML('beforeend', '<button class="footer join-audio-container__btn" aria-label="mute my microphone">Без звуку</button>');
  const btn = doc.querySelector('.join-audio-container__btn');
  const mic = await navigator.mediaDevices.getUserMedia({audio: true});
  const wait = async (ms) => { await new Promise(r => setTimeout(r, 1200)); levels.length = 0; await new Promise(r => setTimeout(r, ms)); return Math.max(-999, ...levels); };
  postMessage({__rtCmd: 'start', session: 'm'}, '*');
  const on = await wait(4500);
  btn.setAttribute('aria-label', 'unmute my microphone');
  const off = await wait(4500);
  const live = mic.getAudioTracks()[0].enabled, seen = muted.at(-1);
  btn.remove();                                  // the toolbar is redrawn: stays muted
  const gone = await wait(4500);
  doc.body.insertAdjacentHTML('beforeend', '<button class="join-audio-container__btn" aria-label="mute my microphone"></button>');
  const again = await wait(4500);
  return {on, off, gone, again, live, seen};
}"""


# a steady tone instead of the browsers' beeping fake microphone
TONE_MIC = """(() => { if (!navigator.mediaDevices) return;
  navigator.mediaDevices.getUserMedia = async () => { const c = new AudioContext(), o = c.createOscillator(),
    d = c.createMediaStreamDestination(); o.connect(d); o.start(); return d.stream; }; })()"""


@pytest.mark.parametrize("browser,launch", [("chromium", CHROME), ("firefox", FIREFOX)])
@pytest.mark.parametrize("framed", [False, True])
def test_recording_follows_zooms_mute_button(browser, launch, framed):
    async def go():
        async with async_playwright() as p:
            try:
                b = await getattr(p, browser).launch(**launch)
            except Exception as e:
                pytest.skip(f"{browser} not available: {e}")
            ctx = await b.new_context(permissions=["microphone"] if browser == "chromium" else [])
            page = await ctx.new_page()
            # one script: the order of several is not guaranteed
            await page.add_init_script(TONE_MIC + ";\n" + HOOK.read_text())
            await page.route("https://app.zoom.us/**", lambda r: r.fulfill(body=PAGE, content_type="text/html"))
            await page.goto("https://app.zoom.us/wc/123456789/join")
            r = await page.evaluate(ZOOM_MUTE, framed)
            await b.close()
            return r
    r = asyncio.run(go())
    assert r["live"] and r["seen"] is True, r   # the track itself stays enabled, as in Zoom
    assert r["on"] > -20 and r["again"] > -20, r
    assert r["off"] <= -100 and r["gone"] <= -100, r


# Meet: the opened microphone stays live, a clone of it is sent and switched off by Mute
MEET_MUTE = """async (button) => {
  const levels = [], muted = [];
  addEventListener('message', e => { if (e.data.__rt === 'level') { levels.push(e.data.db); muted.push(e.data.micMuted); } });
  const mic = await navigator.mediaDevices.getUserMedia({audio: true});
  const sent = mic.getAudioTracks()[0].clone();
  const pc = new RTCPeerConnection(); pc.addTrack(sent, new MediaStream([sent]));
  // somebody else's muted mark comes first; the toolbar has its own button, in Ukrainian
  document.body.insertAdjacentHTML('beforeend', '<div><button><i>mic_off</i></button></div><div id=bar></div>');
  const draw = (m) => { if (button) bar.innerHTML = `<div><button id=mb ${button === 'flag' ? `data-is-muted="${m}"` : ''} aria-label="Мікрофон"><i>${m && button !== 'flag' ? 'mic_off' : 'mic'}</i></button></div>` +
    '<button aria-label="Вийти"><i>call_end</i></button>'; };
  const mute = (m) => { sent.enabled = !m; if (button === 'flag') mb.setAttribute('data-is-muted', m); else if (button) mb.firstChild.textContent = m ? 'mic_off' : 'mic'; };
  const wait = async () => { await new Promise(r => setTimeout(r, 1200)); levels.length = 0; await new Promise(r => setTimeout(r, 4500)); return Math.max(-999, ...levels); };
  draw(false);
  postMessage({__rtCmd: 'start', session: 'mm'}, '*');
  const on = await wait(); mute(true);
  const off = await wait(), live = mic.getAudioTracks()[0].enabled, seen = muted.at(-1);
  bar.remove();                                     // picture-in-picture: the toolbar leaves the page
  const hidden = await wait(); sent.enabled = true; // unmuted there
  const again = await wait();
  return {on, off, hidden, again, live, seen};
}"""


@pytest.mark.parametrize("browser,launch", [("chromium", CHROME), ("firefox", FIREFOX)])
@pytest.mark.parametrize("button", ["flag", "icon", ""])
def test_recording_follows_meets_mute(browser, launch, button):
    async def go():
        async with async_playwright() as p:
            try:
                b = await getattr(p, browser).launch(**launch)
            except Exception as e:
                pytest.skip(f"{browser} not available: {e}")
            page = await b.new_page()
            await page.add_init_script(TONE_MIC + ";\n" + HOOK.read_text())
            await page.route("https://meet.google.com/**", lambda r: r.fulfill(body=PAGE, content_type="text/html"))
            await page.goto("https://meet.google.com/abc-defg-hij")
            r = await page.evaluate(MEET_MUTE, button) if button else await page.evaluate(
                MEET_MUTE.replace("bar.remove();", ""), button)
            await b.close()
            return r
    r = asyncio.run(go())
    assert r["live"] and r["seen"] is True, r
    assert r["on"] > -20 and r["again"] > -20, r
    assert r["off"] <= -100 and r["hidden"] <= -100, r
