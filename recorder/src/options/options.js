const api = globalThis.browser || globalThis.chrome;
const $ = (id) => document.getElementById(id);
const say = (text, cls) => { $('msg').textContent = text; $('msg').className = cls || ''; };
const bg = (msg) => api.runtime.sendMessage(msg);

async function refresh() {
  const r = await bg({ type: 'status' });
  const s = r && r.result || {};
  if (s.server) $('server').value = s.server;
  if (s.user) $('user').value = s.user;
  $('state').textContent = s.loggedIn ? `Logged in as ${s.user} on ${s.server}` : 'Not logged in';
}

$('f').addEventListener('submit', async (e) => {
  e.preventDefault();
  let server;
  try {
    const u = new URL($('server').value.trim());
    const local = ['127.0.0.1', 'localhost', '[::1]'].includes(u.hostname);
    if (u.protocol !== 'https:' && !(local && u.protocol === 'http:')) throw new Error('the server address must start with https://');
    server = u.origin;
  } catch (err) { return say(String(err.message || err), 'err'); }
  // ask for access to this one server only (must run in the click handler)
  try {
    const granted = await api.permissions.request({ origins: [server + '/*'] });
    if (!granted) return say('Access to the server was not allowed.', 'err');
  } catch (err) { /* already granted (e.g. localhost in the manifest) */ }
  say('Logging in…');
  const r = await bg({ type: 'login', server, user: $('user').value.trim(), password: $('password').value });
  $('password').value = '';
  if (r && r.ok) { say('Logged in.', 'ok'); refresh(); } else say('Login failed: ' + (r && r.error), 'err');
});

$('logout').addEventListener('click', async () => { await bg({ type: 'logout' }); say('Logged out.'); refresh(); });
refresh();
