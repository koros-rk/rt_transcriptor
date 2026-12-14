// rt-recorder background (Chrome: service worker; Firefox: background script).
//
// - session with rt-server: access token (30 min) + refresh token (30 days, rotated); the
//   password is never stored (options page logs in and hands over the tokens);
// - upload queue in IndexedDB: packets survive network loss, a browser restart and the
//   service worker being stopped; they are sent in order and deleted once the server has them;
// - finish is sent when every packet of a recording has been uploaded. A recording whose tab
//   disappeared without a finish (crash, browser closed) is finished from here.
//
// The browser may stop this script at any idle moment, so everything that matters is in
// IndexedDB / storage.local, never only in a variable.
const api = globalThis.browser || globalThis.chrome;

const FETCH_TIMEOUT = 60_000;
const VERSION = '__VERSION__';            // set by build.sh
const ORPHAN_AFTER = 90_000;              // no packet for this long: check that the tab still records
const FORGET_AFTER = 14 * 24 * 3600_000;  // never uploaded (e.g. another account): drop, as the server would

// ---------------------------------------------------------------- storage helpers
const store = {
  get: (k) => api.storage.local.get(k),
  set: (o) => api.storage.local.set(o),
};
// Chrome: keep the tokens away from content scripts (Firefox has no such switch)
if (api.storage.local.setAccessLevel) {
  Promise.resolve(api.storage.local.setAccessLevel({ accessLevel: 'TRUSTED_CONTEXTS' })).catch(() => {});
}

// packets   {rid, seq, data}
// finishes  {rid, chunks}
// recs      {rid, server, user, tabId, next, at, sent, error}: every recording not yet finished
//           on the server, and the recently finished ones (done: true)
function idb() {
  return new Promise((resolve, reject) => {
    const r = indexedDB.open('rt-recorder', 2);
    r.onupgradeneeded = () => {
      const db = r.result;
      // version 1 (0.1.0, never released) did not note whose recording a packet belongs to
      for (const name of [...db.objectStoreNames]) db.deleteObjectStore(name);
      db.createObjectStore('packets', { keyPath: ['rid', 'seq'] });
      db.createObjectStore('finishes', { keyPath: 'rid' });
      db.createObjectStore('recs', { keyPath: 'rid' });
    };
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
}

// Runs fn(store, ...) in one transaction and resolves with its result after the commit. fn may
// await only requests of this transaction. Any failure rolls everything back and rejects.
async function tx(names, mode, fn) {
  const db = await idb();
  try {
    return await new Promise((resolve, reject) => {
      const list = [].concat(names);
      const t = db.transaction(list, mode);
      let out, failed = null;
      t.oncomplete = () => resolve(out);
      t.onabort = () => reject(failed || t.error || new Error('storage transaction aborted'));
      (async () => fn(...list.map((n) => t.objectStore(n))))().then((v) => { out = v; }, (e) => {
        failed = e;
        try { t.abort(); } catch (x) { reject(e); }
      });
    });
  } finally {
    db.close();
  }
}

const reqP = (r) => new Promise((res, rej) => { r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error); });
const packetsOf = (rid) => IDBKeyRange.bound([rid, 0], [rid, Infinity]);

const getRec = (rid) => tx('recs', 'readonly', (s) => reqP(s.get(rid)));
// forget the queue of a recording the server no longer takes; keep a note for the control
const dropRec = (rid, error) => tx(['packets', 'finishes', 'recs'], 'readwrite', async (p, f, s) => {
  p.delete(packetsOf(rid));
  f.delete(rid);
  const r = await reqP(s.get(rid));
  if (r) s.put({ ...r, done: true, at: Date.now(), error });
});

// ---------------------------------------------------------------- server session
const settings = () => store.get(['server', 'user', 'access', 'accessExp', 'refresh', 'loggedOut']);

// Refresh tokens are single-use, and the server answers a reused one by revoking every session
// of the user. So everything that reads-then-writes the tokens runs here, one at a time.
let authChain = Promise.resolve();
function authLock(fn) {
  const p = authChain.then(fn);
  authChain = p.catch(() => {});
  return p;
}

function request(url, opts = {}) {
  return fetch(url, { credentials: 'omit', cache: 'no-store', ...opts, signal: AbortSignal.timeout(FETCH_TIMEOUT) });
}
const postJson = (url, body) => request(url, {
  method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
});

const tokensOf = (t) => ({ access: t.access_token, accessExp: Date.now() + t.expires_in * 1000, refresh: t.refresh_token, loggedOut: false });

// a usable access token; `rejected` is one the server has just refused
function token(rejected = null) {
  return authLock(async () => {
    const s = await settings();
    if (!s.server || !s.refresh) throw new Error('not_logged_in');
    if (s.access && s.access !== rejected && s.accessExp > Date.now() + 60_000) return { ...s, token: s.access };
    const r = await postJson(s.server + '/auth/refresh', { refresh_token: s.refresh });
    if (r.status === 401) {
      await store.set({ access: null, refresh: null, loggedOut: true });
      throw new Error('not_logged_in');
    }
    if (!r.ok) throw new Error('server_' + r.status);
    const t = await r.json();
    await store.set(tokensOf(t));
    return { ...s, token: t.access_token };
  });
}

// `account`: only send this to the server and user it belongs to
async function call(method, path, { body, raw, account } = {}) {
  let rejected = null;
  for (let attempt = 0; attempt < 2; attempt++) {
    const s = await token(rejected);
    if (account && (account.server !== s.server || account.user !== s.user)) throw new Error('other_account');
    const headers = { Authorization: 'Bearer ' + s.token };
    let payload;
    if (raw) { payload = raw; headers['Content-Type'] = 'application/octet-stream'; }
    else if (body !== undefined) { payload = JSON.stringify(body); headers['Content-Type'] = 'application/json'; }
    const r = await request(s.server + path, { method, headers, body: payload });
    if (r.status === 401 && attempt === 0) { rejected = s.token; continue; } // expired early: refresh once
    if (!r.ok) {
      const text = await r.text().catch(() => '');
      let detail = null;
      try { detail = JSON.parse(text).detail; } catch (e) { /* not from rt-server */ }
      const e = new Error(typeof detail === 'string' ? detail.slice(0, 300) : 'HTTP ' + r.status);
      e.status = r.status;
      // rt-server itself answered (a proxy's or captive portal's 404 says nothing about the recording)
      e.fromServer = detail !== null && detail !== undefined && detail !== 'Not Found';
      throw e;
    }
    return r.status === 204 ? null : (r.headers.get('content-type') || '').includes('json') ? r.json() : r.text();
  }
  throw new Error('not_logged_in');
}

// ---------------------------------------------------------------- upload queue
let pumping = null;
let pumpAgain = false;

// one pump at a time; a call during a run makes it look once more before it ends
function pump() {
  if (pumping) { pumpAgain = true; return pumping; }
  pumping = (async () => {
    do {
      pumpAgain = false;
      try { await pumpOnce(); } catch (e) { /* offline or not logged in: everything stays queued, the alarm retries */ }
    } while (pumpAgain);
  })().finally(() => { pumping = null; });
  return pumping;
}

const gone = (e) => e.fromServer && (e.status === 404 || e.status === 409);

async function pumpOnce() {
  const s = await settings();
  if (!s.server || !s.refresh) return;
  const recs = (await tx('recs', 'readonly', (r) => reqP(r.getAll())))
    .filter((r) => !r.done && r.server === s.server && r.user === s.user)
    .sort((a, b) => a.created - b.created);
  for (const rec of recs) {
    try { await uploadRec(rec); } catch (e) {
      if (!e.status) throw e; // offline / not logged in: no use trying the others
    }
  }
}

// throws when the upload has to be retried later
async function uploadRec(rec) {
  const { rid } = rec;
  const path = `/recordings/${rid}`;
  for (;;) {
    const next = await tx('packets', 'readonly', async (p) => (await reqP(p.openCursor(packetsOf(rid))))?.value);
    if (!next) break;
    let lost = null;
    try {
      await call('PUT', `${path}/chunks/${next.seq}`, { raw: next.data, account: rec });
    } catch (e) {
      if (gone(e)) return dropRec(rid, 'the server no longer takes this recording: ' + e.message);
      if (!(e.fromServer && (e.status === 413 || e.status === 422))) throw e;
      lost = `packet ${next.seq} was refused: ${e.message}`; // it will never be accepted
    }
    await tx(['packets', 'recs'], 'readwrite', async (p, s) => {
      p.delete([rid, next.seq]);
      const r = await reqP(s.get(rid));
      if (r) s.put({ ...r, sent: r.sent + 1, error: lost || r.error });
    });
  }
  const fin = await tx('finishes', 'readonly', (f) => reqP(f.get(rid)));
  if (!fin) return;
  try {
    if (fin.chunks > 0) await call('POST', `${path}/finish`, { body: { chunks: fin.chunks, reason: fin.reason || null, audio: fin.audio || null }, account: rec });
    else await call('DELETE', path, { account: rec }); // stopped before any audio: nothing to assemble
  } catch (e) {
    // gone: deleted, or already finished by an earlier try whose answer was lost
    if (!gone(e) && !(e.fromServer && e.status === 422)) throw e;
  }
  await tx(['finishes', 'recs'], 'readwrite', async (f, s) => {
    f.delete(rid);
    const r = await reqP(s.get(rid));
    if (r) s.put({ ...r, done: true, at: Date.now() });
  });
}

// queue a finish for recordings whose page is gone, and forget very old entries
async function sweep() {
  const now = Date.now();
  const recs = await tx('recs', 'readonly', (s) => reqP(s.getAll()));
  const fins = new Set(await tx('finishes', 'readonly', (s) => reqP(s.getAllKeys())));
  for (const r of recs) {
    if (now - r.at > (r.done ? 24 * 3600_000 : FORGET_AFTER)) {
      await tx(['packets', 'finishes', 'recs'], 'readwrite', (p, f, s) => { p.delete(packetsOf(r.rid)); f.delete(r.rid); s.delete(r.rid); });
    } else if (!r.done && !fins.has(r.rid) && now - r.at > ORPHAN_AFTER && !(await stillRecording(r))) {
      await tx(['finishes', 'recs'], 'readwrite', async (f, s) => {
        const cur = await reqP(s.get(r.rid));
        if (cur && !cur.done && cur.at === r.at) f.put({ rid: r.rid, chunks: cur.next, reason: 'tab_closed' });
      });
    }
  }
}

async function stillRecording(rec) {
  if (rec.tabId === null) return false;
  try {
    const slow = new Promise((res) => setTimeout(() => res('slow'), 5000));
    const r = await Promise.race([api.tabs.sendMessage(rec.tabId, { cmd: 'status' }, { frameId: 0 }), slow]);
    return r === 'slow' || (!!r && r.recording && r.rid === rec.rid);
  } catch (e) {
    return false; // no such tab, or another page in it
  }
}

// ---------------------------------------------------------------- messages
const validRid = (rid) => { if (!/^[0-9a-f]{32}$/.test(rid)) throw new Error('bad recording id'); return rid; };
const validSeq = (n) => { if (!Number.isInteger(n) || n < 0) throw new Error('bad packet number'); return n; };

const REASONS = ['user', 'call_end', 'limit', 'tab_closed'];
const sources = (a) => (a ? Object.fromEntries(['remote', 'mic', 'webaudio'].map((k) => [k, Math.max(0, Math.min(10000, Math.trunc(a[k]) || 0))])) : null);
function savePackets(rid, list, chunks, reason, audio) {
  const packets = list.map((p) => ({
    rid, seq: validSeq(p.seq), data: Uint8Array.from(atob(p.data), (c) => c.charCodeAt(0)).buffer,
  }));
  return tx(['packets', 'finishes', 'recs'], 'readwrite', async (ps, fs, s) => {
    const r = await reqP(s.get(rid));
    if (!r || r.done) throw new Error('recording_gone');
    for (const p of packets) ps.put(p);
    const next = Math.max(r.next, ...packets.map((p) => p.seq + 1));
    s.put({ ...r, next, at: Date.now() });
    if (chunks !== undefined) fs.put({ rid, chunks: Math.max(validSeq(chunks), next), reason: REASONS.includes(reason) ? reason : null, audio: sources(audio) });
  });
}

async function handle(msg, sender) {
  switch (msg.type) {
    // ---- from the meeting page's content script (and the extension's own pages)
    case 'create': {
      const { server, user } = await settings();
      const account = { server, user };
      const rec = await call('POST', '/recordings', { account, body: {
        platform: msg.platform, meeting_id: msg.meetingId || null,
        client: { browser: navigator.userAgent.includes('Firefox') ? 'firefox' : 'chrome',
                  version: VERSION, page: /^[\d.]{1,12}$/.test(msg.page) ? msg.page : undefined },
      } });
      const now = Date.now();
      const tabId = sender && sender.tab ? sender.tab.id : null;
      await tx('recs', 'readwrite', (s) => reqP(s.put({
        rid: validRid(rec.id), ...account, tabId, next: 0, sent: 0, created: now, at: now, error: null, done: false })));
      return { id: rec.id };
    }
    case 'packet':
      await savePackets(validRid(msg.rid), [msg]);
      pump();
      return { ok: true };
    case 'finish':
      await savePackets(validRid(msg.rid), msg.tail || [], msg.chunks, msg.reason, msg.audio);
      pump();
      return { ok: true };
    case 'progress': {
      const s = await settings();
      const out = { loggedIn: !!(s.server && s.refresh), version: VERSION };
      if (!msg.rid) return out;
      const r = await getRec(validRid(msg.rid));
      const left = await tx('packets', 'readonly', (p) => reqP(p.count(packetsOf(msg.rid))));
      return { ...out, left, sent: !r || r.done, error: r ? r.error : null };
    }
    // ---- from the extension's own pages only
    case 'login': {
      const server = new URL(msg.server).origin;
      return authLock(async () => {
        const r = await postJson(server + '/auth/login', { user: msg.user, password: msg.password });
        if (!r.ok) {
          const detail = (await r.json().catch(() => ({}))).detail;
          throw new Error(typeof detail === 'string' ? detail : 'HTTP ' + r.status);
        }
        const t = await r.json();
        await store.set({ server, user: t.user, ...tokensOf(t) });
        return { user: t.user };
      }).then((out) => { pump(); return out; });
    }
    case 'logout':
      return authLock(async () => {
        const s = await settings();
        await store.set({ access: null, accessExp: 0, refresh: null, loggedOut: false });
        if (!s.server || !s.refresh) return { ok: true };
        try { // best effort: end the session on the server too
          let access = s.access;
          if (!access || s.accessExp < Date.now() + 5000) {
            const r = await postJson(s.server + '/auth/refresh', { refresh_token: s.refresh });
            access = r.ok ? (await r.json()).access_token : null;
          }
          if (access) await request(s.server + '/auth/logout', { method: 'POST', headers: { Authorization: 'Bearer ' + access } });
        } catch (e) { /* offline */ }
        return { ok: true };
      });
    case 'status': {
      const s = await settings();
      let access = true;
      if (s.server) access = await api.permissions.contains({ origins: [originPattern(s.server)] }).catch(() => true);
      const packets = await tx('packets', 'readonly', (p) => reqP(p.count()));
      const recs = await tx('recs', 'readonly', (r) => reqP(r.getAll()));
      return {
        server: s.server || null, user: s.user || null, loggedIn: !!(s.server && s.refresh), expired: !!s.loggedOut, access,
        queue: { packets, otherAccount: recs.some((r) => !r.done && (r.server !== s.server || r.user !== s.user)) },
        errors: recs.filter((r) => r.error).map((r) => ({ rid: r.rid, error: r.error })),
      };
    }
    case 'recordings':
      return call('GET', '/recordings?limit=' + (Number(msg.limit) || 10));
    case 'transcript':
      return call('GET', `/recordings/${validRid(msg.rid)}/transcript?format=${encodeURIComponent(msg.format || 'md')}`);
    case 'retry':
      return call('POST', `/recordings/${validRid(msg.rid)}/retry`);
    case 'delete': {
      const out = await call('DELETE', `/recordings/${validRid(msg.rid)}`);
      await dropRec(msg.rid, 'the recording was deleted');
      return out;
    }
  }
  throw new Error('unknown message');
}

// match patterns take no port (Firefox refuses them); without one they cover every port
const originPattern = (server) => { const u = new URL(server); return `${u.protocol}//${u.hostname}/*`; };

// a meeting page's renderer must not reach the account, transcripts or deletion
const FROM_PAGE = ['create', 'packet', 'finish', 'progress'];
const ownPage = (sender) => (sender.url || '').startsWith(api.runtime.getURL(''));

api.runtime.onMessage.addListener((msg, sender, reply) => {
  if (!msg || !msg.type) return;
  if (!FROM_PAGE.includes(msg.type) && !ownPage(sender)) { reply({ ok: false, error: 'not allowed' }); return; }
  handle(msg, sender).then((r) => reply({ ok: true, result: r }), (e) => reply({ ok: false, error: String(e && e.message || e) }));
  return true; // async reply
});

// every 30 s: retry the queue and look for abandoned recordings (also wakes a stopped worker)
const tick = () => sweep().catch(() => {}).then(pump);
api.alarms.get('rt-pump').then((a) => a || api.alarms.create('rt-pump', { periodInMinutes: 0.5 }));
api.alarms.onAlarm.addListener((a) => { if (a.name === 'rt-pump') tick(); });
tick();
