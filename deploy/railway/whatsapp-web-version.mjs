// WhatsApp refuses a retired web client during setup (status 403/405), and Baileys'
// fetchLatestBaileysVersion() reads its own repository constant rather than WhatsApp,
// so it goes stale between Baileys releases. Resolve the live client revision and keep
// the upstream lookup as the fallback.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash, randomUUID } from 'node:crypto';

const SOURCE = 'https://web.whatsapp.com/sw.js';
const HEADERS = { 'sec-fetch-site': 'none',
  'user-agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36' };
const REVISION = /\\?"client_revision\\?":\s*(\d+)/;
const TTL_MS = 6 * 3_600_000;
const RETRY_MS = 60_000;
const TIMEOUT_MS = 10_000;
let refreshGeneration = 0;
const pendingVersions = new Map();
const stateRoot = () => process.env.OPENCLAW_STATE_DIR || path.join(os.homedir(), '.openclaw');
const validVersion = value => Array.isArray(value) && value.length === 3 && value[0] === 2 && value[1] === 3000 && Number.isSafeInteger(value[2]) && value[2] > 0;
const accountKey = authDir => typeof authDir === 'string' ? createHash('sha256').update(path.resolve(authDir)).digest('hex').slice(0, 32) : null;
const stateFile = root => path.join(root, 'runtime', 'whatsapp-recovery', 'web-version.json');
function versionState(root) {
  try {
    const value = JSON.parse(fs.readFileSync(stateFile(root), 'utf8'));
    if (value.version === 1 && (value.lastGood === null || validVersion(value.lastGood)) && value.rejected && typeof value.rejected === 'object') return value;
  } catch { /* Optional version history never authorizes an application send. */ }
  return { version: 1, lastGood: null, rejected: {} };
}
function saveVersionState(root, state) {
  const file = stateFile(root), temporary = `${file}.${randomUUID()}.tmp`;
  try {
    fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
    fs.writeFileSync(temporary, JSON.stringify(state) + '\n', { mode: 0o600 });
    fs.renameSync(temporary, file);
  } catch { console.warn('[whatsapp-version] version history unavailable; recovery remains bounded.'); }
  finally { try { fs.unlinkSync(temporary); } catch { /* already renamed or unavailable */ } }
}
export function requestWhatsAppWebVersionRefresh({ authDir, root = stateRoot() } = {}) {
  refreshGeneration++;
  const key = accountKey(authDir), attempted = key && pendingVersions.get(`${root}:${key}`);
  if (attempted) {
    const state = versionState(root);
    const previous = Array.isArray(state.rejected[key]) ? state.rejected[key] : [];
    state.rejected[key] = [...new Set([...previous, attempted.join('.')])].slice(-5);
    state.rejected = Object.fromEntries(Object.entries(state.rejected).slice(-128));
    saveVersionState(root, state);
  }
}
export function noteWhatsAppWebVersionConnected({ authDir, root = stateRoot() } = {}) {
  const key = accountKey(authDir), version = key && pendingVersions.get(`${root}:${key}`);
  if (!version) return;
  const state = versionState(root);
  state.lastGood = version;
  saveVersionState(root, state);
}

export function createWhatsAppWebVersionResolver({ fetchImpl = fetch, now = Date.now, ttlMs = TTL_MS,
  retryMs = RETRY_MS, timeoutMs = TIMEOUT_MS, warn = console.warn, info = message => process.stderr.write(message + '\n'), root = stateRoot() } = {}) {
  let cached = null;
  let announced = null;
  let generation = refreshGeneration;
  return async function resolveWhatsAppWebVersion(fallback, { authDir, maxAgeMs = ttlMs } = {}) {
    if (generation !== refreshGeneration) { generation = refreshGeneration; cached = null; }
    const key = accountKey(authDir), state = versionState(root);
    const rejected = version => key && Array.isArray(state.rejected[key]) && state.rejected[key].includes(version.join('.'));
    const use = version => {
      if (!validVersion(version) || rejected(version)) throw Object.assign(new Error('WhatsApp Web revision was rejected; review compatibility.'), { output: { statusCode: 405 } });
      if (key) pendingVersions.set(`${root}:${key}`, version);
      return { version };
    };
    const fallbackVersion = async () => use(state.lastGood && !rejected(state.lastGood) ? state.lastGood : (await fallback()).version);
    // Ordinary reconnects may reuse the six-hour cache. New QR sockets need a
    // recently checked revision: an obsolete revision can still issue QRs that
    // the phone cannot finish linking. Failed lookups retain their independent
    // retry delay, so a short pairing cache cannot create a fetch storm.
    const freshEnough = cached && (cached.version === null ||
      now() - cached.fetchedAt < Math.max(0, Math.min(ttlMs, maxAgeMs)));
    if (cached && now() < cached.until && freshEnough) {
      return cached.version && !rejected(cached.version) ? use(cached.version) : await fallbackVersion();
    }
    try {
      const response = await fetchImpl(SOURCE, { headers: HEADERS, signal: AbortSignal.timeout(timeoutMs) });
      if (!response.ok) throw new Error(`status ${response.status}`);
      const revision = Number(REVISION.exec(await response.text())?.[1]);
      // A truncated or reshaped sw.js must not pin the socket to a bogus revision.
      if (!Number.isSafeInteger(revision) || revision <= 0) throw new Error('no client revision');
      const version = [2, 3000, revision];
      if (rejected(version)) throw new Error('revision previously rejected');
      cached = { version, fetchedAt: now(), until: now() + ttlMs };
      // Say which revision the socket opens with: a silent success is
      // indistinguishable from an unpatched adapter when a handshake is refused.
      if (announced !== revision) {
        announced = revision;
        info(`[whatsapp-version] opening WhatsApp Web sockets with revision ${revision}.`);
      }
      return use(version);
    } catch (error) {
      // Hold the failure briefly: a refused handshake retries a dozen times.
      cached = { version: null, until: now() + retryMs };
      warn(`[whatsapp-version] live WhatsApp Web revision unavailable; using ${state.lastGood && !rejected(state.lastGood) ? 'the last connected' : 'the bundled'} version.`);
      return await fallbackVersion();
    }
  };
}
