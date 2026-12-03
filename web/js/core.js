// Shared state, helpers, UI primitives (sheets, toasts), API + WebSocket.
export const tg = window.Telegram?.WebApp || null;

export const S = {
  session: '', uid: 0, chat: 0, admin: false, group: '',
  parts: new Map(), room: { settings: {}, rec: {}, count: 0 },
  music: null, msgs: [], offset: 0, liked: new Set(), unread: 0, // chat = group id, msgs = chat messages
};

// ---------- tiny event bus ----------
const listeners = {};
export const on = (t, fn) => ((listeners[t] ||= []).push(fn), fn);
export const off = (t, fn) => { const l = listeners[t]; const i = l ? l.indexOf(fn) : -1; if (i >= 0) l.splice(i, 1); };
export const emit = (t, d) => (listeners[t] || []).forEach(fn => { try { fn(d); } catch (e) { console.error(e); } });

// ---------- storage (may be unavailable) ----------
export const store = {
  get(k, d) { try { const v = localStorage.getItem('vc:' + k); return v == null ? d : JSON.parse(v); } catch { return d; } },
  set(k, v) { try { localStorage.setItem('vc:' + k, JSON.stringify(v)); } catch {} },
};

// ---------- DOM ----------
// replaceChildren/append that silently skip null/false (lets UI code use `cond ? el : null`)
for (const proto of [Element.prototype, DocumentFragment.prototype]) {
  for (const fn of ['replaceChildren', 'append']) {
    const orig = proto[fn];
    proto[fn] = function (...k) { return orig.apply(this, k.filter(x => x != null && x !== false && x !== '')); };
  }
}
export function h(tag, attrs, ...kids) {
  if (attrs != null && (attrs.nodeType || typeof attrs !== 'object' || Array.isArray(attrs))) { kids.unshift(attrs); attrs = null; }
  const el = document.createElement(tag);
  if (attrs) for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === 'class') el.className = v;
    else if (k === 'style' && typeof v === 'object') { for (const [sk, sv] of Object.entries(v)) sk.startsWith('--') ? el.style.setProperty(sk, sv) : (el.style[sk] = sv); }
    else if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k === 'html') el.innerHTML = v;
    else el.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat()) if (c != null && c !== false) el.append(c.nodeType ? c : document.createTextNode(c));
  return el;
}
export function icon(name, cls = '') {
  const ns = 'http://www.w3.org/2000/svg';
  const s = document.createElementNS(ns, 'svg');
  s.setAttribute('class', 'ico ' + cls);
  const u = document.createElementNS(ns, 'use');
  u.setAttribute('href', '#i-' + name);
  s.append(u);
  return s;
}
export const $ = (s, r = document) => r.querySelector(s);

export function haptic(kind = 'light') {
  try {
    if (['success', 'warning', 'error'].includes(kind)) tg?.HapticFeedback?.notificationOccurred(kind);
    else if (kind === 'select') tg?.HapticFeedback?.selectionChanged();
    else tg?.HapticFeedback?.impactOccurred(kind);
  } catch {}
}

// ---------- formatting ----------
export function fmtTime(s) {
  s = Math.max(0, Math.floor(s || 0));
  const m = Math.floor(s / 60), r = s % 60;
  if (m >= 60) return `${Math.floor(m / 60)}:${String(m % 60).padStart(2, '0')}:${String(r).padStart(2, '0')}`;
  return `${m}:${String(r).padStart(2, '0')}`;
}
export function fmtDur(s) {
  s = Math.round(s || 0);
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m`;
  const hh = Math.floor(m / 60);
  return `${hh}h ${m % 60}m`;
}
export function fmtDate(ts) {
  const d = new Date(ts * 1000);
  const today = new Date();
  const time = d.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' });
  if (d.toDateString() === today.toDateString()) return `Today ${time}`;
  const y = new Date(Date.now() - 864e5);
  if (d.toDateString() === y.toDateString()) return `Yesterday ${time}`;
  return d.toLocaleDateString([], { day: 'numeric', month: 'short' }) + ' ' + time;
}
const GRADS = [['#ff5e62', '#ff9966'], ['#5f72bd', '#9b23ea'], ['#11998e', '#38ef7d'], ['#fc5c7d', '#6a82fb'],
  ['#f7971e', '#ffd200'], ['#00c6ff', '#0072ff'], ['#ee0979', '#ff6a00'], ['#8e2de2', '#4a00e0']];
export function grad(id) {
  const g = GRADS[Math.abs(Number(id) || 0) % GRADS.length];
  return `linear-gradient(135deg, ${g[0]}, ${g[1]})`;
}
export function initials(name = '?') {
  // letters only, whole characters ("🔥 Rahul" used to show half an emoji: a broken "�R")
  const out = [];
  for (const w of String(name || '').trim().split(/\s+/)) {
    const ch = Array.from(w).find(c => /[\p{L}\p{N}]/u.test(c));
    if (ch) out.push(ch.toUpperCase());
    if (out.length === 2) break;
  }
  return out.join('') || '?';
}
export function avatarEl(p, cls = 'img') {
  const el = h('div', { class: cls, style: { '--g': grad(p.uid) } });
  el.textContent = initials(p.name);
  if (p.photo) {
    const img = h('img', { src: p.photo.startsWith('/api/') ? media(p.photo) : p.photo, alt: '', referrerpolicy: 'no-referrer' });
    img.style.opacity = '0';
    img.onload = () => { el.textContent = ''; el.append(img); img.style.opacity = '1'; };
  }
  return el;
}

// ---------- server time ----------
export const serverNow = () => Date.now() / 1000 + S.offset;
export const media = (path) => path + (path.includes('?') ? '&' : '?') + 's=' + encodeURIComponent(S.session);

// ---------- API ----------
export async function api(path, opts = {}) {
  const init = { method: opts.method || (opts.body ? 'POST' : 'GET'), headers: { 'X-Session': S.session } };
  if (opts.body instanceof FormData) init.body = opts.body;
  else if (opts.body) { init.body = JSON.stringify(opts.body); init.headers['Content-Type'] = 'application/json'; }
  const r = await fetch(path, init);
  let data = {};
  try { data = await r.json(); } catch {}
  if (!r.ok) throw Object.assign(new Error(data.error || `Request failed (${r.status})`), { api: true });
  return data;
}

// ---------- WebSocket ----------
let ws = null, wsTimer = null, retryTimer = null, retry = 0, closedByUs = false, asGroup = false;
// this app's own id: closing it ends only this connection, not the same person's app on another phone
export const CID = Math.random().toString(36).slice(2, 12);
const outbox = [];
export function send(msg) {
  if (ws && ws.readyState === 1) ws.send(JSON.stringify(msg));
  else if (outbox.length < 20) outbox.push({ msg, at: Date.now() });
}
// What was tapped while offline is sent on reconnect only if it's still recent. A skip / seek / vote pressed
// minutes ago used to skip the song for everyone the moment the network came back.
const STALE = (m) => /^(music\.|admin\.|rec\.)|^(mic|video|screen|hand|sound|fly|caps|bg)$/.test(m.t || '');
export function connectWS(opts = {}) {
  if (opts.asGroup != null) asGroup = opts.asGroup;
  clearTimeout(retryTimer); retryTimer = null;
  closedByUs = false;
  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  ws = new WebSocket(`${proto}://${location.host}/ws?s=${encodeURIComponent(S.session)}&c=${CID}${asGroup ? '&asg=1' : ''}`);
  ws.onopen = () => {
    retry = 0;
    while (outbox.length) {
      const { msg, at } = outbox.shift();
      if (Date.now() - at < (STALE(msg) ? 8000 : 120000)) ws.send(JSON.stringify(msg));
    }
    syncClock(true);
    clearInterval(wsTimer);
    wsTimer = setInterval(syncClock, 30000);
  };
  ws.onmessage = (e) => {
    let m;
    try { m = JSON.parse(e.data); } catch { return; }
    if (m.t === 'pong') return onPong(m);
    if (m.now && m.t === 'init' && !clock.length) S.offset = m.now - Date.now() / 1000; // rough, until the pings answer
    // the server hands out fresh sessions (on connect and every hour): one from 12 hours ago would expire
    if (m.t === 'init' && m.session) S.session = m.session;
    if (m.t === 'session' && m.s) { S.session = m.s; return; }
    emit('ws:' + m.t, m);
  };
  const sock = ws;
  ws.onclose = (e) => {
    if (sock !== ws) return; // an old socket we already replaced
    clearInterval(wsTimer);
    if (closedByUs) return;
    if (e.code === 4003) return emit('fatal', { title: 'Removed', text: 'You were removed from this voice chat.' });
    if (e.code === 4004) return emit('fatal', { title: 'Locked', text: 'Admins locked this voice chat.' });
    if (e.code === 4005) return emit('fatal', { title: 'Voice chat ended', text: 'An admin ended the voice chat. Open it again from your group to start a new one.' });
    if (e.code === 4001) return emit('fatal', { title: 'Session expired', text: 'Close and reopen the voice chat from your group.' });
    emit('ws:down');
    retry = Math.min(retry + 1, 6);
    retryTimer = setTimeout(() => connectWS(), 500 * 2 ** retry);
  };
}
// Back in the app after the phone paused it: reconnect now instead of waiting out the retry delay
// (that wait was why the song jumped around for a while after coming back).
document.addEventListener('visibilitychange', () => {
  if (document.hidden || closedByUs || !S.session) return;
  if (!ws || ws.readyState > 1) { retry = 0; connectWS(); }
  else syncClock();
});
// connected to the server right now (a song that fails to load while it's away isn't the song's fault)
export const serverUp = () => !!ws && ws.readyState === 1;
export function reconnectWS(opts) { closedByUs = true; try { ws?.close(); } catch {} setTimeout(() => connectWS(opts), 200); }
export function closeWS() { closedByUs = true; clearTimeout(retryTimer); try { ws?.close(); } catch {} }
// Server clock, NTP style: the music timeline is in server time, so every phone must know it well. One slow
// ping used to skew it by 0.1-0.2 s (everyone's music a little apart); now a few pings are sent and the one
// with the fastest round trip wins (the least delay = the least error).
let pingId = 0, clock = [];
const pings = {};
function syncClock(burst = false) {
  if (!ws || ws.readyState !== 1) return; // don't queue clock pings while offline (stale timings)
  const id = ++pingId; pings[id] = Date.now() / 1000; send({ t: 'ping', id });
  for (const k in pings) if (pings[k] < pings[id] - 60) delete pings[k];
  if (burst) for (let i = 1; i < 5; i++) setTimeout(() => syncClock(), i * 250);
}
function onPong(m) {
  const t0 = pings[m.id]; delete pings[m.id];
  if (!t0) return;
  const t1 = Date.now() / 1000;
  clock.push({ off: m.now - (t0 + t1) / 2, rtt: t1 - t0, at: t1 });
  clock = clock.filter(c => t1 - c.at < 300).slice(-12);
  S.offset = clock.reduce((a, b) => (b.rtt < a.rtt ? b : a)).off;
}

// ---------- problem reports ----------
// Things that go wrong on a phone (music errors, stalls, blocked sound, script errors) are sent to the server
// log with the phone type, so a problem like "the song plays but there's no sound" can be found from the logs
// instead of guessed. A few per minute at most, never any personal data beyond what's needed.
const reported = {};
let reportCount = 0;
export function report(kind, detail = '') {
  const now = Date.now();
  if (reportCount > 40 || now - (reported[kind] || 0) < 30000) return;
  reported[kind] = now; reportCount++;
  send({ t: 'diag', kind: String(kind).slice(0, 40), detail: String(detail).slice(0, 300), app: `${tg?.platform || ''} ${tg?.version || ''}`.trim() });
}
// "Script error." with no file is an error inside a script from another site (Telegram's own telegram-web-app.js):
// the browser hides everything about it, it isn't ours and it doesn't touch the app, so it isn't reported.
window.addEventListener('error', (e) => { if (e.filename && !/^Script error\.?$/.test(e.message || '')) report('js', `${e.message} @${e.filename.split('/').pop()}:${e.lineno}`); });
window.addEventListener('unhandledrejection', (e) => {
  // an API call that failed where nobody caught it: say what went wrong instead of nothing happening
  if (e.reason?.api) { toast(e.reason.message, 3000, 'err'); return; }
  report('promise', e.reason?.message || String(e.reason));
});

// ---------- on-screen keyboard ----------
// iPhone (and some Androids) put the keyboard over the page without making it smaller: a text box at the bottom of a
// sheet, or the message box, ended up behind it. --kb is the keyboard's height; sheets and the room sit above it.
if (window.visualViewport) {
  const vv = window.visualViewport;
  const fit = () => {
    const kb = Math.max(0, Math.round(window.innerHeight - vv.height - vv.offsetTop));
    document.documentElement.style.setProperty('--kb', (kb > 80 ? kb : 0) + 'px');
  };
  vv.addEventListener('resize', fit); vv.addEventListener('scroll', fit); fit();
}

// ---------- toasts ----------
export function toast(text, ms = 2600, kind = '') {
  const el = h('div', { class: 'toast' + (kind ? ' ' + kind : '') }, text);
  const box = $('#toasts');
  while (box.children.length >= 2) box.firstChild.remove();
  box.append(el);
  setTimeout(() => { el.classList.add('out'); setTimeout(() => el.remove(), 320); }, ms);
}

// ---------- bottom sheets ----------
const stack = [];
export function sheet({ title = '', body, tall = false, actions = null, onClose = null, cls = '' }) {
  const bd = h('div', { class: 'backdrop' });
  const head = h('div', { class: 'sh-head' }, h('h2', null, title), actions, h('button', { class: 'close-x', 'aria-label': 'Close', onclick: () => close() }, icon('close')));
  const bodyEl = h('div', { class: 'sh-body' });
  if (body) bodyEl.append(body);
  const el = h('div', { class: `sheet ${tall ? 'tall' : ''} ${cls}`, role: 'dialog' }, h('div', { class: 'grab' }, h('i')), head, bodyEl);
  document.body.append(bd, el);
  requestAnimationFrame(() => requestAnimationFrame(() => { bd.classList.add('show'); el.classList.add('show'); }));
  let closed = false;
  function close() {
    if (closed) return; closed = true;
    bd.classList.remove('show'); el.classList.remove('show');
    el.style.transform = '';
    setTimeout(() => { bd.remove(); el.remove(); }, 450);
    const i = stack.indexOf(api_); if (i >= 0) stack.splice(i, 1);
    syncBack();
    onClose?.();
  }
  bd.onclick = close;
  dragToClose(el, [el.querySelector('.grab'), head], close);
  const api_ = { el, body: bodyEl, head, close, setTitle: (t) => (head.querySelector('h2').textContent = t) };
  stack.push(api_);
  syncBack();
  return api_;
}
export function dragToClose(el, handles, close) {
  let y0 = 0, dy = 0, dragging = false;
  const down = (e) => { if (e.target.closest('button,input')) return; dragging = true; y0 = e.clientY; dy = 0; el.style.transition = 'none'; e.target.setPointerCapture?.(e.pointerId); };
  const move = (e) => { if (!dragging) return; dy = Math.max(0, e.clientY - y0); el.style.transform = `translateY(${dy}px)`; };
  const up = () => {
    if (!dragging) return; dragging = false; el.style.transition = '';
    if (dy > 110) close(); else el.style.transform = '';
  };
  handles.filter(Boolean).forEach(hd => { hd.addEventListener('pointerdown', down); hd.addEventListener('pointermove', move); hd.addEventListener('pointerup', up); hd.addEventListener('pointercancel', up); });
}
export const closeTopSheet = () => { const s = stack[stack.length - 1]; if (s) { s.close(); return true; } return false; };
const backHandlers = [];
export function pushBack(fn) { backHandlers.push(fn); syncBack(); return () => { const i = backHandlers.indexOf(fn); if (i >= 0) backHandlers.splice(i, 1); syncBack(); }; }
function syncBack() {
  try { (stack.length || backHandlers.length) ? tg?.BackButton?.show() : tg?.BackButton?.hide(); } catch {}
}
try { tg?.BackButton?.onClick(() => { if (!closeTopSheet()) backHandlers[backHandlers.length - 1]?.(); }); } catch {}

export function confirmBox(text, okLabel = 'OK', danger = false) {
  return new Promise((res) => {
    const body = h('div', null,
      h('p', { style: { margin: '0 0 16px', color: 'var(--fg2)' } }, text),
      h('div', { style: { display: 'grid', gap: '8px' } },
        h('button', { class: 'btn block ' + (danger ? 'danger' : ''), onclick: () => { res(true); s.close(); } }, okLabel),
        h('button', { class: 'btn soft block', onclick: () => s.close() }, 'Cancel')));
    const s = sheet({ title: 'Are you sure?', body, onClose: () => res(false) });
  });
}

export function switchRow(label, sub, value, onchange) {
  const sw = h('span', { class: 'switch' + (value ? ' on' : '') });
  const row = h('button', { class: 'row', role: 'switch', 'aria-checked': String(!!value), onclick: () => {
    const v = !sw.classList.contains('on'); sw.classList.toggle('on', v); row.setAttribute('aria-checked', String(v)); haptic('select'); onchange(v);
  } }, h('span', { class: 'lab' }, label, sub ? h('small', null, sub) : null), sw);
  return row;
}
export function actionRow(ic, label, onclick, cls = '', sub = null) {
  return h('button', { class: 'row ' + cls, onclick }, ic ? icon(ic) : null, h('span', { class: 'lab' }, label, sub ? h('small', null, sub) : null));
}
function copyFallback(text) {
  const t = h('textarea', { readonly: true, style: { position: 'fixed', top: '0', left: '0', opacity: '0', fontSize: '16px' } }, text);
  document.body.append(t);
  // iPhone ignores select() on a textarea: it needs a range (and contentEditable) to copy
  t.contentEditable = 'true';
  const r = document.createRange(); r.selectNodeContents(t);
  const sel = getSelection(); sel.removeAllRanges(); sel.addRange(r);
  t.setSelectionRange(0, text.length);
  let ok = false;
  try { ok = document.execCommand('copy'); } catch {}
  sel.removeAllRanges(); t.remove();
  toast(ok ? 'Copied' : 'Couldn’t copy');
}
export function copyText(text) {
  // writeText returns a promise that rejects (it doesn't throw) when the clipboard is blocked
  if (navigator.clipboard?.writeText) navigator.clipboard.writeText(text).then(() => toast('Copied'), () => copyFallback(text));
  else copyFallback(text);
}

// ---------- full-screen viewer for videos ----------
// Telegram's in-app browser often ignores element.requestFullscreen(), so the video is moved into a
// full-window overlay. A landscape video on a phone held upright is turned sideways to fill the screen,
// and the controls hide themselves (tap to show them again).
export function fullView(el, { label = '', onClose = null, rotate = null } = {}) {
  const home = el.parentNode, next = el.nextSibling;
  let closed = false, hideT = null;
  // rotate: true = turn sideways (landscape), false = upright, null = decide from the video's shape
  let turn = rotate;
  // video + controls live in one box that is turned as a whole, so the buttons are upright when the phone is sideways
  const inner = h('div', { class: 'fv-inner' });
  const ov = h('div', { class: 'fullview', role: 'dialog', 'aria-label': 'Full screen video' }, inner);
  inner.append(h('div', { class: 'fv-bar' }, label ? h('span', { class: 'fv-lbl' }, label) : h('span'),
      h('span', { class: 'fv-btns' },
        h('button', { class: 'fv-close', 'aria-label': 'Rotate', onclick: (e) => { e.stopPropagation(); turn = !ov.classList.contains('rot'); fit(); autoHide(); } }, icon('rotate')),
        h('button', { class: 'fv-close', 'aria-label': 'Exit full screen', onclick: (e) => { e.stopPropagation(); close(); } }, icon('close')))));
  inner.prepend(el);
  document.body.append(ov);
  const fit = () => {
    ov.style.setProperty('--fw', innerWidth + 'px');
    ov.style.setProperty('--fh', innerHeight + 'px');
    const wide = turn ?? (el.videoWidth > el.videoHeight * 1.1);
    // Telegram doesn't let a mini app rotate the screen, so a landscape picture is turned with CSS instead
    // (this used to switch off whenever the browser granted real fullscreen, so nothing rotated)
    ov.classList.toggle('rot', !!wide && innerHeight > innerWidth);
  };
  const autoHide = () => { clearTimeout(hideT); ov.classList.remove('ui-off'); hideT = setTimeout(() => ov.classList.add('ui-off'), 2500); };
  fit(); autoHide();
  el.addEventListener('loadedmetadata', fit);
  el.addEventListener('resize', fit);
  addEventListener('resize', fit);
  ov.addEventListener('click', () => (ov.classList.contains('ui-off') ? autoHide() : (clearTimeout(hideT), ov.classList.add('ui-off'))));
  const unBack = pushBack(close);
  const onFs = () => { fit(); if (!document.fullscreenElement && !document.webkitFullscreenElement && ov._fs) close(); };
  try {
    const req = ov.requestFullscreen || ov.webkitRequestFullscreen;
    const p = req?.call(ov, { navigationUI: 'hide' });
    if (p?.then) p.then(() => {
      ov._fs = true;
      document.addEventListener('fullscreenchange', onFs);
      if (el.videoWidth > el.videoHeight) screen.orientation?.lock?.('landscape').catch(() => {});
      fit();
    }, () => {});
  } catch {}
  el.play?.().catch(() => {});
  function close() {
    if (closed) return; closed = true;
    clearTimeout(hideT);
    unBack();
    el.removeEventListener('loadedmetadata', fit);
    el.removeEventListener('resize', fit);
    removeEventListener('resize', fit);
    document.removeEventListener('fullscreenchange', onFs);
    try { screen.orientation?.unlock?.(); } catch {}
    try { if (document.fullscreenElement) document.exitFullscreen(); } catch {}
    if (onClose) onClose(el);
    else if (home?.isConnected) home.insertBefore(el, next?.parentNode === home ? next : null);
    ov.remove();
    el.play?.().catch(() => {});
  }
  return { close };
}

// ---------- music permissions ("music auth") ----------
// Mirrors the server: admins can do everything; music DJs get their own set; everyone else gets the room defaults.
export function can(perm) {
  if (S.admin) return true;
  const st = S.room?.settings || {};
  const dj = st.music_dj?.[String(S.uid)];
  if (dj && perm in (dj.perms || {})) return !!dj.perms[perm];
  return !!(st.music_everyone || {})[perm];
}
const DENY = {
  add: 'add songs', next: 'play songs next', vote: 'vote to skip', skip_own: 'skip songs', playback: 'control playback',
  queue: 'change the queue', modes: 'change repeat and autoplay', fx_own: 'change the sound', fx: 'change the sound',
  video: 'turn on video for everyone', stop: 'stop the music',
};
// shown in red when someone taps something they aren't allowed to use
export function denied(text) { haptic('error'); toast('🔒 ' + text, 2800, 'err'); }
export function deny(perm) {
  const djs = Object.keys(S.room?.settings?.music_dj || {}).length;
  denied(`Only ${djs ? 'admins and music DJs' : 'admins'} can ${DENY[perm] || 'do that'}`);
}
