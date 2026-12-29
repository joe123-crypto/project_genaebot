// Gateway-side account controls. No credentials or raw gateway errors leave this bridge.
import { createInterface } from 'node:readline';
import { createHash, randomUUID } from 'node:crypto';
import { pathToFileURL } from 'node:url';
import { mkdir, rename, writeFile, readFile } from 'node:fs/promises';
import { realpathSync } from 'node:fs';
import path from 'node:path';
import os from 'node:os';
import { setTimeout as delay } from 'node:timers/promises';
import { loadCampaignGatewayClient } from './gateway_campaign.mjs';
import { publicWhatsAppRecovery, requestWhatsAppRecovery } from './whatsapp_recovery.mjs';

export const ACCOUNT_ID = /^(?!__proto__$|constructor$|prototype$)[a-z0-9][a-z0-9_-]{0,63}$/;
const METHODS = new Set(['config.get', 'config.set', 'channels.status', 'channels.start',
  'channels.stop', 'channels.logout', 'web.login.start', 'web.login.wait']);
const QR = /^data:image\/png;base64,[A-Za-z0-9+/=]+$/;
const terminal = new Set(['connected', 'expired', 'failed']);
const QR_LIFETIME_MS = 180_000;
const ACTIVATION_LIFETIME_MS = 300_000;
const pairingDelay = failures => [2000, 4000, 8000, 15_000][Math.min(failures, 3)];
export class ControlError extends Error {
  constructor(status, message) { super(message); this.status = status; }
}

export function createControlTransport(GatewayClient, { token, port = '18789' }) {
  let client;
  let ready = false;
  let closed = false;
  const waiters = new Set();
  function settle(error) {
    for (const waiter of waiters) {
      clearTimeout(waiter.timer);
      if (error) waiter.reject(error);
      else waiter.resolve();
    }
    waiters.clear();
  }
  function connect() {
    if (closed) return Promise.reject(new ControlError(503, 'Account controls are closed.'));
    if (ready && client?.connected !== false) return Promise.resolve();
    return new Promise((resolve, reject) => {
      const waiter = { resolve, reject };
      waiter.timer = setTimeout(() => {
        waiters.delete(waiter);
        reject(new ControlError(503, 'Gateway connection timed out; it may be in overnight standby until 05:45 Africa/Algiers.'));
      }, 8000);
      waiters.add(waiter);
      if (client) return; // The same SDK client owns reconnects, never a second one.
      try {
        client = new GatewayClient({
          url: `ws://127.0.0.1:${port}`, token,
          clientName: 'gateway-client', clientDisplayName: 'Genaie account controls',
          mode: 'backend', role: 'operator', scopes: ['operator.admin'],
          deviceIdentity: null, sharedStateMode: 'read-only',
          onHelloOk: () => { if (!closed) { ready = true; settle(); } },
          onConnectError: () => { ready = false; settle(new ControlError(503, 'Gateway is unavailable; it may be in overnight standby until 05:45 Africa/Algiers.')); },
          onClose: () => { ready = false; settle(new ControlError(503, 'Gateway connection closed. Refresh status before retrying.')); },
        });
        client.start();
      } catch {
        client?.stop?.();
        client = undefined;
        settle(new ControlError(503, 'Gateway client could not start.'));
      }
    });
  }
  return {
    async request(method, params = {}) {
      if (!METHODS.has(method)) throw new ControlError(400, 'Unsupported gateway operation.');
      await connect();
      try { return await client.request(method, params, { timeoutMs: 20_000 }); }
      catch (error) {
        // Do not forward gateway details: config errors can contain secrets.
        if (method === 'config.set' && /hash|config changed|conflict/i.test(error.message ?? '')) {
          throw new ControlError(409, 'Configuration changed. Refresh status before retrying.');
        }
        throw new ControlError(502, 'Gateway operation could not be confirmed. Refresh status before retrying.');
      }
    },
    async close() {
      closed = true; ready = false;
      settle(new ControlError(503, 'Account controls closed.'));
      await client?.stopAndWait({ timeoutMs: 2000 });
    },
  };
}

// channels.status can omit auth identity for disabled accounts. Read only the
// persisted login's presence and phone identity; never return credential content.
export async function readAccountIdentity(config, id) {
  const state = process.env.OPENCLAW_STATE_DIR || path.join(os.homedir(), '.openclaw');
  const oauth = process.env.OPENCLAW_OAUTH_DIR?.trim() || path.join(state, 'credentials');
  const credentials = oauth.startsWith('~/') ? path.join(os.homedir(), oauth.slice(2)) : oauth;
  let directory = config.channels?.whatsapp?.accounts?.[id]?.authDir ?? config.channels?.whatsapp?.authDir;
  if (directory?.startsWith('~/')) directory = path.join(os.homedir(), directory.slice(2));
  directory ||= path.join(credentials, 'whatsapp', id);
  const candidates = [path.join(directory, 'creds.json')];
  if (id === 'default' && !config.channels?.whatsapp?.accounts?.[id]?.authDir && !config.channels?.whatsapp?.authDir) {
    candidates.push(path.join(credentials, 'creds.json'));
  }
  for (const filename of candidates) {
    try {
      const value = JSON.parse(await readFile(filename, 'utf8'));
      const match = /^(\d+)(?::\d+)?@s\.whatsapp\.net$/.exec(value?.me?.id ?? '');
      return { linked: true, number: match ? `+${match[1]}` : null };
    } catch (error) {
      if (error.code !== 'ENOENT') return { linked: null, number: null };
    }
  }
  return { linked: false, number: null };
}

export async function publishRosterControl(accountId, state, identity) {
  const root = process.env.OPENCLAW_STATE_DIR || path.join(os.homedir(), '.openclaw');
  const directory = path.join(root, 'runtime', 'whatsapp-roster-control');
  await mkdir(directory, { recursive: true, mode: 0o700 });
  const filename = path.join(directory, `${accountId}.json`), temporary = `${filename}.${randomUUID()}.tmp`;
  const normalized = identity?.number ? `${identity.number.replace(/\D/g, '')}@s.whatsapp.net` : '';
  await writeFile(temporary, JSON.stringify({ state, at: new Date().toISOString(),
    identity: normalized ? createHash('sha256').update(normalized).digest('hex') : null }), { mode: 0o600 });
  await rename(temporary, filename);
}

export function createAccountController(gateway, { now = Date.now, killSwitch = false, readIdentity = readAccountIdentity,
  publishRoster = publishRosterControl, recoveryStatus = publicWhatsAppRecovery, retryRecovery = requestWhatsAppRecovery,
  schedule = setTimeout, cancel = clearTimeout, createPairingAudit = () => () => {} } = {}) {
  const sessions = new Map();
  let closed = false;
  let operation = null;
  // A worker and an operator action must never interleave configuration writes.
  // Contending actions receive the bridge's existing busy response, while cheap
  // session reads remain available even during a slow gateway operation.
  function exclusively(work) {
    if (closed) throw new ControlError(503, 'Account controls are closed.');
    if (operation) throw new ControlError(409, 'An account operation is in progress. Refresh status before retrying.');
    const pending = Promise.resolve().then(work).finally(() => { if (operation === pending) operation = null; });
    operation = pending;
    return pending;
  }
  const params = (accountId) => ({ channel: 'whatsapp', accountId });
  async function snapshot() {
    const value = await gateway.request('config.get');
    if (!value.valid || !value.hash || !value.config) throw new ControlError(503, 'Gateway configuration is unavailable or invalid.');
    return value;
  }
  function accountIds(config) {
    const channel = config.channels?.whatsapp;
    const ids = configuredIds(config);
    if (ids.length === 0 || typeof channel?.authDir === 'string' && channel.authDir.trim()) ids.push('default');
    return [...new Set(ids)];
  }
  // The ids somebody actually configured, as opposed to the implicit 'default'
  // accountIds() falls back to. A workspace that has made no lines has none,
  // and the console shows it an empty page rather than a line it never asked
  // for -- so this, not accountIds(), is what says whether an id is taken.
  function configuredIds(config) {
    return Object.keys(config.channels?.whatsapp?.accounts ?? {});
  }
  function requireAccount(config, accountId) {
    if (typeof accountId !== 'string' || !ACCOUNT_ID.test(accountId)) throw new ControlError(400, 'Use an account ID of 1–64 lowercase letters, digits, underscores or hyphens.');
    if (!accountIds(config).includes(accountId)) throw new ControlError(404, 'Account does not exist.');
  }
  function checkStart(config, accountId) {
    if (accountId === 'default' && killSwitch) throw new ControlError(409, 'REPLIES_DISABLED prevents starting the default account.');
    if (config.channels?.whatsapp?.enabled === false) throw new ControlError(409, 'WhatsApp is disabled in gateway configuration.');
  }
  async function setEnabled(accountId, enabled, { create = false, guard = () => true } = {}) {
    const snap = await snapshot();
    if (!guard()) return;
    if (create && configuredIds(snap.config).includes(accountId)) throw new ControlError(409, 'This account already exists. Link it from its account card.');
    if (!create) requireAccount(snap.config, accountId);
    if (enabled) checkStart(snap.config, accountId);
    // Use the authored object to preserve environment references and unknown fields.
    // config.set restores redacted secrets and rejects a stale baseHash atomically.
    const config = structuredClone(snap.parsed ?? snap.sourceConfig ?? snap.config);
    config.channels ??= {};
    config.channels.whatsapp ??= {};
    config.channels.whatsapp.accounts ??= {};
    const accounts = config.channels.whatsapp.accounts;
    if (!create && accounts[accountId]?.enabled === enabled && isApplied(snap)) return;
    // A line the operator adds answers nobody until they say otherwise. The
    // first one, 'default', is the exception: it inherits the channel's own
    // policies, exactly as the config template's 'default' account used to, so
    // a new workspace's only line still replies to its customers.
    accounts[accountId] = { ...accounts[accountId], enabled,
      ...(create && accountId !== 'default' ? { dmPolicy: 'disabled', groupPolicy: 'disabled' } : {}) };
    await gateway.request('config.set', { baseHash: snap.hash, raw: JSON.stringify(config) });
    // Publication can be deferred while work drains. Never act on old runtime config.
    for (let attempt = 0; attempt < 30; attempt++) {
      const applied = await snapshot();
      if (!guard()) return;
      if (applied.config.channels?.whatsapp?.accounts?.[accountId]?.enabled === enabled &&
          isApplied(applied)) return;
      await delay(200);
    }
    throw new ControlError(409, 'Account setting is saved; gateway configuration is still being applied. Refresh status before retrying.');
  }
  function isApplied(snap) {
    return typeof snap.configRevisionHash === 'string' && snap.configRevisionHash.length > 0 &&
      snap.configRevisionHash === snap.appliedConfigHash;
  }
  async function status() {
    const snap = await snapshot();
    if (!isApplied(snap)) throw new ControlError(503, 'Gateway configuration is still being applied. Refresh account status shortly.');
    const live = await gateway.request('channels.status', { channel: 'whatsapp', probe: false });
    const after = await snapshot();
    if (!isApplied(after) || snap.hash !== after.hash) {
      throw new ControlError(503, 'Gateway configuration changed during the status read. Refresh account status shortly.');
    }
    if (live.partial || !Array.isArray(live.channelAccounts?.whatsapp)) {
      throw new ControlError(503, 'Gateway account status is incomplete. Refresh after its configuration reload finishes.');
    }
    const rows = live.channelAccounts.whatsapp;
    return { observedAt: new Date(now()).toISOString(), accounts: await Promise.all(accountIds(snap.config).map(async (id) => {
      const row = rows.find((entry) => entry.accountId === id);
      const configured = snap.config.channels?.whatsapp?.accounts?.[id];
      const enabled = configured?.enabled !== false && snap.config.channels?.whatsapp?.enabled !== false;
      const identity = await readIdentity(snap.config, id);
      // A stopped runtime may retain its old self identity after logout. It
      // must not turn the gateway's implicit default into a real console line.
      const phantom = !configured && !snap.config.channels?.whatsapp?.authDir && identity.linked === false && row?.linked !== true;
      const number = phantom ? null : row?.self?.e164 ?? identity.number;
      return { id, number, enabled, configured: Boolean(configured),
        linked: typeof row?.linked === 'boolean' ? row.linked : identity.linked,
        running: typeof row?.running === 'boolean' ? row.running : null,
        connected: typeof row?.connected === 'boolean' ? row.connected : null,
        repliesEnabled: (configured?.dmPolicy ?? snap.config.channels?.whatsapp?.dmPolicy) !== 'disabled',
        startBlockedReason: id === 'default' && killSwitch ? 'REPLIES_DISABLED prevents starting this account.' :
          snap.config.channels?.whatsapp?.enabled === false ? 'WhatsApp is disabled in gateway configuration.' : null,
        hasError: Boolean(row?.lastError), pairingSessionId: activeSession(id)?.id ?? null,
        recovery: recoveryStatus(id),
      };
    })) };
  }
  function expireSessions() {
    for (const [id, session] of sessions) {
      if (now() >= session.expiresAt && !terminal.has(session.state)) {
        endSession(session, 'expired');
      }
      if (now() >= session.expiresAt + 60_000) sessions.delete(id);
    }
  }
  function auditPairing(session, stage) {
    try { session.audit?.({ event: 'pairing', stage, elapsedMs: Math.max(0, now() - session.startedAt) }); } catch {}
  }
  function endSession(session, state) {
    auditPairing(session, state === 'connected' ? 'activation_confirmed' : state);
    session.state = state;
    session.qrDataUrl = null;
    cancel(session.timer);
    session.timer = null;
  }
  function currentSession(session) {
    expireSessions();
    return !closed && sessions.get(session.id) === session && !terminal.has(session.state);
  }
  function confirmLogin(session) {
    if (!session.loginConfirmed) {
      auditPairing(session, 'login_confirmed');
      session.loginConfirmed = true;
      session.expiresAt = now() + ACTIVATION_LIFETIME_MS;
    }
    session.qrDataUrl = null;
  }
  function schedulePairing(session, interval = pairingDelay(session.failures ?? 0)) {
    if (!currentSession(session)) return;
    cancel(session.timer);
    session.timer = schedule(() => runPairing(session), Math.max(0, Math.min(interval, session.expiresAt - now())));
    session.timer.unref?.();
  }
  async function runPairing(session) {
    session.timer = null;
    if (!currentSession(session)) return;
    if (operation) { schedulePairing(session, 2000); return; }
    try {
      await exclusively(() => advancePairing(session));
      session.failures = 0;
    } catch (error) {
      // Only transient reads/configuration conflicts are retried. Raw errors and
      // gateway messages are never retained in the public pairing snapshot.
      if (error instanceof ControlError && ![409, 502, 503, 504].includes(error.status)) endSession(session, 'failed');
      else session.failures = Math.min((session.failures ?? 0) + 1, 3);
    }
    schedulePairing(session);
  }
  async function advancePairing(session) {
    if (!currentSession(session)) return;
    if (session.loginConfirmed) { await finishLink(session); return; }
    const result = await gateway.request('web.login.wait', { ...params(session.accountId), timeoutMs: 1000,
      ...(session.gatewaySessionKey ? { sessionKey: session.gatewaySessionKey } : {}),
      ...(session.qrDataUrl ? { currentQrDataUrl: session.qrDataUrl } : {}) });
    if (!currentSession(session)) return;
    updateQr(session, result);
    if (result.connected) {
      confirmLogin(session);
      await finishLink(session);
    } else if (/no active .*login/i.test(result.message ?? '')) {
      // A previous wait response can be lost after native login succeeds.
      const account = (await status()).accounts.find(a => a.id === session.accountId);
      if (!currentSession(session)) return;
      if (account?.linked === true) { confirmLogin(session); await finishLink(session); }
      else endSession(session, 'expired');
    } else if (result.expired || /expired/i.test(result.message ?? '')) endSession(session, 'expired');
    else if (/failed|ended without|logged out/i.test(result.message ?? '')) endSession(session, 'failed');
  }
  function activeSession(accountId) {
    expireSessions();
    return [...sessions.values()].find((s) => s.accountId === accountId && !terminal.has(s.state));
  }
  function publicSession(session) {
    return { id: session.id, accountId: session.accountId, state: session.state,
      qrDataUrl: session.qrDataUrl, expiresAt: new Date(session.expiresAt).toISOString() };
  }
  function updateQr(session, result) {
    if (result.sessionKey) session.gatewaySessionKey = result.sessionKey;
    if (result.qrDataUrl && QR.test(result.qrDataUrl) && result.qrDataUrl.length <= 16384) {
      if (session.qrDataUrl !== result.qrDataUrl) auditPairing(session, 'qr_received');
      session.qrDataUrl = result.qrDataUrl;
    }
  }
  async function finishLink(session) {
    // web.login.wait consumes the native login on success. Remember that result
    // before activation, so a slow reload/read cannot send us back to QR login.
    if (!currentSession(session)) return;
    if (!session.activationEnabled) {
      auditPairing(session, 'activation_started');
      await setEnabled(session.accountId, true, { guard: () => currentSession(session) });
      if (!currentSession(session)) return;
      session.activationEnabled = true;
    }
    let account = (await status()).accounts.find((a) => a.id === session.accountId);
    if (!currentSession(session)) return;
    if (!account?.enabled) return;
    if (account?.running !== true && !session.activationRequested) {
      // Do not replay an uncertain start; subsequent polls reconcile live state.
      session.activationRequested = true;
      await gateway.request('channels.start', params(session.accountId));
      if (!currentSession(session)) return;
      account = (await status()).accounts.find((a) => a.id === session.accountId);
    }
    if (currentSession(session) && account?.enabled && account.linked === true && account.running === true && account.connected === true) {
      endSession(session, 'connected');
    }
  }
  async function dispatchOperation(input) {
      const { action, accountId } = input;
      if (action === 'list') return status();
      if (typeof accountId !== 'string' || !ACCOUNT_ID.test(accountId)) throw new ControlError(400, 'Use an account ID of 1–64 lowercase letters, digits, underscores or hyphens.');
      if (['delete-check', 'delete-unlink', 'forget'].includes(action)) {
        const snap = await snapshot();
        const channel = snap.config.channels?.whatsapp;
        const own = channel?.accounts?.[accountId];
        const exists = Boolean(own) || accountId === 'default' && Boolean(channel?.authDir);
        if (activeSession(accountId)) throw new ControlError(409, 'A pairing attempt is active. Wait for it to finish or expire.');
        if (exists || accountId === 'default') {
          const login = await gateway.request('web.login.wait', { ...params(accountId), timeoutMs: 1000 });
          if (!login.connected && !/no active .*login|expired|failed|ended without|logged out/i.test(login.message ?? '')) {
            throw new ControlError(409, 'WhatsApp pairing is still active. Wait for it to finish or expire.');
          }
        }
        // channels.logout clears the auth directory: never clear one shared by
        // another line, including channel-level legacy authDir inheritance.
        const state = process.env.OPENCLAW_STATE_DIR || path.join(os.homedir(), '.openclaw');
        const oauth = process.env.OPENCLAW_OAUTH_DIR?.trim() || path.join(state, 'credentials');
        const resolvedDir = (id) => {
          const authored = channel?.accounts?.[id]?.authDir ?? channel?.authDir ?? path.join(oauth, 'whatsapp', id);
          const absolute = path.resolve(authored.startsWith('~/') ? path.join(os.homedir(), authored.slice(2)) : authored);
          try { return realpathSync(absolute); } catch { return absolute; }
        };
        if (accountId === 'default' && own?.authDir && channel?.authDir && path.resolve(own.authDir) !== path.resolve(channel.authDir)) {
          throw new ControlError(409, 'This default line has two login directories. Resolve its legacy login directory before deletion.');
        }
        if (accountIds(snap.config).some((id) => id !== accountId && resolvedDir(id) === resolvedDir(accountId))) {
          throw new ControlError(409, 'This line shares a WhatsApp login directory with another line. Separate their login directories before deletion.');
        }
        if (action === 'delete-check') return { exists: exists || (await readIdentity(snap.config, accountId)).linked === true };
        if (action === 'delete-unlink') {
          const identity = await readIdentity(snap.config, accountId);
          // A Firestore-only line need not be invented in gateway config to delete it.
          if (!exists && identity.linked === false) return { unlinked: true };
          requireAccount(snap.config, accountId);
          await publishRoster(accountId, 'unlinked', await readIdentity(snap.config, accountId));
          await setEnabled(accountId, false);
          const stopped = await gateway.request('channels.stop', params(accountId));
          if (!stopped.stopped) throw new ControlError(502, 'Stopping the line could not be confirmed. Retry Delete line to continue.');
          const stoppedAccount = (await status()).accounts.find((row) => row.id === accountId);
          if (stoppedAccount?.linked !== false) {
            const logout = await gateway.request('channels.logout', params(accountId));
            if (!logout.cleared && !logout.loggedOut) throw new ControlError(502, 'Logout could not be confirmed. Retry Delete line to continue.');
          }
          const current = (await status()).accounts.find((row) => row.id === accountId);
          if (current?.linked !== false || current?.running !== false) throw new ControlError(502, 'Logout or stop is not confirmed. Retry Delete line to continue.');
          return { unlinked: true };
        }
        if ((await readIdentity(snap.config, accountId)).linked !== false) throw new ControlError(502, 'Saved login removal is not confirmed. Retry Delete line to continue.');
        const authored = structuredClone(snap.parsed ?? snap.sourceConfig ?? snap.config);
        if (own || accountId === 'default' && channel?.authDir) {
          delete authored.channels.whatsapp.accounts?.[accountId];
          if (accountId === 'default') delete authored.channels.whatsapp.authDir;
          await gateway.request('config.set', { baseHash: snap.hash, raw: JSON.stringify(authored) });
        }
        for (let attempt = 0; attempt < 30; attempt++) {
          const applied = await snapshot();
          if (!applied.config.channels?.whatsapp?.accounts?.[accountId] &&
              !(accountId === 'default' && applied.config.channels?.whatsapp?.authDir) && isApplied(applied)) {
            if ((await readIdentity(applied.config, accountId)).linked !== false) {
              throw new ControlError(409, 'A legacy WhatsApp login remains for this line. Resolve its login directory before completing deletion.');
            }
            for (const [id, session] of sessions) if (session.accountId === accountId) sessions.delete(id);
            return { forgotten: true };
          }
          await delay(200);
        }
        throw new ControlError(409, 'Line removal is saved; gateway configuration is still being applied. Retry Delete line shortly.');
      }
      if (!['link', 'unlink', 'pause', 'start', 'recover'].includes(action)) throw new ControlError(400, 'Unsupported account action.');
      const pending = activeSession(accountId);
      if (pending) {
        if (action === 'link') return publicSession(pending);
        throw new ControlError(409, 'A pairing attempt is already active for this account. Wait for it to finish or expire.');
      }
      const snap = await snapshot();
      if (action === 'link') {
        checkStart(snap.config, accountId);
        if (sessions.size >= 32) throw new ControlError(409, 'Too many pairing sessions. Wait for older sessions to expire.');
        if (input.create) await setEnabled(accountId, false, { create: true });
        else requireAccount(snap.config, accountId);
        const current = input.create ? undefined : (await status()).accounts.find(a => a.id === accountId);
        if (current?.connected !== true) await publishRoster(accountId, 'starting', await readIdentity(snap.config, accountId));
        const session = { id: randomUUID(), accountId, state: 'waiting', qrDataUrl: null, startedAt: now(), expiresAt: now() + QR_LIFETIME_MS };
        try { session.audit = createPairingAudit({ accountId, runId: session.id }); } catch {}
        sessions.set(session.id, session);
        auditPairing(session, 'started');
        try {
          const result = await gateway.request('web.login.start', { ...params(accountId), force: false, timeoutMs: 10_000 });
          updateQr(session, result);
          if (result.connected || !result.qrDataUrl && (await status()).accounts.find((a) => a.id === accountId)?.linked) confirmLogin(session);
          else if (!session.qrDataUrl) throw new ControlError(502, 'Could not generate a WhatsApp QR. Refresh status and try Link again.');
          schedulePairing(session);
          return publicSession(session);
        } catch (error) {
          endSession(session, 'failed'); throw error;
        }
      }
      requireAccount(snap.config, accountId);
      if (action === 'start' || action === 'recover') checkStart(snap.config, accountId);
      // Native QR sessions can outlive this API process. Never interrupt them.
      const login = await gateway.request('web.login.wait', { ...params(accountId), timeoutMs: 1000 });
      if (!login.connected && !/no active .*login|expired|failed|ended without|logged out/i.test(login.message ?? '')) {
        throw new ControlError(409, 'WhatsApp pairing is still active. Continue linking or wait up to three minutes for it to expire.');
      }
      if (action === 'recover') {
        checkStart(snap.config, accountId);
        const paused = snap.config.channels.whatsapp.accounts?.[accountId]?.enabled === false;
        if (input.reviewed !== undefined && typeof input.reviewed !== 'boolean') throw new ControlError(400, 'Invalid recovery request.');
        const recovery = recoveryStatus(accountId);
        if (recovery.state === 'auth_required') throw new ControlError(409, 'WhatsApp authentication requires Link; recovery preserves the saved login.');
        if (recovery.state === 'restricted' && input.reviewed !== true) throw new ControlError(409, 'Review the WhatsApp restriction before resuming this account.');
        if (recovery.state === 'healthy' && (await status()).accounts.find(a => a.id === accountId)?.connected) return status();
        try { retryRecovery(accountId, { reviewed: input.reviewed === true }); }
        catch { throw new ControlError(409, 'Recovery is blocked. Review this account’s recovery status before retrying.'); }
        if (paused) return status();
        const stopped = await gateway.request('channels.stop', params(accountId));
        if (!stopped.stopped) throw new ControlError(502, 'Recovery stop could not be confirmed. Refresh status before retrying.');
        const started = await gateway.request('channels.start', params(accountId));
        if (!started.started) throw new ControlError(502, 'Recovery start could not be confirmed. Refresh status before retrying.');
        return status();
      }
      if (action === 'start') {
        const current = (await status()).accounts.find((a) => a.id === accountId);
        if (current?.linked !== true) throw new ControlError(409, 'This account needs a WhatsApp login. Use Link.');
        const recovery = recoveryStatus(accountId);
        if (['auth_required', 'unavailable'].includes(recovery.state) || recovery.state === 'restricted' && recovery.operatorAction !== 'start') throw new ControlError(409, 'Starting is blocked. Review this account’s recovery status first.');
        if (recovery.state !== 'healthy' && recovery.operatorAction !== 'start') {
          try { retryRecovery(accountId); }
          catch { throw new ControlError(409, 'Recovery state is unavailable. Refresh status before retrying.'); }
        }
        // An idempotent Start may keep the existing socket. Do not invalidate
        // that generation and then wait for a reconnect that will never occur.
        if (current?.connected !== true) await publishRoster(accountId, 'starting', await readIdentity(snap.config, accountId));
        await setEnabled(accountId, true);
        const result = await gateway.request('channels.start', params(accountId));
        if (!result.started) throw new ControlError(502, 'Start is not confirmed yet. Refresh status before retrying.');
      } else {
        // Persist first so watchdogs and future boots cannot undo the stop.
        await setEnabled(accountId, false);
        await publishRoster(accountId, action === 'pause' ? 'paused' : 'unlinked', await readIdentity(snap.config, accountId));
        const result = await gateway.request('channels.stop', params(accountId));
        if (!result.stopped) throw new ControlError(502, 'Stop is not confirmed yet. Refresh status before retrying.');
        if (action === 'unlink') {
          const logout = await gateway.request('channels.logout', params(accountId));
          if (!logout.cleared && !logout.loggedOut) throw new ControlError(502, 'WhatsApp logout could not be confirmed. Refresh status before retrying.');
        }
      }
      const current = await status();
      const account = current.accounts.find((a) => a.id === accountId);
      if ((action === 'start' && (!account?.enabled || account.running !== true || account.linked !== true)) ||
          (action !== 'start' && (account?.enabled !== false || account?.running !== false)) ||
          (action === 'unlink' && account?.linked !== false)) {
        throw new ControlError(502, 'Account operation is not confirmed yet. Refresh status before retrying.');
      }
      return current;
  }
  return {
    async dispatch(input) {
      if (closed) throw new ControlError(503, 'Account controls are closed.');
      if (input.action === 'link-status' || input.action === 'session-account') {
        expireSessions();
        const session = sessions.get(input.sessionId);
        if (!session) throw new ControlError(404, 'Pairing session expired. Start Link again.');
        return input.action === 'session-account' ? { accountId: session.accountId } : publicSession(session);
      }
      return exclusively(() => dispatchOperation(input));
    },
    async close() {
      closed = true;
      for (const session of sessions.values()) {
        if (!terminal.has(session.state)) auditPairing(session, 'finished');
        cancel(session.timer); session.timer = null;
      }
      await operation?.catch(() => {});
      sessions.clear();
    },
  };
}

async function main() {
  if (!process.env.GATEWAY_AUTH_TOKEN) throw new Error('GATEWAY_AUTH_TOKEN is required');
  const Client = await loadCampaignGatewayClient();
  const gateway = createControlTransport(Client, { token: process.env.GATEWAY_AUTH_TOKEN,
    port: process.env.OPENCLAW_GATEWAY_PORT || '18789' });
  const killSwitch = /^(1|true|yes|on)$/i.test((process.env.REPLIES_DISABLED ?? '').trim().replace(/^["']|["']$/g, ''));
  // The image owns the shared bounded audit writer. Local/older installations
  // without it still work, and audit failures never change account operations.
  let createPairingAudit;
  try { ({ createWhatsAppHealthAudit: createPairingAudit } = await import('/usr/local/lib/genaie/whatsapp-health-audit.mjs')); } catch {}
  const controller = createAccountController(gateway, { killSwitch, createPairingAudit });
  const lines = createInterface({ input: process.stdin, crlfDelay: Infinity });
  try {
    for await (const line of lines) {
      try {
        const payload = await controller.dispatch(JSON.parse(line));
        process.stdout.write(JSON.stringify({ ok: true, payload }) + '\n');
      } catch (error) {
        process.stdout.write(JSON.stringify({ ok: false, status: error instanceof ControlError ? error.status : 502,
          error: error instanceof ControlError ? error.message : 'Account control failed. Refresh status before retrying.' }) + '\n');
      }
    }
  } finally { await controller.close(); await gateway.close(); }
}
if (process.argv[1] && import.meta.url === pathToFileURL(realpathSync(process.argv[1])).href) {
  main().catch(() => { process.stderr.write('Account control bridge unavailable.\n'); process.exitCode = 1; });
}
