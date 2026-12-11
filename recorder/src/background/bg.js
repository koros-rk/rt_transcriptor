// rt-recorder background (Chrome: service worker; Firefox: background script).
//
// - session with rt-server: access token (30 min) + refresh token (30 days, rotated); the
//   password is never stored (options page logs in and hands over the tokens);
// - upload queue in IndexedDB: packets survive network loss, a browser restart and the
//   service worker being stopped; they are sent in order and deleted once the server has them;
// - finish is sent when every packet of a recording has been uploaded.
const api = globalThis.browser || globalThis.chrome;

// ---------------------------------------------------------------- storage helpers
const store = {
  get: (k) => api.storage.local.get(k),
  set: (o) => api.storage.local.set(o),
};

function idb() {
  return new Promise((resolve, reject) => {
    const r = indexedDB.open('rt-recorder', 1);
    r.onupgradeneeded = () => {
      const db = r.result;
      db.createObjectStore('packets', { keyPath: ['rid', 'seq'] });
      db.createObjectStore('finishes', { keyPath: 'rid' });
    };
    r.onsuccess = () => resolve(r.result);
    r.onerror = () => reject(r.error);
  });
}

async function tx(storeName, mode, fn) {
  const db = await idb();
  return new Promise((resolve, reject) => {
    const t = db.transaction(storeName, mode);
    const s = t.objectStore(storeName);
    let out;
    Promise.resolve(fn(s)).then((v) => { out = v; });
    t.oncomplete = () => { db.close(); resolve(out); };
    t.onerror = () => { db.close(); reject(t.error); };
  });
}

const reqP = (r) => new Promise((res, rej) => { r.onsuccess = () => res(r.result); r.onerror = () => rej(r.error); });

// ---------------------------------------------------------------- server session
async function settings() {
  const s = await store.get(['server', 'user', 'access', 'accessExp', 'refresh']);
  return s;
}

async function token(force = false) {
  const s = await settings();
  if (!s.server || !s.refresh) throw new Error('not_logged_in');
  if (!force && s.access && s.accessExp > Date.now() + 60_000) return { server: s.server, token: s.access };
  const r = await fetch(s.server + '/auth/refresh', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ refresh_token: s.refresh }),
  });
  if (r.status === 401) { await store.set({ access: null, refresh: null, loggedOut: true }); throw new Error('not_logged_in'); }
  if (!r.ok) throw new Error('server_' + r.status);
  const t = await r.json();
  await store.set({ access: t.access_token, accessExp: Date.now() + t.expires_in * 1000, refresh: t.refresh_token, loggedOut: false });
  return { server: s.server, token: t.access_token };
}

async function call(method, path, body, raw) {
  for (let attempt = 0; attempt < 2; attempt++) {
    const { server, token: tok } = await token(attempt > 0);
    const headers = { Authorization: 'Bearer ' + tok };
    let payload;
    if (raw) { payload = raw; headers['Content-Type'] = 'application/octet-stream'; }
    else if (body !== undefined) { payload = JSON.stringify(body); headers['Content-Type'] = 'application/json'; }
    const r = await fetch(server + path, { method, headers, body: payload });
    if (r.status === 401 && attempt === 0) continue; // access token expired early: refresh once
    if (!r.ok) {
      const e = new Error((await r.text().catch(() => '')).slice(0, 300) || 'HTTP ' + r.status);
      e.status = r.status;
      throw e;
    }
    return r.status === 204 ? null : (r.headers.get('content-type') || '').includes('json') ? r.json() : r.text();
  }
  throw new Error('not_logged_in');
}

// ---------------------------------------------------------------- upload queue
let pumping = false;
const state = {}; // rid -> {queued, sent, finished, error}

async function pump() {
  if (pumping) return;
  pumping = true;
  try {
    for (;;) {
      const next = await tx('packets', 'readonly', (s) => reqP(s.openCursor()).then((c) => c && c.value));
      if (!next) break;
      try {
        await call('PUT', `/recordings/${next.rid}/chunks/${next.seq}`, undefined, next.data);
      } catch (e) {
        if (e.status && e.status >= 400 && e.status < 500 && e.status !== 401 && e.status !== 429) {
          // the server refuses this packet for good (recording deleted, too large): drop it
          note(next.rid, { error: e.message });
        } else {
          note(next.rid, { error: 'offline, will retry' });
          break; // network or server down: retry later (alarm)
        }
      }
      await tx('packets', 'readwrite', (s) => s.delete([next.rid, next.seq]));
      note(next.rid, { sent: (state[next.rid]?.sent || 0) + 1, error: null });
    }
    // finishes whose packets are all uploaded
    const fins = await tx('finishes', 'readonly', (s) => reqP(s.getAll()));
    for (const f of fins) {
      const left = await tx('packets', 'readonly', (s) =>
        reqP(s.count(IDBKeyRange.bound([f.rid, 0], [f.rid, Infinity]))));
      if (left) continue;
      try {
        await call('POST', `/recordings/${f.rid}/finish`, { chunks: f.chunks });
        await tx('finishes', 'readwrite', (s) => s.delete(f.rid));
        note(f.rid, { finished: true });
      } catch (e) {
        if (e.status === 409 || e.status === 404) await tx('finishes', 'readwrite', (s) => s.delete(f.rid));
        else break;
      }
    }
  } catch (e) {
    // not logged in / no server: keep everything queued
  } finally {
    pumping = false;
  }
}

function note(rid, patch) {
  state[rid] = { ...(state[rid] || {}), ...patch };
}

async function pending() {
  const n = await tx('packets', 'readonly', (s) => reqP(s.count()));
  const f = await tx('finishes', 'readonly', (s) => reqP(s.count()));
  return { packets: n, finishes: f };
}

// ---------------------------------------------------------------- messages
async function handle(msg) {
  switch (msg.type) {
    case 'login': {
      const server = msg.server.replace(/\/+$/, '');
      const r = await fetch(server + '/auth/login', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ user: msg.user, password: msg.password }),
      });
      if (!r.ok) throw new Error((await r.json().catch(() => ({}))).detail || 'HTTP ' + r.status);
      const t = await r.json();
      await store.set({ server, user: t.user, access: t.access_token, accessExp: Date.now() + t.expires_in * 1000,
                        refresh: t.refresh_token, loggedOut: false });
      pump();
      return { user: t.user };
    }
    case 'logout': {
      try { await call('POST', '/auth/logout'); } catch (e) {}
      await store.set({ access: null, refresh: null });
      return { ok: true };
    }
    case 'status': {
      const s = await settings();
      return { server: s.server || null, user: s.user || null, loggedIn: !!s.refresh, queue: await pending() };
    }
    case 'create': {
      const rec = await call('POST', '/recordings', {
        platform: msg.platform, meeting_id: msg.meetingId || null,
        client: { browser: navigator.userAgent.includes('Firefox') ? 'firefox' : 'chrome',
                  version: api.runtime.getManifest().version },
      });
      state[rec.id] = { queued: 0, sent: 0 };
      return { id: rec.id };
    }
    case 'packet': {
      const bin = Uint8Array.from(atob(msg.data), (c) => c.charCodeAt(0));
      await tx('packets', 'readwrite', (s) => s.put({ rid: msg.rid, seq: msg.seq, data: bin.buffer }));
      note(msg.rid, { queued: msg.seq + 1 });
      pump();
      return { ok: true };
    }
    case 'finish': {
      await tx('finishes', 'readwrite', (s) => s.put({ rid: msg.rid, chunks: msg.chunks }));
      pump();
      return { ok: true };
    }
    case 'progress':
      return { ...(state[msg.rid] || {}), queue: await pending() };
    case 'recordings':
      return call('GET', '/recordings?limit=' + (msg.limit || 10));
    case 'transcript':
      return call('GET', `/recordings/${msg.rid}/transcript?format=${msg.format || 'md'}`);
    case 'delete':
      return call('DELETE', `/recordings/${msg.rid}`);
  }
  throw new Error('unknown message ' + msg.type);
}

api.runtime.onMessage.addListener((msg, _sender, reply) => {
  handle(msg).then((r) => reply({ ok: true, result: r }), (e) => reply({ ok: false, error: String(e.message || e) }));
  return true; // async reply
});

// retry the queue every 30 s (also wakes a stopped service worker)
if (api.alarms) {
  api.alarms.create('rt-pump', { periodInMinutes: 0.5 });
  api.alarms.onAlarm.addListener((a) => { if (a.name === 'rt-pump') pump(); });
}
pump();
