/* Housing at Noon editor. Plain JS, no build step.
   Content model: the draft JSON from /api/draft. Summaries are markdown with
   [text](url) links; the contenteditable blocks convert to and from that.
   A link the owner wants to stay live in the free edition carries the
   markdown title "free" — [text](url "free") — and data-free="1" on its
   anchor here (see the "Keep in free edition" box).
   An image is a markdown image on a line of its own, ![caption](url); in the
   editor it is a <figure class="img"> (thumbnail, caption field, remove button)
   that is not editable text, so it never counts as a link.
   A Context box is a paragraph group between a line "::: context" and a line ":::";
   in the editor it is a shaded <div class="ctx"> with a CONTEXT label (14 Oct 2026).
   A pull quote is "::: quote", the quote text, an optional "-- Attribution" line and ":::";
   in the editor it is a <div class="pq"> with a quote field and an attribution field (20 Oct 2026). */
(function () {
  'use strict';
  const $ = (s, el) => (el || document).querySelector(s);
  const $$ = (s, el) => Array.from((el || document).querySelectorAll(s));

  const state = { date: null, version: null, status: null, json: null, dirty: false,
                  saving: false, blocked: false, meta: {} };
  const params = new URLSearchParams(location.search);
  const wanted = params.get('d') || 'today';

  // ── markdown <-> html ─────────────────────────────────────────────
  const esc = s => s.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  const escAttr = s => esc(s).replace(/"/g, '&quot;');
  // [text](url) with an optional markdown title: [text](url "free") marks a
  // link that stays live in the free edition. Only the title "free" is kept
  // (as data-free="1"); any other title is dropped.
  const FREE_TITLE = 'free';
  // Bold and italic (owner, 8 Dec 2026): markdown **bold** and *italic*, the same rule as the email
  // renderer (email_lunch._emphasis). A marker must hug its text; a lone * (a footnote) stays as is.
  const BOLD_RE = /(?<![\w*])\*\*(?=\S)((?:(?!<br><br>)[^\n])+?)(?<=\S)\*\*(?![\w*])/g;
  const ITAL_RE = /(?<![\w*])\*(?=[^\s*])((?:(?!<br><br>)[^\n*])+?)(?<=[^\s*])\*(?![\w*])/g;
  const emphasis = html => html.replace(BOLD_RE, '<strong>$1</strong>').replace(ITAL_RE, '<em>$1</em>');
  function inlineToHtml(text) {
    const re = /\[([^\]]+)\]\((https?:\/\/[^\s)]+)(?:\s+(?:"([^"]*)"|'([^']*)'))?\s*\)/g;
    let out = '', i = 0, m;
    while ((m = re.exec(text))) {
      out += esc(text.slice(i, m.index));
      const title = (m[3] !== undefined ? m[3] : m[4] || '').trim().toLowerCase();
      out += '<a href="' + escAttr(m[2]) + '"' + (title === FREE_TITLE ? ' data-free="1"' : '') + '>' + esc(m[1]) + '</a>';
      i = m.index + m[0].length;
    }
    return emphasis(out + esc(text.slice(i)));
  }
  // ![caption](url) on a line of its own: an image block. The caption is the alt text and may
  // hold markdown links (owner, 4 Nov 2026): ![Rents, from [Apartment List](https://…) data](url).
  // In the editor the caption is a one-line editable field (like a quote's attribution), so the
  // Link / Unlink buttons work on it; capToMd() turns it back into the markdown caption.
  const IMG_RE = /^!\[((?:[^\[\]\n]|\[[^\]\n]*\]\([^)\n]*\)|\[)*)\]\((https?:\/\/[^\s)]+)\)$/;
  function figureHtml(caption, url) {
    return '<figure class="img" contenteditable="false" data-url="' + escAttr(url) + '">' +
      '<img src="' + escAttr(url) + '" alt="">' +
      '<div class="caprow"><div class="cap" contenteditable="true" data-placeholder="Caption (optional)">' + inlineToHtml(caption) + '</div>' +
      '<button type="button" class="ctxmv imgopen" data-act="imgopen" title="Open the full-size image in a new tab">⤢</button>' +  // owner, 7 Dec 2026
      '<button type="button" class="ctxmv" data-act="imgup" title="Move the image up one paragraph (Alt+↑ in the caption)">↑</button>' +
      '<button type="button" class="ctxmv" data-act="imgdown" title="Move the image down one paragraph (Alt+↓ in the caption)">↓</button>' +
      '<button type="button" class="btn icon rm" data-act="rmimg" title="Remove image">✕</button></div></figure>';
  }
  // Context box (owner, 14 Oct 2026): background for readers, set apart as a shaded block.
  // Markdown: a paragraph group between a line "::: context" and a line ":::".
  // In the editor: <div class="ctx"> holding a non-editable label row (CONTEXT and a
  // remove button) and editable paragraphs. An empty box is dropped by htmlToMd.
  const CTX_RE = /^[ \t]*:::[ \t]*context[ \t]*$([\s\S]*?)^[ \t]*:::[ \t]*$/gim;
  const CTX_HEAD = '<div class="ctxhead" contenteditable="false"><span class="ctxlabel">Context</span>' +
    '<span class="ctxbtns">' +
    '<button type="button" class="ctxmv" data-act="ctxup" title="Move the box up one paragraph (Alt+↑)">↑</button>' +
    '<button type="button" class="ctxmv" data-act="ctxdown" title="Move the box down one paragraph (Alt+↓)">↓</button>' +
    '<button type="button" class="ctxrm" data-act="rmctx" title="Remove context box">✕</button></span></div>';
  function parasHtml(md) {
    const paras = String(md || '').split(/\n{2,}/).map(p => p.trim()).filter(Boolean);
    return paras.map(p => {
      const m = IMG_RE.exec(p); if (m) return figureHtml(m[1].trim(), m[2]);
      // bullets (owner, 22 Dec 2026): a paragraph whose every line starts with "- " or "• " is a list
      const lines = p.split('\n').map(l => l.trim()).filter(Boolean);
      if (lines.length && lines.every(l => BULLET_RE.test(l)))
        return '<ul>' + lines.map(l => '<li>' + inlineToHtml(l.replace(BULLET_RE, '')) + '</li>').join('') + '</ul>';
      return '<p>' + inlineToHtml(p).replace(/\n/g, '<br>') + '</p>';
    }).reduce((acc, h) => {
      // neighbouring lists become one list
      const last = acc[acc.length - 1];
      if (last && last.startsWith('<ul>') && h.startsWith('<ul>')) acc[acc.length - 1] = last.slice(0, -5) + h.slice(4);
      else acc.push(h);
      return acc;
    }, []);
  }
  const BULLET_RE = /^[-•]\s+/;
  function ctxHtml(innerMd) {
    const inner = parasHtml(innerMd);
    return '<div class="ctx">' + CTX_HEAD + (inner.length ? inner.join('') : '<p><br></p>') + '</div>';
  }
  // Pull quote (owner, 20 Oct 2026, style B): a named person's verbatim words.
  // Markdown: "::: quote", the quote text, an optional last line "-- Attribution", ":::".
  // In the editor: <div class="pq"> (not editable text, like an image figure) holding a
  // label row (QUOTE, up/down, remove), a textarea for the quote and a one-line editable field
  // for the attribution. The attribution's link (on the speaker's name, to the source; owner,
  // 20 Oct 2026) round-trips like a paragraph's. An empty quote is dropped by htmlToMd.
  const FENCE_RE = /^[ \t]*:::[ \t]*(context|quote)[ \t]*$([\s\S]*?)^[ \t]*:::[ \t]*$/gim;
  const PQ_HEAD = '<div class="ctxhead pqhead"><span class="ctxlabel">Quote</span>' +
    '<span class="ctxbtns">' +
    '<button type="button" class="ctxmv" data-act="pqup" title="Move the quote up one paragraph (Alt+↑)">↑</button>' +
    '<button type="button" class="ctxmv" data-act="pqdown" title="Move the quote down one paragraph (Alt+↓)">↓</button>' +
    '<button type="button" class="ctxrm" data-act="rmpq" title="Remove quote">✕</button></span></div>';
  function quoteParts(inner) {
    const lines = String(inner || '').split('\n').map(l => l.trim()).filter(Boolean);
    let who = '';
    const m = lines.length ? /^(?:--|—)\s*(.+)$/.exec(lines[lines.length - 1]) : null;
    if (m) { who = m[1].trim(); lines.pop(); }
    return { text: lines.join(' '), who };
  }
  function pqHtml(text, who) {
    return '<div class="pq" contenteditable="false">' + PQ_HEAD +
      '<div class="pqrow"><span class="pqmark" aria-hidden="true">“</span><div class="pqfields">' +
      '<textarea class="pqtext" rows="1" placeholder="The quote, word for word (no quotation marks)">' + esc(text || '') + '</textarea>' +
      '<div class="pqwhorow"><span class="pqdash">—</span><div class="pqwho" contenteditable="true" data-placeholder="Name (linked to the source), organisation">' + inlineToHtml(who || '') + '</div></div>' +
      '</div></div></div>';
  }
  function mdToHtml(md) {
    md = String(md || '').replace(/\r/g, '');
    const out = []; let i = 0, m;
    FENCE_RE.lastIndex = 0;
    while ((m = FENCE_RE.exec(md))) {
      const before = parasHtml(md.slice(i, m.index));
      out.push(...before);
      if (m[1].toLowerCase() === 'quote') { const q = quoteParts(m[2]); out.push(pqHtml(q.text, q.who)); }
      else out.push(ctxHtml(m[2]));
      i = m.index + m[0].length;
    }
    const rest = parasHtml(md.slice(i));
    out.push(...rest);
    if (!out.length) return '<p><br></p>';
    // an image, a context box or a quote at either end gets an empty paragraph beside it so
    // the caret has somewhere to go; empty paragraphs are dropped again by htmlToMd
    const blockish = s => s.startsWith('<figure') || s.startsWith('<div class="ctx">') || s.startsWith('<div class="pq"');
    if (blockish(out[0])) out.unshift('<p><br></p>');
    if (blockish(out[out.length - 1])) out.push('<p><br></p>');
    return out.join('');
  }
  // Clipboard HTML -> text plus <a href> only (data-free kept). Returns '' when there is
  // no http(s) link, so the caller falls back to plain text. Several blocks become <p>s.
  function pastedLinksHtml(html) {
    if (!html || !/<a\s[^>]*href\s*=|<(b|strong|i|em)[\s>]/i.test(html)) return '';
    const doc = new DOMParser().parseFromString(html, 'text/html');
    const BLOCK = /^(P|DIV|LI|UL|OL|H[1-6]|BLOCKQUOTE|TR|TABLE|SECTION|ARTICLE|FIGURE)$/;
    const blocks = []; let cur = '', links = 0;
    const flush = () => { if (cur.replace(/<br>/g, '').trim()) blocks.push(cur.replace(/^(<br>)+|(<br>)+$/g, '')); cur = ''; };
    (function walk(node) {
      for (const n of node.childNodes) {
        if (n.nodeType === 3) { cur += esc(n.nodeValue.replace(/\s+/g, ' ')); continue; }
        if (n.nodeType !== 1 || /^(SCRIPT|STYLE|META|TITLE|BUTTON|INPUT|TEXTAREA)$/.test(n.tagName) || n.classList.contains('ctxhead')) continue;
        if (n.tagName === 'BR') { cur += '<br>'; continue; }
        if (n.tagName === 'A' && /^https?:\/\//i.test(n.getAttribute('href') || '') && n.textContent.trim()) {
          links++;
          cur += '<a href="' + escAttr(n.getAttribute('href')) + '"' + (n.hasAttribute('data-free') ? ' data-free="1"' : '') + '>' +
            esc(n.textContent.replace(/\s+/g, ' ')) + '</a>';
          continue;
        }
        if (/^(B|STRONG|I|EM)$/.test(n.tagName) && n.textContent.trim()) {
          // bold / italic survive a cut and paste inside the brief (owner, 8 Dec 2026)
          const t = /^(B|STRONG)$/.test(n.tagName) ? 'strong' : 'em'; links++;
          cur += '<' + t + '>'; walk(n); cur += '</' + t + '>'; continue;
        }
        const block = BLOCK.test(n.tagName);
        if (block) flush();
        walk(n);
        if (block) flush();
      }
    })(doc.body);
    flush();
    if (!links) return '';
    return blocks.length === 1 ? blocks[0] : blocks.map(b => '<p>' + b + '</p>').join('');
  }
  // The caption field as a markdown caption: one line, links as [text](url "free"), stray
  // brackets in the text dropped (they would break the image line), ")" and spaces in a URL encoded.
  function capToMd(el) {
    let out = '';
    (function walk(node) {
      for (const n of node.childNodes) {
        if (n.nodeType === 3) { out += n.nodeValue.replace(/[\[\]]/g, ''); continue; }
        if (n.nodeType !== 1) continue;
        if (n.tagName === 'A') {
          const href = (n.getAttribute('href') || '').replace(/\)/g, '%29').replace(/\s/g, '%20');
          const t = n.textContent.replace(/[\[\]]/g, '').replace(/\s+/g, ' ').trim();
          out += href && t ? '[' + t + '](' + href + (n.hasAttribute('data-free') ? ' "' + FREE_TITLE + '"' : '') + ')' : t;
          continue;
        }
        if (n.tagName === 'BR') { out += ' '; continue; }
        walk(n);
      }
    })(el);
    return out.replace(/ /g, ' ').replace(/\s+/g, ' ').trim();
  }
  function htmlToMd(root) {
    const paras = []; let cur = '';
    const flush = () => { const t = cur.replace(/ /g, ' ').replace(/[ \t]+\n/g, '\n').replace(/\n{2,}/g, '\n').trim(); if (t) paras.push(t); cur = ''; };
    (function walk(node) {
      for (const n of node.childNodes) {
        if (n.nodeType === 3) { cur += n.nodeValue; continue; }
        if (n.nodeType !== 1) continue;
        const tag = n.tagName;
        if (tag === 'BR') { cur += '\n'; continue; }
        if (n.classList.contains('ctxhead')) continue;
        if (tag === 'DIV' && n.classList.contains('ctx')) {
          // a context box: its own paragraphs between the fence lines; an empty box is dropped
          flush();
          const inner = htmlToMd(n);
          if (inner.trim()) paras.push('::: context\n' + inner + '\n:::');
          continue;
        }
        if (tag === 'DIV' && n.classList.contains('pq')) {
          // a pull quote: the text on one line, then "-- attribution" when there is one
          flush();
          const tEl = n.querySelector('textarea.pqtext'), wEl = n.querySelector('.pqwho');
          const text = (tEl ? tEl.value : '').replace(/\s+/g, ' ').trim();
          // the attribution keeps its link (on the speaker's name) as markdown, like a paragraph (owner, 20 Oct 2026)
          const who = (wEl ? htmlToMd(wEl) : '').replace(/\s+/g, ' ').replace(/^(?:--|—)\s*/, '').trim();
          if (text) paras.push('::: quote\n' + text + (who ? '\n-- ' + who : '') + '\n:::');
          continue;
        }
        if (tag === 'FIGURE' && n.classList.contains('img')) {
          flush();
          const capEl = n.querySelector('.cap');
          const cap = capEl ? capToMd(capEl) : '';
          const url = n.getAttribute('data-url') || '';
          if (url) paras.push('![' + cap + '](' + url + ')');
          continue;
        }
        if (tag === 'UL' || tag === 'OL') {
          // bullets (owner, 22 Dec 2026): one paragraph, one "- " line per item
          flush();
          const items = Array.from(n.children).filter(li => li.tagName === 'LI')
            .map(li => htmlToMd(li).replace(/\s*\n+\s*/g, ' ').replace(BULLET_RE, '').trim()).filter(Boolean);
          if (items.length) paras.push(items.map(t => '- ' + t).join('\n'));
          continue;
        }
        if (/^(B|STRONG|I|EM)$/.test(tag)) {
          // bold / italic: markers hug the text (spaces stay outside); no doubled markers when nested in the same style
          const sel = /^(B|STRONG)$/.test(tag) ? 'b,strong' : 'i,em', mark = sel === 'b,strong' ? '**' : '*';
          const outer = n.parentElement && n.parentElement.closest(sel);
          if (outer && root.contains(outer)) { walk(n); continue; }
          const saved = cur; cur = ''; walk(n); const inner = cur; cur = saved;
          const m = /^(\s*)([\s\S]*?)(\s*)$/.exec(inner);
          cur += m[2] ? m[1] + mark + m[2] + mark + m[3] : inner; continue;
        }
        if (tag === 'A') {
          const href = n.getAttribute('href') || '', t = n.textContent;
          const title = n.hasAttribute('data-free') ? ' "' + FREE_TITLE + '"' : '';
          cur += href && t.trim() ? '[' + t + '](' + href + title + ')' : t; continue;
        }
        if (/^(P|DIV|LI|H[1-6]|BLOCKQUOTE|PRE)$/.test(tag)) { flush(); walk(n); flush(); } else walk(n);
      }
    })(root);
    flush();
    return paras.join('\n\n');
  }

  // ── ui helpers ────────────────────────────────────────────────────
  const banner = $('#banner');
  // sticky: the message stays until tapped (used for the subscriber send). Tap any message to close it.
  function say(msg, kind, sticky) {
    banner.textContent = msg; banner.className = 'banner' + (kind ? ' ' + kind : ''); banner.hidden = !msg;
    if (kind === 'ok' && !sticky) setTimeout(() => { if (banner.textContent === msg) banner.hidden = true; }, 6000);
  }
  banner.setAttribute('role', 'status');
  banner.addEventListener('click', () => { if (!banner.classList.contains('busy')) banner.hidden = true; });
  function placeToast() {
    const bar = document.querySelector('.actions');
    if (bar) document.documentElement.style.setProperty('--toast-bottom', (bar.offsetHeight + 12) + 'px');
  }
  window.addEventListener('resize', placeToast);
  // Show a button as working while fn runs; put it back afterwards.
  async function busy(btn, label, fn) {
    const was = btn.textContent; btn.disabled = true; btn.classList.add('busy'); btn.textContent = label;
    try { return await fn(); } finally { btn.classList.remove('busy'); btn.textContent = was; btn.disabled = false; }
  }
  // "Sent at 12:49 pm ET to 7,451 subscribers (4 premium, 7,447 free)."
  function sentMessage(meta) {
    let when = '';
    if (meta.sent_at) {
      const iso = /[zZ]|[+-]\d\d:?\d\d$/.test(meta.sent_at) ? meta.sent_at : meta.sent_at + 'Z';
      when = ' at ' + new Date(iso).toLocaleTimeString('en-US', { timeZone: 'America/New_York', hour: 'numeric', minute: '2-digit' }).toLowerCase() + ' ET';
    }
    const n = v => Number(v).toLocaleString('en-US');
    const m = /(\d+)\/(\d+) \((\d+) premium, (\d+) free\)/.exec(meta.send_log || '');
    if (!m) return 'Sent' + when + '. ' + (meta.send_log || '');
    const who = m[1] === m[2] ? n(m[2]) + ' subscribers' : n(m[1]) + ' of ' + n(m[2]) + ' subscribers';
    return 'Sent' + when + ' to ' + who + ' (' + n(m[3]) + ' premium, ' + n(m[4]) + ' free). Inboxes can take a few minutes.';
  }
  function chip(text, cls) { const c = $('#saveChip'); c.textContent = text; c.className = 'chip' + (cls ? ' ' + cls : ''); }
  function statusChip() {
    const c = $('#statusChip'); c.textContent = state.meta.status_label || '';
    c.className = 'chip ' + (state.status === 'held' ? 'held' : state.status === 'sent' ? 'sent' : '');
    $('#btnHold').textContent = state.status === 'held' ? 'Resume today’s send' : 'Hold today’s send';
    const locked = state.status === 'sent';
    ['#btnHold', '#btnSendNow', '#btnReset'].forEach(s => { $(s).disabled = locked; });
    if (locked) $('#btnSendNow').textContent = 'Sent';
    // after the send: link to the cards page (four PNGs for X, carousel PDF for LinkedIn; 28 Sep 2026)
    $('#sentLine').hidden = !locked;
    if (state.date) $('#lnkCards').href = '/cards/' + state.date;
  }
  function counts() {
    const es = state.json.entries || [];
    const shown = es.filter(e => e.tier !== 'premium').length;
    $('#freeShown').textContent = shown; $('#freeTotal').textContent = es.length;
  }
  async function api(method, path, body) {
    const r = await fetch(path, { method, headers: { 'Content-Type': 'application/json' },
                                  body: body === undefined ? undefined : JSON.stringify(body) });
    if (r.status === 401) { location.href = '/login'; throw new Error('signed out'); }
    let data = null; try { data = await r.json(); } catch (_) { /* no body */ }
    if (!r.ok) { const err = new Error((data && data.detail) || ('HTTP ' + r.status)); err.status = r.status; err.data = data; throw err; }
    return data;
  }

  // ── saving ────────────────────────────────────────────────────────
  let saveTimer = null;
  function touch() {
    if (state.blocked) return;
    state.dirty = true; chip('Unsaved', 'dirty');
    clearTimeout(saveTimer); saveTimer = setTimeout(save, 1200);
  }
  async function save() {
    if (!state.dirty || state.saving || state.blocked) return;
    clearTimeout(saveTimer);
    state.saving = true; chip('Saving…');
    (state.json.entries || []).forEach((e, i) => { e.rank = i + 1; });
    try {
      const data = await api('PUT', '/api/draft/' + state.date, { version: state.version, json: state.json });
      state.version = data.version; state.meta = data; state.dirty = false; chip('Saved');
    } catch (e) {
      if (e.status === 409) {
        state.blocked = true; chip('Stale', 'err');
        say('This draft was changed somewhere else (another tab or phone). Reload to pick up the latest version; edits made here since are not saved.', 'err');
      } else { chip('Save failed', 'err'); say('Save failed: ' + e.message, 'err'); }
    } finally { state.saving = false; if (state.dirty && !state.blocked) touch(); }
  }
  async function ensureSaved() { if (state.dirty) await save(); return !state.dirty; }
  window.addEventListener('beforeunload', ev => { if (state.dirty) { save(); ev.preventDefault(); ev.returnValue = ''; } });
  document.addEventListener('visibilitychange', () => { if (document.hidden && state.dirty) save(); });

  // ── selection / links ─────────────────────────────────────────────
  let savedRange = null, activeEditor = null, pending = null;
  function editorOf(node) { const el = node && (node.nodeType === 1 ? node : node.parentElement); return el ? el.closest('.rich') : null; }
  document.addEventListener('selectionchange', () => {
    const sel = document.getSelection(); if (!sel || !sel.rangeCount) return;
    const r = sel.getRangeAt(0); const ed = editorOf(r.startContainer);
    if (!ed) { showOpenPill(null); return; }
    savedRange = r.cloneRange(); activeEditor = ed;
    $$('.rich a.active').forEach(a => a.classList.remove('active'));
    const a = anchorAt(r); if (a) a.classList.add('active');
    showOpenPill(a);
  });
  // ── open the underlying source ────────────────────────────────────
  // A tap on a linked word places the caret so the word can be edited; the
  // pill offers the link itself. On a desktop, Cmd/Ctrl-click opens it too.
  const openPill = document.createElement('a');
  openPill.className = 'openpill'; openPill.target = '_blank'; openPill.rel = 'noopener'; openPill.hidden = true;
  document.body.appendChild(openPill);
  function showOpenPill(a) {
    const href = a && a.getAttribute('href');
    if (!href) { openPill.hidden = true; return; }
    let host = href; try { host = new URL(href).hostname.replace(/^www\./, ''); } catch (e) { /* keep raw */ }
    openPill.href = href;
    openPill.textContent = 'Open “' + a.textContent.trim() + '” → ' + host + ' ↗';
    const bar = document.querySelector('.actions');
    openPill.style.bottom = ((bar ? bar.offsetHeight : 60) + 10) + 'px';
    openPill.hidden = false;
  }
  document.addEventListener('click', ev => {
    const a = ev.target.closest('.rich a');
    if (a && (ev.metaKey || ev.ctrlKey)) { ev.preventDefault(); window.open(a.getAttribute('href'), '_blank', 'noopener'); }
  });
  function anchorAt(range) {
    const el = range.commonAncestorContainer.nodeType === 1 ? range.commonAncestorContainer : range.commonAncestorContainer.parentElement;
    return el ? el.closest('a') : null;
  }
  function restoreRange(range, ed) {
    // a range inside a quote's attribution or an image caption focuses that field (its own editing host), else the editor
    const el = range.startContainer.nodeType === 1 ? range.startContainer : range.startContainer.parentElement;
    const host = (el && el.closest('.pqwho, figure.img .cap')) || ed;
    host.focus(); const sel = document.getSelection(); sel.removeAllRanges(); sel.addRange(range);
  }
  function unwrap(a) { const p = a.parentNode; while (a.firstChild) p.insertBefore(a.firstChild, a); p.removeChild(a); }
  function toolbarFor(ed) { return ed.parentElement.querySelector('.tools[data-for], .tools'); }
  function linkboxFor(ed) { return ed.parentElement.querySelector('.linkbox'); }
  function freeCheckFor(ed) { return $('input[data-free-check]', linkboxFor(ed)); }
  function setFree(a, on) { if (on) a.setAttribute('data-free', '1'); else a.removeAttribute('data-free'); }
  function keepSelection(btn) { btn.addEventListener('mousedown', ev => ev.preventDefault()); }

  function startLink(ed) {
    const box = linkboxFor(ed), input = $('.url', box), selInfo = $('.sel', box), free = freeCheckFor(ed);
    const r = savedRange && activeEditor === ed ? savedRange : null;
    const a = r ? anchorAt(r) : null;
    if (a) {
      pending = { ed, anchor: a }; selInfo.textContent = 'Editing link on “' + a.textContent + '”'; input.value = a.getAttribute('href') || '';
      free.checked = a.hasAttribute('data-free');
    } else if (r && !r.collapsed && r.toString().trim()) {
      pending = { ed, range: r.cloneRange() }; selInfo.textContent = 'Link “' + r.toString().trim() + '” to:'; input.value = '';
      free.checked = false;
    } else { say('Select a word or phrase first, then press Link.', ''); return; }
    box.hidden = false; fitTitle(input); input.focus();
  }
  function applyLink(ed) {
    const box = linkboxFor(ed), input = $('.url', box), keepFree = freeCheckFor(ed).checked;
    let url = input.value.trim();
    if (url && !/^https?:\/\//i.test(url)) url = 'https://' + url;
    if (!pending || pending.ed !== ed) { box.hidden = true; return; }
    if (!url) { say('Enter a URL, or Cancel.', ''); return; }
    if (pending.anchor) { pending.anchor.setAttribute('href', url); setFree(pending.anchor, keepFree); }
    else {
      const before = new Set($$('a', ed));
      restoreRange(pending.range, ed);
      document.execCommand('createLink', false, url);
      // execCommand may add target/rel or leave the new anchor unselected. Find
      // what it created (any anchor not there before) and set the free flag on it.
      let made = $$('a', ed).filter(a => !before.has(a));
      if (!made.length) { const sel = document.getSelection(); const a = sel && sel.rangeCount ? anchorAt(sel.getRangeAt(0)) : null; if (a) made = [a]; }
      made.forEach(a => setFree(a, keepFree));
    }
    pending = null; box.hidden = true; onRichInput(ed);
  }
  function removeLink(ed) {
    const r = savedRange && activeEditor === ed ? savedRange : null;
    const a = r ? anchorAt(r) : (pending && pending.anchor);
    if (!a) { say('Put the cursor on a linked word first.', ''); return; }
    unwrap(a); pending = null; linkboxFor(ed).hidden = true; onRichInput(ed);
  }
  function wireTools(section, ed) {
    // "Keep in free edition" box: added here so every link box (entries,
    // paper, standfirst) gets it without touching the page markup.
    const box = $('.linkbox', section);
    if (box && !$('input[data-free-check]', box)) {
      const lab = document.createElement('label'); lab.className = 'freeopt';
      const cb = document.createElement('input'); cb.type = 'checkbox'; cb.setAttribute('data-free-check', '');
      lab.appendChild(cb); lab.appendChild(document.createTextNode(' Keep in free edition'));
      box.insertBefore(lab, $('[data-act="apply"]', box));
    }
    $$('.tools .btn, .linkbox .btn', section).forEach(keepSelection);
    section.addEventListener('click', ev => {
      const b = ev.target.closest('[data-act]'); if (!b) return;
      const act = b.dataset.act;
      if (act === 'bold' || act === 'italic') { document.execCommand('styleWithCSS', false, false); document.execCommand(act); }
      else if (act === 'bullets') { ed.focus(); document.execCommand('insertUnorderedList'); onRichInput(ed); }
      else if (act === 'link') startLink(ed);
      else if (act === 'unlink') removeLink(ed);
      else if (act === 'image') startImage(ed);
      else if (act === 'imgopen') { const f = b.closest('figure.img'); if (f && f.dataset.url) window.open(f.dataset.url, '_blank', 'noopener'); }
      else if (act === 'rmimg') { const f = b.closest('figure.img'); if (f) { f.remove(); onRichInput(ed); } }
      else if (act === 'context') insertContext(ed);
      else if (act === 'quote') insertQuote(ed);
      else if (act === 'rmpq') { const q = b.closest('.pq'); if (q) removeContext(ed, q); }
      else if (act === 'pqup' || act === 'pqdown') { const q = b.closest('.pq'); if (q) moveContext(ed, q, act === 'pqup' ? -1 : 1); }
      else if (act === 'rmctx') { const c = b.closest('.ctx'); if (c) removeContext(ed, c); }
      else if (act === 'ctxup' || act === 'ctxdown') { const c = b.closest('.ctx'); if (c) moveContext(ed, c, act === 'ctxup' ? -1 : 1); }
      else if (act === 'imgup' || act === 'imgdown') { const f = b.closest('figure.img'); if (f) moveContext(ed, f, act === 'imgup' ? -1 : 1); }  // owner, 16 Oct 2026: images move like boxes
      else if (act === 'apply') applyLink(ed);
      else if (act === 'cancel') { pending = null; linkboxFor(ed).hidden = true; }
    });
    const input = $('.linkbox .url', section);
    input.addEventListener('keydown', ev => { if (ev.key === 'Enter') { ev.preventDefault(); applyLink(ed); } });
    input.addEventListener('input', () => { if (/[\r\n]/.test(input.value)) input.value = input.value.replace(/[\r\n]+/g, ' '); fitTitle(input); });
    ed.addEventListener('paste', ev => {
      // the quote's text is a plain form field: the browser's own paste (plain text) is right there.
      // The attribution takes a pasted link the way a paragraph does, kept on one line (20 Oct 2026).
      // An image caption is a one-line field too (4 Nov 2026).
      const inCap = !!(ev.target && ev.target.closest && ev.target.closest('figure.img .cap'));
      const inPq = (ev.target && ev.target.closest ? ev.target.closest('.pq') : null) || inCap;
      if (inPq && !inCap && !ev.target.closest('.pqwho')) return;
      // A pasted image (screenshot, copied picture or copied image file) is uploaded and placed at the caret,
      // like the Image button (owner, 15 Dec 2026). Only when the clipboard carries no real text of its own.
      const cd0 = ev.clipboardData;
      const pic = cd0 && !inPq ? Array.from(cd0.files || []).find(f => /^image\//.test(f.type)) : null;
      if (pic) {
        const txt = (cd0.getData('text/plain') || '').trim();
        if (!txt || txt === pic.name) { ev.preventDefault(); pasteImage(ed, pic); return; }
      }
      ev.preventDefault(); const cd = ev.clipboardData || window.clipboardData;
      // Cut and paste inside the brief must not lose links: when the clipboard HTML has
      // http(s) links, insert its text with those links and nothing else.
      const linked = pastedLinksHtml(cd.getData('text/html'));
      if (linked) document.execCommand('insertHTML', false, inPq ? linked.replace(/<\/?p>/g, ' ').replace(/<br>/g, ' ').trim() : linked);
      else document.execCommand('insertText', false, inPq ? cd.getData('text/plain').replace(/\s+/g, ' ') : cd.getData('text/plain'));
    });
    ed.addEventListener('input', ev => {
      if (ev.target && ev.target.matches && ev.target.matches('textarea.pqtext')) {
        // the quote stays one paragraph; the field grows with its text
        if (/[\r\n]/.test(ev.target.value)) ev.target.value = ev.target.value.replace(/[\r\n]+/g, ' ');
        fitTitle(ev.target);
      }
      onRichInput(ed);
    });
    $$('textarea.pqtext', ed).forEach(fitTitle);
    ed.addEventListener('keydown', ev => contextKeydown(ed, ev));
    // the move arrows must not take the caret away from where it is
    ed.addEventListener('mousedown', ev => { if (ev.target.closest('.ctxmv')) ev.preventDefault(); });
  }
  // ── context boxes ─────────────────────────────────────────────────
  // Context button: with whole paragraphs selected, wraps them in a box; otherwise
  // inserts an empty box at the caret (above the paragraph when the caret is at its
  // start, below it at its end, splitting it in the middle). Boxes never nest.
  function caretPlace(node, atEnd) {
    const sel = document.getSelection(); const r = document.createRange();
    r.selectNodeContents(node); r.collapse(!atEnd);
    sel.removeAllRanges(); sel.addRange(r); savedRange = r.cloneRange();
  }
  function newContext() {
    const tmp = document.createElement('div'); tmp.innerHTML = ctxHtml(''); return tmp.firstChild;
  }
  function insertContext(ed) {
    const r = savedRange && activeEditor === ed && ed.contains(savedRange.startContainer) ? savedRange.cloneRange() : null;
    const startEl = r ? (r.startContainer.nodeType === 1 ? r.startContainer : r.startContainer.parentElement) : null;
    if (startEl && startEl.closest('.ctx')) { say('The cursor is already inside a Context box.', ''); return; }
    let box;
    const a = blockOf(r ? r.startContainer : ed, ed), z = r ? blockOf(r.endContainer, ed) : null;
    if (r && !r.collapsed && a && z && a.tagName === 'P' && z.tagName === 'P' && r.toString().trim()) {
      // wrap every paragraph the selection touches (a..z)
      const blocks = []; for (let n = a; n; n = n.nextSibling) { blocks.push(n); if (n === z) break; }
      if (blocks.some(n => n.nodeType === 1 && n.classList.contains('ctx'))) { say('That selection already includes a Context box.', ''); return; }
      box = newContext(); box.lastChild.remove();  // drop the empty paragraph
      a.before(box); blocks.forEach(n => box.appendChild(n));
    } else {
      box = newContext();
      const blk = r ? blockOf(r.startContainer, ed) : null;
      if (!blk) ed.appendChild(box);
      else if (blk.tagName !== 'P') blk.after(box);
      else {
        const anc = anchorAt(r); if (anc) { r.setStartAfter(anc); r.collapse(true); }  // never split a link
        const before = document.createRange(); before.selectNodeContents(blk); before.setEnd(r.startContainer, r.startOffset);
        const rest = document.createRange(); rest.selectNodeContents(blk); rest.setStart(r.startContainer, r.startOffset);
        if (!before.toString().trim() && blk.textContent.trim()) blk.before(box);
        else if (!rest.toString().trim()) blk.after(box);
        else { const p = document.createElement('p'); p.appendChild(rest.extractContents()); blk.after(box); box.after(p); }
      }
    }
    // keep a paragraph on each side so the caret can always leave the box
    if (!box.previousSibling) { const p = document.createElement('p'); p.innerHTML = '<br>'; box.before(p); }
    if (!box.nextSibling) { const p = document.createElement('p'); p.innerHTML = '<br>'; box.after(p); }
    activeEditor = ed; ed.focus();
    caretPlace(box.lastChild, true);
    onRichInput(ed);
  }
  // Quote button (owner, 20 Oct 2026): with whole paragraphs selected, turns them into a
  // pull quote (their text becomes the quote; quotation marks around it are dropped);
  // otherwise inserts an empty quote at the caret, placed as a Context box would be.
  // Never inside a Context box (the email would not render it there).
  function newQuote(text) {
    const tmp = document.createElement('div'); tmp.innerHTML = pqHtml(text || '', ''); return tmp.firstChild;
  }
  function insertQuote(ed) {
    const r = savedRange && activeEditor === ed && ed.contains(savedRange.startContainer) ? savedRange.cloneRange() : null;
    const startEl = r ? (r.startContainer.nodeType === 1 ? r.startContainer : r.startContainer.parentElement) : null;
    if (startEl && startEl.closest('.ctx')) { say('A quote cannot go inside a Context box. Put the cursor in a paragraph outside it.', ''); return; }
    let q;
    const a = blockOf(r ? r.startContainer : ed, ed), z = r ? blockOf(r.endContainer, ed) : null;
    if (r && !r.collapsed && a && z && a.tagName === 'P' && z.tagName === 'P' && r.toString().trim()) {
      const blocks = []; for (let n = a; n; n = n.nextSibling) { blocks.push(n); if (n === z) break; }
      if (blocks.some(n => n.nodeType === 1 && !(n.tagName === 'P'))) { say('Select whole paragraphs of text only (no image, box or quote) to turn them into a quote.', ''); return; }
      const holder = document.createElement('div'); blocks.forEach(n => holder.appendChild(n.cloneNode(true)));
      let text = htmlToMd(holder).replace(/\s+/g, ' ').trim();
      if (text.length > 1 && /^["“]/.test(text) && /["”]$/.test(text)) text = text.slice(1, -1).trim();
      q = newQuote(text);
      a.before(q); blocks.forEach(n => n.remove());
    } else {
      q = newQuote('');
      const blk = r ? blockOf(r.startContainer, ed) : null;
      if (!blk) ed.appendChild(q);
      else if (blk.tagName !== 'P') blk.after(q);
      else {
        const anc = anchorAt(r); if (anc) { r.setStartAfter(anc); r.collapse(true); }  // never split a link
        const before = document.createRange(); before.selectNodeContents(blk); before.setEnd(r.startContainer, r.startOffset);
        const rest = document.createRange(); rest.selectNodeContents(blk); rest.setStart(r.startContainer, r.startOffset);
        if (!before.toString().trim() && blk.textContent.trim()) blk.before(q);
        else if (!rest.toString().trim()) blk.after(q);
        else { const p = document.createElement('p'); p.appendChild(rest.extractContents()); blk.after(q); q.after(p); }
      }
    }
    // keep a paragraph on each side so the caret can always leave the quote
    if (!q.previousSibling) q.before(emptyP());
    if (!q.nextSibling) q.after(emptyP());
    activeEditor = ed;
    const ta = $('textarea.pqtext', q); fitTitle(ta); ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length);
    onRichInput(ed);
  }
  function removeContext(ed, box) {
    const next = box.nextSibling;
    box.remove();
    if (next && next.nodeType === 1) { ed.focus(); caretPlace(next, false); }
    onRichInput(ed);
  }
  // Move a box (or, since 16 Oct 2026, an image figure) one block up (dir -1) or down (+1) among the editor's top-level blocks
  // (paragraphs, images, other boxes; owner, 14 Oct 2026). Empty spacer paragraphs are
  // stepped over because they do not exist in the markdown. At either end it does
  // nothing. The caret stays where it was, and the page does not scroll.
  function isSpacer(n) {
    return n.nodeType === 3 ? !n.nodeValue.trim() :
      n.nodeType === 1 && n.tagName === 'P' && !n.textContent.trim() && !n.querySelector('img,figure');
  }
  function emptyP() { const p = document.createElement('p'); p.innerHTML = '<br>'; return p; }
  function moveContext(ed, box, dir) {
    let t = dir < 0 ? box.previousSibling : box.nextSibling;
    while (t && isSpacer(t)) t = dir < 0 ? t.previousSibling : t.nextSibling;
    if (!t) return false;
    const sx = window.scrollX, sy = window.scrollY;
    const sel = document.getSelection();
    const r = sel && sel.rangeCount && ed.contains(sel.getRangeAt(0).commonAncestorContainer) ? sel.getRangeAt(0) : null;
    const keep = r ? [r.startContainer, r.startOffset, r.endContainer, r.endOffset] : null;
    const oldPrev = box.previousSibling, oldNext = box.nextSibling;
    if (dir < 0) t.before(box); else t.after(box);
    // the gap the box left: two spacer paragraphs side by side become one
    if (oldPrev && oldNext && oldPrev.parentNode === box.parentNode && oldPrev.nextSibling === oldNext && isSpacer(oldPrev) && isSpacer(oldNext)) oldNext.remove();
    // keep a paragraph on each side so the caret can always leave the box
    if (!box.previousSibling) box.before(emptyP());
    if (!box.nextSibling) box.after(emptyP());
    if (keep && ed.contains(keep[0]) && ed.contains(keep[2])) {
      try {
        const nr = document.createRange(); nr.setStart(keep[0], keep[1]); nr.setEnd(keep[2], keep[3]);
        sel.removeAllRanges(); sel.addRange(nr); savedRange = nr.cloneRange(); activeEditor = ed;
      } catch (e) { /* the range no longer fits; leave the selection to the browser */ }
    }
    window.scrollTo(sx, sy);
    onRichInput(ed);
    return true;
  }
  // Backspace in an empty box removes the box; Backspace at the very start of a box's
  // first paragraph does nothing (it would otherwise pull the text out of the box).
  // Alt+↑ / Alt+↓ with the caret inside a box move the box.
  function contextKeydown(ed, ev) {
    const isMove = ev.altKey && !ev.ctrlKey && !ev.metaKey && !ev.shiftKey && (ev.key === 'ArrowUp' || ev.key === 'ArrowDown');
    // In a quote's fields (owner, 20 Oct 2026): Alt+↑/↓ moves the quote, Enter in the quote
    // moves to the attribution (and leaves the attribution), Backspace with both fields
    // empty removes the quote. Everything else is ordinary typing in a form field.
    const pq = ev.target && ev.target.closest ? ev.target.closest('.pq') : null;
    if (pq && ed.contains(pq)) {
      if (isMove) { ev.preventDefault(); moveContext(ed, pq, ev.key === 'ArrowUp' ? -1 : 1); return; }
      if (ev.key === 'Enter') {
        ev.preventDefault();
        if (ev.target.matches('textarea.pqtext')) caretPlace($('.pqwho', pq), true);
        else { const nx = pq.nextSibling; if (nx && nx.nodeType === 1) { ed.focus(); caretPlace(nx, false); } }
        return;
      }
      if (ev.key === 'Backspace' || ev.key === 'Delete') {
        const t = $('textarea.pqtext', pq).value.trim(), w = $('.pqwho', pq).textContent.trim();
        if (!t && !w) { ev.preventDefault(); removeContext(ed, pq); return; }
        if (ev.key === 'Backspace' && ev.target.closest('.pqwho') && !$('.pqwho', pq).textContent.trim()) {
          ev.preventDefault(); const ta = $('textarea.pqtext', pq); ta.focus(); ta.setSelectionRange(ta.value.length, ta.value.length);
        }
      }
      return;
    }
    if (!isMove && ev.key !== 'Backspace' && ev.key !== 'Delete' && ev.key !== 'Enter') return;
    // Alt+arrows typed in an image's caption field move the image (owner, 16 Oct 2026)
    const fig = ev.target && ev.target.closest ? ev.target.closest('figure.img') : null;
    // Enter in a caption stays on one line: it leaves the caption for the paragraph after the image
    if (fig && ed.contains(fig) && ev.key === 'Enter' && ev.target.closest('.cap')) {
      ev.preventDefault(); const nx = fig.nextSibling; if (nx && nx.nodeType === 1) { ed.focus(); caretPlace(nx, false); } return;
    }
    if (ev.key === 'Enter') return;
    if (fig && ed.contains(fig)) { if (isMove) { ev.preventDefault(); moveContext(ed, fig, ev.key === 'ArrowUp' ? -1 : 1); } return; }
    const sel = document.getSelection(); if (!sel || !sel.rangeCount) return;
    const r = sel.getRangeAt(0);
    const el = r.startContainer.nodeType === 1 ? r.startContainer : r.startContainer.parentElement;
    const box = el && el.closest('.ctx'); if (!box || !ed.contains(box)) return;
    if (isMove) { ev.preventDefault(); moveContext(ed, box, ev.key === 'ArrowUp' ? -1 : 1); return; }
    const body = Array.from(box.childNodes).filter(n => !(n.nodeType === 1 && n.classList.contains('ctxhead')));
    const text = body.map(n => n.textContent).join('').replace(/ /g, ' ').trim();
    const hasFig = body.some(n => n.nodeType === 1 && n.querySelector && (n.matches('figure') || n.querySelector('figure')));
    if (!text && !hasFig) { ev.preventDefault(); removeContext(ed, box); return; }
    if (ev.key === 'Backspace' && r.collapsed && body.length) {
      const first = body[0];
      const pre = document.createRange(); pre.selectNodeContents(first); pre.setEnd(r.startContainer, r.startOffset);
      if (first.contains(r.startContainer) && !pre.toString().length) ev.preventDefault();
    }
  }
  // ── images ────────────────────────────────────────────────────────
  // Image button -> the hidden file input (camera roll / files on a phone) ->
  // POST /api/upload -> a <figure> at the caret, splitting the paragraph when
  // the caret is inside one. The caret is remembered before the picker opens
  // because the selection is lost while it is up.
  const fileInput = $('#imgFile');
  let imgTarget = null;
  function startImage(ed) {
    imgTarget = { ed, range: savedRange && activeEditor === ed ? savedRange.cloneRange() : null };
    fileInput.value = ''; fileInput.click();
  }
  function blockOf(node, ed) {
    let el = node.nodeType === 1 ? node : node.parentElement;
    while (el && el.parentElement !== ed) el = el.parentElement;
    return el;
  }
  function insertImage(ed, url, caption, range) {
    const tmp = document.createElement('div'); tmp.innerHTML = figureHtml(caption || '', url);
    const figure = tmp.firstChild;
    const r = range && ed.contains(range.startContainer) ? range.cloneRange() : null;
    const a = r ? anchorAt(r) : null;
    if (a) { r.setStartAfter(a); r.collapse(true); }  // never split a link in two
    const blk = r ? blockOf(r.startContainer, ed) : null;
    if (!blk) ed.appendChild(figure);
    else if (blk.tagName !== 'P') blk.after(figure);
    else {
      const before = document.createRange(); before.selectNodeContents(blk); before.setEnd(r.startContainer, r.startOffset);
      const rest = document.createRange(); rest.selectNodeContents(blk); rest.setStart(r.startContainer, r.startOffset);
      if (!before.toString().trim()) blk.before(figure);          // caret at the start: image above this paragraph
      else if (!rest.toString().trim()) blk.after(figure);        // caret at the end: image below it
      else { const p = document.createElement('p'); p.appendChild(rest.extractContents()); blk.after(figure); figure.after(p); }
    }
    if (!figure.nextSibling) { const p = document.createElement('p'); p.innerHTML = '<br>'; figure.after(p); }
    const after = figure.nextSibling;
    const sel = document.getSelection(); const nr = document.createRange(); nr.setStart(after, 0); nr.collapse(true);
    sel.removeAllRanges(); sel.addRange(nr); savedRange = nr.cloneRange(); activeEditor = ed;
    onRichInput(ed);
    const cap = $('.cap', figure); if (cap) cap.focus();
    return figure;
  }
  async function uploadImage(file) {
    const fd = new FormData(); fd.append('file', file, file.name || 'image');
    const r = await fetch('/api/upload', { method: 'POST', body: fd });
    if (r.status === 401) { location.href = '/login'; throw new Error('signed out'); }
    let data = null; try { data = await r.json(); } catch (_) { /* no body */ }
    if (!r.ok) throw new Error((data && data.detail) || ('HTTP ' + r.status));
    return data;
  }
  async function pasteImage(ed, f) {
    const sel = document.getSelection();
    const range = sel && sel.rangeCount && ed.contains(sel.getRangeAt(0).startContainer) ? sel.getRangeAt(0).cloneRange()
      : (savedRange && activeEditor === ed ? savedRange.cloneRange() : null);
    if (f.size > 8 * 1024 * 1024) { say('That image is over 8 MB.', 'err'); return; }
    say('Uploading pasted image…');
    try {
      const data = await uploadImage(f);
      insertImage(ed, data.url, '', range);
      say('Image added. Type a caption under it, or leave it blank.', 'ok');
    } catch (e) { say('Upload failed: ' + e.message, 'err'); }
  }
  fileInput.addEventListener('change', async () => {
    const f = fileInput.files && fileInput.files[0]; const t = imgTarget; imgTarget = null;
    if (!f || !t) return;
    // Any image type: the server converts HEIC/WebP/GIF/TIFF to PNG and refuses non-images.
    if (f.size > 8 * 1024 * 1024) { say('That image is over 8 MB.', 'err'); fileInput.value = ''; return; }
    say('Uploading ' + (f.name || 'image') + '…');
    try {
      const data = await uploadImage(f);
      insertImage(t.ed, data.url, '', t.range);
      say('Image added. Type a caption under it, or leave it blank.', 'ok');
    } catch (e) { say('Upload failed: ' + e.message, 'err'); }
    fileInput.value = '';
  });
  function onRichInput(ed) {
    const md = htmlToMd(ed);
    const kind = ed.dataset.kind;
    if (kind === 'intro') state.json.intro = md;
    else if (kind === 'summary') state.json.entries[+ed.dataset.idx].summary = md;
    else if (kind === 'paper') state.json.paper_of_the_day.summary = md;
    touch();
  }

  // ── entries ───────────────────────────────────────────────────────
  const FMT_BTNS = '<button class="btn fmt" data-act="bold" title="Bold the selection (⌘B)"><b>B</b></button>' +
    '<button class="btn fmt" data-act="italic" title="Italicize the selection (⌘I)"><i>I</i></button>' +
    '<button class="btn" data-act="bullets" title="Turn the selected paragraphs into bullets, or bullets back into paragraphs">Bullets</button>';
  function toolsHtml() {
    return '<div class="tools">' + FMT_BTNS +
      '<button class="btn" data-act="link">Link</button>' +
      '<button class="btn" data-act="unlink">Unlink</button>' +
      '<button class="btn" data-act="image">Image</button>' +
      '<button class="btn" data-act="context" title="Add a shaded Context box at the cursor (or around the selected paragraphs)">Context</button>' +
      '<button class="btn" data-act="quote" title="Add a pull quote at the cursor (or turn the selected paragraph into one)">Quote</button>' +
      '<span class="spacer"></span>' +
      '<div class="seg"><button data-act="free">Free</button><button data-act="premium">Premium</button></div>' +
      '<span class="move">' +
      '<button class="btn icon" data-act="up" title="Move up">↑</button>' +
      '<button class="btn icon" data-act="down" title="Move down">↓</button>' +
      '<button class="btn icon danger" data-act="delete" title="Delete">✕</button>' +
      '</span></div>' +
      '<div class="linkbox" hidden><div class="sel"></div>' +
      '<textarea class="url" rows="1" placeholder="https://…" inputmode="url" autocapitalize="off" autocomplete="off"></textarea>' +
      '<button class="btn primary" data-act="apply">Apply</button><button class="btn" data-act="cancel">Cancel</button></div>';
  }
  // Titles, link-box URLs and paper fields are one-row textareas so long text wraps on a phone.
  // Height follows the text; the stored value stays single-line (Enter is handled, newlines stripped).
  function fitTitle(t) { t.style.height = 'auto'; t.style.height = t.scrollHeight + 'px'; }
  window.addEventListener('resize', () => $$('.entry .title, .linkbox .url, .field textarea, .rich .pqtext').forEach(fitTitle));
  // "Move to" dropdown in each theme's header (owner, 2 Oct 2026): lists every slot as
  // "N · current title" with the theme's own slot selected; picking a slot removes the theme
  // and inserts it there, so the others shift. Rebuilt on every render, so titles stay current.
  function moveLabel(j, title) {
    let t = String(title || '(untitled)').replace(/\s+/g, ' ').trim();
    if (t.length > 60) t = t.slice(0, 59).trimEnd() + '…';
    return (j + 1) + ' · ' + t;
  }
  function moveToHtml(i) {
    return '<select class="moveto" title="Move to…" aria-label="Move to slot">' +
      (state.json.entries || []).map((e, j) =>
        '<option value="' + j + '"' + (j === i ? ' selected' : '') + '>' + esc(moveLabel(j, e.title)) + '</option>').join('') +
      '</select>';
  }
  function moveEntry(from, to) {
    const es = state.json.entries;
    if (from === to || to < 0 || to >= es.length) return;
    const [it] = es.splice(from, 1); es.splice(to, 0, it);
    // the screen stays where it is (owner, 2 Oct 2026): no jump to the moved theme
    const y = window.scrollY;
    touch(); renderEntries();
    window.scrollTo(0, y);
  }
  // ── theme order list at the top (owner, 21 Dec 2026): every theme with its tier; reorder by dragging a row or with
  // the arrows, switch free/premium with one press, press a title to jump to the theme. It edits state.json.entries,
  // the same list the theme sections below edit, and is redrawn with them.
  function setTier(i, tier) {
    const es = state.json.entries; if (!es[i]) return;
    es[i].tier = tier;
    const y = window.scrollY; touch(); renderEntries(); window.scrollTo(0, y);
  }
  function renderOutline() {
    const host = $('#outline'); if (!host) return;
    const es = state.json.entries || [];
    host.innerHTML = es.map((e, i) => {
      const prem = e.tier === 'premium';
      return '<div class="orow' + (prem ? ' premium' : '') + '" draggable="true" data-idx="' + i + '">' +
        '<span class="ogrip" title="Drag to reorder" aria-hidden="true">⋮⋮</span>' +
        '<span class="onum">' + (i + 1) + '</span>' +
        '<a class="otitle" href="#" data-act="jump">' + esc(e.title || 'Untitled') + '</a>' +
        '<button class="otier ' + (prem ? 'premium' : 'free') + '" data-act="tier" title="Switch between free and premium">' + (prem ? 'Premium' : 'Free') + '</button>' +
        '<button class="obtn" data-act="up" aria-label="Move up"' + (i === 0 ? ' disabled' : '') + '>↑</button>' +
        '<button class="obtn" data-act="down" aria-label="Move down"' + (i === es.length - 1 ? ' disabled' : '') + '>↓</button>' +
        '<button class="obtn odel" data-act="delete" aria-label="Delete theme" title="Delete this theme (it moves to Deleted themes and can be restored)">×</button></div>';
    }).join('');
    if (host.dataset.wired) return;
    host.dataset.wired = '1';
    host.addEventListener('click', ev => {
      const b = ev.target.closest('[data-act]'), row = ev.target.closest('.orow'); if (!b || !row) return;
      const i = +row.dataset.idx, act = b.dataset.act;
      if (act === 'jump') { ev.preventDefault(); const sec = $$('#entries .entry')[i]; if (sec) sec.scrollIntoView({ behavior: 'smooth', block: 'start' }); }
      else if (act === 'tier') setTier(i, state.json.entries[i].tier === 'premium' ? 'free' : 'premium');
      else if (act === 'up') moveEntry(i, i - 1);
      else if (act === 'down') moveEntry(i, i + 1);
      else if (act === 'delete') {
        // owner, 22 Dec 2026: delete from the order list; same effect as the theme's own Delete (restorable below)
        const es = state.json.entries, [gone] = es.splice(i, 1);
        (state.json._deleted_entries = state.json._deleted_entries || []).push(gone);
        const y = window.scrollY; touch(); renderEntries(); window.scrollTo(0, y);
      }
    });
    let from = null;
    const clear = () => $$('.orow', host).forEach(r => r.classList.remove('over-top', 'over-bottom', 'dragging'));
    host.addEventListener('dragstart', ev => {
      const row = ev.target.closest('.orow'); if (!row) return;
      from = +row.dataset.idx; row.classList.add('dragging');
      ev.dataTransfer.effectAllowed = 'move'; ev.dataTransfer.setData('text/plain', String(from));
    });
    host.addEventListener('dragover', ev => {
      const row = ev.target.closest('.orow'); if (from === null || !row) return;
      ev.preventDefault();
      const r = row.getBoundingClientRect(), top = ev.clientY < r.top + r.height / 2;
      $$('.orow', host).forEach(x => x.classList.remove('over-top', 'over-bottom'));
      row.classList.add(top ? 'over-top' : 'over-bottom');
    });
    host.addEventListener('drop', ev => {
      const row = ev.target.closest('.orow'); if (from === null || !row) return;
      ev.preventDefault();
      const r = row.getBoundingClientRect(); let to = +row.dataset.idx + (ev.clientY < r.top + r.height / 2 ? 0 : 1);
      if (from < to) to -= 1;
      const f = from; from = null; clear(); moveEntry(f, to);
    });
    host.addEventListener('dragend', () => { from = null; clear(); });
  }
  function renderEntries() {
    const host = $('#entries'); host.innerHTML = '';
    (state.json.entries || []).forEach((e, i) => {
      const sec = document.createElement('section');
      sec.className = 'entry' + (e.tier === 'premium' ? ' premium' : ''); sec.dataset.idx = i;
      const pills = (e.news_outlets || []).slice(0, 6).join(' · ');
      sec.innerHTML =
        '<div class="head"><span class="num">' + (i + 1) + '</span>' +
        '<textarea class="title" rows="1" placeholder="Title">' + esc(e.title || '') + '</textarea>' +
        moveToHtml(i) + '</div>' +
        '<div class="meta">' + esc(e.origin === 'cluster' ? 'From social' : 'From news') + (pills ? ' · ' + esc(pills) : '') + '</div>' +
        '<div class="scan" data-idx="' + i + '"></div>' +
        '<div class="rich" contenteditable="true" data-kind="summary" data-idx="' + i + '">' + mdToHtml(e.summary) + '</div>' +
        toolsHtml() + '<div class="social" data-idx="' + i + '"></div>';
      host.appendChild(sec);
      const ed = $('.rich', sec);
      wireTools(sec, ed);
      renderScan(i); renderSocial(i);
      const title = $('.title', sec); fitTitle(title);
      title.addEventListener('keydown', ev => { if (ev.key === 'Enter') { ev.preventDefault(); title.blur(); } });
      title.addEventListener('input', () => {
        if (/[\r\n]/.test(title.value)) title.value = title.value.replace(/[\r\n]+/g, ' ');
        fitTitle(title); state.json.entries[i].title = title.value; touch();
        $$('#entries .moveto').forEach(s => { if (s.options[i]) s.options[i].textContent = moveLabel(i, title.value); });
        const ot = $$('#outline .otitle')[i]; if (ot) ot.textContent = title.value || 'Untitled';
      });
      $('.moveto', sec).addEventListener('change', ev => moveEntry(i, +ev.target.value));
      const seg = $('.seg', sec); seg.children[e.tier === 'premium' ? 1 : 0].classList.add('on', e.tier === 'premium' ? 'premium' : 'free');
      sec.addEventListener('click', ev => {
        const b = ev.target.closest('[data-act]'); if (!b) return;
        const act = b.dataset.act, es = state.json.entries;
        if (act === 'free' || act === 'premium') {
          es[i].tier = act; sec.classList.toggle('premium', act === 'premium');
          Array.from(seg.children).forEach(c => c.className = ''); b.className = 'on ' + act;
          counts(); touch(); renderOutline();
        } else if (act === 'up' && i > 0) { [es[i - 1], es[i]] = [es[i], es[i - 1]]; touch(); renderEntries(); }
        else if (act === 'down' && i < es.length - 1) { [es[i + 1], es[i]] = [es[i], es[i + 1]]; touch(); renderEntries(); }
        else if (act === 'delete') {
          const [gone] = es.splice(i, 1); (state.json._deleted_entries = state.json._deleted_entries || []).push(gone);
          touch(); renderEntries();
        }
      });
    });
    renderDeleted(); counts(); renderOutline();
  }
  // ── scannable summary (owner, 18 Dec 2026): What happened / Why it matters / My take, drafted automatically, edited
  // here, saved with the draft; Redraft redoes them from the theme's current text. The highlight lives inside each line
  // (stored as ==words==, shown as a yellow mark): select words and press Highlight (or Cmd/Ctrl+Shift+H) to mark or
  // unmark them, so editing a line never means retyping its highlight. Free readers see only the first sentence of My
  // take on premium themes; an empty take drops the line.
  // ── chart post for X and LinkedIn (owner, 28 Dec 2026): "select one theme to be posted on X and LinkedIn. Once I
  // select it ... edit the text that gets posted. When HousingAtNoon goes out, it should take that and post it."
  // The choice lives on the theme as social_post {text, signup}; only one theme carries it. social_post.py posts it
  // after the send: this text, then the sign-up line and link, with the theme's first chart attached.
  const DEFAULT_SIGNUP = "This is from today's Housing at Noon, my free weekday email on the housing market. Get it here:";  // keep in step with social_post.py
  const SIGNUP_SHOWN = 'https://homeeconomics.us/noon';
  function plainScan(t) { return (t || '').replace(/==/g, '').replace(/\s+/g, ' ').trim(); }
  function firstChart(e) { const m = /!\[[^\]]*\]\((https?:\/\/[^\s)]+)\)/.exec(e.summary || ''); return m ? m[1] : ''; }
  function socialDefault(e) {
    const s = e.scan || {};
    return [plainScan(s.what_happened), plainScan(s.my_take)].filter(Boolean).join('\n\n') || (e.title || '');
  }
  function renderSocial(i) {
    const box = $('.social[data-idx="' + i + '"]'); if (!box) return;
    const e = state.json.entries[i], sp = e.social_post, img = firstChart(e);
    if (!sp) {
      box.innerHTML = '<button class="btn" data-social="on"' + (img ? '' : ' disabled') + '>Post this theme on X, LinkedIn, Bluesky and Substack</button>' +
        (img ? '' : ' <span class="muted">Needs a chart in this theme.</span>');
      const b = $('[data-social="on"]', box);
      b.addEventListener('click', () => {
        const es = state.json.entries;
        es.forEach(x => { delete x.social_post; });
        e.social_post = { text: socialDefault(e), signup: DEFAULT_SIGNUP };
        touch(); es.forEach((_, k) => renderSocial(k));
        say('This theme will be posted on X, LinkedIn, Bluesky and Substack when the edition goes out. Edit the text below.', 'ok');
      });
      return;
    }
    const full = () => (sp.text || '').trim() + '\n\n' + (sp.signup || DEFAULT_SIGNUP).trim() + ' ' + SIGNUP_SHOWN;
    box.innerHTML = '<div class="scanhead"><span class="sub">Post on X, LinkedIn, Bluesky and Substack</span>' +
      '<button class="btn" data-social="off">Do not post this theme</button></div>' +
      '<div class="socrow">' + (img ? '<img class="socimg" src="' + esc(img) + '" alt="The chart that will be attached">' : '<p class="muted">This theme has no chart now, so nothing will be posted.</p>') +
      '<div class="socedit"><label class="muted" for="soctext' + i + '">Post text</label>' +
      '<textarea class="soctext" id="soctext' + i + '" rows="6">' + esc(sp.text || '') + '</textarea>' +
      '<label class="muted" for="socsign' + i + '">Sign-up line (the link is added after it)</label>' +
      '<textarea class="socsign" id="socsign' + i + '" rows="2">' + esc(sp.signup || DEFAULT_SIGNUP) + '</textarea>' +
      '<div class="muted soccount"></div></div></div>' +
      '<div class="muted">Goes out with the chart on X, LinkedIn, Bluesky and Substack Notes as soon as the edition is sent. The post as it will read:</div>' +
      '<pre class="socprev"></pre>';
    const ta = $('.soctext', box), sg = $('.socsign', box);
    const refresh = () => {
      $('.socprev', box).textContent = full();
      const head = (sp.text || '').trim().length;
      $('.soccount', box).textContent = head + ' characters before the sign-up line. X shows the first 280, then "Show more". Bluesky allows 300 in all, so it gets a shorter sign-up line and only the sentences that fit.';
    };
    ta.addEventListener('input', () => { sp.text = ta.value; touch(); refresh(); });
    sg.addEventListener('input', () => { sp.signup = sg.value.replace(/\s+/g, ' '); touch(); refresh(); });
    $('[data-social="off"]', box).addEventListener('click', () => { delete e.social_post; touch(); renderSocial(i); say('No theme is set to post on social media.', 'ok'); });
    refresh();
  }
  const SCAN_FIELDS = [['what_happened', 'What happened'], ['why_it_matters', 'Why it matters'],
                       ['my_take', 'My take (shown as "My take: ..."; free readers see only its first sentence on premium themes; leave empty for none)']];
  const removedTakes = new Map();   // entry -> the take that × Remove took away, for Undo remove
  function scanToHtml(t) { return esc(t || '').replace(/==(.+?)==/g, '<mark>$1</mark>').replace(/==/g, ''); }
  function scanFromEl(el) {
    let out = '';
    el.childNodes.forEach(n => {
      if (n.nodeType === 3) out += n.textContent;
      else if (n.nodeName === 'MARK') { const t = n.textContent; out += t.trim() ? '==' + t + '==' : t; }
      else out += n.textContent || '';
    });
    return out.replace(/\s+/g, ' ').replace(/====/g, '').trim();
  }
  function foldOldHighlights(s) {
    // summaries drafted before inline highlights kept the phrase separately: put it into its line once
    const h = s.highlights || {};
    SCAN_FIELDS.forEach(([k]) => {
      const line = s[k] || '', p = h[k];
      if (p && line.indexOf('==') < 0 && line.indexOf(p) >= 0) s[k] = line.replace(p, '==' + p + '==');
    });
    s.highlights = {};
  }
  function toggleMark(line) {
    const sel = window.getSelection(); if (!sel.rangeCount) return false;
    const r = sel.getRangeAt(0);
    if (!line.contains(r.commonAncestorContainer)) return false;
    const anc = r.commonAncestorContainer.nodeType === 1 ? r.commonAncestorContainer : r.commonAncestorContainer.parentElement;
    const inMark = anc.closest('mark');
    // owner, 21 Dec 2026: one highlight per line. Selected words take the highlight and any earlier one in the line
    // goes, always (a selection is never a removal). Only the cursor inside the highlight with nothing selected
    // removes it.
    if (inMark && line.contains(inMark) && r.collapsed) { unwrap(inMark); line.normalize(); return true; }
    if (r.collapsed || !r.toString().trim()) return false;
    const frag = r.extractContents();
    frag.querySelectorAll('mark').forEach(m => unwrap(m));
    const m = document.createElement('mark'); m.dataset.fresh = '1'; m.appendChild(frag); r.insertNode(m);
    Array.from(line.querySelectorAll('mark')).forEach(x => { if (x !== m && !x.contains(m)) unwrap(x); });
    // a selection made inside the old highlight leaves the new mark nested in it: lift it out
    let p = m.parentElement.closest('mark');
    while (p && line.contains(p)) { unwrap(p); p = m.parentElement.closest('mark'); }
    delete m.dataset.fresh;
    sel.removeAllRanges(); line.normalize(); return true;
  }
  function renderScan(i) {
    const box = $('.scan[data-idx="' + i + '"]'); if (!box) return;
    const e = state.json.entries[i], s = e.scan;
    if (!s) {
      box.innerHTML = '<div class="scanhead"><span class="sub">Summary</span><button class="btn" data-scan="redraft">Draft summary</button></div>' +
                      '<p class="muted">No summary yet: this theme shows in the old style until it has one.</p>';
    } else {
      foldOldHighlights(s);
      box.innerHTML = '<div class="scanhead"><span class="sub">Summary</span><span class="scanbtns">' +
        '<button class="btn hlbtn" data-scan="mark" title="Select words in a line, then press this (or Cmd/Ctrl+Shift+H)">Highlight</button>' +
        '<button class="btn" data-scan="redraft">Redraft from text</button></span></div>' +
        SCAN_FIELDS.map(([k, lab]) =>
          '<div class="field scanf"><label>' + esc(lab) +
          ' <button class="xbtn nohl" data-nohl="' + k + '" title="Take the highlight off this line">No highlight</button>' +
          (k === 'my_take' ? (removedTakes.has(e) && !s.my_take
              ? ' <button class="xbtn undo" data-undo="my_take" title="Put the take back">Undo remove</button>'
              : ' <button class="xbtn" data-clear="my_take" title="No take for this theme">&times; Remove</button>') : '') + '</label>' +
          '<div class="sline" contenteditable="true" data-k="' + k + '">' + scanToHtml(s[k]) + '</div></div>'
        ).join('');
    }
    const lines = $$('.sline', box);
    const commit = line => { e.scan[line.dataset.k] = scanFromEl(line); e.scan.edited = true; touch(); };
    lines.forEach(line => {
      line.addEventListener('input', () => commit(line));
      line.addEventListener('keydown', ev => {
        if (ev.key === 'Enter') { ev.preventDefault(); line.blur(); }
        if ((ev.metaKey || ev.ctrlKey) && ev.shiftKey && (ev.key === 'h' || ev.key === 'H')) {
          ev.preventDefault(); if (toggleMark(line)) commit(line);
        }
      });
      line.addEventListener('paste', ev => {
        ev.preventDefault();
        const t = (ev.clipboardData || window.clipboardData).getData('text/plain').replace(/\s+/g, ' ');
        document.execCommand('insertText', false, t);
      });
    });
    const mb = $('[data-scan="mark"]', box);
    if (mb) {
      mb.addEventListener('mousedown', ev => ev.preventDefault());    // keep the selection in the line
      mb.addEventListener('click', ev => {
        ev.preventDefault();
        const sel = window.getSelection();
        const line = lines.find(l => sel.rangeCount && l.contains(sel.getRangeAt(0).commonAncestorContainer));
        if (!line) { say('Select some words in a summary line first, then press Highlight.', 'err'); return; }
        if (toggleMark(line)) commit(line);
      });
    }
    // owner, 22 Dec 2026: one press takes a line's highlight away (a line may go out with none)
    $$('[data-nohl]', box).forEach(nb => {
      nb.addEventListener('mousedown', ev => ev.preventDefault());
      nb.addEventListener('click', ev => {
        ev.preventDefault();
        const line = lines.find(l => l.dataset.k === nb.dataset.nohl); if (!line) return;
        const marks = Array.from(line.querySelectorAll('mark'));
        if (!marks.length) { say('This line has no highlight.', 'ok'); return; }
        marks.forEach(m => unwrap(m)); line.normalize(); commit(line);
        say('Highlight taken off. Select words and press Highlight to add one back.', 'ok');
      });
    });
    const xb = $('[data-clear="my_take"]', box);
    if (xb) xb.addEventListener('click', ev => {
      ev.preventDefault();
      removedTakes.set(e, e.scan.my_take);
      e.scan.my_take = ''; e.scan.edited = true; touch(); renderScan(i);
      say('Take removed. Click Undo remove to put it back.', 'ok');
    });
    const ub = $('[data-undo="my_take"]', box);
    if (ub) ub.addEventListener('click', ev => {
      ev.preventDefault(); if (!removedTakes.has(e)) return;
      e.scan.my_take = removedTakes.get(e); removedTakes.delete(e);
      e.scan.edited = true; touch(); renderScan(i); say('Take restored.', 'ok');
    });
    const rb = $('[data-scan="redraft"]', box);
    rb.addEventListener('click', async () => {
      const cur = state.json.entries[i];
      if (cur.scan && cur.scan.edited && !confirmInline(rb)) return;
      try {
        const r = await busy(rb, 'Drafting…', () => api('POST', '/api/scan/draft', { title: cur.title || '', summary: cur.summary || '' }));
        cur.scan = r; touch(); renderScan(i); say('Summary redrafted from the current text.', 'ok');
      } catch (err) { say('Redraft failed: ' + err.message, 'err'); }
    });
  }
  function confirmInline(btn) {
    // Redraft replaces hand edits: the first tap arms the button, a second tap within 4 s redrafts.
    if (btn.dataset.armed === '1') { btn.dataset.armed = ''; return true; }
    btn.dataset.armed = '1'; const old = btn.textContent; btn.textContent = 'Tap again to replace your edits';
    setTimeout(() => { btn.dataset.armed = ''; btn.textContent = old; }, 4000);
    return false;
  }
  function renderDeleted() {
    const host = $('#deleted'); host.innerHTML = '';
    (state.json._deleted_entries || []).forEach((e, i) => {
      const row = document.createElement('div'); row.className = 'deleted';
      row.innerHTML = '<span class="t">' + esc(e.title || '(untitled)') + (e._deleted_reason ? ' <span class="muted" style="font-size:12px">(' + esc(e._deleted_reason) + ')</span>' : '') + '</span><button class="btn">Restore</button>';
      $('button', row).addEventListener('click', () => {
        const [back] = state.json._deleted_entries.splice(i, 1); back.tier = back.tier || 'premium';
        state.json.entries.push(back); touch(); renderEntries();
      });
      host.appendChild(row);
    });
  }

  // ── odds and ends (owner, 19 Dec 2026) ────────────────────────────
  // One row per piece: source, headline, link. × removes a row (kept under "Removed" with Restore).
  function renderOdds() {
    const host = $('#odds'); host.innerHTML = '';
    const rows = state.json.odds_ends = state.json.odds_ends || [];
    const gone = state.json._removed_odds = state.json._removed_odds || [];
    if (!rows.length) host.innerHTML = '<p class="muted">No pieces today.</p>';
    rows.forEach((r, i) => {
      const row = document.createElement('div'); row.className = 'oddrow';
      const f = (k, ph, extra) => '<textarea class="odd-' + k + '" data-k="' + k + '" rows="1" placeholder="' + ph + '"' + (extra || '') + '>' + esc(r[k] || '') + '</textarea>';
      row.innerHTML = '<div class="oddhead"><span class="oddnum">' + (i + 1) + '</span>' + f('source', 'Source') +
        (i > 0 ? '<button class="btn" data-odd="up" title="Move up">↑</button>' : '') +
        '<button class="btn xbtn" data-odd="x">× Remove</button></div>' +
        f('headline', 'Headline') + f('url', 'https://…', ' inputmode="url" autocapitalize="off" autocomplete="off"');
      host.appendChild(row);   // attached first, so fitTitle measures real heights
      $$('textarea[data-k]', row).forEach(t => {
        fitTitle(t);
        t.addEventListener('keydown', ev => { if (ev.key === 'Enter') { ev.preventDefault(); t.blur(); } });
        t.addEventListener('input', () => {
          if (/[\r\n]/.test(t.value)) t.value = t.value.replace(/[\r\n]+/g, ' ');
          fitTitle(t); r[t.dataset.k] = t.value; touch();
        });
      });
      $('[data-odd="x"]', row).addEventListener('click', () => { gone.push(rows.splice(i, 1)[0]); touch(); renderOdds(); });
      const up = $('[data-odd="up"]', row);
      if (up) up.addEventListener('click', () => { const [m] = rows.splice(i, 1); rows.splice(i - 1, 0, m); touch(); renderOdds(); });
    });
    gone.forEach((r, i) => {
      const row = document.createElement('div'); row.className = 'deleted';
      row.innerHTML = '<span class="t">' + esc(r.headline || '(untitled)') + ' <span class="muted" style="font-size:12px">(removed)</span></span><button class="btn">Restore</button>';
      $('button', row).addEventListener('click', () => { rows.push(gone.splice(i, 1)[0]); touch(); renderOdds(); });
      host.appendChild(row);
    });
  }

  // ── paper of the day ──────────────────────────────────────────────
  function renderPaper() {
    const host = $('#paper'); host.innerHTML = '';
    const p = state.json.paper_of_the_day;
    if (!p || !p.title) {
      const removed = state.json._removed_paper;
      host.innerHTML = '<p class="muted">No paper today.' + (removed ? ' <button class="btn" id="paperRestore">Restore “' + esc(removed.title) + '”</button>' : '') + '</p>';
      const b = $('#paperRestore'); if (b) b.addEventListener('click', () => { state.json.paper_of_the_day = state.json._removed_paper; delete state.json._removed_paper; touch(); renderPaper(); });
      return;
    }
    const f = (k, label) => '<div class="field"><label>' + label + '</label><textarea data-k="' + k + '" rows="1"' + (k === 'url' ? ' inputmode="url" autocapitalize="off" autocomplete="off"' : '') + '>' + esc(p[k] || '') + '</textarea></div>';
    host.innerHTML = f('title', 'Title') + f('authors', 'Authors') + f('publication', 'Publication') + f('url', 'URL') +
      '<div class="sub">Summary</div><div class="rich" contenteditable="true" data-kind="paper">' + mdToHtml(p.summary) + '</div>' +
      '<div class="tools">' + FMT_BTNS + '<button class="btn" data-act="link">Link</button><button class="btn" data-act="unlink">Unlink</button>' +
      '<button class="btn" data-act="image">Image</button>' +
      '<button class="btn" data-act="context" title="Add a shaded Context box at the cursor (or around the selected paragraphs)">Context</button>' +
      '<button class="btn" data-act="quote" title="Add a pull quote at the cursor (or turn the selected paragraph into one)">Quote</button>' +
      '<span class="spacer"></span><button class="btn danger" id="paperRemove">Remove paper</button></div>' +
      '<div class="linkbox" hidden><div class="sel"></div><textarea class="url" rows="1" placeholder="https://…" inputmode="url" autocapitalize="off" autocomplete="off"></textarea>' +
      '<button class="btn primary" data-act="apply">Apply</button><button class="btn" data-act="cancel">Cancel</button></div>';
    $$('textarea[data-k]', host).forEach(t => {
      fitTitle(t);
      t.addEventListener('keydown', ev => { if (ev.key === 'Enter') { ev.preventDefault(); t.blur(); } });
      t.addEventListener('input', () => {
        if (/[\r\n]/.test(t.value)) t.value = t.value.replace(/[\r\n]+/g, ' ');
        fitTitle(t); p[t.dataset.k] = t.value; touch();
      });
    });
    wireTools(host, $('.rich', host));
    $('#paperRemove').addEventListener('click', () => { state.json._removed_paper = p; state.json.paper_of_the_day = null; touch(); renderPaper(); });
  }

  // ── actions ───────────────────────────────────────────────────────
  // First tap turns the button yellow ("Tap again to confirm"); the second runs fn with the button shown as busy.
  function twoTap(btn, label, fn, busyLabel) {
    let armed = null;
    const disarm = () => { armed = null; btn.classList.remove('armed'); btn.textContent = label; };
    btn.addEventListener('click', async () => {
      if (btn.classList.contains('busy')) return;
      if (armed) { clearTimeout(armed); disarm(); await busy(btn, busyLabel || 'Working…', fn); if (state.meta) statusChip(); return; }
      // statusChip() (above) relabels Send now as 'Sent' and disables it after a successful send; busy() had put the old label back.
      btn.classList.add('armed'); btn.textContent = 'Tap again to confirm'; armed = setTimeout(disarm, 4000);
    });
  }
  async function openPreview(tier) {
    if (!(await ensureSaved())) { say('Could not save before preview.', 'err'); return; }
    window.open('/preview/' + state.date + '?tier=' + tier, '_blank');
  }
  async function sendTest(tier, btn) {
    if (btn && btn.classList.contains('busy')) return;
    await busy(btn, 'Sending…', async () => {
      if (!(await ensureSaved())) { say('Could not save before sending.', 'err'); return; }
      say('Sending the ' + tier + ' edition to you…', 'busy');
      try { const r = await api('POST', '/api/draft/' + state.date + '/send-test', { tier }); say('Sent the ' + tier + ' edition to ' + r.to + '.', 'ok'); }
      catch (e) { say('Test send failed: ' + e.message, 'err'); }
    });
  }
  function applyMeta(data) {
    state.meta = data; state.status = data.status; state.version = data.version; statusChip();
    $('#footnote').textContent = 'Draft from brief #' + (data.source_id || '?') + ' · version ' + data.version +
      ' · noon send mode: ' + data.send_mode + (data.sent_at ? ' · sent ' + data.sent_at.slice(0, 16).replace('T', ' ') + ' UTC' : '');
  }

  function wireActions() {
    $('#btnPreviewFree').addEventListener('click', () => openPreview('free'));
    $('#btnPreviewPremium').addEventListener('click', () => openPreview('premium'));
    $('#btnPdf').addEventListener('click', async () => { if (!(await ensureSaved())) { say('Could not save before the PDF.', 'err'); return; } window.open('/pdf/' + state.date, '_blank'); });
    $('#btnCards').addEventListener('click', async () => {
      if (!(await ensureSaved())) { say('Could not save before the cards.', 'err'); return; }
      say('Rendering cards… this takes about half a minute.');
      window.open('/cards/' + state.date, '_blank');
    });
    $('#btnTestFree').addEventListener('click', e => sendTest('free', e.currentTarget));
    $('#btnTestPremium').addEventListener('click', e => sendTest('premium', e.currentTarget));
    $('#btnHold').addEventListener('click', async () => {
      const next = state.status === 'held' ? 'draft' : 'held';
      try { const r = await api('POST', '/api/draft/' + state.date + '/status', { status: next }); applyMeta(r); say(next === 'held' ? 'Held. Today’s edition will not send until you resume it.' : (r.notice || 'Resumed. It sends at 11:59 am ET.'), 'ok'); }
      catch (e) { say(e.message, 'err'); }
    });
    twoTap($('#btnSendNow'), 'Send now', async () => {
      if (!(await ensureSaved())) { say('Could not save before sending.', 'err'); return; }
      say('Sending to all subscribers… this takes about a minute. Keep this page open.', 'busy');
      try { applyMeta(await api('POST', '/api/draft/' + state.date + '/send-now', { confirm: true })); say(sentMessage(state.meta), 'ok', true); }
      catch (e) { say('Send failed: ' + e.message, 'err'); }
    }, 'Sending to subscribers…');
    twoTap($('#btnReset'), 'Discard edits and rebuild', async () => {
      try { const d = await api('POST', '/api/draft/' + state.date + '/reset'); load(d); say('Rebuilt from the stored brief. Your edits were discarded.', 'ok'); }
      catch (e) { say(e.message, 'err'); }
    }, 'Rebuilding…');
  }

  // ── load ──────────────────────────────────────────────────────────
  function load(data) {
    window.noonDate = data.date;
    state.date = data.date; state.json = data.json; state.dirty = false; state.blocked = false;
    applyMeta(data);
    $('#dateLabel').textContent = data.date_label;
    document.title = 'Housing at Noon — ' + data.date_label;
    const intro = $('#intro'); intro.innerHTML = mdToHtml(state.json.intro || '');
    renderEntries(); renderOdds(); renderPaper(); chip('Saved');
  }
  async function boot() {
    placeToast();
    wireTools($('.standfirst'), $('#intro'));
    wireActions();
    try { load(await api('GET', '/api/draft?d=' + encodeURIComponent(wanted))); }
    catch (e) {
      chip('No draft', 'err');
      say((e.message || 'No draft.') + ' The pipeline runs at 7:00 ET; the draft appears here a few minutes after. Reload to check again.', 'err');
    }
  }
  boot();
})();
