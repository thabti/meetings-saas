const { app, BrowserWindow, Tray, Menu, dialog, ipcMain, nativeImage, Notification, shell } = require('electron');
const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');

const HOME = os.homedir();
const DEFAULT_SOURCES = [
  {
    id: 'anarlog',
    kind: 'anarlog',
    name: 'Anarlog',
    path: path.join(HOME, 'Library', 'Application Support', 'Anarlog', 'anarlog.db'),
    enabled: true,
  },
  {
    id: 'granola',
    kind: 'granola',
    name: 'Granola',
    path: path.join(HOME, 'Library', 'Application Support', 'Granola', 'cache-v3.json'),
    enabled: true,
  },
  {
    id: 'drop',
    kind: 'folder',
    name: 'Drop Folder (Zoom / Teams / Otter / VTT)',
    path: path.join(HOME, 'Meetings', 'Drop'),
    enabled: true,
  },
];

let tray = null;
let win = null;
let timer = null;
let syncing = false;
let lastLog = [];

const cfgPath = () => path.join(app.getPath('userData'), 'config.json');
const statePath = () => path.join(app.getPath('userData'), 'state.json');

function readJson(p, fallback) {
  try { return JSON.parse(fs.readFileSync(p, 'utf8')); } catch { return fallback; }
}
function writeJson(p, data) {
  fs.mkdirSync(path.dirname(p), { recursive: true });
  fs.writeFileSync(p, JSON.stringify(data, null, 2), 'utf8');
}

function getConfig() {
  const saved = readJson(cfgPath(), {});
  return {
    serverUrl: saved.serverUrl || '',
    token: saved.token || '',
    userEmail: saved.userEmail || '',
    userName: saved.userName || '',
    intervalSec: saved.intervalSec || 60,
    launchAtLogin: Boolean(saved.launchAtLogin),
    sources: Array.isArray(saved.sources) && saved.sources.length ? saved.sources : DEFAULT_SOURCES,
  };
}

function getSyncState() {
  return readJson(statePath(), { hashes: {}, lastSync: null, totalSynced: 0 });
}

function contentHash(s) {
  return crypto.createHash('sha256').update(s || '', 'utf8').digest('hex').slice(0, 24);
}

function addLog(msg) {
  const entry = `${new Date().toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })} · ${msg}`;
  lastLog = [entry, ...lastLog].slice(0, 25);
  broadcast();
}

// ---------- Multi-source Collectors ----------

function extractProseMirror(node) {
  if (typeof node === 'string') return node;
  if (Array.isArray(node)) return node.map(extractProseMirror).filter(Boolean).join('\n');
  if (node && typeof node === 'object') {
    if (node.type === 'text') return String(node.text || '');
    return (node.content || []).map(extractProseMirror).filter(Boolean).join('\n');
  }
  return '';
}

function collectGranola(filePath) {
  const items = [];
  if (!filePath || !fs.existsSync(filePath)) return items;
  try {
    const raw = JSON.parse(fs.readFileSync(filePath, 'utf8'));
    const cache = typeof raw.cache === 'string' ? JSON.parse(raw.cache) : (raw.cache || raw);
    const state = cache.state || {};
    const docs = state.documents || {};
    const transcripts = state.transcripts || {};
    const list = Array.isArray(docs) ? docs : Object.values(docs);
    for (const doc of list.slice(0, 80)) {
      if (!doc || doc.deleted_at) continue;
      const id = String(doc.id || '');
      const title = String(doc.title || 'Granola Meeting').trim();
      const date = String(doc.created_at || new Date().toISOString()).slice(0, 10);
      const notes = String(doc.notes_markdown || doc.notes_plain || extractProseMirror(doc.notes) || '').trim();
      const tr = Array.isArray(transcripts[id])
        ? transcripts[id].map(s => `${s.source || 'Speaker'}: ${s.text || ''}`).join('\n')
        : '';
      const content = [notes, tr].filter(Boolean).join('\n\n').trim();
      if (content.length < 30) continue;
      const attendees = ((doc.people && doc.people.attendees) || [])
        .map(p => (p && (p.name || p.email)) || '')
        .filter(Boolean);
      items.push({
        external_id: `granola:${id || contentHash(content)}`,
        source: 'granola',
        title,
        meeting_date: /^\d{4}-\d{2}-\d{2}$/.test(date) ? date : new Date().toISOString().slice(0, 10),
        content: content.slice(0, 140000),
        attendees: attendees.slice(0, 20),
      });
    }
  } catch (err) {
    addLog(`Granola skipped: ${err.message}`);
  }
  return items;
}

function collectAnarlog(dbPath) {
  const items = [];
  if (!dbPath || !fs.existsSync(dbPath)) return items;
  try {
    // Use macOS built-in sqlite3 CLI (zero native Node modules required!)
    const tablesOut = execFileSync('sqlite3', [dbPath, "SELECT name FROM sqlite_master WHERE type='table';"], { encoding: 'utf8', timeout: 5000 });
    const tables = tablesOut.split(/\r?\n/).map(s => s.trim());
    const tbl = tables.includes('sessions') ? 'sessions' : (tables.includes('meetings') ? 'meetings' : '');
    if (!tbl) return items;
    const jsonOut = execFileSync('sqlite3', ['-json', dbPath, `SELECT * FROM ${tbl} ORDER BY rowid DESC LIMIT 60;`], { encoding: 'utf8', timeout: 8000, maxBuffer: 20 * 1024 * 1024 });
    const rows = JSON.parse(jsonOut || '[]');
    for (const r of rows) {
      const content = String(r.transcript || r.content || r.notes || '').trim();
      if (content.length < 30) continue;
      const sid = String(r.id || r.session_id || contentHash(content));
      const title = String(r.title || 'Anarlog Meeting').trim();
      const date = String(r.created_at || r.date || new Date().toISOString()).slice(0, 10);
      items.push({
        external_id: `anarlog:${sid}`,
        source: 'anarlog',
        title,
        meeting_date: /^\d{4}-\d{2}-\d{2}$/.test(date) ? date : new Date().toISOString().slice(0, 10),
        content: content.slice(0, 140000),
        attendees: [],
      });
    }
  } catch (err) {
    addLog(`Anarlog skipped: ${err.message}`);
  }
  return items;
}

function collectFolder(dirPath, sourceName) {
  const items = [];
  if (!dirPath || !fs.existsSync(dirPath)) return items;
  try {
    const entries = fs.readdirSync(dirPath, { withFileTypes: true });
    for (const ent of entries) {
      if (!ent.isFile()) continue;
      const ext = path.extname(ent.name).toLowerCase();
      if (!['.vtt', '.srt', '.md', '.txt'].includes(ext)) continue;
      const full = path.join(dirPath, ent.name);
      const content = fs.readFileSync(full, 'utf8').trim();
      if (content.length < 20) continue;
      const st = fs.statSync(full);
      const stem = path.basename(ent.name, ext);
      const mDate = stem.match(/(\d{4}-\d{2}-\d{2})/);
      const title = stem.replace(/^\d{4}-\d{2}-\d{2}[_\-\s]*/, '').replace(/_/g, ' ').trim() || stem;
      items.push({
        external_id: `folder:${path.basename(dirPath)}:${ent.name}`,
        source: sourceName || 'drop_folder',
        title,
        meeting_date: mDate ? mDate[1] : st.mtime.toISOString().slice(0, 10),
        content: content.slice(0, 140000),
        attendees: [],
      });
    }
  } catch (err) {
    addLog(`Folder skipped (${dirPath}): ${err.message}`);
  }
  return items;
}

// ---------- Sync Engine ----------

async function runSync() {
  if (syncing) return { ok: true, pushed: 0 };
  const cfg = getConfig();
  if (!cfg.serverUrl || !cfg.token) {
    updateTray('Setup');
    return { ok: false, error: 'Add your Server URL and Sync Token first.' };
  }

  syncing = true;
  updateTray('Syncing…');
  broadcast();

  const state = getSyncState();
  let items = [];
  for (const src of cfg.sources) {
    if (!src.enabled || !src.path) continue;
    if (src.kind === 'anarlog') items.push(...collectAnarlog(src.path));
    else if (src.kind === 'granola') items.push(...collectGranola(src.path));
    else items.push(...collectFolder(src.path, src.name.toLowerCase().replace(/[^a-z0-9]+/g, '_')));
  }

  let pushed = 0;
  const endpoint = cfg.serverUrl.replace(/\/+$/, '') + '/api/sync/ingest';
  for (const item of items) {
    const h = contentHash(`${item.title}\n${item.content}`);
    if (state.hashes[item.external_id] === h) continue;
    try {
      const resp = await fetch(endpoint, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${cfg.token}` },
        body: JSON.stringify(item),
      });
      if (!resp.ok) {
        const txt = await resp.text();
        addLog(`Error (${resp.status}) on "${item.title}": ${txt.slice(0, 120)}`);
        continue;
      }
      state.hashes[item.external_id] = h;
      pushed++;
      addLog(`Synced (${item.source}): ${item.title}`);
    } catch (err) {
      addLog(`Network error: ${err.message}`);
      break;
    }
  }

  state.lastSync = new Date().toISOString();
  state.totalSynced = (state.totalSynced || 0) + pushed;
  writeJson(statePath(), state);

  // Also trigger cloud Google Workspace sync (Calendar + Drive Meet notes + Gmail)
  try {
    const gResp = await fetch(cfg.serverUrl.replace(/\/+$/, '') + '/api/sync/google', {
      method: 'POST',
      headers: { Authorization: `Bearer ${cfg.token}` },
    });
    if (gResp.ok) addLog('Triggered Google Calendar & Drive sync');
  } catch {}

  syncing = false;
  updateTray(pushed > 0 ? `+${pushed}` : '');
  if (pushed > 0 && Notification.isSupported()) {
    new Notification({ title: 'Meetings Sync', body: `Imported ${pushed} new meeting${pushed === 1 ? '' : 's'} into Meetings Cloud.` }).show();
  }
  broadcast();
  return { ok: true, pushed };
}

// ---------- One-Click Google OAuth Loopback Login ----------

let activeAuthServer = null;

function startGoogleLogin(rawServerUrl) {
  const serverUrl = String(rawServerUrl || '').trim().replace(/\/+$/, '');
  if (!/^https?:\/\/.+/.test(serverUrl)) {
    return Promise.resolve({ ok: false, error: 'Enter a valid Meetings Cloud URL (https://...)' });
  }
  if (activeAuthServer) {
    try { activeAuthServer.close(); } catch {}
    activeAuthServer = null;
  }

  return new Promise((resolve) => {
    const nonce = crypto.randomBytes(18).toString('base64url');
    const srv = http.createServer((req, res) => {
      try {
        const u = new URL(req.url, 'http://127.0.0.1');
        if (u.pathname !== '/callback') {
          res.writeHead(404);
          res.end('Not found');
          return;
        }
        const gotNonce = u.searchParams.get('nonce') || '';
        const token = u.searchParams.get('token') || '';
        const email = u.searchParams.get('email') || '';
        const name = u.searchParams.get('name') || '';
        if (gotNonce !== nonce || !token) {
          res.writeHead(400, { 'Content-Type': 'text/html; charset=utf-8' });
          res.end('<h2>Sign-in failed</h2><p>Invalid state. Please try again from Meetings Sync.</p>');
          return;
        }
        const cfg = getConfig();
        cfg.serverUrl = serverUrl;
        cfg.token = token;
        cfg.userEmail = email;
        cfg.userName = name;
        writeJson(cfgPath(), cfg);
        addLog(`Signed in as ${name || email}`);
        res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
        res.end(`<!doctype html><html><body style="font-family:-apple-system,sans-serif;background:#fffefa;color:#242421;display:grid;place-items:center;min-height:100vh;margin:0"><div style="text-align:center;padding:32px;border:1px solid #e4e3dd;border-radius:14px;background:#fff"><h2>✓ Connected to Meetings Sync</h2><p style="color:#6c6d67">Signed in as <b>${email}</b>. You can close this tab now.</p></div></body></html>`);
        srv.close();
        activeAuthServer = null;
        updateTray();
        if (win) { win.show(); win.focus(); }
        broadcast();
        runSync();
        resolve({ ok: true, email, name });
      } catch (err) {
        res.writeHead(500);
        res.end('Error');
        resolve({ ok: false, error: err.message });
      }
    });

    srv.listen(0, '127.0.0.1', () => {
      activeAuthServer = srv;
      const port = srv.address().port;
      const device = `Meetings Tray (${os.hostname().split('.')[0]})`;
      const startUrl = `${serverUrl}/auth/desktop/start?port=${port}&nonce=${encodeURIComponent(nonce)}&device=${encodeURIComponent(device)}`;
      addLog('Opened browser for Google sign-in…');
      shell.openExternal(startUrl);
      // Auto-close loopback server after 5 minutes if user abandons sign-in
      setTimeout(() => {
        if (activeAuthServer === srv) {
          try { srv.close(); } catch {}
          activeAuthServer = null;
        }
      }, 5 * 60 * 1000);
    });
  });
}

// ---------- macOS Menu-Bar Tray & Window ----------

function makeTrayIcon() {
  // Crisp 18x18 monochrome template SVG icon for macOS menu bar
  const svg = `<svg xmlns="http://www.w3.org/2000/svg" width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="black" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="5" width="18" height="16" rx="3"/><path d="M16 3v4M8 3v4M3 10h18"/></svg>`;
  const img = nativeImage.createFromDataURL('data:image/svg+xml;base64,' + Buffer.from(svg).toString('base64'));
  img.setTemplateImage(true);
  return img;
}

function updateTray(badge = '') {
  if (!tray) return;
  tray.setTitle(badge ? ` ${badge}` : '');
  const cfg = getConfig();
  const st = getSyncState();
  const menu = Menu.buildFromTemplate([
    { label: syncing ? '● Syncing meetings…' : `✓ ${Object.keys(st.hashes || {}).length} meetings synced`, enabled: false },
    { type: 'separator' },
    { label: 'Sync Now', click: () => runSync() },
    { label: 'Configure Sources & Token…', click: () => toggleWindow(true) },
    { label: 'Open Meetings Cloud', enabled: Boolean(cfg.serverUrl), click: () => shell.openExternal(cfg.serverUrl) },
    { type: 'separator' },
    { label: 'Quit Meetings Sync', role: 'quit' },
  ]);
  tray.setContextMenu(menu);
}

function toggleWindow(forceShow = false) {
  if (!win) {
    win = new BrowserWindow({
      width: 460,
      height: 600,
      show: false,
      resizable: false,
      title: 'Meetings Sync',
      backgroundColor: '#fffefa',
      webPreferences: { preload: path.join(__dirname, 'preload.js'), contextIsolation: true, nodeIntegration: false },
    });
    win.loadFile(path.join(__dirname, 'renderer.html'));
    win.on('close', (e) => { if (!app.isQuitting) { e.preventDefault(); win.hide(); } });
  }
  if (forceShow || !win.isVisible()) {
    win.show();
    win.focus();
  } else {
    win.hide();
  }
}

function broadcast() {
  if (win && !win.isDestroyed()) {
    win.webContents.send('status-update', {
      config: getConfig(),
      state: getSyncState(),
      syncing,
      logs: lastLog,
    });
  }
}

function scheduleLoop() {
  if (timer) clearInterval(timer);
  const cfg = getConfig();
  timer = setInterval(() => runSync(), Math.max(15, cfg.intervalSec || 60) * 1000);
}

ipcMain.handle('get-state', () => {
  const cfg = getConfig();
  const sources = cfg.sources.map(s => ({ ...s, exists: Boolean(s.path && fs.existsSync(s.path)) }));
  return { config: { ...cfg, sources }, state: getSyncState(), syncing, logs: lastLog };
});

ipcMain.handle('save-config', (_e, next) => {
  writeJson(cfgPath(), next);
  try { app.setLoginItemSettings({ openAtLogin: Boolean(next.launchAtLogin) }); } catch {}
  scheduleLoop();
  updateTray();
  return { ok: true };
});

ipcMain.handle('login-google', (_e, serverUrl) => startGoogleLogin(serverUrl));

ipcMain.handle('sign-out', () => {
  const cfg = getConfig();
  cfg.token = '';
  cfg.userEmail = '';
  cfg.userName = '';
  writeJson(cfgPath(), cfg);
  addLog('Signed out');
  updateTray('Setup');
  broadcast();
  return { ok: true };
});

ipcMain.handle('pick-path', async (_e, opts) => {
  const properties = opts && opts.file ? ['openFile'] : ['openDirectory', 'createDirectory'];
  const res = await dialog.showOpenDialog({ properties });
  return res.canceled ? '' : res.filePaths[0];
});

ipcMain.handle('sync-now', () => runSync());
ipcMain.handle('open-dashboard', () => {
  const cfg = getConfig();
  if (cfg.serverUrl) shell.openExternal(cfg.serverUrl);
});

app.on('before-quit', () => { app.isQuitting = true; });

app.whenReady().then(() => {
  if (process.platform === 'darwin' && app.dock) app.dock.hide();
  tray = new Tray(makeTrayIcon());
  tray.setToolTip('Meetings Sync — Auto-imports Anarlog, Granola & Drop Folders');
  tray.on('click', () => toggleWindow());
  updateTray();
  scheduleLoop();
  const cfg = getConfig();
  if (!cfg.serverUrl || !cfg.token) toggleWindow(true);
  else runSync();
});
