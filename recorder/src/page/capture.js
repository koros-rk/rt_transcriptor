// rt-recorder page hook. Runs in the page's own JS world (content script, world: MAIN) at
// document_start, before Meet / Zoom create their media objects.
//
// It records what the meeting sounds like for this user: every remote WebRTC audio track,
// audio the page plays through WebAudio (Zoom), and this user's own microphone track as the
// page uses it (a muted / disabled track gives silence, so muting in the meeting mutes the
// recording too). Nothing is recorded until the user presses Record in the extension.
//
// Talks to the extension's content script (bridge.js) only through window.postMessage with
// {__rt: ...} messages; it never touches the network.
(() => {
  if (window.__rtRecorder) return;
  const TAG = '__rt';
  const st = (window.__rtRecorder = {
    ctx: null, mix: null, dest: null, analyser: null, rec: null,
    seq: 0, remote: 0, webaudio: 0, mic: 0, keep: [], levelTimer: null, startedAt: 0,
    pendingSources: [],
  });

  const post = (type, data = {}, transfer) => window.postMessage({ [TAG]: type, ...data }, '*', transfer);

  function graph() {
    if (st.ctx) return;
    st.ctx = new (window.__rtOrigAudioContext || AudioContext)({ sampleRate: 48000 });
    st.mix = st.ctx.createGain();
    st.dest = st.ctx.createMediaStreamDestination();
    st.analyser = st.ctx.createAnalyser();
    st.analyser.fftSize = 2048;
    st.mix.connect(st.dest);
    st.mix.connect(st.analyser);
  }

  function addTrack(track, kind) {
    try {
      graph();
      const stream = new MediaStream([track]);
      if (kind === 'remote') {
        // Chrome feeds a remote WebRTC stream into WebAudio only while a media element plays it
        const el = new Audio();
        el.muted = true;
        el.srcObject = stream;
        el.play().catch(() => {});
        st.keep.push(el);
      }
      const src = st.ctx.createMediaStreamSource(stream);
      src.connect(st.mix);
      st.keep.push(src);
      st[kind] += 1;
      track.addEventListener('ended', () => { try { src.disconnect(); } catch (e) {} });
      post('track', { kind, counts: { remote: st.remote, webaudio: st.webaudio, mic: st.mic } });
    } catch (e) {
      post('error', { where: 'addTrack:' + kind, error: String(e) });
    }
  }

  // 1. remote WebRTC audio (Meet, and Zoom when it uses WebRTC)
  const OrigPC = window.RTCPeerConnection;
  if (OrigPC) {
    class RtPC extends OrigPC {
      constructor(...a) {
        super(...a);
        this.addEventListener('track', (e) => { if (e.track && e.track.kind === 'audio') addTrack(e.track, 'remote'); });
      }
    }
    for (const k of Object.getOwnPropertyNames(OrigPC)) { if (!(k in RtPC)) { try { RtPC[k] = OrigPC[k]; } catch (e) {} } }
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

  // 3. audio the page plays through WebAudio (Zoom's web client decodes audio itself)
  // only on Zoom: Meet plays remote audio through media elements, and tapping its WebAudio
  // (notification sounds) would double or pollute the recording
  const OrigAC = window.AudioContext;
  if (OrigAC && /(^|\.)zoom\.(us|com)$/.test(location.hostname)) {
    window.__rtOrigAudioContext = OrigAC;
    const origConnect = AudioNode.prototype.connect;
    const taps = new WeakMap(); // page AudioContext -> MediaStreamDestination in that context
    AudioNode.prototype.connect = function (target, ...rest) {
      const r = origConnect.call(this, target, ...rest);
      try {
        if (target instanceof AudioDestinationNode && this.context !== (st.ctx || null)) {
          let tap = taps.get(this.context);
          if (!tap) {
            tap = this.context.createMediaStreamDestination();
            taps.set(this.context, tap);
            const t = tap.stream.getAudioTracks()[0];
            if (t) addTrack(t, 'webaudio');
          }
          origConnect.call(this, tap);
        }
      } catch (e) { /* never break the page */ }
      return r;
    };
  }

  function start() {
    graph();
    if (st.ctx.state === 'suspended') st.ctx.resume();
    if (st.rec) return post('state', { state: 'recording', already: true });
    st.rec = new MediaRecorder(st.dest.stream, { mimeType: 'audio/webm;codecs=opus', audioBitsPerSecond: 48000 });
    st.startedAt = Date.now();
    st.rec.ondataavailable = async (e) => {
      if (!e.data || !e.data.size) return;
      const seq = st.seq++;
      const buf = await e.data.arrayBuffer();
      post('chunk', { seq, wall: Date.now(), data: buf }, [buf]);
    };
    st.rec.onstop = () => { post('state', { state: 'stopped', chunks: st.seq }); st.rec = null; };
    st.rec.start(1000);
    const buf = new Float32Array(st.analyser.fftSize);
    st.levelTimer = setInterval(() => {
      st.analyser.getFloatTimeDomainData(buf);
      let s = 0;
      for (let i = 0; i < buf.length; i++) s += buf[i] * buf[i];
      const rms = Math.sqrt(s / buf.length);
      post('level', { db: rms > 0 ? 20 * Math.log10(rms) : -120,
        counts: { remote: st.remote, webaudio: st.webaudio, mic: st.mic }, secs: (Date.now() - st.startedAt) / 1000 });
    }, 2000);
    post('state', { state: 'recording', counts: { remote: st.remote, webaudio: st.webaudio, mic: st.mic } });
  }

  function stop() {
    if (st.levelTimer) clearInterval(st.levelTimer);
    if (st.rec && st.rec.state !== 'inactive') st.rec.stop();
    else post('state', { state: 'stopped', chunks: st.seq });
  }

  window.addEventListener('message', (ev) => {
    if (ev.source !== window || !ev.data || ev.data.__rtCmd === undefined) return;
    if (ev.data.__rtCmd === 'start') start();
    else if (ev.data.__rtCmd === 'stop') stop();
    else if (ev.data.__rtCmd === 'status') post('status', {
      recording: !!st.rec, counts: { remote: st.remote, webaudio: st.webaudio, mic: st.mic } });
  });
  post('ready');
})();
