// rt-recorder page hook. Runs in the page's own JS world (content script, world: MAIN) at
// document_start, before Meet / Zoom create their media objects.
//
// It records what the meeting sounds like for this user: every remote WebRTC audio track,
// audio the page plays through WebAudio or a media element (Zoom), and this user's own microphone track as the
// page uses it: muting in the meeting mutes the recording too (see "Muting" below). Nothing is recorded until the user presses Record in the extension.
//
// Frames: Zoom runs its client in a same-origin iframe, while the Record button lives in the
// top page. The hook in a same-origin child frame therefore hands its tracks to the top
// frame's hook, which is the only one that records.
//
// Talks to the extension's content script (bridge.js) only through window.postMessage with
// {__rt: ...} messages; it never touches the network. Every recording has a session id chosen
// by the bridge; chunk numbers start at 0 in each session (chunk 0 carries the WebM header).
(() => {
  if (window.__rtRecorder) return;
  const TAG = '__rt';
  const ZOOM = /(^|\.)zoom\.us$/.test(location.hostname);
  const MEET = location.hostname === 'meet.google.com';
  const st = {
    ctx: null, mix: null, micGain: null, micMuted: null, dest: null, analyser: null, rec: null, session: null,
    remote: 0, webaudio: 0, mic: 0, seen: new WeakMap(), keep: new Set(), levelTimer: null, startedAt: 0,
    pcs: new Set(),
  };
  window.__rtRecorder = { addTrack, addCall };
  // the page's own constructors, taken before the page can replace them
  const { AudioContext: AC, MediaStream: MS, MediaRecorder: MR } = window;

  const post = (type, data = {}, transfer) => window.postMessage({ [TAG]: type, ...data }, '*', transfer);
  const counts = () => ({ remote: st.remote, webaudio: st.webaudio, mic: st.mic });

  // the top frame's hook when this is a same-origin child frame, else null
  function topHook() {
    if (window.top === window) return null;
    try { return window.top.__rtRecorder || null; } catch (e) { return null; } // cross-origin
  }

  function graph() {
    if (st.ctx) return;
    const ctx = new AC({ sampleRate: 48000 });
    st.mix = ctx.createGain();
    st.dest = ctx.createMediaStreamDestination();
    st.analyser = ctx.createAnalyser();
    st.analyser.fftSize = 2048;
    st.micGain = ctx.createGain();
    st.micGain.connect(st.mix);
    st.mix.connect(st.dest);
    st.mix.connect(st.analyser);
    st.ctx = ctx;
  }

  // Connections that are still part of a call: the bridge uses their number to notice that the
  // call ended. A failed one counts as open: the network may be down while the meeting goes on.
  function addCall(pc) {
    const top = topHook();
    if (top) return top.addCall(pc);
    openCalls(); // forgets the closed ones, also while nothing is recorded
    st.pcs.add(pc);
  }
  function openCalls() {
    let n = 0;
    for (const pc of st.pcs) {
      if (pc.signalingState === 'closed' || pc.connectionState === 'closed') st.pcs.delete(pc);
      else if (pc.connectionState !== 'new') n++;
    }
    return n;
  }

  // track.stop() and pc.close() end a track without an "ended" event
  function release(held) {
    try { held.src.disconnect(); } catch (e) {}
    if (held.el) held.el.srcObject = null;
    st.keep.delete(held);
  }
  function prune() {
    for (const held of st.keep) if (held.track.readyState === 'ended') release(held);
    route();
  }

  // Which sources go into the mix:
  // - of several live tracks of one microphone (a level meter beside the call, a device being
  //   changed) only the newest: the same voice twice, slightly shifted, sounds hollow;
  // - on Zoom a WebRTC track counts when the user hears it. Zoom also sends audio around through
  //   a local connection (echo cancellation): taking both ends would double the meeting, and the
  //   microphone could come in past its mute. With nothing heard at all, every track is taken.
  function route() {
    const all = [...st.keep];
    const heard = all.some((h) => h.heard);
    const mics = new Set();
    for (const h of all.reverse()) {
      let on = true;
      if (h.kind === 'mic' && h.track.enabled) {
        const id = h.track.getSettings?.().deviceId;
        on = !id || !mics.has(id);
        if (id) mics.add(id);
      } else if (h.kind === 'remote' && ZOOM) on = h.heard || !heard;
      if (on === h.on) continue;
      h.on = on;
      if (on) h.src.connect(h.kind === 'mic' ? st.micGain : st.mix); else h.src.disconnect();
    }
  }

  function addTrack(track, kind) {
    const top = topHook();
    if (top) return top.addTrack(track, kind);
    // the same track can be announced again (WebRTC renegotiation); adding it twice would
    // double its volume
    const known = st.seen.get(track);
    if (known) {
      if (kind === 'webaudio' && known.kind === 'remote' && !known.heard) { known.heard = true; route(); } // a WebRTC track Zoom now plays
      return;
    }
    try {
      graph();
      prune();
      const stream = new MS([track]);
      const src = st.ctx.createMediaStreamSource(stream);
      const held = { src, el: null, track, kind, on: false, heard: kind === 'webaudio' };
      st.seen.set(track, held);
      if (kind === 'remote') {
        // Chrome feeds a remote WebRTC stream into WebAudio only while a media element plays it
        held.el = new Audio();
        held.el.muted = true;
        held.el.srcObject = stream;
        held.el.play().catch(() => {});
      }
      st.keep.add(held);
      route();
      st[kind] += 1;
      track.addEventListener('ended', () => release(held));
      post('track', { kind, counts: counts() });
    } catch (e) {
      st.seen.delete(track); // may work when it is announced again
      post('error', { where: 'addTrack:' + kind, error: String(e) });
    }
  }

  // 1. remote WebRTC audio (Meet, and Zoom when it uses WebRTC)
  const OrigPC = window.RTCPeerConnection;
  if (OrigPC) {
    class RtPC extends OrigPC {
      constructor(...a) {
        super(...a);
        addCall(this);
        this.addEventListener('track', (e) => { if (e.track && e.track.kind === 'audio') addTrack(e.track, 'remote'); });
      }
    }
    if (window.webkitRTCPeerConnection === OrigPC) window.webkitRTCPeerConnection = RtPC;
    window.RTCPeerConnection = RtPC;
  }

  // 2. this user's microphone, as the page uses it (the same track object, not a clone)
  const md = navigator.mediaDevices;
  if (md && md.getUserMedia) {
    const orig = md.getUserMedia.bind(md);
    md.getUserMedia = async (c) => {
      const stream = await orig(c);
      for (const t of stream.getAudioTracks()) addTrack(t, 'mic');
      return stream;
    };
  }

  // Muting: both platforms keep the microphone they opened live and mute only their own copy of it
  // (they listen on, to hint "you are muted"). So the recording has to follow the platform:
  //   1. its microphone button, told apart without relying on the interface language;
  //   2. Meet, when the button is not on the page (picture-in-picture): what is really sent.
  let muteButton = null, muteObserver = null;
  let sending = new WeakSet(), notMic = new WeakSet(), liveBefore = new Set(), silentBefore = false, sendersTell = true;
  let lookedAt = 0, knownAt = 0, labelsKnown = false;

  function docs() {
    const all = [document];
    const pip = window.documentPictureInPicture?.window; // Chrome: the toolbar may move to that window
    if (pip) all.unshift(pip.document);
    for (const f of document.querySelectorAll('iframe')) { try { if (f.contentDocument) all.push(f.contentDocument); } catch (e) { /* cross-origin */ } }
    return all;
  }
  // names of the Material icons in an element: Meet's icons are text in every language
  const icons = (el) => [...el.querySelectorAll('i, span')].map((e) => (e.childElementCount ? '' : e.textContent.trim()));

  function findMuteButton() {
    if (ZOOM) { // its aria-label is the same in every language
      for (const d of docs()) {
        const b = d.querySelector('.join-audio-container__btn, button[aria-label$="mute my microphone" i]');
        if (b) return b;
      }
      return null;
    }
    // Meet: the microphone button next to the Leave button, not the mute marks of other people
    const leave = docs().flatMap((d) => [...d.querySelectorAll('i, span')]).find((e) => !e.childElementCount && e.textContent.trim() === 'call_end');
    for (let box = leave && leave.parentElement, n = 0; box && n < 10; box = box.parentElement, n++) {
      for (const b of box.querySelectorAll('button, [role="button"]')) {
        if (icons(b).some((t) => t === 'mic' || t === 'mic_off')) return b;
      }
    }
    return null;
  }

  function buttonSaysMuted(b) {
    if (ZOOM) {
      const label = (b.getAttribute('aria-label') || '').trim().toLowerCase();
      if (label.startsWith('mute my')) { labelsKnown = true; return false; }
      if (/^(unmute my|join|connect|audio)/.test(label)) { labelsKnown = true; return true; } // "join audio", "audio settings"
      // another label: not "mute" where that is known to be the wording, else a language not seen yet
      return label && labelsKnown ? true : null;
    }
    const flag = b.getAttribute('data-is-muted');
    if (flag === 'true' || flag === 'false') return flag === 'true';
    const on = icons(b).includes('mic'), off = icons(b).includes('mic_off');
    return on === off ? null : off;
  }

  function audioSenders() {
    const out = [];
    for (const pc of st.pcs) {
      if (pc.signalingState === 'closed') continue;
      for (const s of pc.getSenders()) {
        if (s.track && s.track.kind === 'audio') sending.add(s);
        if (sending.has(s) && !notMic.has(s)) out.push(s);
      }
    }
    return out;
  }
  const isLive = (s) => !!s.track && s.track.enabled && s.track.readyState === 'live';

  function nothingIsSent() {
    const senders = sendersTell ? audioSenders() : [];
    return senders.length ? !senders.some(isLive) : null;
  }

  // Run every 2 s while the button is in sight: learns what the senders are worth without it.
  // One that stays live while muted is not the microphone (shared tab sound) or sends silence;
  // when none is live while unmuted, the microphone goes out some other way.
  function learnSenders() {
    const seen = MEET && usable(muteButton) && buttonSaysMuted(muteButton);
    const live = new Set(seen === true || seen === false ? audioSenders().filter(isLive) : []);
    if (seen === true) for (const s of live) if (liveBefore.has(s)) notMic.add(s);
    const silent = seen === false && !live.size;
    if (silent && silentBefore) sendersTell = false;
    silentBefore = silent;
    liveBefore = seen === true ? live : new Set();
  }

  function followMute() {
    try { readMute(); } catch (e) { /* not known right now; never break the recording */ }
  }

  // A button of an iframe that was reloaded or removed (Zoom: rejoin, breakout rooms) stays
  // "connected" to its dead document, which has no window any more.
  const usable = (b) => b && b.isConnected && b.ownerDocument.defaultView;

  function readMute() {
    if (!(ZOOM || MEET) || !st.ctx) return;
    if (!usable(muteButton) && (muteButton || Date.now() - lookedAt >= 700)) { // looking is costly on a big page
      lookedAt = Date.now();
      muteButton = findMuteButton();
      if (muteObserver) muteObserver.disconnect();
      muteObserver = null;
      if (muteButton) { // react at once, not at the next look
        muteObserver = new MutationObserver(followMute);
        muteObserver.observe(muteButton, { attributes: true, childList: true, characterData: true, subtree: true });
      }
    }
    let muted = muteButton ? buttonSaysMuted(muteButton) : null;
    if (muted === null && MEET) muted = nothingIsSent();
    if (muted !== null) knownAt = Date.now();
    if (muted === null || muted === st.micMuted) return; // not known right now: the last state stays
    st.micMuted = muted;
    st.micGain.gain.value = muted ? 0 : 1;
  }

  // 3. audio the page plays through WebAudio (Zoom's web client decodes audio itself)
  // only on Zoom: Meet plays remote audio through media elements, and tapping its WebAudio
  // (notification sounds) would double or pollute the recording
  if (AC && ZOOM) {
    const origConnect = AudioNode.prototype.connect;
    const origDisconnect = AudioNode.prototype.disconnect;
    const taps = new WeakMap(); // page AudioContext -> MediaStreamDestination in that context
    AudioNode.prototype.connect = function (target, ...rest) {
      const r = origConnect.call(this, target, ...rest);
      try {
        if (target instanceof AudioDestinationNode && this.context !== st.ctx) {
          let tap = taps.get(this.context);
          if (!tap) {
            tap = this.context.createMediaStreamDestination();
            taps.set(this.context, tap);
            const t = tap.stream.getAudioTracks()[0];
            if (t) addTrack(t, 'webaudio');
          }
          origConnect.call(this, tap, ...rest.slice(0, 1));
        }
      } catch (e) { /* never break the page */ }
      return r;
    };
    AudioNode.prototype.disconnect = function (target, ...rest) {
      const r = arguments.length ? origDisconnect.call(this, target, ...rest) : origDisconnect.call(this);
      try {
        // what the page no longer plays is no longer recorded
        const tap = target instanceof AudioDestinationNode && taps.get(this.context);
        if (tap) origDisconnect.call(this, tap);
      } catch (e) { /* was not connected to the tap */ }
      return r;
    };
  }

  // 4. audio Zoom plays through a media element: in Firefox (and for echo cancellation elsewhere)
  // its web client sends the meeting to a MediaStreamDestination and plays that stream with a
  // detached <audio>, so nothing ever reaches a WebAudio destination. Zoom only, as above.
  const so = window.HTMLMediaElement && Object.getOwnPropertyDescriptor(HTMLMediaElement.prototype, 'srcObject');
  if (so && so.set && ZOOM) {
    const watched = new WeakSet();
    const tapElement = (el) => {
      const stream = so.get.call(el);
      if (!stream || !stream.getAudioTracks || el.muted || el.volume === 0 || el.paused) return; // not heard
      for (const t of stream.getAudioTracks()) addTrack(t, 'webaudio'); // a known track is not added twice
    };
    Object.defineProperty(HTMLMediaElement.prototype, 'srcObject', {
      ...so,
      set(stream) {
        so.set.call(this, stream);
        try {
          if (!stream || watched.has(this)) return;
          watched.add(this);
          for (const ev of ['playing', 'volumechange']) this.addEventListener(ev, () => tapElement(this));
        } catch (e) { /* never break the page */ }
      },
    });
  }

  function wakeContext() {
    if (st.ctx.state !== 'running') st.ctx.resume().catch(() => {});
  }

  // what an earlier recording on this page knew about the microphone may be long out of date
  function resetMute() {
    st.micMuted = null;
    st.micGain.gain.value = 1;
    muteButton = null;
    sending = new WeakSet(); notMic = new WeakSet(); liveBefore = new Set();
    silentBefore = false; sendersTell = true;
    lookedAt = knownAt = 0;
  }

  function start(session) {
    if (st.rec) {
      if (st.session === session) return;
      stop(); // a new session needs its own WebM header, so never join a running recorder
    }
    try {
      graph();
      wakeContext();
      prune();
      for (const kind of ['remote', 'webaudio', 'mic']) st[kind] = [...st.keep].filter((h) => h.kind === kind).length;
      resetMute();
      followMute();
      clearInterval(st.muteTimer);
      st.muteTimer = setInterval(followMute, 250);
      const rec = new MR(st.dest.stream, { mimeType: 'audio/webm;codecs=opus', audioBitsPerSecond: 48000 });
      let seq = 0;
      let chain = Promise.resolve(); // keeps chunks in order and "stopped" after the last one
      rec.ondataavailable = (e) => {
        if (!e.data || !e.data.size) return;
        const n = seq++;
        chain = chain.then(() => e.data.arrayBuffer())
          .then((buf) => post('chunk', { session, seq: n, data: buf }, [buf]))
          .catch((err) => post('error', { where: 'chunk', error: String(err) }));
      };
      rec.onerror = (e) => post('error', { where: 'recorder', error: String(e.error || 'unknown') });
      rec.onstop = () => {
        if (st.rec === rec) { st.rec = null; clearInterval(st.levelTimer); clearInterval(st.muteTimer); }
        chain.then(() => post('state', { state: 'stopped', session, chunks: seq }));
      };
      rec.start(1000);
      st.rec = rec;
      st.session = session;
      st.startedAt = Date.now();
    } catch (e) {
      clearInterval(st.muteTimer);
      post('error', { where: 'start', error: String(e) });
      post('state', { state: 'stopped', session, chunks: 0 });
      return;
    }
    const buf = new Float32Array(st.analyser.fftSize);
    clearInterval(st.levelTimer);
    st.levelTimer = setInterval(() => {
      prune();
      followMute();
      try { learnSenders(); } catch (e) { /* only a fallback */ }
      wakeContext(); // the browser may suspend it (no click on the page yet, audio device change)
      st.analyser.getFloatTimeDomainData(buf);
      let s = 0;
      for (let i = 0; i < buf.length; i++) s += buf[i] * buf[i];
      const rms = Math.sqrt(s / buf.length);
      post('level', { session, db: rms > 0 ? 20 * Math.log10(rms) : -120, running: st.ctx.state === 'running',
        counts: counts(), calls: openCalls(), micMuted: ZOOM || MEET ? st.micMuted : undefined, micSeen: Date.now() - knownAt < 3000, secs: (Date.now() - st.startedAt) / 1000 });
    }, 2000);
    post('state', { state: 'recording', session, counts: counts() });
  }

  function stop() {
    clearInterval(st.levelTimer);
    clearInterval(st.muteTimer);
    const rec = st.rec;
    st.rec = null;
    if (rec && rec.state !== 'inactive') rec.stop(); // onstop reports "stopped" after the last chunk
  }

  window.addEventListener('message', (ev) => {
    if (ev.source !== window || !ev.data || ev.data.__rtCmd === undefined) return;
    if (ev.data.__rtCmd === 'start') start(ev.data.session);
    else if (ev.data.__rtCmd === 'stop') {
      if (st.rec) stop();
      // else if it is the last session, its onstop reports (or has reported) the real end
      else if (ev.data.session !== st.session) post('state', { state: 'stopped', session: ev.data.session, chunks: 0 });
    } else if (ev.data.__rtCmd === 'status') post('status', { recording: !!st.rec, counts: counts() });
  });
  post('ready');
})();
