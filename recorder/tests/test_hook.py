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
  const a = new RTCPeerConnection(), b = new RTCPeerConnection();
  a.onicecandidate = e => e.candidate && b.addIceCandidate(e.candidate);
  b.onicecandidate = e => e.candidate && a.addIceCandidate(e.candidate);
  const ctx = new AudioContext(); const osc = ctx.createOscillator(); osc.frequency.value = 440;
  const d = ctx.createMediaStreamDestination(); osc.connect(d); osc.start();
  b.ontrack = e => { const el = new Audio(); el.srcObject = new MediaStream([e.track]); el.play(); };
  d.stream.getTracks().forEach(t => a.addTrack(t, d.stream));
  const o = await a.createOffer(); await a.setLocalDescription(o); await b.setRemoteDescription(o);
  const ans = await b.createAnswer(); await b.setLocalDescription(ans); await a.setRemoteDescription(ans);
}
</script></body></html>"""


async def _run(browser_type, **launch):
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
        await page.goto("https://rt.test/")
        await page.evaluate("call()")
        await page.wait_for_function("() => got.tracks.includes('remote')", timeout=15000)
        await page.evaluate("() => window.postMessage({__rtCmd: 'start'}, '*')")
        await asyncio.sleep(5)
        await page.evaluate("() => { micTrack.enabled = false; }")  # user mutes
        await asyncio.sleep(2)
        await page.evaluate("() => window.postMessage({__rtCmd: 'stop'}, '*')")
        await asyncio.sleep(1)
        got = await page.evaluate("() => got")
        await browser.close()
        return got


def _check(got):
    assert "mic" in got["tracks"], got["tracks"]
    assert "remote" in got["tracks"], got["tracks"]
    assert got["states"][:1] == ["recording"] and got["states"][-1] == "stopped", got["states"]
    assert got["chunks"] >= 5 and got["bytes"] > 5000, got
    assert max(got["levels"]) > -40, got["levels"]  # the tone, not silence


def test_chrome():
    got = asyncio.run(_run("chromium", channel="chrome", headless=True, args=[
        "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
        "--autoplay-policy=no-user-gesture-required"]))
    _check(got)


def test_firefox():
    got = asyncio.run(_run("firefox", headless=True, firefox_user_prefs={
        "media.navigator.streams.fake": True, "media.navigator.permission.disabled": True,
        "media.autoplay.default": 0, "media.autoplay.blocking_policy": 0}))
    _check(got)
