const api = globalThis.browser || globalThis.chrome;
const out = document.getElementById('out');

async function send(cmd) {
  const [tab] = await api.tabs.query({ active: true, currentWindow: true });
  if (!tab) return;
  try {
    const r = await api.tabs.sendMessage(tab.id, { cmd });
    const c = r.counts || {};
    out.textContent = [
      `page: ${r.host} (hook ${r.ready ? 'ready' : 'NOT loaded – reload the meeting tab'})`,
      `recording: ${r.recording}  ${Math.round(r.secs || 0)} s`,
      `tracks: remote ${c.remote || 0}, mic ${c.mic || 0}, webaudio ${c.webaudio || 0}`,
      `chunks: ${r.chunks} (${Math.round((r.bytes || 0) / 1024)} KB)`,
      `level: last ${r.lastDb == null ? '-' : Math.round(r.lastDb)} dB, max ${Math.round(r.maxDb)} dB`,
      r.file ? `saved: ${r.file}` : '',
      r.errors && r.errors.length ? 'errors:\n' + r.errors.join('\n') : '',
    ].filter(Boolean).join('\n');
  } catch (e) {
    out.textContent = 'Open a Google Meet or Zoom (web) meeting tab first.\n' + e;
  }
}

document.getElementById('start').onclick = () => send('start');
document.getElementById('stop').onclick = () => send('stop');
send('status');
setInterval(() => send('status'), 2000);
