// rt-recorder bridge (content script, isolated world). Connects the page hook (capture.js)
// with the popup. E0 spike: chunks stay in memory and are saved as a .webm file on Stop;
// the upload to rt-server replaces that in E2.
(() => {
  const api = globalThis.browser || globalThis.chrome;
  const st = { chunks: [], recording: false, counts: null, lastDb: null, maxDb: -120, secs: 0,
               ready: false, errors: [], startedAt: null, file: null };
  let badge = null;

  function showBadge() {
    if (window.top !== window) return;
    if (!badge) {
      badge = document.createElement('div');
      badge.style.cssText = 'position:fixed;top:8px;left:50%;transform:translateX(-50%);z-index:2147483647;' +
        'background:#202124;color:#fff;font:13px/1.4 system-ui,sans-serif;padding:4px 10px;border-radius:12px;' +
        'box-shadow:0 1px 4px rgba(0,0,0,.4);pointer-events:none';
      (document.body || document.documentElement).appendChild(badge);
    }
    const c = st.counts || {};
    const m = Math.floor(st.secs / 60), s = Math.floor(st.secs % 60).toString().padStart(2, '0');
    badge.textContent = st.recording
      ? `● REC ${m}:${s}  · tracks ${c.remote || 0}/${c.mic || 0}/${c.webaudio || 0} · ${st.lastDb === null ? '…' : Math.round(st.lastDb) + ' dB'}`
      : `saved ${st.file || ''}`;
    badge.firstChild && (badge.style.color = st.recording ? '#fff' : '#8f8');
  }

  function save() {
    if (!st.chunks.length) return null;
    const blob = new Blob(st.chunks.map((c) => c.data), { type: 'audio/webm' });
    const host = location.hostname.includes('zoom') ? 'zoom' : 'meet';
    const name = `rt-${host}-${new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19)}.webm`;
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob);
    a.download = name;
    (document.body || document.documentElement).appendChild(a);
    a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 60000);
    st.file = name;
    return { name, bytes: blob.size };
  }

  window.addEventListener('message', (ev) => {
    if (ev.source !== window || !ev.data || typeof ev.data.__rt !== 'string') return;
    const d = ev.data;
    switch (d.__rt) {
      case 'ready': st.ready = true; break;
      case 'track': st.counts = d.counts; break;
      case 'error': st.errors.push(d.where + ': ' + d.error); break;
      case 'chunk': st.chunks.push({ seq: d.seq, wall: d.wall, data: d.data }); break;
      case 'level':
        st.lastDb = d.db; st.maxDb = Math.max(st.maxDb, d.db); st.counts = d.counts; st.secs = d.secs;
        showBadge(); break;
      case 'state':
        if (d.counts) st.counts = d.counts;
        if (d.state === 'recording') { st.recording = true; st.startedAt = Date.now(); showBadge(); }
        if (d.state === 'stopped' && st.recording) {
          st.recording = false;
          setTimeout(() => { save(); showBadge(); }, 300);
        }
        break;
    }
  });

  api.runtime.onMessage.addListener((msg, _sender, reply) => {
    if (window.top !== window && !(st.counts && (st.counts.remote || st.counts.webaudio))) return; // let the top frame answer
    if (msg.cmd === 'start') { st.chunks = []; st.maxDb = -120; st.file = null; window.postMessage({ __rtCmd: 'start' }, '*'); }
    if (msg.cmd === 'stop') window.postMessage({ __rtCmd: 'stop' }, '*');
    reply({
      ready: st.ready, recording: st.recording, counts: st.counts, chunks: st.chunks.length,
      bytes: st.chunks.reduce((n, c) => n + c.data.byteLength, 0), lastDb: st.lastDb, maxDb: st.maxDb,
      secs: st.secs, errors: st.errors.slice(-5), file: st.file, host: location.hostname,
    });
  });
})();
