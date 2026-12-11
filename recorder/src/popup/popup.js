const api = globalThis.browser || globalThis.chrome;
const $ = (id) => document.getElementById(id);
const esc = (x) => String(x ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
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
  if (!s.loggedIn) { $('list').innerHTML = ''; return; }
  const r = await bg({ type: 'recordings', limit: 8 });
  const tbl = $('list');
  tbl.innerHTML = '';
  if (!r.ok) { tbl.innerHTML = `<tr><td class="err">${esc(r.error)}</td></tr>`; return; }
  for (const rec of r.result) {
    const tr = document.createElement('tr');
    const when = new Date(rec.created * 1000).toLocaleString([], { dateStyle: 'short', timeStyle: 'short' });
    const dur = rec.duration ? ` · ${Math.round(rec.duration / 60)} min` : '';
    tr.innerHTML = `<td>${when}<br><span class="muted">${esc(rec.platform)}${dur}</span></td>` +
      `<td>${esc(STATUS[rec.status] || rec.status)}${rec.warnings && rec.warnings.length ? '<br><span class="muted">' +
        esc(rec.warnings.join(', ')) + '</span>' : ''}</td><td></td>`;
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
