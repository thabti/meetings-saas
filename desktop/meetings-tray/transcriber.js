/**
 * Local on-device Whisper transcription & GGML model manager.
 * Uses the exact same q8_0 quantized GGML models as Anarlog (fastrepl/anarlog)
 * and automatically detects & reuses any models Anarlog has already downloaded on this Mac.
 */
'use strict';

const fs = require('fs');
const os = require('os');
const path = require('path');
const { execFile } = require('child_process');

const HOME = os.homedir();
const ANARLOG_CDN = 'https://models.anarlog.so/v0/ggerganov/whisper.cpp/main';
const HF_BASE = 'https://huggingface.co/ggerganov/whisper.cpp/resolve/main';

// Exact Whisper q8_0 models from fastrepl/anarlog (crates/whisper-local-model/src/lib.rs)
const MODELS = [
  {
    id: 'tiny.en-q8_0',
    name: 'Whisper Tiny (English)',
    file: 'ggml-tiny.en-q8_0.bin',
    sizeMB: 42,
    speed: '15× real-time',
    accuracy: 'Good',
    ram: '~85 MB RAM',
    desc: 'Anarlog’s fastest English model — tiny download, instant on any Mac.',
    url: `${ANARLOG_CDN}/ggml-tiny.en-q8_0.bin`,
    fallbackUrl: `${HF_BASE}/ggml-tiny.en-q8_0.bin`,
  },
  {
    id: 'base.en-q8_0',
    name: 'Whisper Base (English)',
    file: 'ggml-base.en-q8_0.bin',
    sizeMB: 78,
    speed: '10× real-time',
    accuracy: 'Great',
    ram: '~160 MB RAM',
    recommended: true,
    desc: 'Anarlog’s recommended default — crisp accuracy with tiny size and Metal GPU speed.',
    url: `${ANARLOG_CDN}/ggml-base.en-q8_0.bin`,
    fallbackUrl: `${HF_BASE}/ggml-base.en-q8_0.bin`,
  },
  {
    id: 'small.en-q8_0',
    name: 'Whisper Small (English)',
    file: 'ggml-small.en-q8_0.bin',
    sizeMB: 252,
    speed: '6× real-time',
    accuracy: 'High',
    ram: '~400 MB RAM',
    desc: 'High accuracy for accents, fast speakers, and technical product jargon.',
    url: `${ANARLOG_CDN}/ggml-small.en-q8_0.bin`,
    fallbackUrl: `${HF_BASE}/ggml-small.en-q8_0.bin`,
  },
  {
    id: 'large-v3-turbo-q8_0',
    name: 'Whisper Large v3 Turbo (Multilingual)',
    file: 'ggml-large-v3-turbo-q8_0.bin',
    sizeMB: 834,
    speed: '4× real-time',
    accuracy: 'Best (99 languages)',
    ram: '~1.1 GB RAM',
    desc: 'Anarlog’s top multilingual model (English, Arabic, French & 90+ languages) on Apple Silicon.',
    url: `${ANARLOG_CDN}/ggml-large-v3-turbo-q8_0.bin`,
    fallbackUrl: `${HF_BASE}/ggml-large-v3-turbo-q8_0.bin`,
  },
];

// Folders where Anarlog / Hyprnote store downloaded GGML models on macOS
const ANARLOG_MODEL_DIRS = [
  path.join(HOME, 'Library', 'Application Support', 'anarlog', 'models'),
  path.join(HOME, 'Library', 'Application Support', 'anarlog', 'models', 'stt'),
  path.join(HOME, 'Library', 'Application Support', 'com.hyprnote.stable', 'models'),
  path.join(HOME, 'Library', 'Application Support', 'hyprnote', 'models'),
  path.join(HOME, 'Library', 'Caches', 'anarlog', 'models'),
];

const WHISPER_CANDIDATES = [
  '/opt/homebrew/bin/whisper-cli',
  '/usr/local/bin/whisper-cli',
  '/opt/homebrew/bin/whisper-cpp',
  '/usr/local/bin/whisper-cpp',
  'whisper-cli',
  'whisper-cpp',
];

function detectAnarlogInstallation() {
  const dbPath = path.join(HOME, 'Library', 'Application Support', 'anarlog', 'app.db');
  const appExists = fs.existsSync('/Applications/Anarlog.app') || fs.existsSync(path.join(HOME, 'Applications', 'Anarlog.app'));
  const dbExists = fs.existsSync(dbPath);
  return { installed: dbExists || appExists, dbExists, appExists, dbPath };
}

function findSharedModel(fileName) {
  for (const dir of ANARLOG_MODEL_DIRS) {
    const candidate = path.join(dir, fileName);
    try {
      if (fs.existsSync(candidate) && fs.statSync(candidate).size > 1024 * 1024) {
        return candidate;
      }
    } catch {}
  }
  return '';
}

function checkWhisperInstalled() {
  return new Promise((resolve) => {
    for (const p of WHISPER_CANDIDATES) {
      if (p.startsWith('/') && fs.existsSync(p)) return resolve({ installed: true, bin: p });
    }
    execFile('which', ['whisper-cli'], (err, out) => {
      if (!err && out.trim()) return resolve({ installed: true, bin: out.trim() });
      execFile('which', ['whisper-cpp'], (err2, out2) => {
        if (!err2 && out2.trim()) return resolve({ installed: true, bin: out2.trim() });
        resolve({ installed: false, bin: '' });
      });
    });
  });
}

function listModels(modelsDir, activeModelId) {
  fs.mkdirSync(modelsDir, { recursive: true });
  return MODELS.map((m) => {
    const ownPath = path.join(modelsDir, m.file);
    const ownInstalled = fs.existsSync(ownPath) && fs.statSync(ownPath).size > 1024 * 1024;
    const sharedPath = ownInstalled ? '' : findSharedModel(m.file);
    const installed = ownInstalled || Boolean(sharedPath);
    return {
      ...m,
      path: ownInstalled ? ownPath : (sharedPath || ownPath),
      installed,
      sharedFrom: sharedPath ? 'Anarlog' : '',
      active: m.id === activeModelId,
    };
  });
}

async function downloadModel(modelsDir, modelId, onProgress) {
  const m = MODELS.find((x) => x.id === modelId);
  if (!m) throw new Error(`Unknown model: ${modelId}`);
  fs.mkdirSync(modelsDir, { recursive: true });
  const dest = path.join(modelsDir, m.file);
  const part = dest + '.part';

  let resp = await fetch(m.url, { redirect: 'follow' });
  if (!resp.ok && m.fallbackUrl) {
    resp = await fetch(m.fallbackUrl, { redirect: 'follow' });
  }
  if (!resp.ok || !resp.body) throw new Error(`Download failed (HTTP ${resp.status})`);

  const total = Number(resp.headers.get('content-length') || m.sizeMB * 1024 * 1024);
  const ws = fs.createWriteStream(part);
  let downloaded = 0;
  const t0 = Date.now();
  let lastEmit = 0;

  const reader = resp.body.getReader();
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      ws.write(Buffer.from(value));
      downloaded += value.byteLength;
      const now = Date.now();
      if (now - lastEmit > 150) {
        lastEmit = now;
        const sec = Math.max(0.1, (now - t0) / 1000);
        onProgress({
          modelId,
          percent: Math.min(99, Math.round((downloaded / total) * 100)),
          downloadedMB: +(downloaded / 1e6).toFixed(1),
          totalMB: +(total / 1e6).toFixed(1),
          speedMBs: +(downloaded / 1e6 / sec).toFixed(1),
        });
      }
    }
    await new Promise((res, rej) => { ws.end(res); ws.on('error', rej); });
    fs.renameSync(part, dest);
    onProgress({ modelId, percent: 100, downloadedMB: m.sizeMB, totalMB: m.sizeMB, speedMBs: 0, done: true });
    return { ok: true, path: dest };
  } catch (err) {
    try { ws.destroy(); fs.unlinkSync(part); } catch {}
    throw err;
  }
}

function deleteModel(modelsDir, modelId) {
  const m = MODELS.find((x) => x.id === modelId);
  if (!m) return;
  const full = path.join(modelsDir, m.file);
  if (fs.existsSync(full)) fs.unlinkSync(full);
}

async function transcribeWav(wavPath, modelPath) {
  const runtime = await checkWhisperInstalled();
  if (!runtime.installed) {
    throw new Error('whisper-cpp is not installed. Run: brew install whisper-cpp');
  }
  if (!fs.existsSync(modelPath)) {
    throw new Error('Selected Whisper model is not downloaded yet. Open the Local Models tab to download it.');
  }
  const outPrefix = wavPath.replace(/\.wav$/i, '');
  const txtPath = outPrefix + '.txt';
  return new Promise((resolve, reject) => {
    const args = [
      '-m', modelPath,
      '-f', wavPath,
      '-otxt',
      '-of', outPrefix,
      '-nt',
      '-t', String(Math.max(2, Math.min(8, os.cpus().length - 1))),
    ];
    execFile(runtime.bin, args, { encoding: 'utf8', timeout: 15 * 60 * 1000, maxBuffer: 20 * 1024 * 1024 }, (err, stdout, stderr) => {
      if (err) {
        return reject(new Error((stderr || err.message || 'whisper transcription failed').slice(0, 300)));
      }
      let text = '';
      if (fs.existsSync(txtPath)) {
        text = fs.readFileSync(txtPath, 'utf8').trim();
        try { fs.unlinkSync(txtPath); } catch {}
      } else {
        text = String(stdout || '').trim();
      }
      resolve(text);
    });
  });
}

function installWhisperRuntime() {
  return new Promise((resolve) => {
    const brew = fs.existsSync('/opt/homebrew/bin/brew')
      ? '/opt/homebrew/bin/brew'
      : (fs.existsSync('/usr/local/bin/brew') ? '/usr/local/bin/brew' : '');
    if (!brew) {
      return resolve({ ok: false, error: 'Homebrew is not installed on this Mac yet. Visit https://brew.sh to install it in one step.' });
    }
    execFile(brew, ['install', 'whisper-cpp'], { encoding: 'utf8', timeout: 10 * 60 * 1000 }, (err, _stdout, stderr) => {
      if (err) return resolve({ ok: false, error: (stderr || err.message || 'Install failed').slice(0, 240) });
      resolve({ ok: true });
    });
  });
}

module.exports = {
  MODELS,
  detectAnarlogInstallation,
  checkWhisperInstalled,
  installWhisperRuntime,
  listModels,
  downloadModel,
  deleteModel,
  transcribeWav,
};
