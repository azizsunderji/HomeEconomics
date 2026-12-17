/* Housing at Noon: the recorder strip in the editor's bottom bar. Owner, 17 Dec 2026: "integrate the recording settings
   in some minimized way ... at the bottom ... always visible even as I'm scrolling ... keep it minimal and tight": he
   reads the edition from the editor itself. Same server routes as /record (audio.py). Plain JS, no build step.
   The microphone is opened only to record, or for 20 s after choosing one, so the browser's mic light is not on all day. */
(function () {
  'use strict';
  const bar = document.getElementById('recbar'); if (!bar) return;
  const $ = s => bar.querySelector(s);
  const fmt = s => Math.floor(s / 60) + ':' + ('0' + Math.floor(s % 60)).slice(-2);
  let date = null, stream = null, ctx = null, raf = 0, rec = null, chunks = [], started = 0, pausedMs = 0, pauseAt = 0, tick = 0, idleOff = 0, last = null, st = null;
  const micSel = $('#rbMic'), fill = $('#rbFill'), msg = $('#rbMsg'), player = $('#rbAudio');
  function note(t, cls) { msg.textContent = t || ''; msg.className = 'rb-msg' + (cls ? ' ' + cls : ''); msg.title = t || ''; }
  async function api(method, path, body) {
    const r = await fetch(path, { method, headers: body ? { 'Content-Type': 'application/json' } : {}, body: body ? JSON.stringify(body) : undefined });
    if (r.status === 401) { location.href = '/login'; throw new Error('signed out'); }
    let d = null; try { d = await r.json(); } catch (_) { /* no body */ }
    if (!r.ok) throw new Error((d && d.detail) || ('HTTP ' + r.status));
    return d;
  }
  async function listMics() {
    const devs = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === 'audioinput' && d.label);
    let want = null; try { want = localStorage.getItem('noon-mic'); } catch (_) { /* */ }
    const cur = stream ? stream.getAudioTracks()[0].getSettings().deviceId : want;
    micSel.innerHTML = devs.length ? '' : '<option value="">Microphone</option>';
    devs.forEach(d => { const o = document.createElement('option'); o.value = d.deviceId; o.textContent = d.label.replace(/\s*\([0-9a-f]{4}:[0-9a-f]{4}\)$/i, ''); if (d.deviceId === cur) o.selected = true; micSel.appendChild(o); });
  }
  function closeMic() { if (rec && rec.state !== 'inactive') return; cancelAnimationFrame(raf); if (stream) stream.getTracks().forEach(t => t.stop()); stream = null; fill.style.width = '0'; }
  async function openMic(id) {
    if (stream) stream.getTracks().forEach(t => t.stop());
    const audio = { echoCancellation: false, noiseSuppression: false, autoGainControl: false, channelCount: 1 };   // studio mic: no call processing
    if (id) audio.deviceId = { exact: id };
    try { stream = await navigator.mediaDevices.getUserMedia({ audio }); }
    catch (e) { if (!id) throw e; delete audio.deviceId; stream = await navigator.mediaDevices.getUserMedia({ audio }); }
    if (!ctx) ctx = new (window.AudioContext || window.webkitAudioContext)();
    if (ctx.state === 'suspended') await ctx.resume();
    const an = ctx.createAnalyser(); an.fftSize = 2048; ctx.createMediaStreamSource(stream).connect(an);
    const buf = new Float32Array(an.fftSize); cancelAnimationFrame(raf);
    (function draw() {
      an.getFloatTimeDomainData(buf); let p = 0; for (let i = 0; i < buf.length; i++) { const a = Math.abs(buf[i]); if (a > p) p = a; }
      const db = 20 * Math.log10(p || 1e-6); fill.style.width = Math.max(0, Math.min(100, (db + 60) / 60 * 100)) + '%'; fill.classList.toggle('hot', db > -3);
      raf = requestAnimationFrame(draw);
    })();
    try { localStorage.setItem('noon-mic', stream.getAudioTracks()[0].getSettings().deviceId); } catch (_) { /* */ }
    await listMics();
  }
  micSel.addEventListener('change', async () => {
    try { await openMic(micSel.value); clearTimeout(idleOff); idleOff = setTimeout(closeMic, 20000); } catch (e) { note('No microphone: ' + e.message, 'err'); }
  });
  micSel.addEventListener('mousedown', async () => {     // first use: labels appear only once the browser has permission
    if (micSel.options.length > 1 || stream) return;
    try { await openMic(null); clearTimeout(idleOff); idleOff = setTimeout(closeMic, 20000); } catch (e) { note('No microphone: ' + e.message, 'err'); }
  });

  function mode(m) {   // idle | rec | paused | busy
    bar.dataset.mode = m;
    $('#rbRec').hidden = m !== 'idle'; $('#rbPause').hidden = $('#rbStop').hidden = !(m === 'rec' || m === 'paused');
    $('#rbPause').textContent = m === 'paused' ? 'Resume' : 'Pause'; micSel.disabled = m !== 'idle';
    $('#rbTime').hidden = m === 'idle' || m === 'busy';
  }
  const elapsed = () => (Date.now() - started - pausedMs - (pauseAt ? Date.now() - pauseAt : 0)) / 1000;
  window.addEventListener('beforeunload', ev => { if (rec && rec.state !== 'inactive') { ev.preventDefault(); ev.returnValue = ''; } });
  $('#rbRec').addEventListener('click', async () => {
    try {
      clearTimeout(idleOff); player.pause();
      if (!stream || !stream.active) await openMic(micSel.value || null);
      const m = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/webm'].find(t => window.MediaRecorder && MediaRecorder.isTypeSupported(t)) || '';
      chunks = []; rec = new MediaRecorder(stream, m ? { mimeType: m, audioBitsPerSecond: 192000 } : undefined);
      rec.ondataavailable = e => { if (e.data && e.data.size) chunks.push(e.data); };
      rec.onstop = () => { clearInterval(tick); const type = rec.mimeType || m || 'audio/webm'; closeMic(); upload(new Blob(chunks, { type }), type.indexOf('mp4') >= 0 ? 'm4a' : 'webm'); };
      rec.start(5000); started = Date.now(); pausedMs = 0; pauseAt = 0; $('#rbTime').textContent = '0:00';
      tick = setInterval(() => { $('#rbTime').textContent = fmt(elapsed()); }, 250);
      mode('rec'); note(''); results(null);
    } catch (e) { note('Could not record: ' + e.message, 'err'); }
  });
  $('#rbPause').addEventListener('click', () => {
    if (!rec) return;
    if (rec.state === 'recording') { rec.pause(); pauseAt = Date.now(); mode('paused'); }
    else if (rec.state === 'paused') { rec.resume(); pausedMs += Date.now() - pauseAt; pauseAt = 0; mode('rec'); }
  });
  $('#rbStop').addEventListener('click', () => { if (rec && rec.state !== 'inactive') { mode('busy'); rec.stop(); } });

  function upload(blob, ext) {
    last = { blob, ext }; mode('busy'); note('Uploading…');
    const fd = new FormData(); fd.append('file', blob, 'recording.' + ext);
    const x = new XMLHttpRequest(); x.open('POST', '/api/audio/' + date);
    x.upload.onprogress = e => { if (e.lengthComputable) note('Uploading ' + Math.round(100 * e.loaded / e.total) + '%'); };
    x.onload = () => { if (x.status === 401) { location.href = '/login'; return; } if (x.status >= 300) { let d = ''; try { d = JSON.parse(x.responseText).detail; } catch (_) { /* */ } failed(d || 'HTTP ' + x.status); return; } note('Processing…'); poll(); };
    x.onerror = () => failed('connection dropped'); x.send(fd);
  }
  function failed(why) { mode('idle'); note('Upload failed (' + why + '). Click here to retry.', 'err'); msg.onclick = () => { msg.onclick = null; if (last) upload(last.blob, last.ext); }; }
  async function poll() {
    try {
      const s = await api('GET', '/api/audio/' + date); show(s);
      if (s.state === 'processing' || (s.state === 'ready' && (s.free || {}).state === 'processing')) { note(s.state === 'processing' ? 'Processing…' : 'Cutting the free version…'); setTimeout(poll, 2000); return; }
      mode('idle');
    } catch (e) { note(e.message, 'err'); mode('idle'); }
  }
  function results(s) { ['#rbPlayFull', '#rbPlayFree', '#rbUse', '#rbHide'].forEach(q => { $(q).hidden = true; }); if (!s) { player.pause(); player.removeAttribute('src'); } }
  function show(s) {
    st = s; results(s.state === 'ready' ? s : null);
    if (s.state === 'error') { note('Processing failed: ' + (s.error || ''), 'err'); return; }
    if (s.state !== 'ready') { if (s.state === 'none' && bar.dataset.mode === 'idle') note(''); return; }
    const fr = s.free || {}, split = s.audience === 'split';
    $('#rbPlayFull').hidden = false; $('#rbPlayFull').dataset.label = (split ? 'Premium ' : '') + fmt(s.duration || 0);
    $('#rbPlayFree').hidden = !(split && fr.state === 'ready'); $('#rbPlayFree').dataset.label = 'Free ' + fmt(fr.duration || 0);
    $('#rbPlayFree').title = fr.state === 'ready' ? 'Kept: ' + (fr.kept || []).join(' · ') + '\nCut: ' + (fr.cut || []).join(' · ') : '';
    paintPlay();
    $('#rbUse').hidden = !!s.approved; $('#rbHide').hidden = !s.approved;
    if (split && fr.state === 'error') note('No free version: ' + fr.error, 'err');
    else note(s.approved ? 'Live' : '', s.approved ? 'ok' : '');
  }
  let playing = null;
  function paintPlay() { ['Full', 'Free'].forEach(w => { const b = $('#rbPlay' + w); b.textContent = (playing === w && !player.paused ? '❚❚ ' : '▶ ') + (b.dataset.label || ''); b.classList.toggle('armed', playing === w && !player.paused); }); }
  function play(w) {
    if (playing === w && !player.paused) { player.pause(); return; }
    const src = '/audio/' + st.date + '.mp3?which=' + (w === 'Free' ? 'free' : 'full') + '&v=' + encodeURIComponent(st.updated || '');
    if (playing !== w || !player.getAttribute('src')) { player.setAttribute('src', src); playing = w; }
    player.play();
  }
  player.addEventListener('play', paintPlay); player.addEventListener('pause', paintPlay); player.addEventListener('ended', paintPlay);
  $('#rbPlayFull').addEventListener('click', () => play('Full')); $('#rbPlayFree').addEventListener('click', () => play('Free'));
  async function approve(on) {
    const b = on ? $('#rbUse') : $('#rbHide'); b.classList.add('busy'); b.disabled = true;
    try { await api('POST', '/api/audio/' + date + '/approve', { on }); show(await api('GET', '/api/audio/' + date)); } catch (e) { note(e.message, 'err'); }
    b.classList.remove('busy'); b.disabled = false;
  }
  $('#rbUse').addEventListener('click', () => approve(true)); $('#rbHide').addEventListener('click', () => approve(false));

  async function start(d) {
    if (!d || d === date) return; date = d; mode('idle');
    try { const s = await api('GET', '/api/audio/' + date); show(s); if (s.state === 'processing' || (s.free || {}).state === 'processing') { mode('busy'); poll(); } } catch (e) { note(e.message, 'err'); }
    try { const p = navigator.permissions && await navigator.permissions.query({ name: 'microphone' }); if (p && p.state === 'granted') await listMics(); } catch (_) { /* Safari: labels appear on first use */ }
  }
  document.addEventListener('noon:date', e => start(e.detail));
  if (window.noonDate) start(window.noonDate);
})();
