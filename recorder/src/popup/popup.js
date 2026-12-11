const api = globalThis.browser || globalThis.chrome;
const $ = (id) => document.getElementById(id);
const bg = (msg) => api.runtime.sendMessage(msg).catch((e) => ({ ok: false, error: String(e) }));

async function tab(cmd) {
  const [t] = await api.tabs.query({ active: true, currentWindow: true });
  if (!t) return null;
  try { return await api.tabs.sendMessage(t.id, { cmd }); } catch (e) { return null; }
}

async function showTab(cmd = 'status') {
  const r = await tab(cmd);
  const el = $('tabstate');
  if (!r) { el.textContent = 'Open a Google Meet or Zoom (web) meeting tab to record.'; return; }
  if (!r.ready) { el.textContent = 'Reload the meeting tab once to enable recording.'; return; }
  const c = r.counts || {};
  el.textContent = r.recording
    ? `Recording ${Math.round(r.secs)} s → ${r.local ? 'local file (not logged in)' : 'server'} · ` +
      `audio: ${c.remote || 0} remote, ${c.mic || 0} mic, ${c.webaudio || 0} page`
    : (r.file ? `Saved ${r.file}` : r.rid ? 'Last recording sent to the server.' : 'Ready.');
  if (r.errors && r.errors.length) el.textContent += '\n' + r.errors.join('\n');
}

const STATUS = { receiving: 'recording', assembling: 'uploading', queued: 'queued', transcribing: 'transcribing',
                 done: 'ready', failed: 'failed', cancelled: 'cancelled' };

async function showList() {
  const st = await bg({ type: 'status' });
  const s = st && st.result || {};
  $('who').textContent = s.loggedIn ? s.user : 'not logged in';
  const q = s.queue || {};
  $('queue').textContent = q.packets ? `· ${q.packets} packets waiting to upload` : '';
  if (!s.loggedIn) { $('list').replaceChildren(); return; }
  const r = await bg({ type: 'recordings', limit: 8 });
  const tbl = $('list');
  tbl.replaceChildren();
  const td = (...parts) => {
    const c = document.createElement('td');
    parts.forEach((p, i) => {
      if (i) c.append(document.createElement('br'));
      const span = document.createElement('span');
      span.textContent = p.text;
      if (p.cls) span.className = p.cls;
      c.append(span);
    });
    return c;
  };
  if (!r.ok) { const tr = document.createElement('tr'); tr.append(td({ text: r.error, cls: 'err' })); tbl.append(tr); return; }
  for (const rec of r.result) {
    const tr = document.createElement('tr');
    const when = new Date(rec.created * 1000).toLocaleString([], { dateStyle: 'short', timeStyle: 'short' });
    const dur = rec.duration ? ` · ${Math.round(rec.duration / 60)} min` : '';
    const warn = rec.warnings && rec.warnings.length ? [{ text: rec.warnings.join(', '), cls: 'muted' }] : [];
    tr.append(td({ text: when }, { text: rec.platform + dur, cls: 'muted' }),
              td({ text: STATUS[rec.status] || rec.status }, ...warn), document.createElement('td'));
    const actions = tr.lastChild;
    if (rec.status === 'done') {
      for (const fmt of ['md', 'txt', 'srt']) {
        const a = document.createElement('a');
        a.textContent = fmt;
        a.onclick = () => download(rec, fmt);
        actions.append(a);
      }
    }
    const del = document.createElement('a');
    del.textContent = 'delete';
    del.onclick = async () => { if (confirm('Delete this recording and its transcript now?')) { await bg({ type: 'delete', rid: rec.id }); showList(); } };
    actions.append(del);
    tbl.append(tr);
  }
}

async function download(rec, fmt) {
  const r = await bg({ type: 'transcript', rid: rec.id, format: fmt });
  if (!r.ok) return alert(r.error);
  const blob = new Blob([r.result], { type: 'text/plain;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `${rec.platform}-${new Date(rec.created * 1000).toISOString().slice(0, 16).replace(/[:T]/g, '-')}.${fmt}`;
  a.click();
}

$('start').onclick = () => showTab('start');
$('stop').onclick = () => showTab('stop');
$('opts').onclick = () => api.runtime.openOptionsPage();
showTab();
showList();
setInterval(showTab, 2000);
setInterval(showList, 10000);
