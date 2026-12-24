// Portal web client: browse libraries and play media in the browser.
//
// Served by portal behind `tailscale serve`; the server authorizes every
// request by Tailscale identity, so there is no token or login in here.
// Entry names come from the filesystem: they are only ever rendered with
// textContent, never as HTML.
'use strict';

const API = 'api/v1/';

const $ = (sel) => document.querySelector(sel);
const view = $('#view');
const titleEl = $('#title');
const backBtn = $('#back');
const sortBtn = $('#sort');

// --- small state kept across reloads ---------------------------------------

const session = {
  get(key, fallback) {
    try { return JSON.parse(sessionStorage.getItem(key)) ?? fallback; } catch { return fallback; }
  },
  set(key, value) { sessionStorage.setItem(key, JSON.stringify(value)); },
};
// token -> {name, parent}. Path tokens are opaque, so the folder title and
// the way back up come from here.
let folders = session.get('folders', {});
const saveFolders = () => session.set('folders', folders);

const SORTS = [
  ['name', 'Name'],
  ['mtime', 'Newest first'],
  ['size', 'Largest first'],
];
let sortKey = localStorage.getItem('sort') || 'name';

// --- API -------------------------------------------------------------------

class ApiError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

async function api(endpoint, params) {
  const url = API + endpoint + (params ? '?' + new URLSearchParams(params) : '');
  let res;
  try {
    res = await fetch(url, { credentials: 'same-origin', cache: 'no-store' });
  } catch {
    throw new ApiError(0, "Can't reach portal. Is Tailscale connected on this phone, and is portal running?");
  }
  if (!res.ok) {
    const text = await res.text();
    let message = text;
    try { message = JSON.parse(text).detail ?? text; } catch { /* plain-text body */ }
    throw new ApiError(res.status, String(message || res.statusText));
  }
  return res.json();
}

const streamUrl = (token) => API + 'stream?' + new URLSearchParams({ path: token });
const thumbUrl = (token, css) =>
  API + 'thumbnail?' + new URLSearchParams({ path: token, size: Math.round(css * (window.devicePixelRatio || 1)) });

// --- formatting and playability --------------------------------------------

function formatSize(bytes) {
  if (bytes == null) return '';
  const units = ['B', 'KB', 'MB', 'GB', 'TB'];
  let i = 0;
  let n = bytes;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return (i === 0 ? n : n.toFixed(n < 10 ? 1 : 0)) + ' ' + units[i];
}

function formatTime(s) {
  if (!isFinite(s)) return '';
  s = Math.floor(s);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  const sec = String(s % 60).padStart(2, '0');
  return h ? `${h}:${String(m).padStart(2, '0')}:${sec}` : `${m}:${sec}`;
}

const MIME = {
  mp4: 'video/mp4', m4v: 'video/mp4', mov: 'video/quicktime', webm: 'video/webm',
  mkv: 'video/x-matroska', avi: 'video/x-msvideo',
  mp3: 'audio/mpeg', aac: 'audio/aac', m4a: 'audio/mp4', flac: 'audio/flac',
  ogg: 'audio/ogg', wav: 'audio/wav',
};
const probe = { video: document.createElement('video'), audio: document.createElement('audio') };

// Whether this browser says it can play the container at all. Codecs inside
// it can still fail (the player reports that when it happens).
function playable(entry) {
  if (entry.type === 'photo') return true;
  const ext = entry.name.split('.').pop().toLowerCase();
  const mime = MIME[ext];
  return Boolean(mime && probe[entry.type]?.canPlayType(mime));
}

const HIDDEN = /^(\.|@eaDir$|#recycle$|Thumbs\.db$|desktop\.ini$)/i;

function visible(entries) {
  return entries.filter((e) => !HIDDEN.test(e.name) && (e.type === 'folder' || e.type in probe || e.type === 'photo'));
}

function sorted(entries) {
  const byName = (a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' });
  const cmp = {
    name: byName,
    mtime: (a, b) => (b.mtime ?? 0) - (a.mtime ?? 0) || byName(a, b),
    size: (a, b) => (b.size ?? 0) - (a.size ?? 0) || byName(a, b),
  }[sortKey] || byName;
  return [...entries].sort(cmp);
}

// --- rendering --------------------------------------------------------------

function notice(text, { error = false, action } = {}) {
  const div = document.createElement('div');
  div.className = 'notice' + (error ? ' error' : '');
  div.textContent = text;
  if (action) {
    const btn = document.createElement('button');
    btn.className = 'pill';
    btn.textContent = action.label;
    btn.addEventListener('click', action.run);
    div.append(document.createElement('br'), btn);
  }
  view.replaceChildren(div);
}

function showError(err) {
  if (err.status === 400 && /unknown path token/i.test(err.message)) {
    // Path tokens are minted per server run, so a restart invalidates
    // every saved link. Start again from the top.
    folders = {};
    saveFolders();
    notice('Portal was restarted, so its links changed. Starting again from your libraries.');
    setTimeout(() => go('#/'), 1200);
    return;
  }
  notice(err.message, { error: true, action: { label: 'Try again', run: render } });
}

function folderRow(entry, parent) {
  const node = $('#tpl-folder').content.firstElementChild.cloneNode(true);
  node.querySelector('.name').textContent = entry.name;
  node.addEventListener('click', () => {
    folders[entry.path] = { name: entry.name, parent };
    saveFolders();
    go('#/d/' + entry.path);
  });
  return node;
}

function mediaCard(entry, index, items) {
  const node = $('#tpl-card').content.firstElementChild.cloneNode(true);
  node.classList.add(entry.type);
  const ok = playable(entry);
  if (!ok) node.classList.add('unplayable');
  node.querySelector('.name').textContent = entry.name;
  node.querySelector('.meta').textContent = ok ? formatSize(entry.size) : "Won't play in this browser";
  const img = node.querySelector('img');
  img.addEventListener('error', () => img.classList.add('failed'), { once: true });
  img.src = thumbUrl(entry.path, 200);
  node.querySelector('.badge').textContent = entry.type === 'video' ? '' : entry.type;
  node.addEventListener('click', () => openPlayer(items, index));
  return node;
}

async function renderLibraries() {
  titleEl.textContent = 'Portal';
  backBtn.hidden = true;
  sortBtn.hidden = true;
  notice('Loading…');
  const { libraries } = await api('libraries');
  if (!libraries.length) {
    notice('No libraries are configured. Add folders in the portal settings on your computer.');
    return;
  }
  const frag = document.createDocumentFragment();
  for (const lib of libraries) {
    frag.append(folderRow({ name: lib.name, path: lib.path }, null));
  }
  view.replaceChildren(frag);
}

async function renderFolder(token) {
  const info = folders[token];
  titleEl.textContent = info?.name || 'Folder';
  backBtn.hidden = false;
  sortBtn.hidden = false;
  notice('Loading…');
  const { entries } = await api('browse', { path: token });
  if (location.hash !== '#/d/' + token) return; // navigated away meanwhile

  const shown = sorted(visible(entries));
  const subfolders = shown.filter((e) => e.type === 'folder');
  const media = shown.filter((e) => e.type !== 'folder');

  if (!shown.length) {
    notice('Nothing playable in this folder.');
    return;
  }
  const frag = document.createDocumentFragment();
  for (const f of subfolders) frag.append(folderRow(f, token));
  if (media.length) {
    if (subfolders.length) {
      const label = document.createElement('div');
      label.className = 'section-label';
      label.textContent = `${media.length} item${media.length === 1 ? '' : 's'}`;
      frag.append(label);
    }
    const grid = document.createElement('div');
    grid.className = 'grid';
    media.forEach((m, i) => grid.append(mediaCard(m, i, media)));
    frag.append(grid);
  }
  view.replaceChildren(frag);
}

async function render() {
  closeSortMenu();
  const match = location.hash.match(/^#\/d\/([0-9a-f]+)$/);
  try {
    if (match) await renderFolder(match[1]);
    else await renderLibraries();
  } catch (err) {
    showError(err);
  }
}

function go(hash) {
  if (location.hash === hash) render();
  else location.hash = hash;
}

backBtn.addEventListener('click', () => {
  const match = location.hash.match(/^#\/d\/([0-9a-f]+)$/);
  const parent = match && folders[match[1]]?.parent;
  go(parent ? '#/d/' + parent : '#/');
});

// --- sort menu ---------------------------------------------------------------

let sortMenu = null;
function closeSortMenu() { sortMenu?.remove(); sortMenu = null; }
sortBtn.addEventListener('click', (ev) => {
  ev.stopPropagation();
  if (sortMenu) { closeSortMenu(); return; }
  sortMenu = document.createElement('div');
  sortMenu.className = 'sort-menu';
  sortMenu.setAttribute('role', 'menu');
  for (const [key, label] of SORTS) {
    const b = document.createElement('button');
    b.setAttribute('role', 'menuitemradio');
    b.setAttribute('aria-checked', String(key === sortKey));
    b.textContent = label;
    b.addEventListener('click', () => {
      sortKey = key;
      localStorage.setItem('sort', key);
      render();
    });
    sortMenu.append(b);
  }
  document.body.append(sortMenu);
});
document.addEventListener('click', (ev) => {
  if (sortMenu && !sortMenu.contains(ev.target)) closeSortMenu();
});

// --- player -------------------------------------------------------------------

const player = $('#player');
const stage = $('#player-stage');
const playerTitle = $('#player-title');
const statusEl = $('#player-status');
const prevBtn = $('#player-prev');
const nextBtn = $('#player-next');

let queue = [];
let current = -1;
let mediaEl = null;
let lastSaved = 0;

// Resume points are keyed by name and size, not path token: tokens change
// every time portal restarts.
const resumeKey = (e) => `pos:${e.name}:${e.size}`;

function setStatus(text, error = false) {
  statusEl.textContent = text;
  statusEl.classList.toggle('error', error);
}

function stopMedia() {
  if (mediaEl) {
    mediaEl.pause();
    mediaEl.removeAttribute('src');
    mediaEl.load(); // drops the connection instead of buffering on in the background
    mediaEl = null;
  }
  stage.replaceChildren();
}

async function explainFailure(entry) {
  let codec = '';
  try { codec = (await api('metadata', { path: entry.path })).codec || ''; } catch { /* best effort */ }
  setStatus(`This browser can't play this file${codec ? ` (codec: ${codec})` : ''}.`, true);
}

function show(index) {
  stopMedia();
  resetZoom();
  current = index;
  const entry = queue[index];
  stage.classList.toggle('photo', entry.type === 'photo');
  playerTitle.textContent = entry.name;
  prevBtn.disabled = index <= 0;
  nextBtn.disabled = index >= queue.length - 1;
  setStatus(queue.length > 1 ? `${index + 1} of ${queue.length}` : '');

  if (entry.type === 'photo') {
    const img = document.createElement('img');
    img.alt = entry.name;
    img.addEventListener('error', () => setStatus("Couldn't load this photo.", true));
    img.src = streamUrl(entry.path);
    stage.append(img);
    return;
  }

  const el = document.createElement(entry.type === 'audio' ? 'audio' : 'video');
  el.controls = true;
  el.preload = 'metadata';
  el.playsInline = true;
  el.setAttribute('playsinline', '');
  el.setAttribute('x-webkit-airplay', 'allow');

  el.addEventListener('loadedmetadata', () => {
    const saved = Number(localStorage.getItem(resumeKey(entry)));
    if (saved > 10 && saved < el.duration - 30) {
      el.currentTime = saved;
      setStatus(`Resumed at ${formatTime(saved)}`);
    }
  });
  el.addEventListener('timeupdate', () => {
    const now = Date.now();
    if (now - lastSaved < 5000 || el.currentTime < 10) return;
    lastSaved = now;
    localStorage.setItem(resumeKey(entry), String(Math.floor(el.currentTime)));
  });
  el.addEventListener('ended', () => {
    localStorage.removeItem(resumeKey(entry));
    if (entry.type === 'audio' && current < queue.length - 1) show(current + 1);
  });
  el.addEventListener('error', () => { if (mediaEl === el) explainFailure(entry); });

  if (entry.type === 'audio') {
    const wrap = document.createElement('div');
    wrap.className = 'audio-wrap';
    const art = document.createElement('img');
    art.alt = '';
    art.addEventListener('error', () => { art.style.visibility = 'hidden'; }, { once: true });
    art.src = thumbUrl(entry.path, 420);
    wrap.append(art, el);
    stage.append(wrap);
    if ('mediaSession' in navigator) {
      navigator.mediaSession.metadata = new MediaMetadata({
        title: entry.name.replace(/\.[^.]+$/, ''),
        album: folders[location.hash.slice(4)]?.name || '',
        artwork: [{ src: new URL(thumbUrl(entry.path, 512), location.href).href, sizes: '512x512', type: 'image/jpeg' }],
      });
      navigator.mediaSession.setActionHandler('previoustrack', current > 0 ? () => show(current - 1) : null);
      navigator.mediaSession.setActionHandler('nexttrack', current < queue.length - 1 ? () => show(current + 1) : null);
    }
  } else {
    stage.append(el);
  }

  mediaEl = el;
  el.src = streamUrl(entry.path);
  el.play().catch(() => { /* autoplay refused; the controls are there */ });
}

function openPlayer(items, index) {
  queue = items;
  player.hidden = false;
  document.body.style.overflow = 'hidden';
  // An extra history entry so the phone's back gesture closes the player
  // instead of leaving the folder.
  history.pushState({ player: true }, '');
  show(index);
}

function closePlayer() {
  stopMedia();
  player.hidden = true;
  document.body.style.overflow = '';
  queue = [];
  current = -1;
}

$('#player-close').addEventListener('click', () => {
  if (history.state?.player) history.back(); // popstate closes it
  else closePlayer();
});
prevBtn.addEventListener('click', () => current > 0 && show(current - 1));
nextBtn.addEventListener('click', () => current < queue.length - 1 && show(current + 1));

window.addEventListener('popstate', (ev) => {
  if (!player.hidden && !ev.state?.player) closePlayer();
});
window.addEventListener('hashchange', render);

document.addEventListener('keydown', (ev) => {
  if (player.hidden) return;
  if (ev.key === 'Escape') $('#player-close').click();
  if (queue[current]?.type !== 'photo') return; // arrows seek in video and audio
  if (ev.key === 'ArrowLeft') prevBtn.click();
  if (ev.key === 'ArrowRight') nextBtn.click();
});

// --- photo gestures: pinch to zoom, drag to pan, swipe between photos ---------

const MAX_ZOOM = 8;
let zoom = { scale: 1, x: 0, y: 0 }; // x, y: offset of the photo's centre, in px
let gesture = null; // {type: 'pinch' | 'pan' | 'swipe', ...}

function resetZoom() {
  zoom = { scale: 1, x: 0, y: 0 };
  gesture = null;
}

function photoEl() {
  return queue[current]?.type === 'photo' ? stage.querySelector('img') : null;
}

function applyZoom(img, scale, x, y) {
  scale = Math.min(MAX_ZOOM, Math.max(1, scale));
  // Keep the photo's edges (not its letterbox bars) at or beyond the stage's.
  const w = stage.clientWidth;
  const h = stage.clientHeight;
  const fit = img.naturalWidth ? Math.min(w / img.naturalWidth, h / img.naturalHeight) : 0;
  const maxX = Math.max(0, ((fit ? img.naturalWidth * fit : w) * scale - w) / 2);
  const maxY = Math.max(0, ((fit ? img.naturalHeight * fit : h) * scale - h) / 2);
  zoom = {
    scale,
    x: Math.min(maxX, Math.max(-maxX, x)),
    y: Math.min(maxY, Math.max(-maxY, y)),
  };
  img.style.transform = scale === 1 ? '' : `translate(${zoom.x}px, ${zoom.y}px) scale(${scale})`;
}

// Distance between two fingers, and their midpoint relative to the stage centre.
function pinchOf(touches) {
  const [a, b] = touches;
  const box = stage.getBoundingClientRect();
  return {
    dist: Math.max(1, Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY)),
    x: (a.clientX + b.clientX) / 2 - box.left - box.width / 2,
    y: (a.clientY + b.clientY) / 2 - box.top - box.height / 2,
  };
}

function startPinchOrPan(touches) {
  if (touches.length === 2) {
    gesture = { type: 'pinch', from: pinchOf(touches), zoom };
  } else if (touches.length === 1 && zoom.scale > 1) {
    gesture = { type: 'pan', x: touches[0].clientX, y: touches[0].clientY, zoom };
  } else {
    gesture = null;
  }
}

stage.addEventListener('touchstart', (ev) => {
  if (!photoEl()) { gesture = null; return; }
  startPinchOrPan(ev.touches);
  if (!gesture && ev.touches.length === 1) gesture = { type: 'swipe', x: ev.touches[0].clientX };
}, { passive: true });

stage.addEventListener('touchmove', (ev) => {
  const img = photoEl();
  if (!img || !gesture) return;
  ev.preventDefault(); // or Safari zooms or scrolls the whole page
  const start = gesture.zoom;
  if (gesture.type === 'pinch' && ev.touches.length === 2) {
    const now = pinchOf(ev.touches);
    const scale = Math.min(MAX_ZOOM, Math.max(1, start.scale * now.dist / gesture.from.dist));
    // The point of the photo first under the fingers stays under them.
    const k = scale / start.scale;
    applyZoom(img, scale, now.x - (gesture.from.x - start.x) * k, now.y - (gesture.from.y - start.y) * k);
  } else if (gesture.type === 'pan') {
    const t = ev.touches[0];
    applyZoom(img, start.scale, start.x + t.clientX - gesture.x, start.y + t.clientY - gesture.y);
  }
}, { passive: false });

stage.addEventListener('touchend', (ev) => {
  if (gesture?.type === 'swipe') {
    const dx = ev.changedTouches[0].clientX - gesture.x;
    gesture = null;
    if (Math.abs(dx) >= 50) (dx < 0 ? nextBtn : prevBtn).click();
    return;
  }
  // Lifting one finger of a pinch carries on as a pan, never as a swipe.
  if (gesture) startPinchOrPan(ev.touches);
});
stage.addEventListener('touchcancel', () => { gesture = null; });

// Safari's own page pinch-zoom, which it reports as separate gesture events.
stage.addEventListener('gesturestart', (ev) => { if (photoEl()) ev.preventDefault(); });

// Rotating the phone changes the stage size, and with it the pan limits.
window.addEventListener('resize', () => {
  const img = photoEl();
  if (img) applyZoom(img, zoom.scale, zoom.x, zoom.y);
});

render();
