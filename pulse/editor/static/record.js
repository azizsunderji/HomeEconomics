/* Housing at Noon: the Record page (/record, owner only). Owner's request, 17 Dec 2026: record one raw take in the
   browser with the studio microphone, no Audition; the server does the editing (audio.py). Plain JS, no build step.
   ?d=YYYY-MM-DD records for another date; the default is today's edition. */
(function () {
  'use strict';
  const $ = s => document.querySelector(s);
  const date = new URLSearchParams(location.search).get('d') || 'today';
  const banner = $('#banner');
  function say(msg, kind) {
    banner.textContent = msg; banner.className = 'banner' + (kind ? ' ' + kind : ''); banner.hidden = !msg;
    if (kind === 'ok') setTimeout(() => { if (banner.textContent === msg) banner.hidden = true; }, 5000);
  }
  function chip(text, cls) { const c = $('#chip'); c.textContent = text; c.className = 'chip' + (cls ? ' ' + cls : ''); }
  async function api(method, path, body) {
    const r = await fetch(path, { method, headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined });
    if (r.status === 401) { location.href = '/login'; throw new Error('signed out'); }
    let data = null; try { data = await r.json(); } catch (_) { /* no body */ }
    if (!r.ok) throw new Error((data && data.detail) || ('HTTP ' + r.status));
    return data;
  }
  const fmt = s => Math.floor(s / 60) + ':' + ('0' + Math.floor(s % 60)).slice(-2);

  // ── microphone, level meter ──
  let stream = null, ctx = null, analyser = null, raf = 0, rec = null, chunks = [], started = 0, pausedMs = 0, pauseAt = 0, tick = 0;
  const micSel = $('#mic');
  async function openMic(deviceId) {
    if (stream) stream.getTracks().forEach(t => t.stop());
    // A studio microphone needs none of the browser's call processing; it would pump the volume and dull the voice.
    const audio = { echoCancellation: false, noiseSuppression: false, autoGainControl: false, channelCount: 1 };
    if (deviceId) audio.deviceId = { exact: deviceId };
    stream = await navigator.mediaDevices.getUserMedia({ audio });
    if (!ctx) ctx = new (window.AudioContext || window.webkitAudioContext)();
    if (ctx.state === 'suspended') { try { await ctx.resume(); } catch (_) { /* resumes on the first click */ } }
    analyser = ctx.createAnalyser(); analyser.fftSize = 2048;
    ctx.createMediaStreamSource(stream).connect(analyser);
    const buf = new Float32Array(analyser.fftSize), fill = $('#meterFill');
    cancelAnimationFrame(raf);
    (function draw() {
      analyser.getFloatTimeDomainData(buf);
      let peak = 0; for (let i = 0; i < buf.length; i++) { const a = Math.abs(buf[i]); if (a > peak) peak = a; }
      const db = 20 * Math.log10(peak || 1e-6), pct = Math.max(0, Math.min(100, (db + 60) / 60 * 100));
      fill.style.width = pct + '%'; fill.classList.toggle('hot', db > -3);
      raf = requestAnimationFrame(draw);
    })();
    const devs = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === 'audioinput');
    const cur = stream.getAudioTracks()[0].getSettings().deviceId;
    micSel.innerHTML = '';
    devs.forEach(d => { const o = document.createElement('option'); o.value = d.deviceId; o.textContent = d.label || 'Microphone'; if (d.deviceId === cur) o.selected = true; micSel.appendChild(o); });
    try { localStorage.setItem('noon-mic', cur); } catch (_) { /* private mode */ }
  }
  micSel.addEventListener('change', () => openMic(micSel.value).catch(e => say('Could not open that microphone: ' + e.message, 'err')));

  // ── recording ──
  function mime() {
    const c = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/webm', 'audio/ogg;codecs=opus'];
    return c.find(m => window.MediaRecorder && MediaRecorder.isTypeSupported(m)) || '';
  }
  function elapsed() { return (Date.now() - started - pausedMs - (pauseAt ? Date.now() - pauseAt : 0)) / 1000; }
  function buttons(mode) {   // idle | rec | paused | busy
    $('#btnRec').hidden = mode !== 'idle'; $('#btnPause').hidden = mode === 'idle' || mode === 'busy'; $('#btnStop').hidden = mode === 'idle' || mode === 'busy';
    $('#btnPause').textContent = mode === 'paused' ? 'Resume' : 'Pause';
    $('#btnPause').classList.toggle('armed', mode === 'paused'); $('#btnStop').classList.toggle('rec-on', mode === 'rec');
    micSel.disabled = mode !== 'idle';
    chip(mode === 'rec' ? 'Recording' : mode === 'paused' ? 'Paused' : mode === 'busy' ? 'Working' : 'Ready', mode === 'rec' ? 'err' : mode === 'paused' ? 'dirty' : '');
  }
  window.addEventListener('beforeunload', ev => { if (rec && rec.state !== 'inactive') { ev.preventDefault(); ev.returnValue = ''; } });
  $('#btnRec').addEventListener('click', async () => {
    try {
      if (!stream || !stream.active) await openMic(micSel.value);
      if (ctx.state === 'suspended') await ctx.resume();
      const m = mime(); chunks = [];
      rec = new MediaRecorder(stream, m ? { mimeType: m, audioBitsPerSecond: 192000 } : undefined);
      rec.ondataavailable = e => { if (e.data && e.data.size) chunks.push(e.data); };
      rec.onstop = () => { clearInterval(tick); const type = rec.mimeType || m || 'audio/webm'; upload(new Blob(chunks, { type }), type.indexOf('mp4') >= 0 ? 'm4a' : type.indexOf('ogg') >= 0 ? 'ogg' : 'webm'); };
      rec.start(5000); started = Date.now(); pausedMs = 0; pauseAt = 0;
      tick = setInterval(() => { $('#timer').textContent = fmt(elapsed()); }, 250);
      buttons('rec'); say('');
    } catch (e) { say('Could not start recording: ' + e.message, 'err'); }
  });
  $('#btnPause').addEventListener('click', () => {
    if (!rec) return;
    if (rec.state === 'recording') { rec.pause(); pauseAt = Date.now(); buttons('paused'); }
    else if (rec.state === 'paused') { rec.resume(); pausedMs += Date.now() - pauseAt; pauseAt = 0; buttons('rec'); }
  });
  $('#btnStop').addEventListener('click', () => { if (rec && rec.state !== 'inactive') { buttons('busy'); rec.stop(); } });
  $('#fileIn').addEventListener('change', () => { const f = $('#fileIn').files[0]; if (f) upload(f, (f.name.split('.').pop() || 'm4a').toLowerCase()); $('#fileIn').value = ''; });

  // ── upload, then wait for the server's clean-up ──
  let lastBlob = null;
  function upload(blob, ext) {
    lastBlob = { blob, ext };
    buttons('busy'); say('Uploading the recording (' + (blob.size / 1048576).toFixed(1) + ' MB)…', 'busy');
    const fd = new FormData(); fd.append('file', blob, 'recording.' + ext);
    const x = new XMLHttpRequest(); x.open('POST', '/api/audio/' + date);
    x.upload.onprogress = e => { if (e.lengthComputable) say('Uploading the recording: ' + Math.round(100 * e.loaded / e.total) + '%', 'busy'); };
    x.onload = () => {
      if (x.status === 401) { location.href = '/login'; return; }
      if (x.status >= 300) { let d = ''; try { d = JSON.parse(x.responseText).detail; } catch (_) { /* */ } failed(d || ('HTTP ' + x.status)); return; }
      say('Uploaded. Cleaning up the audio…', 'busy'); poll();
    };
    x.onerror = () => failed('the connection dropped');
    x.send(fd);
  }
  function failed(why) {
    buttons('idle');
    say('The upload failed (' + why + '). Your recording is still in this page: press here to try again.', 'err');
    banner.onclick = () => { banner.onclick = null; if (lastBlob) upload(lastBlob.blob, lastBlob.ext); };
  }
  async function poll() {
    try {
      const s = await api('GET', '/api/audio/' + date);
      show(s);
      if (s.state === 'processing' || (s.state === 'ready' && (s.free || {}).state === 'processing')) { setTimeout(poll, 2000); return; }
      buttons('idle');
      if (s.state === 'ready') say('The recording is ready. Listen to it below, then press “Use this recording”.', 'ok');
      if (s.state === 'error') say('The audio could not be processed: ' + (s.error || 'unknown error'), 'err');
    } catch (e) { say('Could not read the status: ' + e.message, 'err'); buttons('idle'); }
  }
  function show(s) {
    $('#dateLabel').textContent = 'Record · ' + (s.label || s.date);
    const box = $('#result'), p = $('#player');
    box.hidden = s.state === 'none';
    const ready = s.state === 'ready';
    p.hidden = !ready; $('#btnUse').hidden = !ready || s.approved; $('#btnUnuse').hidden = !ready || !s.approved; $('#btnRemove').hidden = s.state === 'none' || s.state === 'processing';
    if (ready) { const src = '/audio/' + s.date + '.mp3?which=full&v=' + encodeURIComponent(s.updated || ''); if (p.getAttribute('src') !== src) p.setAttribute('src', src); }
    const who = s.audience === 'paid' ? 'premium readers' : s.audience === 'split' ? 'readers (premium: full recording; free: the free version)' : 'all readers';
    const fr = s.free || {}, split = s.audience === 'split', pf = $('#playerFree');
    $('#fullLabel').hidden = !(ready && split); $('#fullLabel').textContent = 'Premium version: the full recording, ' + fmt(s.duration || 0);
    $('#freeLabel').hidden = !(ready && split); pf.hidden = !(ready && split && fr.state === 'ready'); $('#freeNote').hidden = !(ready && split);
    $('#btnRecut').hidden = !(ready && split);
    if (ready && split) {
      $('#freeLabel').textContent = fr.state === 'ready' ? 'Free version, ' + fmt(fr.duration || 0) : fr.state === 'processing' ? 'Free version: being cut…' : 'Free version: not made';
      $('#freeNote').textContent = fr.state === 'ready' ? 'Kept: ' + (fr.kept || []).join(' · ') + '. Cut out: ' + ((fr.cut || []).join(' · ') || 'nothing') + '.'
        : fr.state === 'error' ? 'The free version could not be cut: ' + fr.error + '. Free readers will get no Listen link; premium readers are not affected.' : '';
      if (fr.state === 'ready') { const fsrc = '/audio/' + s.date + '.mp3?which=free&v=' + encodeURIComponent(s.updated || ''); if (pf.getAttribute('src') !== fsrc) pf.setAttribute('src', fsrc); }
    }
    $('#stateLine').textContent = s.state === 'processing' ? 'Cleaning up the audio…' : s.state === 'error' ? 'Processing failed' :
      ready ? (s.approved ? 'Live: ' + who + ' can hear this recording' : 'Ready to check: readers cannot hear it yet') : '';
    $('#stateNote').textContent = ready ? (fmt(s.duration || 0) + ' long, ' + ((s.bytes || 0) / 1048576).toFixed(1) + ' MB. ' +
      (s.approved ? 'The Listen button goes into the email if this is live when the edition is sent. Page: ' + s.listen_url
                  : 'Press “Use this recording” before the noon send and the email gets a Listen button.')) : (s.error || '');
  }
  $('#btnUse').addEventListener('click', async () => { try { show(await api('POST', '/api/audio/' + date + '/approve', { on: true }).then(() => api('GET', '/api/audio/' + date))); say('Done. This recording is now live.', 'ok'); } catch (e) { say(e.message, 'err'); } });
  $('#btnUnuse').addEventListener('click', async () => { try { show(await api('POST', '/api/audio/' + date + '/approve', { on: false }).then(() => api('GET', '/api/audio/' + date))); say('Hidden from readers.', 'ok'); } catch (e) { say(e.message, 'err'); } });
  $('#btnRecut').addEventListener('click', async e => {
    const b = e.currentTarget; b.classList.add('busy'); b.disabled = true;
    try { await api('POST', '/api/audio/' + date + '/recut'); show(await api('GET', '/api/audio/' + date)); say('The free version was cut again from the current draft.', 'ok'); } catch (err) { say(err.message, 'err'); }
    b.classList.remove('busy'); b.disabled = false;
  });
  $('#btnRemove').addEventListener('click', async () => {
    const b = $('#btnRemove');
    if (!b.classList.contains('armed')) { b.classList.add('armed'); b.textContent = 'Press again to delete'; setTimeout(() => { b.classList.remove('armed'); b.textContent = 'Delete this recording'; }, 4000); return; }
    try { await api('DELETE', '/api/audio/' + date); show(await api('GET', '/api/audio/' + date)); say('Deleted.', 'ok'); } catch (e) { say(e.message, 'err'); }
    b.classList.remove('armed'); b.textContent = 'Delete this recording';
  });

  (async function init() {
    buttons('idle');
    try { const s = await api('GET', '/api/audio/' + date); show(s); if (s.state === 'processing') poll(); } catch (e) { say('Could not load: ' + e.message, 'err'); }
    let saved = null; try { saved = localStorage.getItem('noon-mic'); } catch (_) { /* */ }
    try { await openMic(saved); } catch (_) { try { await openMic(null); } catch (e) { say('The browser has no access to a microphone: ' + e.message, 'err'); } }
  })();
})();
