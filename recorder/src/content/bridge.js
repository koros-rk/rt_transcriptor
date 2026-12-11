// rt-recorder bridge (content script, isolated world).
// - Record / Stop control on the meeting page itself (and from the popup);
// - joins the hook's 1-s chunks into 10-s packets and hands them to the background, which
//   queues and uploads them to rt-server; without a server login it saves a local .webm.
(() => {
  const api = globalThis.browser || globalThis.chrome;
  const TOP = window.top === window;
  const PACKET_MS = 10_000;

  const st = {
    ready: false, recording: false, rid: null, local: false, seq: 0, buf: [], bufBytes: 0,
    firstWall: null, counts: null, lastDb: null, secs: 0, startedAt: 0, errors: [], localChunks: [],
    progress: null, savedFile: null,
  };

  function meeting() {
    const h = location.hostname, p = location.pathname;
    if (h === 'meet.google.com') {
      const m = p.match(/^\/([a-z]{3}-[a-z]{4}-[a-z]{3})(?:$|[/?])/);
      return m ? { platform: 'meet', meetingId: m[1] } : null;
    }
    if (/(^|\.)zoom\.(us|com)$/.test(h)) {
      const m = p.match(/\/wc\/(?:join\/)?(\d{9,12})/);
      return m ? { platform: 'zoom', meetingId: m[1] } : null;
    }
    return null;
  }

  // promise form works in both Chrome (MV3) and Firefox
  const send = (msg) => Promise.resolve()
    .then(() => api.runtime.sendMessage(msg))
    .then((r) => r || { ok: false, error: 'no reply' }, (e) => ({ ok: false, error: String(e && e.message || e) }));

  function b64(u8) {
    let s = '';
    for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000));
    return btoa(s);
  }

  async function flush() {
    if (!st.buf.length) return;
    const total = new Uint8Array(st.bufBytes);
    let off = 0;
    for (const b of st.buf) { total.set(new Uint8Array(b), off); off += b.byteLength; }
    st.buf = []; st.bufBytes = 0;
    if (st.local) { st.localChunks.push(total); return; }
    const seq = st.seq++;
    const r = await send({ type: 'packet', rid: st.rid, seq, data: b64(total) });
    if (!r.ok) st.errors.push('queue: ' + r.error);
  }

  // ---------------------------------------------------------------- start / stop
  async function start() {
    if (st.recording) return;
    const m = meeting() || { platform: 'other', meetingId: null };
    st.errors = []; st.seq = 0; st.buf = []; st.bufBytes = 0; st.localChunks = []; st.savedFile = null;
    const r = await send({ type: 'create', platform: m.platform, meetingId: m.meetingId });
    if (r.ok) { st.rid = r.result.id; st.local = false; }
    else {
      st.rid = null; st.local = true; // no server / not logged in: record locally, save on Stop
      st.errors.push(r.error === 'not_logged_in' ? 'not logged in: saving locally' : 'server: ' + r.error + ' (saving locally)');
    }
    st.recording = true; st.startedAt = Date.now();
    window.postMessage({ __rtCmd: 'start' }, '*');
    render();
  }

  async function stop() {
    if (!st.recording) return;
    window.postMessage({ __rtCmd: 'stop' }, '*');
    // the hook answers with state=stopped after its last chunk; finishing happens there
  }

  async function finished() {
    st.recording = false;
    await flush();
    if (st.local) saveLocal();
    else if (st.rid) {
      const r = await send({ type: 'finish', rid: st.rid, chunks: st.seq });
      if (!r.ok) st.errors.push('finish: ' + r.error);
    }
    render();
  }

  function saveLocal() {
    if (!st.localChunks.length) return;
    const blob = new Blob(st.localChunks, { type: 'audio/webm' });
    const m = meeting();
    const name = `rt-${m ? m.platform : 'meeting'}-${new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19)}.webm`;
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob); a.download = name;
    document.documentElement.appendChild(a); a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 60000);
    st.savedFile = name;
  }

  // ---------------------------------------------------------------- page hook messages
  window.addEventListener('message', (ev) => {
    if (ev.source !== window || !ev.data || typeof ev.data.__rt !== 'string') return;
    const d = ev.data;
    switch (d.__rt) {
      case 'ready': st.ready = true; render(); break;
      case 'track': st.counts = d.counts; break;
      case 'error': st.errors.push(d.where + ': ' + d.error); break;
      case 'chunk':
        if (!st.recording) break;
        st.buf.push(d.data); st.bufBytes += d.data.byteLength;
        if (st.firstWall === null) st.firstWall = d.wall;
        if (st.bufBytes && (d.seq + 1) % (PACKET_MS / 1000) === 0) flush();
        break;
      case 'level': st.lastDb = d.db; st.counts = d.counts; st.secs = d.secs; render(); break;
      case 'state':
        if (d.counts) st.counts = d.counts;
        if (d.state === 'stopped' && st.recording) setTimeout(finished, 200);
        break;
    }
  });

  // ---------------------------------------------------------------- on-page control
  let ui = null, btn = null, info = null;
  function mountUi() {
    if (!TOP || ui || !meeting()) return;
    ui = document.createElement('div');
    ui.setAttribute('data-rt-recorder', '');
    ui.style.cssText = 'position:fixed;left:12px;bottom:84px;z-index:2147483647;display:flex;align-items:center;gap:8px;' +
      'background:rgba(32,33,36,.92);color:#fff;font:13px/1.3 system-ui,sans-serif;padding:6px 8px;border-radius:18px;' +
      'box-shadow:0 2px 6px rgba(0,0,0,.4);user-select:none';
    btn = document.createElement('button');
    btn.style.cssText = 'all:unset;cursor:pointer;padding:4px 12px;border-radius:14px;font-weight:600;';
    btn.addEventListener('click', () => (st.recording ? stop() : start()));
    info = document.createElement('span');
    info.style.cssText = 'opacity:.85;white-space:nowrap';
    ui.append(btn, info);
    (document.body || document.documentElement).appendChild(ui);
    render();
  }

  async function render() {
    if (!ui) return;
    if (st.recording) {
      btn.textContent = '■ Stop';
      btn.style.background = '#d93025';
      const m = Math.floor(st.secs / 60), s = String(Math.floor(st.secs % 60)).padStart(2, '0');
      const c = st.counts || {};
      const where = st.local ? 'local' : 'server';
      info.textContent = `● REC ${m}:${s} · ${where}` + (c.remote || c.webaudio ? '' : ' · no remote audio yet');
    } else {
      btn.textContent = '● Record';
      btn.style.background = '#1a73e8';
      info.textContent = st.savedFile ? `saved ${st.savedFile}` : st.rid ? 'uploading / sent to server' : (st.ready ? '' : 'reload the page to enable');
    }
    if (st.errors.length) info.title = st.errors.slice(-3).join('\n');
  }

  // the meeting page is a single-page app: the meeting URL appears after the lobby
  setInterval(() => { mountUi(); if (st.recording) render(); }, 1000);

  // ---------------------------------------------------------------- popup commands
  api.runtime.onMessage.addListener((msg, _sender, reply) => {
    if (!TOP) return; // the top frame owns the recording
    if (msg.cmd === 'start') start();
    if (msg.cmd === 'stop') stop();
    if (!msg.cmd) return;
    reply({
      ready: st.ready, recording: st.recording, rid: st.rid, local: st.local, counts: st.counts,
      packets: st.seq, lastDb: st.lastDb, secs: st.secs, errors: st.errors.slice(-5), file: st.savedFile,
      host: location.hostname, meeting: meeting(),
    });
  });

  // closing the tab while recording: hand over what we have
  window.addEventListener('pagehide', () => { if (st.recording) { st.recording = false; finished(); } });
})();
