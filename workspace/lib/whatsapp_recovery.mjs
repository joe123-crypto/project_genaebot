// Account-local policy used by the native connection owner. No second reconnect
// worker, credentials or message bodies. Restriction signals contain only
// hashed group-fence keys, never raw recipient identifiers.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash, randomUUID } from 'node:crypto';

export const RECOVERY_WINDOW_MS = 15 * 60_000;
export const RECOVERY_DELAYS_MS = [2000, 5000, 15_000, 30_000, 60_000];
const STATES = new Set(['healthy', 'retrying', 'cooldown', 'auth_required', 'conflict', 'compatibility_error', 'restricted', 'unavailable']);
const TERMINAL = new Set(['auth_required', 'conflict', 'compatibility_error', 'restricted', 'unavailable']);
const REASONS = new Set([null, 'logged_out', 'session_conflict', 'account_restricted', 'setup_rejected',
  'version_refresh', 'transport', 'retry_budget', 'operator_retry', 'state_unavailable']);
const ACCOUNT = /^(?!__proto__$|constructor$|prototype$)[a-z0-9][a-z0-9_-]{0,63}$/;
const defaultRoot = () => process.env.OPENCLAW_STATE_DIR || path.join(os.homedir(), '.openclaw');
const EMPTY = () => ({ version: 1, state: 'healthy', reason: null, failures: [], nextRetryAt: null,
  lastConnectedAt: null, lastTransportAt: null, compatibilityRetryUsed: false, cooldownProbe: false, automaticAttempt: false, owner: null });

export class WhatsAppRecoveryBlocked extends Error {
  constructor(state = 'unavailable') {
    super(`WhatsApp recovery blocked: ${state}`);
    this.recoveryState = state;
    this.genaieRecoveryBlocked = true;
    this.output = { statusCode: state === 'auth_required' ? 401 : state === 'conflict' ? 440 : 503 };
  }
}

function filename(root, accountId, suffix = '') {
  if (!ACCOUNT.test(accountId ?? '')) throw new WhatsAppRecoveryBlocked();
  return path.join(root, 'runtime', 'whatsapp-recovery', `${accountId}${suffix}.json`);
}
function write(file, value) {
  fs.mkdirSync(path.dirname(file), { recursive: true, mode: 0o700 });
  const temporary = `${file}.${randomUUID()}.tmp`;
  try {
    const fd = fs.openSync(temporary, 'wx', 0o600);
    try { fs.writeFileSync(fd, JSON.stringify(value) + '\n'); fs.fsyncSync(fd); }
    finally { fs.closeSync(fd); }
    fs.renameSync(temporary, file);
  } finally { try { fs.unlinkSync(temporary); } catch (error) { if (error.code !== 'ENOENT') throw error; } }
}
function load(file, missing = null) {
  try {
    if (fs.statSync(file).size > 1024 * 1024) throw new WhatsAppRecoveryBlocked();
    return JSON.parse(fs.readFileSync(file, 'utf8'));
  }
  catch (error) { if (error.code === 'ENOENT') return missing; throw new WhatsAppRecoveryBlocked(); }
}
function validate(value) {
  const timestamp = n => n === null || Number.isFinite(n) && n >= 0 && n <= 8_640_000_000_000_000;
  if (!value || value.version !== 1 || !STATES.has(value.state) || !REASONS.has(value.reason) || !Array.isArray(value.failures) ||
      value.failures.length > 32 || !value.failures.every(n => Number.isFinite(n) && n >= 0) ||
      !timestamp(value.nextRetryAt) || !timestamp(value.lastConnectedAt) || !timestamp(value.lastTransportAt) ||
      typeof value.compatibilityRetryUsed !== 'boolean' || typeof value.cooldownProbe !== 'boolean' ||
      typeof value.automaticAttempt !== 'boolean') throw new WhatsAppRecoveryBlocked();
  return value;
}
export function readWhatsAppRecovery(accountId, root = defaultRoot()) {
  return validate(load(filename(root, accountId), EMPTY()));
}
export function publicWhatsAppRecovery(accountId, root = defaultRoot(), now = Date.now()) {
  let state;
  try { state = readWhatsAppRecovery(accountId, root); }
  catch { state = { ...EMPTY(), state: 'unavailable', reason: 'state_unavailable' }; }
  let retryRequested = false;
  try {
    const incident = load(filename(root, accountId, '.restriction'));
    if (incident && (incident.version !== 1 || typeof incident.id !== 'string')) throw new WhatsAppRecoveryBlocked();
    if (state.state !== 'unavailable' && incident?.id && incident.id !== state.restrictionId) state = { ...state, state: 'restricted', reason: 'account_restricted', restrictionId: incident.id };
    const pending = load(filename(root, accountId, '.request'));
    retryRequested = pending?.version === 1 && typeof pending.id === 'string' && pending.id !== state.requestId &&
      Number.isFinite(pending.at) && pending.at <= now && now - pending.at <= RECOVERY_WINDOW_MS &&
      !['auth_required', 'unavailable'].includes(state.state) && (state.state !== 'restricted' || pending.reviewed === true && pending.restrictionId === (state.restrictionId ?? null));
  } catch { state = { ...EMPTY(), state: 'unavailable', reason: 'state_unavailable' }; }
  const actions = { auth_required: 'link', conflict: 'resolve_conflict', compatibility_error: 'review_compatibility',
    restricted: 'review_restriction', unavailable: 'review_storage' };
  return { state: state.state, reasonCode: state.reason, attemptCount: state.failures.filter(t => now - t < RECOVERY_WINDOW_MS).length,
    nextRetryAt: state.nextRetryAt === null ? null : new Date(state.nextRetryAt).toISOString(),
    lastConnectedAt: state.lastConnectedAt === null ? null : new Date(state.lastConnectedAt).toISOString(),
    lastTransportAt: Number.isFinite(state.lastTransportAt) ? new Date(state.lastTransportAt).toISOString() : null,
    operatorAction: retryRequested ? 'start' : actions[state.state] ?? null };
}
export function resolveWhatsAppRecoveryAccount(authDir, root = defaultRoot()) {
  if (typeof authDir !== 'string' || !authDir) throw new WhatsAppRecoveryBlocked();
  const config = load(path.join(root, 'openclaw.json'), {});
  const whatsapp = config.channels?.whatsapp ?? {};
  const absolute = path.resolve(authDir), matches = [];
  for (const [id, account] of Object.entries(whatsapp.accounts ?? {})) {
    if (ACCOUNT.test(id) && path.resolve(account.authDir ?? whatsapp.authDir ?? path.join(root, 'credentials/whatsapp', id)) === absolute) matches.push(id);
  }
  if (matches.length === 1) return matches[0];
  if (!Object.keys(whatsapp.accounts ?? {}).length && path.resolve(whatsapp.authDir ?? path.join(root, 'credentials/whatsapp/default')) === absolute) return 'default';
  throw new WhatsAppRecoveryBlocked();
}
export function requestWhatsAppRecovery(accountId, { reviewed = false, root = defaultRoot(), now = Date.now() } = {}) {
  const state = readWhatsAppRecovery(accountId, root);
  const incident = load(filename(root, accountId, '.restriction'));
  if (state.state === 'auth_required') throw new WhatsAppRecoveryBlocked('auth_required');
  if ((state.state === 'restricted' || incident?.id && incident.id !== state.restrictionId) && !reviewed) throw new WhatsAppRecoveryBlocked('restricted');
  if (state.state === 'unavailable') throw new WhatsAppRecoveryBlocked();
  // Only the native owner applies this request while holding its session lease.
  write(filename(root, accountId, '.request'), { version: 1, id: randomUUID(), at: now, reviewed,
    restrictionId: incident?.id ?? state.restrictionId ?? null });
}
export function recordWhatsAppRestriction(accountId, root = defaultRoot()) {
  const file = filename(root, accountId, '.restriction');
  let groups = null;
  try {
    const inventory = load(path.join(root, 'runtime', 'whatsapp-groups', `${accountId}.json`));
    const ids = inventory?.groups && typeof inventory.groups === 'object' && !Array.isArray(inventory.groups) ? Object.keys(inventory.groups) : null;
    if (ids && ids.length <= 4096 && ids.every(id => /^\d{1,32}@g\.us$/.test(id))) {
      groups = ids.map(id => createHash('sha256').update(id).digest('hex'));
    }
  } catch { /* Unknown membership holds marketing until this incident is reviewed. */ }
  write(file, { version: 1, id: randomUUID(), groups });
}
export function noteWhatsAppLogin(authDir, { root = defaultRoot(), statusCode = null } = {}) {
  const accountId = resolveWhatsAppRecoveryAccount(authDir, root);
  if (statusCode === 401) {
    const state = readWhatsAppRecovery(accountId, root);
    write(filename(root, accountId), { ...state, state: 'auth_required', reason: 'logged_out', nextRetryAt: null });
  } else {
    const state = readWhatsAppRecovery(accountId, root);
    // A successful relink repairs authentication, not a policy restriction.
    if (state.state !== 'restricted') write(filename(root, accountId), { ...state, state: 'healthy', reason: null,
      nextRetryAt: null, compatibilityRetryUsed: false });
  }
}

export function createWhatsAppRecovery({ accountId, authDir, root = defaultRoot(), now = Date.now,
  random = Math.random, audit = () => {}, refreshVersion = () => {} } = {}) {
  const file = filename(root, accountId), owner = randomUUID();
  let storageFailed = false;
  const read = () => {
    if (storageFailed) throw new WhatsAppRecoveryBlocked();
    return readWhatsAppRecovery(accountId, root);
  };
  const save = (state) => {
    try { write(file, state); return state; }
    catch { storageFailed = true; throw new WhatsAppRecoveryBlocked(); }
  };
  const current = () => {
    let state = read();
    const incident = load(filename(root, accountId, '.restriction'));
    if (incident && (incident.version !== 1 || typeof incident.id !== 'string')) throw new WhatsAppRecoveryBlocked();
    if (incident?.id && incident.id !== state.restrictionId) {
      state = save({ ...state, state: 'restricted', reason: 'account_restricted', nextRetryAt: null, restrictionId: incident.id });
      audit({ event: 'recovery', reason: 'restricted', statusCode: 463 });
    }
    return state;
  };
  const decision = (state, delayMs = 0) => ({ action: TERMINAL.has(state.state) ? 'stop' : 'retry', delayMs,
    reconnectAttempts: state.failures.length,
    healthState: state.state === 'auth_required' ? 'logged-out' : state.state === 'conflict' ? 'conflict' : 'reconnecting' });
  const policy = {
    snapshot: () => publicWhatsAppRecovery(accountId, root, now()),
    async beforeOpen({ sleep, signal } = {}) {
      let state = current();
      const request = load(filename(root, accountId, '.request'));
      if (request?.version === 1 && typeof request.id === 'string' && request.id !== state.requestId &&
          Number.isFinite(request.at) && request.at <= now() && now() - request.at <= RECOVERY_WINDOW_MS &&
          !['auth_required', 'unavailable'].includes(state.state) && (state.state !== 'restricted' || request.reviewed === true && request.restrictionId === (state.restrictionId ?? null))) {
        state = save({ ...state, state: 'retrying', reason: 'operator_retry', nextRetryAt: null,
          compatibilityRetryUsed: false, requestId: request.id, cooldownProbe: state.cooldownProbe });
      }
      if (TERMINAL.has(state.state)) throw new WhatsAppRecoveryBlocked(state.state);
      if (state.nextRetryAt !== null && state.nextRetryAt > now()) {
        await sleep(state.nextRetryAt - now(), signal);
        if (signal?.aborted) throw new WhatsAppRecoveryBlocked();
        state = current();
        if (TERMINAL.has(state.state)) throw new WhatsAppRecoveryBlocked(state.state);
      }
      const briefConnection = state.state === 'healthy' && state.automaticAttempt && state.lastConnectedAt !== null && now() - state.lastConnectedAt < 10 * 60_000;
      const automaticAttempt = (['retrying', 'cooldown'].includes(state.state) || briefConnection) && state.reason !== 'operator_retry';
      if (state.state === 'cooldown') state = { ...state, cooldownProbe: true };
      save({ ...state, state: 'retrying', nextRetryAt: null, automaticAttempt, owner, transport: null });
    },
    connected(transport = {}) {
      const state = current();
      if (state.owner !== owner || TERMINAL.has(state.state)) throw new WhatsAppRecoveryBlocked(state.state);
      const effective = ['retry-mitigation-v1', 'patched-transport-v2'].includes(transport.securityProfile) ? {
        securityProfile: transport.securityProfile, baileysVersion: transport.baileysVersion === '7.0.2' ? '7.0.2' : null,
        libsignalVersion: transport.libsignalVersion === '6.0.1' ? '6.0.1' : null } : null;
      save({ ...state, state: 'healthy', reason: null, nextRetryAt: null, lastConnectedAt: now(), lastTransportAt: now(), transport: effective });
      audit({ ...effective, event: 'recovery', reason: 'connected' });
    },
    failure({ statusCode = null, isLoggedOut = false, phase = 'connected', blocked = null } = {}) {
      let state = current();
      if (state.owner && state.owner !== owner) return { ...decision(state), action: 'stop' };
      if ([463, 475].includes(statusCode) && state.state !== 'restricted') {
        recordWhatsAppRestriction(accountId, root); state = current();
      }
      if (blocked || TERMINAL.has(state.state)) return decision(state);
      if (state.state === 'healthy' && state.lastConnectedAt !== null && now() - state.lastConnectedAt >= 10 * 60_000) {
        state = { ...state, cooldownProbe: false, compatibilityRetryUsed: false, automaticAttempt: false };
      }
      const failures = state.failures.filter(t => now() - t < RECOVERY_WINDOW_MS)
        .concat(state.automaticAttempt ? [now()] : []).slice(-32);
      let next = 'retrying', reason = 'transport', nextRetryAt = null, delayMs = 0;
      if (isLoggedOut || statusCode === 401) { next = 'auth_required'; reason = 'logged_out'; }
      else if (statusCode === 440) { next = 'conflict'; reason = 'session_conflict'; }
      else if (statusCode === 463 || statusCode === 475) { next = 'restricted'; reason = 'account_restricted'; }
      else if (phase === 'setup' && (statusCode === 403 || statusCode === 405)) {
        if (state.compatibilityRetryUsed) { next = 'compatibility_error'; reason = 'setup_rejected'; }
        else { state = { ...state, compatibilityRetryUsed: true }; refreshVersion({ accountId, authDir }); reason = 'version_refresh'; }
      }
      if (!TERMINAL.has(next)) {
        if (state.cooldownProbe || failures.length >= 5) { next = 'cooldown'; reason = 'retry_budget'; delayMs = RECOVERY_WINDOW_MS; }
        else delayMs = Math.round(RECOVERY_DELAYS_MS[Math.min(failures.length, 4)] * (0.8 + Math.min(1, Math.max(0, random())) * 0.4));
        nextRetryAt = now() + delayMs;
      }
      const result = save({ ...state, state: next, reason, failures, nextRetryAt });
      audit({ event: 'recovery', reason: next === 'restricted' ? 'restricted' : next === 'cooldown' ? 'cooldown' : next,
        statusCode, nextRetryAt });
      return decision(result, delayMs);
    },
    setupDecision(error, getStatusCode) {
      if (error?.genaieRecoveryBlocked) return { ...decision(current()), action: 'stop', normalized: {
        statusCode: error.output.statusCode, statusLabel: error.output.statusCode, errorText: error.message } };
      const statusCode = getStatusCode(error);
      return { ...policy.failure({ statusCode, phase: 'setup' }), normalized: {
        statusCode: typeof statusCode === 'number' ? statusCode : null, statusLabel: typeof statusCode === 'number' ? statusCode : 'unknown',
        isLoggedOut: statusCode === 401, errorText: 'WhatsApp connection setup failed' } };
    },
    assertCanSend() {
      const state = current();
      if (state.state !== 'healthy' || state.owner !== owner) throw new WhatsAppRecoveryBlocked(state.state === 'healthy' ? 'conflict' : state.state);
    },
    observeSocket(sock, close) {
      const onUpdate = update => {
        if (!update?.reachoutTimeLock?.isActive) return;
        try {
          if (read().owner !== owner) return;
          recordWhatsAppRestriction(accountId, root); policy.failure({ statusCode: 463 });
        } catch { storageFailed = true; }
        finally { close({ status: 463, isLoggedOut: false, error: 'account-restricted' }); }
      };
      const onMessages = updates => {
        for (const item of Array.isArray(updates) ? updates : []) {
          const update = item?.update;
          const code = update?.error?.output?.statusCode ?? update?.error?.statusCode;
          if (code === 463 || (Array.isArray(update?.messageStubParameters) && update.messageStubParameters.some(value => /^463(?:\b|$)/.test(String(value))))) {
            onUpdate({ reachoutTimeLock: { isActive: true } });
          }
        }
      };
      const onFrame = () => {
        try {
          const state = current();
          if (state.owner === owner && state.state === 'restricted') close({ status: 463, isLoggedOut: false, error: 'account-restricted' });
          else if (state.owner === owner && now() - (state.lastTransportAt ?? 0) >= 60_000) save({ ...state, lastTransportAt: now() });
        } catch { storageFailed = true; close({ status: 503, isLoggedOut: false, error: 'recovery-state-unavailable' }); }
      };
      const original = sock.sendMessage;
      const rejectedSend = error => {
        const code = error?.output?.statusCode ?? error?.statusCode ?? error?.data?.statusCode;
        if (code === 463 || code === 475) onUpdate({ reachoutTimeLock: { isActive: true } });
        throw error;
      };
      if (typeof original === 'function') sock.sendMessage = function (...args) {
        policy.assertCanSend();
        try {
          const result = original.apply(this, args);
          return typeof result?.then === 'function' ? Promise.resolve(result).catch(rejectedSend) : result;
        } catch (error) { return rejectedSend(error); }
      };
      sock.ev?.on('connection.update', onUpdate);
      sock.ev?.on('messages.update', onMessages);
      sock.ws?.on?.('frame', onFrame);
      return () => {
        sock.ev?.off?.('connection.update', onUpdate); sock.ev?.off?.('messages.update', onMessages);
        sock.ws?.off?.('frame', onFrame);
        if (typeof original === 'function') sock.sendMessage = original;
      };
    },
  };
  return policy;
}
