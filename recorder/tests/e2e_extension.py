"""End-to-end check of the extension (manual run, needs a local rt-server and Playwright's Chromium):

    playwright install chromium
    python e2e_extension.py --server http://127.0.0.1:8793 --user tester --password ... --audio speech.webm

A fake "meeting" page is served at https://meet.google.com/abc-defg-hij (intercepted, nothing
reaches Google): it plays the given audio file into a WebRTC call, so the extension's hook sees
a remote track. The script logs the extension in, clicks the on-page Record button, waits,
clicks Stop and waits until the server has a transcript.
"""

import argparse
import asyncio
import json
import tempfile
import time
import urllib.request
from pathlib import Path

from playwright.async_api import async_playwright

DIST = Path(__file__).resolve().parents[1] / "dist" / "chrome"

PAGE = """<!doctype html><html><body><h3>fake meeting</h3><script>
async function call() {
  const mic = await navigator.mediaDevices.getUserMedia({audio: true});
  const a = new RTCPeerConnection(), b = new RTCPeerConnection();
  a.onicecandidate = e => e.candidate && b.addIceCandidate(e.candidate);
  b.onicecandidate = e => e.candidate && a.addIceCandidate(e.candidate);
  const el = new Audio('/speech.webm'); el.crossOrigin = 'anonymous';
  const ctx = new AudioContext(); const src = ctx.createMediaElementSource(el);
  const d = ctx.createMediaStreamDestination(); src.connect(d);
  b.ontrack = e => { const o = new Audio(); o.srcObject = new MediaStream([e.track]); o.play(); };
  d.stream.getTracks().forEach(t => a.addTrack(t, d.stream));
  const o = await a.createOffer(); await a.setLocalDescription(o); await b.setRemoteDescription(o);
  const ans = await b.createAnswer(); await b.setLocalDescription(ans); await a.setRemoteDescription(ans);
  await el.play();
}
</script></body></html>"""


def get(server, path, token):
    r = urllib.request.urlopen(urllib.request.Request(server + path, headers={"Authorization": "Bearer " + token}))
    return json.loads(r.read())


async def main(a):
    audio = Path(a.audio).read_bytes()
    async with async_playwright() as p:
        ctx = await p.chromium.launch_persistent_context(
            tempfile.mkdtemp(prefix="rt-ext-"), channel="chromium", headless=True,
            args=[f"--disable-extensions-except={DIST}", f"--load-extension={DIST}",
                  "--use-fake-ui-for-media-stream", "--use-fake-device-for-media-stream",
                  "--autoplay-policy=no-user-gesture-required", "--mute-audio"])
        sw = ctx.service_workers[0] if ctx.service_workers else await ctx.wait_for_event("serviceworker")
        r = await sw.evaluate("m => handle(m)", {"type": "login", "server": a.server, "user": a.user, "password": a.password})
        print("login:", r)
        await ctx.route("https://meet.google.com/abc-defg-hij*", lambda rt: rt.fulfill(body=PAGE, content_type="text/html"))
        await ctx.route("https://meet.google.com/speech.webm", lambda rt: rt.fulfill(body=audio, content_type="audio/webm"))
        page = await ctx.new_page()
        await page.goto("https://meet.google.com/abc-defg-hij")
        await page.evaluate("call()")
        btn = page.locator("[data-rt-recorder] button")
        await btn.wait_for(timeout=10000)
        print("button:", await btn.inner_text())
        await btn.click()
        await asyncio.sleep(a.seconds)
        print("control:", await page.locator("[data-rt-recorder]").inner_text())
        await btn.click()  # Stop
        await asyncio.sleep(3)
        token = (await sw.evaluate("() => chrome.storage.local.get('access')"))["access"]
        await ctx.close()
    t0 = time.time()
    while time.time() - t0 < 300:
        recs = get(a.server, "/recordings?limit=1", token)
        if recs and recs[0]["status"] in ("done", "failed"):
            break
        await asyncio.sleep(3)
    rec = recs[0]
    print("recording:", json.dumps({k: rec[k] for k in ("status", "duration", "chunks", "warnings", "error")}))
    if rec["status"] == "done":
        tr = get(a.server, f"/recordings/{rec['id']}/transcript?format=json", token)
        print("transcript:", len(tr["utterances"]), "utterances,", tr.get("speakers"), "speakers")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--server", required=True)
    ap.add_argument("--user", required=True)
    ap.add_argument("--password", required=True)
    ap.add_argument("--audio", required=True)
    ap.add_argument("--seconds", type=float, default=18)
    asyncio.run(main(ap.parse_args()))
