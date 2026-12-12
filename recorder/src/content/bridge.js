// rt-recorder bridge (content script, isolated world).
// - Record / Stop control on the meeting page itself (and from the popup);
// - joins the hook's 1-s chunks into 10-s packets and hands them to the background, which
//   queues and uploads them to rt-server; without a server login it saves a local .webm.
//
// The page can read and forge window messages, so whatever arrives from the hook is checked,
// and no message from the page can start a recording or reach the server session.
(() => {
  const api = globalThis.browser || globalThis.chrome;
  if (window.top !== window) return; // the top frame owns the recording (see capture.js, "Frames")

  const VERSION = '__VERSION__';            // set by build.sh
  const CHUNKS_PER_PACKET = 10;             // 1-s chunks
  const MAX_PACKET_BYTES = 1024 * 1024;     // the server takes up to 2 MB
  const MAX_PACKETS = 3990;                 // the server takes up to 4000 (about 11 h)
  const STOP_TIMEOUT_MS = 5000;             // the hook did not answer Stop: finish anyway
  const START_TIMEOUT_MS = 10_000;          // no audio data after Record: say so
  const SEND_RETRIES = 5;
  const MAX_SECONDS = 2 * 3600;             // longest recording (the server cuts there too)
  const LIMIT_WARNING = 5 * 60;             // s before the limit: say so
  // the call must look ended for this long before Stop is offered: shorter the surer the sign
  const END_AFTER_MS = { finalScreen: 500, otherPage: 2000, noConnection: 4000 };
  const END_COUNTDOWN_MS = 20_000;          // Stop presses itself after this

  let ready = false;       // the page hook answered
  let starting = false;    // waiting for the server to create the recording
  let loggedIn = null;     // null: not known yet
  let outdated = false;    // the background runs another version than this page
  let counts = null;
  let errors = [];
  // one object per recording, so a new recording never mixes with one that is still finishing
  let cur = null;          // the recording in progress or being stopped
  let last = null;         // the last finished one (for the control and the popup)

  const addError = (text) => { errors.push(String(text).slice(0, 300)); errors = errors.slice(-5); };

  function meeting() {
    const h = location.hostname, p = location.pathname;
    if (h === 'meet.google.com') {
      const m = p.match(/^\/([a-z]{3}-[a-z]{4}-[a-z]{3})(?:$|[/?])/);
      return m ? { platform: 'meet', meetingId: m[1] } : null;
    }
    if (/(^|\.)zoom\.us$/.test(h)) {
      const m = p.match(/\/wc\/(?:join\/)?(\d{9,12})/);
      return m ? { platform: 'zoom', meetingId: m[1] } : null;
    }
    return null;
  }

  // the call itself is synchronous (it must leave the page during pagehide)
  function send(msg) {
    let p;
    try { p = Promise.resolve(api.runtime.sendMessage(msg)); } catch (e) { p = Promise.reject(e); }
    return p.then((r) => r || { ok: false, error: 'no reply' }, (e) => ({ ok: false, error: String(e && e.message || e) }));
  }
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  const toHook = (cmd, session) => window.postMessage({ __rtCmd: cmd, session }, '*');

  function b64(u8) {
    let s = '';
    for (let i = 0; i < u8.length; i += 0x8000) s += String.fromCharCode.apply(null, u8.subarray(i, i + 0x8000));
    return btoa(s);
  }

  // ---------------------------------------------------------------- packets
  // takes the buffered chunks as one packet; null when there is nothing
  function takePacket(rec) {
    if (!rec.buf.length) return null;
    const data = new Uint8Array(rec.bytes);
    let off = 0;
    for (const b of rec.buf) { data.set(new Uint8Array(b), off); off += b.byteLength; }
    rec.buf = []; rec.bytes = 0;
    const p = { seq: rec.packets++, data };
    if (p.seq === 0) rec.head = data; // has the WebM header: needed to save leftovers as a file
    return p;
  }

  // Packets go to the background one after another. One that cannot be queued is retried and
  // then kept in memory, so a hole never goes unnoticed: finished() saves those to a file.
  function flush(rec) {
    const p = takePacket(rec);
    if (!p) return;
    if (rec.local) { rec.kept.push(p.data); return; }
    rec.pending.push(p);
    const settle = () => { rec.pending = rec.pending.filter((x) => x !== p); };
    rec.chain = rec.chain.then(async () => {
      if (rec.gone) return;
      const msg = { type: 'packet', rid: rec.rid, seq: p.seq, data: b64(p.data) };
      for (let i = 0; i < (rec.kept.length ? 1 : SEND_RETRIES); i++) {
        const r = await send(msg);
        if (r.ok) return settle();
        if (r.error === 'recording_gone') {
          rec.gone = true;
          addError('the recording was deleted or closed on the server: stopped');
          if (rec === cur) stop();
          return;
        }
        if (i + 1 < SEND_RETRIES) await sleep(500 * 2 ** i);
      }
      settle();
      rec.kept.push(p.data);
      addError('the extension did not take a packet; it will be saved to a file on Stop');
    });
  }

  // ---------------------------------------------------------------- start / stop
  async function start() {
    if (cur || starting) return;
    if (!ready) { addError('reload the page to enable recording'); render(); return; }
    starting = true;
    errors = [];
    render();
    const m = meeting() || { platform: 'other', meetingId: null };
    const r = await send({ type: 'create', platform: m.platform, meetingId: m.meetingId, page: VERSION });
    starting = false;
    const rec = cur = {
      session: crypto.randomUUID(), meetingId: m.meetingId, rid: r.ok ? r.result.id : null, local: !r.ok, platform: m.platform,
      packets: 0, next: 0, buf: [], bytes: 0, head: null, kept: [], chain: Promise.resolve(), pending: [],
      db: null, secs: 0, running: true, stopping: false, ended: false, gone: false, file: null, left: null, sent: false,
      startedAt: Date.now(), reason: null, calls: null, micMuted: undefined, micSeen: true, handed: false, inCall: false, endedSince: null, stopAt: null, keep: false,
    };
    last = null;
    if (!r.ok) addError(r.error === 'not_logged_in' ? 'not logged in: saving to a local file'
      : 'server: ' + r.error + ' (saving to a local file)');
    toHook('start', rec.session);
    setTimeout(() => {
      if (rec === cur && !rec.next) { addError('no audio data from the page: press Stop and reload the page'); render(); }
    }, START_TIMEOUT_MS);
    render();
  }

  function stop(reason = 'user') {
    const rec = cur;
    if (!rec || rec.stopping) return;
    rec.stopping = true;
    rec.reason = reason;
    toHook('stop', rec.session);
    // the hook answers with state=stopped after its last chunk; finishing happens there
    setTimeout(() => finished(rec), STOP_TIMEOUT_MS);
    render();
  }

  async function finished(rec) {
    if (rec.ended) return;
    rec.ended = true;
    if (cur === rec) cur = null;
    last = rec;
    flush(rec);
    render();
    await rec.chain;
    if (rec.kept.length) saveFile(rec);
    if (rec.rid && !rec.gone) {
      const r = await send({ type: 'finish', rid: rec.rid, chunks: rec.packets, reason: rec.reason, audio: counts });
      rec.handed = r.ok;
      if (!r.ok) addError('finish: ' + r.error); // the background also closes it on its own later
      watchUpload(rec);
    }
    render();
  }

  // shows how the upload goes after Stop
  async function watchUpload(rec) {
    while (last === rec && !rec.sent) {
      const r = await send({ type: 'progress', rid: rec.rid });
      if (r.ok) { rec.left = r.result.left; rec.sent = r.result.sent; loggedIn = r.result.loggedIn; }
      if (r.ok && r.result.error) { addError(r.result.error); rec.gone = true; render(); return; }
      render();
      if (!rec.sent) await sleep(document.hidden ? 30_000 : 5000);
    }
  }

  function saveFile(rec) {
    const parts = rec.local || rec.kept[0] === rec.head ? rec.kept : [rec.head, ...rec.kept];
    const blob = new Blob(parts, { type: 'audio/webm' });
    const name = `rt-${rec.platform}-${new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19)}${rec.local ? '' : '-not-sent'}.webm`;
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob); a.download = name;
    document.documentElement.appendChild(a); a.click();
    setTimeout(() => { URL.revokeObjectURL(a.href); a.remove(); }, 60000);
    rec.file = name;
    rec.kept = [];
  }

  // ---------------------------------------------------------------- page hook messages
  // in Firefox the buffer belongs to the page's realm, so instanceof is false there
  const isBuffer = (v) => Object.prototype.toString.call(v) === '[object ArrayBuffer]';
  const num = (v) => (Number.isFinite(v) ? v : 0);
  const cleanCounts = (c) => (c && typeof c === 'object' ? { remote: num(c.remote), webaudio: num(c.webaudio), mic: num(c.mic) } : counts);

  window.addEventListener('message', (ev) => {
    if (ev.source !== window || !ev.data || typeof ev.data.__rt !== 'string') return;
    const d = ev.data;
    const mine = cur && d.session === cur.session;
    switch (d.__rt) {
      case 'ready':
      case 'status': if (!ready) { ready = true; render(); } break;
      case 'track': counts = cleanCounts(d.counts); break;
      case 'error': addError(`${d.where}: ${d.error}`); break;
      case 'chunk':
        // only the next chunk of this very recording: the WebM stream must stay contiguous
        if (!mine || d.seq !== cur.next || !isBuffer(d.data)) break;
        cur.next++;
        cur.buf.push(d.data); cur.bytes += d.data.byteLength;
        if (cur.buf.length >= CHUNKS_PER_PACKET || cur.bytes >= MAX_PACKET_BYTES) flush(cur);
        if (cur.packets >= MAX_PACKETS && !cur.stopping) { addError('the longest possible recording is reached: stopped'); stop('limit'); }
        break;
      case 'level':
        if (!mine) break;
        cur.db = num(d.db); cur.secs = num(d.secs); cur.running = d.running !== false; cur.calls = num(d.calls); cur.micMuted = d.micMuted; cur.micSeen = d.micSeen !== false;
        checkLimit(); checkCallEnd();
        counts = cleanCounts(d.counts); render(); break;
      case 'state':
        if (!mine) break;
        counts = cleanCounts(d.counts);
        if (d.state === 'stopped') finished(cur);
        break;
    }
  });

  // ---------------------------------------------------------------- time limit, end of the call
  const elapsed = (rec) => (Date.now() - rec.startedAt) / 1000;

  function checkLimit() {
    if (cur && !cur.stopping && elapsed(cur) >= MAX_SECONDS) {
      addError(`recordings are limited to ${MAX_SECONDS / 3600} hours: stopped`);
      stop('limit');
    }
  }

  // Meet's Leave button is the Material icon "call_end" in every interface language
  const inCallUi = () => [document, window.documentPictureInPicture?.window?.document].filter(Boolean)
    .flatMap((d) => [...d.querySelectorAll('i, span[class*="material"], span[class*="symbols"]')])
    .some((e) => e.textContent.trim() === 'call_end');

  const FINAL = new RegExp([
    "you('ve| have)? left the (meeting|call)", "you('ve| have) been removed from the meeting", '(call|meeting) has (been )?ended',
    'return to home screen',
    'ви (вийшли|залишили|покинули)[^.]{0,20}(зустріч|виклик|нарад)', '(зустріч|виклик|нарад[ау]) (завершен|завершил|закінчен|закінчил)', 'на головний екран',
    'вы (вышли|покинули)[^.]{0,20}(встреч|звон|конференц)', '(встреча|звонок|конференция) заверш(ен|ён|ил)', 'на главный экран',
  ].join('|'), 'i');

  function zoomToolbar() {
    const docs = [document];
    for (const f of document.querySelectorAll('iframe')) { try { if (f.contentDocument) docs.push(f.contentDocument); } catch (e) { /* cross-origin */ } }
    return docs.some((d) => d.querySelector('.join-audio-container__btn'));
  }

  // the screen Meet / Zoom show after the call (Zoom's client lives in a same-origin iframe)
  function finalScreen() {
    const docs = [document];
    for (const f of document.querySelectorAll('iframe')) { try { if (f.contentDocument) docs.push(f.contentDocument); } catch (e) { /* cross-origin */ } }
    return docs.some((doc) => [...doc.querySelectorAll('h1, h2, [role="heading"], button')]
      .some((e) => !ui?.contains(e) && !banner?.contains(e) && FINAL.test(e.textContent.slice(0, 200).replace('’', "'"))));
  }

  // The sign (a key of END_AFTER_MS) that the meeting this recording started in is over, or null. Deliberately needs a positive sign:
  // a recording that runs too long is a smaller harm than one cut in the middle of a call.
  function callLooksEnded(rec) {
    const now = meeting();
    if (rec.meetingId && (!now || now.meetingId !== rec.meetingId)) return 'otherPage'; // went on to another page
    if (inCallUi()) { rec.inCall = true; return null; }
    if (rec.calls > 0) rec.inCall = true;
    if (finalScreen()) return 'finalScreen';
    if (rec.platform === 'zoom' && zoomToolbar()) return null; // reconnecting, or the user left only the audio
    return rec.inCall && rec.calls === 0 && navigator.onLine ? 'noConnection' : null; // every connection was closed
  }

  function checkCallEnd() {
    const rec = cur;
    if (!rec || rec.stopping) return;
    const sign = callLooksEnded(rec);
    if (!sign) { // in the call, or back in it
      rec.endedSince = rec.stopAt = null; rec.keep = false;
    } else if (!rec.endedSince) rec.endedSince = Date.now();
    else if (!rec.stopAt && !rec.keep && Date.now() - rec.endedSince >= END_AFTER_MS[sign]) rec.stopAt = Date.now() + END_COUNTDOWN_MS;
    else if (rec.stopAt && Date.now() >= rec.stopAt) stop('call_end');
    renderBanner();
  }

  // Stop in plain sight on the screen after the call; without an answer it presses itself
  let banner = null;
  function renderBanner() {
    const rec = cur;
    const show = rec && !rec.stopping && rec.stopAt;
    if (!show) { if (banner) { banner.remove(); banner = null; } return; }
    if (!banner) {
      banner = document.createElement('div');
      banner.setAttribute('data-rt-ended', '');
      banner.setAttribute('role', 'alertdialog');
      banner.style.cssText = 'position:fixed;top:24px;left:50%;transform:translateX(-50%);z-index:2147483647;' +
        'background:#202124;color:#fff;font:15px/1.4 system-ui,sans-serif;padding:18px 22px;border-radius:12px;' +
        'box-shadow:0 6px 24px rgba(0,0,0,.45);text-align:center;min-width:320px';
      const text = document.createElement('div');
      text.style.cssText = 'margin-bottom:14px;white-space:pre-line';
      const button = (label, bg, fn) => {
        const b = document.createElement('button');
        b.textContent = label;
        b.style.cssText = `all:unset;cursor:pointer;margin:0 5px;padding:9px 18px;border-radius:18px;font-weight:600;background:${bg}`;
        b.addEventListener('click', (e) => { if (e.isTrusted) fn(); });
        return b;
      };
      banner.append(text, button('■ Stop recording', '#d93025', () => stop('call_end')),
        button('Keep recording', '#5f6368', () => { if (cur) { cur.keep = true; cur.stopAt = null; renderBanner(); render(); } }));
      (document.body || document.documentElement).appendChild(banner);
    }
    const left = Math.max(0, Math.ceil((rec.stopAt - Date.now()) / 1000));
    banner.firstChild.textContent = `The call has ended, the recording is still running.\nIt stops by itself in ${left} s.`;
    if (!banner.isConnected) (document.body || document.documentElement).appendChild(banner);
  }

  // ---------------------------------------------------------------- on-page control
  let ui = null, btn = null, info = null;
  function mountUi() {
    const want = !!meeting() || !!cur;
    if (!want) { if (ui) ui.remove(); return; }
    if (!ui) {
      ui = document.createElement('div');
      ui.setAttribute('data-rt-recorder', '');
      ui.style.cssText = 'position:fixed;left:12px;bottom:84px;z-index:2147483647;display:flex;align-items:center;gap:8px;' +
        'background:rgba(32,33,36,.92);color:#fff;font:13px/1.3 system-ui,sans-serif;padding:6px 8px;border-radius:18px;' +
        'box-shadow:0 2px 6px rgba(0,0,0,.4);user-select:none';
      btn = document.createElement('button');
      btn.style.cssText = 'all:unset;cursor:pointer;padding:4px 12px;border-radius:14px;font-weight:600;';
      // isTrusted: only a real click counts, the page cannot press Record by script
      btn.addEventListener('click', (e) => { if (e.isTrusted) { if (cur) stop('user'); else start(); } });
      info = document.createElement('span');
      info.style.cssText = 'opacity:.85;white-space:nowrap';
      ui.append(btn, info);
    }
    if (!ui.isConnected) { // first time, or the single-page app replaced its body
      (document.body || document.documentElement).appendChild(ui);
      refreshLogin();
      render();
    }
  }

  function idleText() {
    if (!ready) return 'reload the page to enable';
    if (outdated) return 'the extension was updated: press Reload on the extensions page';
    if (!last) return loggedIn === false ? 'not logged in: will save to a file' : '';
    const file = last.file ? `saved ${last.file}` : '';
    if (!last.next) return 'nothing was recorded';
    if (last.local) return file;
    if (last.gone) return 'not sent: see the tooltip';
    const up = last.sent ? 'sent to server'
      : loggedIn === false ? 'waiting: log in to send' : last.left ? `uploading, ${last.left} left` : 'uploading…';
    return file ? `${up} · ${file}` : up;
  }

  function render() {
    if (!ui) return;
    if (cur) {
      btn.textContent = cur.stopping ? '…' : '■ Stop';
      btn.style.background = '#d93025';
      const t = Math.floor(elapsed(cur)), m = Math.floor(t / 60), s = String(t % 60).padStart(2, '0');
      const c = counts || {};
      info.textContent = `● REC ${m}:${s} · ${cur.local ? 'local file' : 'server'}` +
        (elapsed(cur) > MAX_SECONDS - LIMIT_WARNING ? ` · stops in ${Math.max(0, Math.ceil((MAX_SECONDS - elapsed(cur)) / 60))} min (limit)` :
        !cur.running ? ' · click the page to allow audio' : c.remote || c.webaudio ? '' : ' · no remote audio yet') +
        (cur.micMuted ? (cur.micSeen ? ' · mic off' : ' · mic off (cannot see the mute button)')
          : cur.micMuted === false && !cur.micSeen && c.mic ? ' · cannot see mute: your mic is recorded' : cur.micMuted === null && c.mic ? ' · cannot see mute: your mic is always recorded' : '');
    } else {
      btn.textContent = starting ? '…' : '● Record';
      btn.style.background = '#1a73e8';
      info.textContent = idleText();
    }
    ui.title = errors.join('\n');
  }

  async function refreshLogin() {
    const r = await send({ type: 'progress' });
    if (!r.ok) return;
    loggedIn = r.result.loggedIn;
    // Firefox reads this file from the folder anew, but keeps running the old background
    outdated = r.result.version !== VERSION;
    render();
  }
  document.addEventListener('visibilitychange', () => { if (!document.hidden && ui && ui.isConnected) refreshLogin(); });

  // the meeting page is a single-page app: the meeting URL appears after the lobby
  setInterval(() => { if (!ready) toHook('status'); mountUi(); checkLimit(); checkCallEnd(); if (cur) render(); }, 1000);
  toHook('status'); // the hook's own "ready" may have been posted before this script listened

  // ---------------------------------------------------------------- popup and background commands
  api.runtime.onMessage.addListener((msg, _sender, reply) => {
    if (!msg || !msg.cmd) return;
    if (msg.cmd === 'start') start();
    if (msg.cmd === 'stop') stop();
    const r = cur || last;
    reply({
      ready, recording: !!cur, starting, rid: r && r.rid, local: !!r && r.local, counts,
      lastDb: r && r.db, secs: r ? r.secs : 0, errors, file: r && r.file, sent: !!r && r.sent, left: r && r.left,
      host: location.hostname, meeting: meeting(),
    });
  });

  // ---------------------------------------------------------------- closing the tab
  window.addEventListener('beforeunload', (e) => {
    // a local recording lives only in this page: ask before it is lost
    if (cur && cur.local && cur.next) { e.preventDefault(); e.returnValue = ''; }
  });

  window.addEventListener('pagehide', () => {
    // also one that was stopped a moment ago and is still handing over its last packets
    const rec = cur || (last && last.rid && !last.handed && !last.gone ? last : null);
    if (!rec) return;
    toHook('stop', rec.session);
    if (rec.local) { flush(rec); rec.ended = true; cur = null; last = rec; if (rec.kept.length) saveFile(rec); return; }
    // No reply will be read here, so everything goes out now, in one message: the packets
    // still on their way (repeating one is harmless), the rest, and the finish.
    rec.ended = true; cur = null; last = rec;
    const tail = [...rec.pending, takePacket(rec)].filter(Boolean).map((p) => ({ seq: p.seq, data: b64(p.data) }));
    send({ type: 'finish', rid: rec.rid, chunks: rec.packets, reason: rec.reason || 'tab_closed', audio: counts, tail });
  });
})();
