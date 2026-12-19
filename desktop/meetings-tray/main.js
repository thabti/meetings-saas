const { app, BrowserWindow, Tray, Menu, dialog, ipcMain, nativeImage, Notification, session, shell, desktopCapturer } = require('electron');
const crypto = require('crypto');
const fs = require('fs');
const http = require('http');
const os = require('os');
const path = require('path');
const { execFileSync } = require('child_process');
const { MeetingDetector } = require('./detector');
const { detectAnarlogInstallation, checkWhisperInstalled, installWhisperRuntime, listModels, downloadModel, deleteModel, transcribeWav } = require('./transcriber');

const HOME = os.homedir();
const MEETINGS_DIR = path.join(HOME, '.meetings');
const TRANSCRIPTS_DIR = path.join(MEETINGS_DIR, 'transcripts');
const DEFAULT_SOURCES = [
  {
    id: 'anarlog',
    kind: 'anarlog',
    name: 'Anarlog',
    path: path.join(HOME, 'Library', 'Application Support', 'anarlog', 'app.db'),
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
let detectedCall = null;
let calendarEvents = [];
let recentMeetings = [];
let recState = { active: false, transcribing: false, file: '', bytes: 0, title: '', startedAt: null, stream: null };

const cfgPath = () => path.join(app.getPath('userData'), 'config.json');
const statePath = () => path.join(app.getPath('userData'), 'state.json');
const modelsDir = () => path.join(app.getPath('userData'), 'models');
const recsDir = () => path.join(app.getPath('userData'), 'recordings');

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
    serverUrl: saved.serverUrl || process.env.MEETINGS_CLOUD_URL || '',
    token: saved.token || '',
    userEmail: saved.userEmail || '',
    userName: saved.userName || '',
    intervalSec: saved.intervalSec || 60,
    syncDays: typeof saved.syncDays === 'number' ? saved.syncDays : 14,
    launchAtLogin: Boolean(saved.launchAtLogin),
    detectMode: saved.detectMode || 'notify', // 'off' | 'notify' | 'auto'
    activeModel: saved.activeModel || 'base.en-q8_0',
    deleteAudioAfterTranscribe: saved.deleteAudioAfterTranscribe !== false,
    sources: Array.isArray(saved.sources) && saved.sources.length ? saved.sources : DEFAULT_SOURCES,
  };
}

function getSyncState() {
  return readJson(statePath(), { hashes: {}, lastSync: null, totalSynced: 0 });
}

// local calendar day (not UTC: a recording at 01:00 in Dubai belongs to today, not yesterday)
function localDate(d) {
  const x = d instanceof Date ? d : new Date(d);
  if (isNaN(x)) return '';
  return `${x.getFullYear()}-${String(x.getMonth() + 1).padStart(2, '0')}-${String(x.getDate()).padStart(2, '0')}`;
}
// ISO time with offset from an ISO string, epoch seconds or epoch ms ('' if unknown)
function isoTime(v) {
  if (v === null || v === undefined || v === '') return '';
  const n = typeof v === 'number' ? v : (/^\d+(\.\d+)?$/.test(String(v)) ? Number(v) : NaN);
  const d = isNaN(n) ? new Date(String(v)) : new Date(n < 1e12 ? n * 1000 : n);
  return isNaN(d) ? '' : d.toISOString();
}

function contentHash(s) {
  return crypto.createHash('sha256').update(s || '', 'utf8').digest('hex').slice(0, 24);
}

// ---------- Local Transcript Archive (~/.meetings/transcripts/) ----------

function slugifyTitle(s) {
  return String(s || 'meeting')
    .toLowerCase()
    .replace(/[^a-z0-9]+/g, '-')
    .replace(/^-+|-+$/g, '')
    .slice(0, 48) || 'meeting';
}

function yamlStr(v) {
  return JSON.stringify(String(v ?? ''));
}

function saveLocalTranscript(opts) {
  fs.mkdirSync(TRANSCRIPTS_DIR, { recursive: true });
  const started = opts.startedAt ? new Date(opts.startedAt) : new Date();
  const dateStr = localDate(started) || localDate(new Date());
  const hh = String(started.getHours()).padStart(2, '0');
  const mm = String(started.getMinutes()).padStart(2, '0');
  const filePath = opts.existingPath || path.join(
    TRANSCRIPTS_DIR,
    `${dateStr}_${hh}-${mm}_${slugifyTitle(opts.title)}.md`
  );
  // Avoid clobbering an unrelated file on same-minute collisions when creating new
  let targetPath = filePath;
  if (!opts.existingPath && fs.existsSync(targetPath)) {
    targetPath = targetPath.replace(/\.md$/, `_${Date.now().toString().slice(-4)}.md`);
  }
  const frontmatter = [
    '---',
    `title: ${yamlStr(opts.title || 'Recorded Meeting')}`,
    `date: ${yamlStr(dateStr)}`,
    `start_time: ${yamlStr(opts.startedAt || '')}`,
    `end_time: ${yamlStr(opts.endedAt || '')}`,
    `duration_sec: ${Math.max(0, Math.round(Number(opts.durationSec || 0)))}`,
    `model: ${yamlStr(opts.model || '')}`,
    `external_id: ${yamlStr(opts.externalId || '')}`,
    `synced: ${opts.synced ? 'true' : 'false'}`,
    `meeting_id: ${yamlStr(opts.meetingId || '')}`,
    `url: ${yamlStr(opts.url || '')}`,
    '---',
    '',
    `# ${opts.title || 'Recorded Meeting'}`,
    '',
    String(opts.transcript || '').trim(),
    '',
  ].join('\n');
  fs.writeFileSync(targetPath, frontmatter, 'utf8');
  return targetPath;
}

function parseLocalTranscriptFile(fullPath) {
  try {
    const raw = fs.readFileSync(fullPath, 'utf8');
    const meta = {};
    let body = raw;
    if (raw.startsWith('---\n')) {
      const endIdx = raw.indexOf('\n---\n', 4);
      if (endIdx !== -1) {
        const fm = raw.slice(4, endIdx).split('\n');
        for (const line of fm) {
          const m = line.match(/^([a-z_]+):\s*(.*)$/);
          if (!m) continue;
          const k = m[1], v = m[2].trim();
          if (v === 'true' || v === 'false') meta[k] = v === 'true';
          else if (/^\d+$/.test(v)) meta[k] = Number(v);
          else {
            try { meta[k] = JSON.parse(v); } catch { meta[k] = v.replace(/^["']|["']$/g, ''); }
          }
        }
        body = raw.slice(endIdx + 5).replace(/^#\s+[^\n]*\n+/, '').trim();
      }
    }
    const st = fs.statSync(fullPath);
    return {
      path: fullPath,
      file: path.basename(fullPath),
      title: String(meta.title || path.basename(fullPath, '.md')),
      date: String(meta.date || localDate(st.mtime)),
      start_time: String(meta.start_time || ''),
      end_time: String(meta.end_time || ''),
      duration_sec: Number(meta.duration_sec || 0),
      model: String(meta.model || ''),
      external_id: String(meta.external_id || `local-file:${path.basename(fullPath)}`),
      synced: Boolean(meta.synced),
      meeting_id: String(meta.meeting_id || ''),
      url: String(meta.url || ''),
      chars: body.length,
      transcript: body,
      mtimeMs: st.mtimeMs,
    };
  } catch {
    return null;
  }
}

function listLocalTranscripts(limit = 30) {
  if (!fs.existsSync(TRANSCRIPTS_DIR)) return [];
  try {
    return fs.readdirSync(TRANSCRIPTS_DIR, { withFileTypes: true })
      .filter(e => e.isFile() && e.name.endsWith('.md'))
      .map(e => parseLocalTranscriptFile(path.join(TRANSCRIPTS_DIR, e.name)))
      .filter(Boolean)
      .sort((a, b) => b.mtimeMs - a.mtimeMs)
      .slice(0, limit)
      .map(({ transcript: _omit, mtimeMs: _m, ...summary }) => summary);
  } catch {
    return [];
  }
}

function sendToWindow(channel, payload) {
  if (!win || win.isDestroyed()) return;
  if (win.webContents.isLoading()) {
    win.webContents.once('did-finish-load', () => {
      if (win && !win.isDestroyed()) win.webContents.send(channel, payload);
    });
  } else {
    win.webContents.send(channel, payload);
  }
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
      const ev = doc.google_calendar_event || {};
      const start = isoTime((ev.start && (ev.start.dateTime || ev.start.date)) || doc.created_at);
      const end = isoTime(ev.end && (ev.end.dateTime || ev.end.date));
      const date = start ? localDate(start) : localDate(new Date());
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
        meeting_date: date,
        start_time: start,
        end_time: end,
        content: content.slice(0, 140000),
        attendees: attendees.slice(0, 20),
      });
    }
  } catch (err) {
    addLog(`Granola skipped: ${err.message}`);
  }
  return items;
}

function formatAnarlogWords(wordsJson) {
  try {
    const words = JSON.parse(wordsJson || '[]');
    if (!Array.isArray(words) || !words.length) return '';
    const turns = [];
    let curSpk = null, curTxt = [];
    for (const w of words) {
      if (!w || typeof w !== 'object') continue;
      const txt = String(w.punctuated_word || w.text || w.word || '').trim();
      if (!txt) continue;
      const spk = w.speaker ?? w.speaker_index ?? w.channel ?? 'Speaker';
      if (spk !== curSpk && curTxt.length) {
        turns.push(`**Speaker ${curSpk}:** ${curTxt.join(' ')}`);
        curTxt = [];
      }
      curSpk = spk;
      curTxt.push(txt);
    }
    if (curTxt.length) turns.push(`**Speaker ${curSpk}:** ${curTxt.join(' ')}`);
    return turns.join('\n\n');
  } catch {
    return '';
  }
}

function collectAnarlog(dbPath) {
  const items = [];
  if (!dbPath || !fs.existsSync(dbPath)) return items;
  try {
    const q = (sql) => {
      const out = execFileSync('sqlite3', ['-readonly', '-json', dbPath, sql], {
        encoding: 'utf8',
        timeout: 8000,
        maxBuffer: 25 * 1024 * 1024,
      });
      return JSON.parse(out || '[]');
    };
    const sessions = q("SELECT id, title, started_at, created_at, ended_at FROM sessions WHERE deleted_at IS NULL ORDER BY COALESCE(started_at, created_at) DESC LIMIT 60;");
    for (const s of sessions) {
      const sid = String(s.id || '').replace(/'/g, "''");
      if (!sid) continue;
      let trText = '';
      try {
        const trs = q(`SELECT words_json FROM transcripts WHERE session_id='${sid}' AND deleted_at IS NULL ORDER BY started_at_ms;`);
        trText = trs.map(t => formatAnarlogWords(t.words_json)).filter(Boolean).join('\n\n');
      } catch {}
      let docText = '';
      try {
        const docs = q(`SELECT body_format, body FROM session_documents WHERE session_id='${sid}' AND deleted_at IS NULL ORDER BY sort_order, created_at;`);
        docText = docs.map(d => {
          if (!d.body) return '';
          if (String(d.body_format || '').includes('json')) {
            try { return extractProseMirror(JSON.parse(d.body)); } catch { return ''; }
          }
          return String(d.body);
        }).filter(Boolean).join('\n\n');
      } catch {}
      const content = [docText, trText].filter(Boolean).join('\n\n').trim();
      if (content.length < 30) continue;
      let attendees = [];
      try {
        const ppl = q(`SELECT COALESCE(NULLIF(p.display_name,''), NULLIF(h.name,''), NULLIF(p.email,''), h.email) AS name FROM session_participants p LEFT JOIN humans h ON h.id=p.human_id AND h.deleted_at IS NULL WHERE p.session_id='${sid}' AND p.deleted_at IS NULL;`);
        attendees = ppl.map(p => p.name).filter(Boolean).slice(0, 20);
      } catch {}
      const start = isoTime(s.started_at || s.created_at), end = isoTime(s.ended_at);
      items.push({
        external_id: `anarlog:${s.id}`,
        source: 'anarlog',
        title: String(s.title || 'Anarlog Meeting').trim(),
        meeting_date: start ? localDate(start) : localDate(new Date()),
        start_time: start,
        end_time: end,
        content: content.slice(0, 140000),
        attendees,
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
        meeting_date: mDate ? mDate[1] : localDate(st.mtime),
        content: content.slice(0, 140000),
        attendees: [],
      });
    }
  } catch (err) {
    addLog(`Folder skipped (${dirPath}): ${err.message}`);
  }
  return items;
}

async function fetchCloudMeetings() {
  const cfg = getConfig();
  if (!cfg.serverUrl || !cfg.token) return;
  try {
    const resp = await fetch(cfg.serverUrl.replace(/\/+$/, '') + '/api/data', {
      headers: { Authorization: `Bearer ${cfg.token}` },
    });
    if (!resp.ok) return;
    const d = await resp.json();
    const today = d.today || localDate(new Date());
    calendarEvents = (d.events || [])
      .filter(e => e && e.date >= today)
      .sort((a, b) => `${a.date} ${a.start || ''}`.localeCompare(`${b.date} ${b.start || ''}`))
      .slice(0, 14);
    recentMeetings = (d.meetings || [])
      .slice(-8)
      .reverse()
      .map(m => ({ id: m.id, title: m.title, date: m.date, start: m.start || '', source: m.source || '' }));
    updateTray();
    broadcast();
  } catch {}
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
  const syncDays = typeof cfg.syncDays === 'number' ? cfg.syncDays : 14;
  const cutoffDate = syncDays > 0
    ? localDate(new Date(Date.now() - syncDays * 24 * 3600 * 1000))
    : '';
  let items = [];
  for (const src of cfg.sources) {
    if (!src.enabled || !src.path) continue;
    if (src.kind === 'anarlog') items.push(...collectAnarlog(src.path));
    else if (src.kind === 'granola') items.push(...collectGranola(src.path));
    else items.push(...collectFolder(src.path, src.name.toLowerCase().replace(/[^a-z0-9]+/g, '_')));
  }
  if (cutoffDate) {
    items = items.filter(it => !it.meeting_date || it.meeting_date >= cutoffDate);
  }

  let pushed = 0;
  let lastSyncedUrl = '';
  const endpoint = cfg.serverUrl.replace(/\/+$/, '') + '/api/sync/ingest';

  // Retry any unsynced local recordings saved in ~/.meetings/transcripts/ (offline resilience)
  if (fs.existsSync(TRANSCRIPTS_DIR)) {
    try {
      const localFiles = fs.readdirSync(TRANSCRIPTS_DIR).filter(f => f.endsWith('.md'));
      for (const f of localFiles) {
        const rec = parseLocalTranscriptFile(path.join(TRANSCRIPTS_DIR, f));
        if (!rec || rec.synced || rec.chars < 10) continue;
        try {
          const resp = await fetch(endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${cfg.token}` },
            body: JSON.stringify({
              external_id: rec.external_id,
              source: 'local_recorder',
              title: rec.title,
              meeting_date: rec.date,
              start_time: rec.start_time,
              end_time: rec.end_time,
              content: rec.transcript,
              attendees: [],
            }),
          });
          if (resp.ok) {
            const info = await resp.json().catch(() => ({}));
            const mId = String(info.meeting_id || '');
            const mTitle = String(info.title || rec.title);
            const mUrl = meetingNoteUrl(cfg.serverUrl, mId);
            saveLocalTranscript({
              existingPath: rec.path,
              title: mTitle,
              startedAt: rec.start_time,
              endedAt: rec.end_time,
              durationSec: rec.duration_sec,
              model: rec.model,
              externalId: rec.external_id,
              transcript: rec.transcript,
              synced: true,
              meetingId: mId,
              url: mUrl,
            });
            lastSyncedUrl = mUrl;
            pushed++;
            addLog(`Synced offline recording: ${mTitle}`);
          }
        } catch {
          break;
        }
      }
    } catch {}
  }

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
      const info = await resp.json().catch(() => ({}));
      if (info.meeting_id) lastSyncedUrl = meetingNoteUrl(cfg.serverUrl, info.meeting_id);
      state.hashes[item.external_id] = h;
      pushed++;
      addLog(`Synced (${item.source}): ${info.title || item.title}`);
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

  await fetchCloudMeetings();

  syncing = false;
  updateTray(pushed > 0 ? `+${pushed}` : '');
  if (pushed > 0 && Notification.isSupported()) {
    const n = new Notification({
      title: 'Meetings Sync',
      body: `Imported ${pushed} new meeting${pushed === 1 ? '' : 's'} — click to view notes.`,
    });
    const openTarget = pushed === 1 && lastSyncedUrl ? lastSyncedUrl : cfg.serverUrl;
    if (openTarget) n.on('click', () => shell.openExternal(openTarget));
    n.show();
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

function makeTrayIcon(recording = false) {
  const file = path.join(__dirname, 'assets', recording ? 'trayRec.png' : 'trayTemplate.png');
  const img = nativeImage.createFromPath(file);
  if (!recording) img.setTemplateImage(true);
  return img;
}

function meetingNoteUrl(serverUrl, meetingId) {
  const base = String(serverUrl || '').replace(/\/+$/, '');
  if (!base) return '';
  return meetingId ? `${base}/#note=${encodeURIComponent(meetingId)}` : base;
}

function updateTray(badge = '') {
  if (!tray) return;
  tray.setImage(makeTrayIcon(Boolean(recState && recState.active)));
  tray.setTitle(badge ? ` ${badge}` : '');
  const cfg = getConfig();
  const st = getSyncState();
  const today = localDate(new Date());
  const todays = calendarEvents.filter(e => e.date === today && !e.all_day).slice(0, 4);
  const calItems = todays.length
    ? [
        { type: 'separator' },
        { label: "Today's Meetings", enabled: false },
        ...todays.map(e => ({
          label: `${e.start || ''} ${String(e.title || '').slice(0, 32)}`,
          click: () => {
            if (e.join) shell.openExternal(e.join);
            toggleWindow(true);
            sendToWindow('auto-rec-cmd', { action: 'prefill', title: e.title });
          },
        })),
      ]
    : [];
  const recentItems = (cfg.serverUrl && recentMeetings.length)
    ? [
        { type: 'separator' },
        { label: 'Recent Meeting Notes', enabled: false },
        ...recentMeetings.slice(0, 4).map(m => ({
          label: `${(m.date || '').slice(5)} ${String(m.title || 'Meeting').slice(0, 32)} ↗`,
          click: () => shell.openExternal(meetingNoteUrl(cfg.serverUrl, m.id)),
        })),
      ]
    : [];
  const menu = Menu.buildFromTemplate([
    { label: recState.active ? `● Recording: ${recState.title}` : (syncing ? '● Syncing meetings…' : `✓ ${Object.keys(st.hashes || {}).length} local meetings synced`), enabled: false },
    ...calItems,
    ...recentItems,
    { type: 'separator' },
    { label: 'Open Meetings Sync', click: () => toggleWindow(true) },
    { label: 'Sync Now', click: () => runSync() },
    { label: 'Open Meetings Cloud', enabled: Boolean(cfg.serverUrl), click: () => shell.openExternal(cfg.serverUrl) },
    { label: 'Open ~/.meetings Folder', click: () => { fs.mkdirSync(TRANSCRIPTS_DIR, { recursive: true }); shell.openPath(MEETINGS_DIR); } },
    { type: 'separator' },
    { label: 'Quit Meetings Sync', role: 'quit' },
  ]);
  tray.setContextMenu(menu);
}

function toggleWindow(forceShow = false) {
  if (!win) {
    win = new BrowserWindow({
      width: 740,
      height: 560,
      minWidth: 620,
      minHeight: 460,
      show: false,
      resizable: true,
      title: 'Meetings Sync',
      titleBarStyle: process.platform === 'darwin' ? 'hiddenInset' : 'default',
      trafficLightPosition: { x: 14, y: 14 },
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
    const cfg = getConfig();
    const sources = cfg.sources.map(s => ({ ...s, exists: Boolean(s.path && fs.existsSync(s.path)) }));
    win.webContents.send('status-update', {
      config: { ...cfg, sources },
      state: getSyncState(),
      syncing,
      anarlog: detectAnarlogInstallation(),
      detectedCall,
      calendarEvents,
      recentMeetings,
      localTranscripts: listLocalTranscripts(),
      meetingsDir: MEETINGS_DIR,
      recording: { active: recState.active, transcribing: recState.transcribing, title: recState.title, startedAt: recState.startedAt },
      logs: lastLog,
    });
  }
}

// ---------- WAV Header Helper (16 kHz, 16-bit PCM, Mono — native whisper.cpp format) ----------

function makeWavHeader(dataBytes, sampleRate = 16000) {
  const buf = Buffer.alloc(44);
  buf.write('RIFF', 0);
  buf.writeUInt32LE(36 + dataBytes, 4);
  buf.write('WAVE', 8);
  buf.write('fmt ', 12);
  buf.writeUInt32LE(16, 16);        // PCM chunk size
  buf.writeUInt16LE(1, 20);         // PCM format
  buf.writeUInt16LE(1, 22);         // Mono
  buf.writeUInt32LE(sampleRate, 24);
  buf.writeUInt32LE(sampleRate * 2, 28);
  buf.writeUInt16LE(2, 32);
  buf.writeUInt16LE(16, 34);
  buf.write('data', 36);
  buf.writeUInt32LE(dataBytes, 40);
  return buf;
}

ipcMain.handle('get-models', async () => {
  const cfg = getConfig();
  const runtime = await checkWhisperInstalled();
  return { runtime, models: listModels(modelsDir(), cfg.activeModel) };
});

ipcMain.handle('install-whisper', async () => {
  addLog('Installing local Whisper engine…');
  const res = await installWhisperRuntime();
  if (res.ok) addLog('✓ Local Whisper engine installed');
  else addLog(`Whisper install: ${res.error}`);
  return res;
});

ipcMain.handle('download-model', async (_e, modelId) => {
  try {
    const res = await downloadModel(modelsDir(), modelId, (prog) => {
      if (win && !win.isDestroyed()) win.webContents.send('model-progress', prog);
    });
    const cfg = getConfig();
    cfg.activeModel = modelId;
    writeJson(cfgPath(), cfg);
    addLog(`Downloaded local Whisper model: ${modelId}`);
    return res;
  } catch (err) {
    return { ok: false, error: err.message };
  }
});

ipcMain.handle('select-model', (_e, modelId) => {
  const cfg = getConfig();
  cfg.activeModel = modelId;
  writeJson(cfgPath(), cfg);
  return { ok: true };
});

ipcMain.handle('delete-model', (_e, modelId) => {
  deleteModel(modelsDir(), modelId);
  addLog(`Removed local model: ${modelId}`);
  return { ok: true };
});

ipcMain.handle('rec-start', (_e, title) => {
  fs.mkdirSync(recsDir(), { recursive: true });
  const id = `rec-${Date.now()}`;
  const file = path.join(recsDir(), `${id}.wav`);
  const ws = fs.createWriteStream(file);
  ws.write(makeWavHeader(0));
  recState = {
    active: true,
    transcribing: false,
    file,
    bytes: 0,
    title: String(title || (detectedCall && detectedCall.title) || 'Recorded Meeting').trim(),
    startedAt: new Date().toISOString(),
    stream: ws,
  };
  updateTray('● REC');
  addLog(`Recording started: ${recState.title}`);
  broadcast();
  return { ok: true, file };
});

ipcMain.on('rec-chunk', (_e, chunk) => {
  if (!recState.active || !recState.stream) return;
  const buf = Buffer.from(chunk);
  recState.stream.write(buf);
  recState.bytes += buf.length;
});

ipcMain.handle('rec-finish', async (_e, customTitle) => {
  if (!recState.active) return { ok: false, error: 'Not recording' };
  const wavFile = recState.file;
  const dataBytes = recState.bytes;
  const title = String(customTitle || recState.title || 'Recorded Meeting').trim();
  const startedAt = recState.startedAt || new Date().toISOString(), endedAt = new Date().toISOString();
  const ws = recState.stream;
  recState.active = false;
  recState.stream = null;
  recState.transcribing = true;
  updateTray('Transcribing…');
  broadcast();

  await new Promise((res) => ws.end(res));
  // Patch final RIFF/data lengths in the 44-byte WAV header
  try {
    const fd = fs.openSync(wavFile, 'r+');
    fs.writeSync(fd, makeWavHeader(dataBytes), 0, 44, 0);
    fs.closeSync(fd);
  } catch {}

  const cfg = getConfig();
  const models = listModels(modelsDir(), cfg.activeModel);
  const chosen = models.find(m => m.active && m.installed) || models.find(m => m.installed);
  if (!chosen) {
    recState.transcribing = false;
    updateTray('');
    addLog('Recording saved, but no local Whisper model is downloaded yet.');
    broadcast();
    return { ok: false, error: 'Download a local Whisper model in the Models tab first.' };
  }

  try {
    addLog(`Transcribing locally with ${chosen.name}…`);
    const transcript = await transcribeWav(wavFile, chosen.path);
    if (!transcript || transcript.length < 10) {
      if (cfg.deleteAudioAfterTranscribe) {
        try { fs.unlinkSync(wavFile); } catch {}
      }
      recState.transcribing = false;
      updateTray('');
      addLog('Recording finished (no speech detected).');
      broadcast();
      return { ok: true, empty: true };
    }

    // 1. Always save the local transcript to ~/.meetings/transcripts/ FIRST so nothing is ever lost
    const externalId = `local-rec:${path.basename(wavFile, '.wav')}`;
    const durationSec = Math.max(1, Math.round((new Date(endedAt).getTime() - new Date(startedAt).getTime()) / 1000));
    const savedPath = saveLocalTranscript({
      title,
      startedAt,
      endedAt,
      durationSec,
      model: chosen.id || chosen.name,
      externalId,
      transcript,
      synced: false,
      meetingId: '',
      url: '',
    });
    addLog(`Saved local transcript → ~/.meetings/transcripts/${path.basename(savedPath)}`);

    // 2. Now safe to delete the raw WAV audio file if privacy setting is enabled
    if (cfg.deleteAudioAfterTranscribe) {
      try { fs.unlinkSync(wavFile); } catch {}
    }

    // 3. Push local transcript to Meetings Cloud for AI summary, actions & Mind Map!
    let syncedMeetingId = '';
    let syncedTitle = title;
    let syncedUrl = '';
    let synced = false;
    if (cfg.serverUrl && cfg.token) {
      try {
        const resp = await fetch(cfg.serverUrl.replace(/\/+$/, '') + '/api/sync/ingest', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${cfg.token}` },
          body: JSON.stringify({
            external_id: externalId,
            source: 'local_recorder',
            title,
            meeting_date: localDate(startedAt),
            start_time: startedAt,   // the server links it to the calendar event at that time, or keeps it as ad hoc
            end_time: endedAt,
            content: transcript,
            attendees: [],
          }),
        });
        if (resp.ok) {
          const info = await resp.json().catch(() => ({}));
          synced = true;
          syncedMeetingId = String(info.meeting_id || '');
          syncedTitle = String(info.title || title);
          syncedUrl = meetingNoteUrl(cfg.serverUrl, syncedMeetingId);
          // Update ~/.meetings/transcripts/*.md frontmatter with synced status, meeting_id, and web URL
          saveLocalTranscript({
            existingPath: savedPath,
            title: syncedTitle,
            startedAt,
            endedAt,
            durationSec,
            model: chosen.id || chosen.name,
            externalId,
            transcript,
            synced: true,
            meetingId: syncedMeetingId,
            url: syncedUrl,
          });
          addLog(`✓ Transcribed locally & synced: ${syncedTitle}${info.calendar_event ? ` · linked to “${info.calendar_event}”` : info.adhoc ? ' · ad hoc (not on your calendar)' : ''}`);
          if (Notification.isSupported()) {
            const n = new Notification({
              title: 'Meeting Notes Ready',
              body: `“${syncedTitle}” transcribed & synced — click to open meeting notes.`,
            });
            if (syncedUrl) n.on('click', () => shell.openExternal(syncedUrl));
            n.show();
          }
          fetchCloudMeetings();
        } else {
          addLog(`Saved locally to ~/.meetings (cloud returned HTTP ${resp.status} — will retry on next sync)`);
        }
      } catch (netErr) {
        addLog(`Saved locally to ~/.meetings (offline: ${netErr.message} — will auto-sync when back online)`);
      }
    }
    recState.transcribing = false;
    updateTray('');
    broadcast();
    return { ok: true, chars: transcript.length, meetingId: syncedMeetingId, title: syncedTitle, url: syncedUrl, localPath: savedPath, synced };
  } catch (err) {
    recState.transcribing = false;
    updateTray('');
    addLog(`Transcription error: ${err.message}`);
    broadcast();
    return { ok: false, error: err.message };
  }
});

function scheduleLoop() {
  if (timer) clearInterval(timer);
  const cfg = getConfig();
  timer = setInterval(() => runSync(), Math.max(15, cfg.intervalSec || 60) * 1000);
}

ipcMain.handle('get-state', () => {
  const cfg = getConfig();
  const sources = cfg.sources.map(s => ({ ...s, exists: Boolean(s.path && fs.existsSync(s.path)) }));
  return {
    config: { ...cfg, sources },
    state: getSyncState(),
    syncing,
    anarlog: detectAnarlogInstallation(),
    detectedCall,
    calendarEvents,
    recentMeetings,
    localTranscripts: listLocalTranscripts(),
    meetingsDir: MEETINGS_DIR,
    recording: { active: recState.active, transcribing: recState.transcribing, title: recState.title, startedAt: recState.startedAt },
    logs: lastLog,
  };
});

ipcMain.handle('refresh-calendar', async () => {
  await fetchCloudMeetings();
  return { ok: true, count: calendarEvents.length };
});

ipcMain.handle('open-url', (_e, url) => {
  if (typeof url === 'string' && /^https?:\/\//i.test(url)) shell.openExternal(url);
});
ipcMain.handle('open-meetings-folder', () => {
  fs.mkdirSync(TRANSCRIPTS_DIR, { recursive: true });
  shell.openPath(MEETINGS_DIR);
});
ipcMain.handle('open-local-file', (_e, filePath) => {
  if (typeof filePath !== 'string') return;
  const resolved = path.resolve(filePath);
  if (resolved.startsWith(path.resolve(MEETINGS_DIR) + path.sep) && fs.existsSync(resolved)) {
    shell.openPath(resolved);
  }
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

  // Enable macOS ScreenCaptureKit bot-free system audio loopback inside Electron
  session.defaultSession.setDisplayMediaRequestHandler(async (_request, callback) => {
    try {
      const sources = await desktopCapturer.getSources({ types: ['screen'] });
      callback({ video: sources[0], audio: 'loopback' });
    } catch {
      callback({});
    }
  });

  tray = new Tray(makeTrayIcon());
  tray.setToolTip('Meetings Sync — Bot-Free Local Recorder & Multi-Source Importer');
  tray.on('click', () => toggleWindow());
  updateTray();
  scheduleLoop();

  // Smart validated meeting + mic detector (only triggers on real meetings, never general mic usage)
  const detector = new MeetingDetector({
    getCalendarEvents: () => calendarEvents,
    onStart: (call) => {
      detectedCall = call;
      const cfg = getConfig();
      addLog(`Validated meeting detected: ${call.app} (${call.title})`);
      if (cfg.detectMode === 'auto' && !recState.active) {
        toggleWindow(true);
        sendToWindow('auto-rec-cmd', { action: 'start', title: call.title });
      } else if (cfg.detectMode === 'notify' && !recState.active && Notification.isSupported()) {
        const n = new Notification({
          title: `Meeting started: ${call.title}`,
          body: `${call.app}${call.micActive ? ' · Mic active' : ''} — Click to start bot-free local recording.`,
        });
        n.on('click', () => {
          toggleWindow(true);
          sendToWindow('auto-rec-cmd', { action: 'start', title: call.title });
        });
        n.show();
      }
      broadcast();
    },
    onStop: (call) => {
      detectedCall = null;
      const cfg = getConfig();
      addLog(`Meeting ended: ${call.app}`);
      if (cfg.detectMode === 'auto' && recState.active && win && !win.isDestroyed()) {
        win.webContents.send('auto-rec-cmd', { action: 'stop' });
      }
      broadcast();
    },
    onTick: (call) => {
      detectedCall = call;
    },
  });
  detector.start(5000);

  const cfg = getConfig();
  if (!cfg.serverUrl || !cfg.token) toggleWindow(true);
  else {
    fetchCloudMeetings();
    runSync();
  }
  setInterval(() => fetchCloudMeetings(), 120 * 1000);
});
