// Decisions of the page hook (src/page/capture.js) with a fake browser: no browser, no sound.
//   node --test recorder/tests/hook_logic.test.mjs
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import vm from 'node:vm';

const CODE = readFileSync(new URL('../src/page/capture.js', import.meta.url), 'utf8');

class Node_ {
  constructor(context) { this.context = context; this.to = new Set(); this.gain = { value: 1 }; }
  connect(n) { this.to.add(n); return n; }
  disconnect(n) { if (n) this.to.delete(n); else this.to.clear(); }
}
class Dest extends Node_ {}
class Track extends EventTarget {
  constructor(deviceId, kind = 'audio') { super(); Object.assign(this, { deviceId, kind, enabled: true, readyState: 'live' }); }
  getSettings() { return { deviceId: this.deviceId }; }
}
class Stream { constructor(t = []) { this.t = t; } getAudioTracks() { return this.t; } }
class Ctx {
  constructor() { this.state = 'running'; this.destination = new Dest(this); this.sources = []; }
  createGain() { return new Node_(this); }
  createAnalyser() { const n = new Node_(this); n.getFloatTimeDomainData = () => {}; return n; }
  createMediaStreamDestination() { const n = new Node_(this); n.stream = new Stream([new Track()]); return n; }
  createMediaStreamSource(s) { const n = new Node_(this); n.track = s.t[0]; this.sources.push(n); return n; }
  async resume() {}
}
class Recorder { constructor() { this.state = 'inactive'; } start() { this.state = 'recording'; } stop() { this.state = 'inactive'; this.onstop(); } }
class PC extends EventTarget {
  constructor() { super(); this.signalingState = 'stable'; this.connectionState = 'connected'; this.senders = []; }
  getSenders() { return this.senders; }
  remote(t) { const e = new Event('track'); e.track = t; this.dispatchEvent(e); }
}
class Media extends EventTarget {
  constructor() { super(); this.paused = true; this.muted = false; this.volume = 1; }
  get srcObject() { return this.s; } set srcObject(s) { this.s = s; }
  async play() { this.paused = false; this.dispatchEvent(new Event('playing')); }
}

function page(host) {
  let now = 1e6, ctx;
  const timers = new Map(); let id = 0;
  const listeners = [], posts = [];
  const doc = { button: null, defaultView: {}, querySelectorAll: () => [], querySelector: () => doc.button };
  const w = {
    document: doc, location: { hostname: host }, navigator: { mediaDevices: { getUserMedia: async () => w.nextMic } },
    AudioContext: class extends Ctx { constructor(...a) { super(...a); ctx ??= this; } },
    MediaStream: Stream, MediaRecorder: Recorder, RTCPeerConnection: PC, HTMLMediaElement: Media, Audio: Media,
    AudioNode: Node_, AudioDestinationNode: Dest, MutationObserver: class { observe() {} disconnect() {} },
    Date: { now: () => now }, Float32Array, console,
    setInterval: (fn, ms) => { timers.set(++id, { fn, ms, at: now + ms }); return id; }, clearInterval: (i) => timers.delete(i),
    postMessage: (m) => posts.push(m), addEventListener: (_t, fn) => listeners.push(fn),
  };
  w.window = w; w.top = w;
  vm.createContext(w);
  vm.runInContext(CODE, w);
  const cmd = (c, session) => listeners.forEach((l) => l({ source: vm.runInContext('window', w), data: { __rtCmd: c, session } }));
  return {
    w, doc, cmd, posts,
    tick(ms) { for (const end = now + ms; now < end;) { now += 50; for (const t of [...timers.values()]) if (now >= t.at) { t.at = now + t.ms; t.fn(); } } },
    level: () => posts.filter((p) => p.__rt === 'level').at(-1),
    async mic(t) { w.nextMic = new Stream([t]); await w.navigator.mediaDevices.getUserMedia({ audio: true }); return t; },
    // is this track in the recording? (a connected path of gains that are not zero)
    recorded(t) {
      const reach = (n) => [...n.to].some((m) => m.stream || (m.gain.value !== 0 && reach(m)));
      return !!ctx && ctx.sources.some((s) => s.track === t && reach(s));
    },
  };
}
const zoomButton = (doc, label) => ({ label, isConnected: true, ownerDocument: doc, getAttribute() { return this.label; } });
// Meet's toolbar: <div><button data-is-muted><i>mic</i></button><i>call_end</i></div>
function meetBar(p, muted) {
  const btn = { muted, isConnected: true, ownerDocument: p.doc, getAttribute() { return String(this.muted); }, querySelectorAll: () => [{ childElementCount: 0, textContent: 'mic' }] };
  const leave = { childElementCount: 0, textContent: 'call_end', parentElement: { querySelectorAll: () => [btn] } };
  p.doc.querySelectorAll = (q) => (q === 'i, span' ? [leave] : []);
  return { btn, remove() { btn.isConnected = false; p.doc.querySelectorAll = () => []; } };
}

test('Zoom: mute follows the button from the first moment, and only known labels', async () => {
  const p = page('app.zoom.us'), t = await p.mic(new Track('a'));
  p.doc.button = zoomButton(p.doc, 'unmute my microphone');
  p.cmd('start', '1');
  assert.equal(p.recorded(t), false);
  p.doc.button.label = 'mute my microphone'; p.tick(300);
  assert.equal(p.recorded(t), true);
  p.doc.button.label = 'join audio'; p.tick(300);
  assert.equal(p.recorded(t), false);
  const q = page('app.zoom.us'), u = await q.mic(new Track('a'));
  q.doc.button = zoomButton(q.doc, 'Вимкнути мій мікрофон'); // wording not known: recorded, and said so
  q.cmd('start', '1'); q.tick(4000);
  assert.equal(q.recorded(u), true);
  assert.deepEqual([q.level().micMuted, q.level().micSeen], [null, false]);
});

test('Zoom: the button of a reloaded iframe is not trusted', async () => {
  const p = page('app.zoom.us'), t = await p.mic(new Track('a'));
  const old = p.doc.button = zoomButton({ defaultView: {} }, 'mute my microphone');
  p.cmd('start', '1');
  assert.equal(p.recorded(t), true);
  old.ownerDocument.defaultView = null; // still isConnected in its dead document
  p.doc.button = zoomButton(p.doc, 'unmute my microphone'); p.tick(300);
  assert.equal(p.recorded(t), false);
});

test('a new recording does not inherit the mute state', async () => {
  for (const label of ['mute my microphone', 'unmute my microphone']) {
    const p = page('app.zoom.us'); await p.mic(new Track('a'));
    p.doc.button = zoomButton(p.doc, label);
    p.cmd('start', '1'); p.tick(2100); p.cmd('stop', '1');
    p.doc.button.isConnected = false; p.doc.button = null;
    p.cmd('start', '2'); p.tick(4100);
    assert.equal(p.level().micMuted, null);
  }
});

test('a lost button is reported and the last state stays', async () => {
  const p = page('app.zoom.us'), t = await p.mic(new Track('a'));
  p.doc.button = zoomButton(p.doc, 'unmute my microphone');
  p.cmd('start', '1'); p.tick(2100);
  assert.equal(p.level().micSeen, true);
  p.doc.button.isConnected = false; p.doc.button = null; p.tick(6000);
  assert.deepEqual([p.level().micMuted, p.level().micSeen, p.recorded(t)], [true, false, false]);
});

test('one microphone opened twice is mixed once; a stopped track gives way', async () => {
  const p = page('meet.google.com');
  const a = await p.mic(new Track('x')), b = await p.mic(new Track('x')), c = await p.mic(new Track('y'));
  p.cmd('start', '1');
  assert.deepEqual([a, b, c].map(p.recorded), [false, true, true]);
  b.readyState = 'ended'; p.tick(2100); // track.stop(): no event
  assert.deepEqual([a, b, c].map(p.recorded), [true, false, true]);
});

test('Zoom: of a local loopback only the end that is heard is recorded', async () => {
  const p = page('app.zoom.us'); p.cmd('start', '1');
  const pc = new p.w.RTCPeerConnection(), far = new Track(), own = new Track();
  pc.remote(far); pc.remote(own);
  assert.deepEqual([far, own].map(p.recorded), [true, true]); // nothing heard yet: take all
  const el = new p.w.Audio(); el.srcObject = new Stream([far]); await el.play();
  assert.deepEqual([far, own].map(p.recorded), [true, false]);
  el.srcObject = new Stream([own]); await el.play();
  assert.equal(p.recorded(own), true);
});

test('Meet: every remote track is recorded', () => {
  const p = page('meet.google.com'); p.cmd('start', '1');
  const pc = new p.w.RTCPeerConnection(), ts = [new Track(), new Track(), new Track()];
  ts.forEach((t) => pc.remote(t));
  assert.ok(ts.every(p.recorded));
});

test('Meet without its toolbar: what is sent decides, shared tab sound does not', async () => {
  const p = page('meet.google.com'), t = await p.mic(new Track('a'));
  const pc = new p.w.RTCPeerConnection(), mic = { track: new Track() }, tab = { track: new Track() };
  pc.senders = [mic, tab];
  const bar = meetBar(p, false);
  p.cmd('start', '1'); p.tick(5000);
  bar.btn.muted = true; mic.track.enabled = false; p.tick(5000);
  assert.equal(p.recorded(t), false);
  bar.remove(); p.tick(3000);
  assert.equal(p.recorded(t), false);
  mic.track.enabled = true; p.tick(300);
  assert.equal(p.recorded(t), true);
});

test('Meet: senders that stay live while muted say nothing', async () => {
  const p = page('meet.google.com'), t = await p.mic(new Track('a'));
  const pc = new p.w.RTCPeerConnection(); pc.senders = [{ track: new Track() }];
  const bar = meetBar(p, true);
  p.cmd('start', '1'); p.tick(6000); bar.remove(); p.tick(6000);
  assert.deepEqual([p.recorded(t), p.level().micSeen], [false, false]);
});

test('source counts are those of this recording', () => {
  const p = page('meet.google.com'); p.cmd('start', '1');
  const pc = new p.w.RTCPeerConnection(), t = new Track(); pc.remote(t); p.tick(2100);
  assert.equal(p.level().counts.remote, 1);
  t.readyState = 'ended'; p.tick(2100);
  assert.equal(p.level().counts.remote, 1); // was there: no "no_remote_audio"
  p.cmd('stop', '1'); p.cmd('start', '2'); p.tick(2100);
  assert.equal(p.level().counts.remote, 0);
});
