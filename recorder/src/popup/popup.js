const api = globalThis.browser || globalThis.chrome;
const $ = (id) => document.getElementById(id);
const bg = (msg) => api.runtime.sendMessage(msg).catch((e) => ({ ok: false, error: String(e) }));

const MEETING_SITE = /^https:\/\/(meet\.google\.com|([a-z0-9-]+\.)*zoom\.us)\//;

async function tab(cmd) {
  const [t] = await api.tabs.query({ active: true, currentWindow: true });
  if (!t) return null;
  try {
    const r = await api.tabs.sendMessage(t.id, { cmd }, { frameId: 0 });
    if (r) return r;
  } catch (e) { /* no content script in this tab */ }
  // a meeting tab opened before the extension was installed or updated has no working script
  return MEETING_SITE.test(t.url || '') ? { ready: false } : null;
}

async function showTab(cmd = 'status') {
  const r = await tab(cmd);
  const el = $('tabstate');
  $('start').disabled = !r || !r.ready || r.recording || r.starting;
  $('stop').disabled = !r || !r.recording;
  if (!r) { el.textContent = 'Open a Google Meet or Zoom (web) meeting tab to record.'; return; }
  if (!r.ready) { el.textContent = 'Reload the meeting tab once to enable recording.'; return; }
  const c = r.counts || {};
  el.textContent = r.recording
    ? `Recording ${Math.round(r.secs)} s → ${r.local ? 'local file' : 'server'} · ` +
      `audio: ${c.remote || 0} remote, ${c.mic || 0} mic, ${c.webaudio || 0} page`
    : r.starting ? 'Starting…'
      : [r.file && `Saved ${r.file}.`, r.rid && (r.sent ? 'Last recording sent to the server.' : 'Last recording is being sent.')]
        .filter(Boolean).join(' ') || 'Ready.';
  if (r.errors && r.errors.length) el.textContent += '\n' + r.errors.join('\n');
}

let armed = null; // id of the recording whose delete was clicked once
const STATUS = { receiving: 'recording', assembling: 'uploading', queued: 'queued', transcribing: 'transcribing',
                 editing: 'editing the text', edit_failed: 'no text yet',
                 done: 'ready', failed: 'failed', cancelled: 'cancelled' };

async function showList() {
  if (armed) return; // a delete is waiting for its second click
  const st = await bg({ type: 'status' });
  const s = st && st.result || {};
  $('who').textContent = !s.loggedIn ? (s.expired ? 'session expired: log in in settings' : 'not logged in')
    : s.access ? s.user : 'no access to the server: log in again in settings';
  const q = s.queue || {};
  $('queue').textContent = (q.packets ? `· ${q.packets} packets waiting to upload` : '') +
    (q.otherAccount ? ' · some belong to another login' : '');
  const problems = Object.fromEntries((s.errors || []).map((e) => [e.rid, e.error]));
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
    for (const text of [rec.error, problems[rec.id]]) if (text) warn.push({ text, cls: 'err' });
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
    if (rec.status === 'edit_failed') {
      const again = document.createElement('a');
      again.textContent = 'edit again';
      again.onclick = async () => {
        again.onclick = null;
        const a = await bg({ type: 'retry', rid: rec.id });
        if (a.ok) showList(); else again.textContent = a.error;
      };
      actions.append(again);
    }
    const del = document.createElement('a');
    del.textContent = 'delete';
    // asks with a second click: confirm() closes the popup in Firefox
    del.onclick = async () => {
      if (armed !== rec.id) {
        armed = rec.id;
        del.textContent = 'delete with transcript?';
        del.className = 'err';
        setTimeout(() => { if (armed === rec.id) { armed = null; showList(); } }, 5000);
        return;
      }
      del.onclick = null;
      del.textContent = 'deleting…';
      const d = await bg({ type: 'delete', rid: rec.id });
      armed = null;
      if (d.ok) showList(); else del.textContent = d.error;
    };
    actions.append(del);
    tbl.append(tr);
  }
}

async function download(rec, fmt) {
  const r = await bg({ type: 'transcript', rid: rec.id, format: fmt });
  if (!r.ok) { $('queue').textContent = '· ' + r.error; return; }
  const blob = new Blob([r.result], { type: 'text/plain;charset=utf-8' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = `${rec.platform}-${new Date(rec.created * 1000).toISOString().slice(0, 16).replace(/[:T]/g, '-')}.${fmt}`;
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 60000);
}

$('start').onclick = () => showTab('start');
$('stop').onclick = () => showTab('stop');
$('opts').onclick = () => api.runtime.openOptionsPage();
showTab();
showList();
setInterval(showTab, 2000);
setInterval(showList, 10000);
