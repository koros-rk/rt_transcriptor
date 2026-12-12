const api = globalThis.browser || globalThis.chrome;
const $ = (id) => document.getElementById(id);
const say = (text, cls) => { $('msg').textContent = text; $('msg').className = cls || ''; };
const bg = (msg) => api.runtime.sendMessage(msg).catch((e) => ({ ok: false, error: String(e && e.message || e) }));
// match patterns take no port (Firefox refuses them); without one they cover every port
const pattern = (server) => { const u = new URL(server); return `${u.protocol}//${u.hostname}/*`; };
const isLocal = (server) => ['127.0.0.1', 'localhost'].includes(new URL(server).hostname);
const DEFAULT_SERVER = '__SERVER__'; // build.sh: RT_RECORDER_SERVER, so that people type only login and password
let current = null; // the server used so far

async function refresh() {
  const r = await bg({ type: 'status' });
  const s = r && r.result || {};
  current = s.server || null;
  $('server').value = s.server || (DEFAULT_SERVER.startsWith('http') ? DEFAULT_SERVER : '');
  if (s.user) $('user').value = s.user;
  $('state').textContent = s.loggedIn ? `Logged in as ${s.user} on ${s.server}` : s.expired ? 'The session has expired, log in again'
    : 'Not logged in';
}

$('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  let server;
  try {
    const u = new URL($('server').value.trim());
    if (u.protocol !== 'https:' && !(isLocal(u.origin) && u.protocol === 'http:')) throw new Error('the server address must start with https://');
    server = u.origin;
  } catch (err) { return say(String(err.message || err), 'err'); }
  // ask for access to this one server only (must run in the click handler)
  if (!isLocal(server)) try {
    const granted = await api.permissions.request({ origins: [pattern(server)] });
    if (!granted) return say('Access to the server was not allowed.', 'err');
  } catch (err) { return say('Cannot ask for access to the server: ' + (err.message || err), 'err'); }
  const before = current;
  say('Logging in…');
  const r = await bg({ type: 'login', server, user: $('user').value.trim(), password: $('password').value });
  $('password').value = '';
  if (r && r.ok) {
    say('Logged in.', 'ok');
    // keep access to the configured server only
    if (before && !isLocal(before) && pattern(before) !== pattern(server)) api.permissions.remove({ origins: [pattern(before)] }).catch(() => {});
    refresh();
  } else say('Login failed: ' + (r && r.error), 'err');
});

$('logout').addEventListener('click', async () => { await bg({ type: 'logout' }); say('Logged out.'); refresh(); });
refresh();
