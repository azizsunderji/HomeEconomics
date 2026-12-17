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
  // saving while recording: each run of the recorder is a "segment" sent to the server in pieces as he reads
  let seg = null, segExt = 'webm', sent = 0, queue = [], pumping = false, savedSecs = 0, failing = 0, broken = false, prior = 0, stopping = false;
  const saved = $('#rbSaved'), sleep = ms => new Promise(r => setTimeout(r, ms));
  function paintSaved() {
    if (!seg) { saved.textContent = ''; return; }
    const total = prior + savedSecs;
    saved.textContent = failing > 1 ? 'not saving, retrying…' : ('saved ' + fmt(total));
    saved.className = 'rb-saved' + (failing > 1 ? ' err' : ' ok');
    saved.title = failing > 1 ? 'The server is not answering. The recording is kept in this page and will be sent when the connection returns. Do not close the page.' : 'This much of the recording is stored on the server.';
  }
  async function pump() {
    if (pumping) return; pumping = true;
    while (queue.length && !broken) {
      const q = queue[0];
      try {
        const r = await fetch('/api/audio/' + date + '/part?seg=' + seg + '&ext=' + segExt + '&offset=' + sent + '&secs=' + q.secs.toFixed(1), { method: 'POST', body: q.blob });
        if (r.status === 401) { location.href = '/login'; return; }
        const d = await r.json();
        if (r.ok && d.ok) { sent = d.size; }
        else if (r.ok && d.size === sent + q.blob.size) { sent = d.size; }     // it had arrived; only the answer was lost
        else if (r.ok) { broken = true; break; }                               // the server's copy does not match: start a fresh segment below
        else throw new Error(d.detail || ('HTTP ' + r.status));
        savedSecs = q.secs; queue.shift(); failing = 0; paintSaved();
      } catch (e) { failing++; paintSaved(); await sleep(Math.min(15000, 1500 * failing)); }
    }
    pumping = false;
    if (broken) {            // resend this run from the copy held in the page, as a new segment
      const old = seg; broken = false; seg = String(Date.now()); sent = 0; savedSecs = 0;
      queue = chunks.map(c => ({ blob: c.blob, secs: c.secs }));
      try { await fetch('/api/audio/' + date + '/segments?seg=' + old, { method: 'DELETE' }); } catch (_) { /* cleaned on finish */ }
      pump();
    }
  }
  async function finishSaved() {
    stopping = true; note('Saving the last seconds…');
    for (let i = 0; i < 2400 && (queue.length || pumping); i++) await sleep(250);     // up to 10 minutes; the page says if it is retrying
    try {
      await api('POST', '/api/audio/' + date + '/finish'); seg = null; prior = 0; paintSaved(); pending(null); note('Processing…'); poll();
    } catch (e) { mode('idle'); note('Could not finish: ' + e.message + '. What was saved is still on the server: reload the page.', 'err'); }
    stopping = false;
  }
  function pending(p) {      // an unfinished recording is on the server
    const has = !!(p && p.segments && p.segments.length);
    prior = has ? p.secs : 0;
    $('#rbFinish').hidden = !has || bar.dataset.mode !== 'idle'; $('#rbDiscard').hidden = !has || bar.dataset.mode !== 'idle';
    $('#rbRec').lastChild.textContent = has ? 'Continue' : 'Rec';
    if (has && bar.dataset.mode === 'idle') { results(null); note('Unfinished recording saved: ' + fmt(p.secs), 'ok'); }
  }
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
  window.addEventListener('beforeunload', ev => { if ((rec && rec.state !== 'inactive') || stopping) { ev.preventDefault(); ev.returnValue = ''; } });
  $('#rbRec').addEventListener('click', async () => {
    try {
      clearTimeout(idleOff); player.pause();
      if (!stream || !stream.active) await openMic(micSel.value || null);
      const m = ['audio/webm;codecs=opus', 'audio/mp4', 'audio/webm'].find(t => window.MediaRecorder && MediaRecorder.isTypeSupported(t)) || '';
      chunks = []; rec = new MediaRecorder(stream, m ? { mimeType: m, audioBitsPerSecond: 192000 } : undefined);
      segExt = (rec.mimeType || m || '').indexOf('mp4') >= 0 ? 'm4a' : 'webm';
      seg = String(Date.now()); sent = 0; queue = []; savedSecs = 0; failing = 0; broken = false;
      rec.ondataavailable = e => { if (e.data && e.data.size) { const c = { blob: e.data, secs: elapsed() }; chunks.push(c); queue.push(c); pump(); } };
      rec.onstop = () => { clearInterval(tick); closeMic(); finishSaved(); };
      rec.start(4000); started = Date.now(); pausedMs = 0; pauseAt = 0; $('#rbTime').textContent = fmt(prior);
      tick = setInterval(() => { $('#rbTime').textContent = fmt(prior + elapsed()); }, 250);
      mode('rec'); note(''); results(null); $('#rbFinish').hidden = true; $('#rbDiscard').hidden = true; paintSaved();
    } catch (e) { note('Could not record: ' + e.message, 'err'); }
  });
  $('#rbPause').addEventListener('click', () => {
    if (!rec) return;
    if (rec.state === 'recording') { rec.pause(); rec.requestData(); pauseAt = Date.now(); mode('paused'); }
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
  $('#rbFinish').addEventListener('click', async () => { mode('busy'); $('#rbFinish').hidden = true; $('#rbDiscard').hidden = true; await finishSaved(); });
  $('#rbDiscard').addEventListener('click', async () => {
    const b = $('#rbDiscard');
    if (!b.classList.contains('armed')) { b.classList.add('armed'); b.textContent = 'Press again'; setTimeout(() => { b.classList.remove('armed'); b.textContent = 'Discard'; }, 4000); return; }
    b.classList.remove('armed'); b.textContent = 'Discard';
    try { await api('DELETE', '/api/audio/' + date + '/segments'); pending(null); note(''); show(await api('GET', '/api/audio/' + date)); } catch (e) { note(e.message, 'err'); }
  });

  async function start(d) {
    if (!d || d === date) return; date = d; mode('idle');
    try { const s = await api('GET', '/api/audio/' + date); show(s); if (s.state === 'processing' || (s.free || {}).state === 'processing') { mode('busy'); poll(); } } catch (e) { note(e.message, 'err'); }
    try { pending(await api('GET', '/api/audio/' + date + '/segments')); } catch (_) { /* older server */ }
    try { const p = navigator.permissions && await navigator.permissions.query({ name: 'microphone' }); if (p && p.state === 'granted') await listMics(); } catch (_) { /* Safari: labels appear on first use */ }
  }
  document.addEventListener('noon:date', e => start(e.detail));
  if (window.noonDate) start(window.noonDate);
})();
