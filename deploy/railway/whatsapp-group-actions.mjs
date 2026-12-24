// Operator-requested group actions, run on the account's own live socket.
//
// Leaving a WhatsApp group is the one thing the console cannot do for itself:
// the gateway exposes no RPC for it, and a second process cannot borrow an
// account's socket. So the console API drops a request file on the shared state
// volume and this module -- injected into the channel monitor beside the group
// inventory, holding the same socket -- performs it and writes back a result.
//
// The contract is deliberately small: one group leave per request, a result for
// every request, and never a rejection into the channel's lifecycle.
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createHash, randomUUID } from 'node:crypto';
import { inventoryPath, pruneGroupFromInventory } from './whatsapp-group-discovery.mjs';

export const POLL_INTERVAL_MS = 1_000;
export const LEAVE_TIMEOUT_MS = 20_000;
// A result nobody collected is litter, not state. The bridge waits far less
// than this, so anything older has been abandoned.
export const RESULT_TTL_MS = 10 * 60 * 1000;
const ACCOUNT = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const GROUP = /^\d+(?:-\d+)?@g\.us$/;
const ID = /^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/;
// A reconnect may replace the monitor before an old request finishes.
const owners = new Map();
// Shared across monitor generations: an unknown provider outcome must not open
// the door to a second join while the first socket call is still settling.
const joins = new Map();
const CODE = /^[A-Za-z0-9_-]{16,64}$/;

function classifyJoinError(error, submitted) {
  const status = error?.output?.statusCode ?? error?.data?.statusCode ?? error?.status;
  if (submitted && status === 202) return { state: 'submitted', jid: null };
  if (status === 400 || status === 404 || status === 410) return { error: 'invalid_invite' };
  if (status === 403 || status === 409) return { error: 'join_refused' };
  return submitted ? { state: 'unconfirmed', jid: null } : { error: 'join_failed' };
}

/** Where an account's request queue lives. The console API writes here. */
export function actionsDirectory(root, accountId) {
  return path.join(root, 'runtime', 'whatsapp-group-actions', accountId);
}

async function atomicWrite(filename, value) {
  const temporary = `${filename}.${randomUUID()}.tmp`;
  let handle;
  try {
    handle = await fs.open(temporary, 'wx', 0o600);
    await handle.writeFile(JSON.stringify(value) + '\n');
    await handle.sync();
    await handle.close();
    handle = null;
    await fs.rename(temporary, filename);
  } finally {
    await handle?.close();
    await fs.rm(temporary, { force: true });
  }
}

/**
 * What a failed leave is called, in words safe to hand back to an operator.
 *
 * Baileys raises a Boom-shaped error. 403 and 404 mean the account is not in
 * the group, which is the end state the request asked for, so they are not
 * failures -- the inventory is still pruned, because it is what claims the
 * membership that does not exist.
 */
export function classifyLeaveError(error) {
  if (error?.leaveTimeout) return { ok: false, error: 'leave_timeout' };
  const status = error?.output?.statusCode ?? error?.data?.statusCode ?? error?.status;
  if (status === 403 || status === 404) return { ok: true, already: true };
  if (status === 401) return { ok: false, error: 'not_authorized' };
  return { ok: false, error: 'leave_failed' };
}

export function createWhatsAppGroupActions({ accountId,
  root = process.env.OPENCLAW_STATE_DIR || path.join(os.homedir(), '.openclaw'),
  environment = process.env, now = () => new Date(), warn = console.warn,
  intervalMs = POLL_INTERVAL_MS, timeoutMs = LEAVE_TIMEOUT_MS, resultTtlMs = RESULT_TTL_MS,
  setIntervalFn = setInterval, clearIntervalFn = clearInterval,
  canJoin = () => false,
} = {}) {
  const enabled = environment.GENAIE_GROUP_ACTIONS !== '0' && ACCOUNT.test(accountId ?? '') &&
    !['__proto__', 'constructor', 'prototype'].includes(accountId);
  const directory = actionsDirectory(root, accountId);
  const requests = path.join(directory, 'requests');
  const results = path.join(directory, 'results');
  const owner = {};
  let socket, timer, generation = 0, inFlight;

  function stop() {
    generation++;
    socket = null;
    inFlight = null;
    if (timer !== undefined) clearIntervalFn(timer);
    timer = undefined;
    if (owners.get(directory) === owner) owners.delete(directory);
  }

  async function leave(sock, jid) {
    let deadline;
    try {
      await Promise.race([
        Promise.resolve().then(() => sock.groupLeave(jid)),
        // Deliberately NOT unref'd, unlike the poll interval: this timer is
        // what guarantees every queued request gets an answer, so it has to
        // keep the loop alive until it fires.
        new Promise((_, reject) => {
          deadline = setTimeout(() => reject(Object.assign(new Error(), { leaveTimeout: true })), timeoutMs);
        }),
      ]);
      return { ok: true, already: false };
    } catch (error) {
      return classifyLeaveError(error);
    } finally {
      clearTimeout(deadline);
    }
  }

  function active(sock, current) {
    try { return current() && canJoin() === true && sock.ws?.isOpen === true; }
    catch { return false; }
  }

  async function join(sock, request, current) {
    const code = request.code;
    if (typeof code !== 'string' || !CODE.test(code) ||
        request.inviteHash !== createHash('sha256').update(code).digest('hex') ||
        !Number.isFinite(request.expiresAt) || request.expiresAt > now().getTime() + 20_000) return { error: 'invalid_request' };
    if (request.expiresAt <= now().getTime()) return { error: 'expired' };
    if (!active(sock, current)) return { error: 'line_unavailable' };
    if (typeof sock.groupGetInviteInfo !== 'function' || typeof sock.groupAcceptInvite !== 'function') return { error: 'unsupported' };
    const key = `${directory}/${request.inviteHash}`;
    const previous = joins.get(key);
    if (previous && (!previous.finishedAt || now().getTime() - previous.finishedAt < resultTtlMs)) return previous.promise;
    const attempt = { promise: null, finishedAt: null };
    attempt.promise = (async () => {
      let submitted = false;
      try {
        const info = await sock.groupGetInviteInfo(code);
        if (!GROUP.test(info?.id ?? '')) return { error: 'invalid_invite' };
        if (!active(sock, current)) return { error: 'line_unavailable' };
        if (request.expiresAt <= now().getTime()) return { error: 'expired' };
        const normalize = jid => typeof jid === 'string' ? jid.replace(/:\d+@/, '@') : null;
        const identities = new Set([normalize(sock.user?.id), normalize(sock.user?.lid)].filter(Boolean));
        if (info.participants?.some(person => [person.id, person.lid, person.phoneNumber].some(jid => identities.has(normalize(jid))))) {
          return { state: 'already_member', jid: info.id };
        }
        submitted = true;
        const jid = await sock.groupAcceptInvite(code);
        // Even a returned JID can represent an approval request. Discovery, not
        // this result, establishes when membership becomes visible.
        return { state: GROUP.test(jid ?? '') ? 'submitted' : 'unconfirmed', jid: GROUP.test(jid ?? '') ? jid : null };
      } catch (error) { return classifyJoinError(error, submitted); }
    })().then(outcome => {
      if (outcome.error && joins.get(key) === attempt) joins.delete(key);
      return outcome;
    }).finally(() => { attempt.finishedAt = now().getTime(); });
    joins.set(key, attempt);
    return attempt.promise;
  }

  async function handleJoin(sock, request, filename, current) {
    let deadline;
    const outcome = await Promise.race([
      join(sock, request, current),
      new Promise(resolve => { deadline = setTimeout(() => resolve({ state: 'unconfirmed', jid: null }), timeoutMs); }),
    ]).finally(() => clearTimeout(deadline));
    await atomicWrite(path.join(results, `${request.id}.json`), {
      id: request.id, account: accountId, inviteHash: typeof request.inviteHash === 'string' ? request.inviteHash : null,
      state: outcome.state ?? null, jid: outcome.jid ?? null, error: outcome.error ?? null,
      finishedAt: now().toISOString(),
    });
    await fs.rm(filename, { force: true });
  }

  /** One request: leave, prune, answer. A request that cannot be understood
   *  still gets an answer, so the bridge never waits out its whole budget on a
   *  file it was never going to be told about. */
  async function handle(sock, filename, current) {
    let request = null;
    try {
      request = JSON.parse(await fs.readFile(filename, 'utf8'));
    } catch { /* unreadable or half-written; answered as invalid below */ }

    const id = typeof request?.id === 'string' && ID.test(request.id) ? request.id : null;
    const jid = typeof request?.jid === 'string' && request.jid.length <= 128 &&
      GROUP.test(request.jid) ? request.jid : null;

    // Without a usable id there is nowhere to put an answer; drop the file so
    // it cannot be retried forever.
    if (!id) {
      await fs.rm(filename, { force: true });
      return;
    }

    if (request?.operation === 'campaign-ad') {
      const receipt = path.join(results, `${id}.json`);
      const attempts = path.join(directory, 'campaign-attempts');
      const barrier = path.join(attempts, `${id}.json`);
      try {
        await fs.access(receipt);
        await fs.rm(filename, { force: true });
        return;
      } catch { /* no completed receipt */ }
      await fs.mkdir(attempts, { recursive: true, mode: 0o700 });
      let outcome;
      try {
        // Exclusive creation survives monitor replacement and process restart.
        const handle = await fs.open(barrier, 'wx', 0o600);
        await handle.writeFile(JSON.stringify({ id, outcome: 'uncertain' }));
        await handle.sync();
        await handle.close();
        outcome = await sendCampaignAd(sock, request, { root, active: () => active(sock, current), now });
      } catch {
        outcome = { error: 'uncertain' };
      }
      await atomicWrite(receipt, { id, ...outcome, finishedAt: now().toISOString() });
      await fs.rm(filename, { force: true });
      return;
    }

    if (request?.operation === 'join') {
      // A completed receipt is retained for retries; never run that ID again.
      try {
        await fs.access(path.join(results, `${id}.json`));
        await fs.rm(filename, { force: true });
        return;
      } catch { /* No receipt yet. */ }
      await handleJoin(sock, request, filename, current);
      return;
    }

    const outcome = jid ? await leave(sock, jid) : { ok: false, error: 'invalid_request' };
    if (outcome.ok && jid && current()) {
      try {
        await pruneGroupFromInventory(inventoryPath(root, accountId), accountId, jid);
      } catch {
        // The account has left; an inventory that still lists the group is a
        // stale read, not a failed leave. The next scan corrects it.
        warn(`[whatsapp-group-actions] ${accountId}: inventory prune unavailable`);
      }
    }
    await atomicWrite(path.join(results, `${id}.json`), {
      id, jid, ok: Boolean(outcome.ok), already: Boolean(outcome.already),
      error: outcome.ok ? null : outcome.error, finishedAt: now().toISOString(),
    });
    await fs.rm(filename, { force: true });
  }

  async function sweep() {
    const cutoff = now().getTime() - resultTtlMs;
    for (const [key, attempt] of joins) {
      if (attempt.finishedAt && attempt.finishedAt < cutoff) joins.delete(key);
    }
    let entries;
    try { entries = await fs.readdir(results); } catch { return; }
    for (const entry of entries) {
      if (!entry.endsWith('.json')) continue;
      const filename = path.join(results, entry);
      try {
        const stats = await fs.stat(filename);
        if (stats.mtimeMs < cutoff) await fs.rm(filename, { force: true });
      } catch { /* raced with a collector; nothing to clean */ }
    }
  }

  function poll() {
    if (!enabled || !socket || owners.get(directory) !== owner) return Promise.resolve();
    if (inFlight) return inFlight;
    const epoch = generation, sock = socket;
    const current = () => generation === epoch && owners.get(directory) === owner && socket === sock;
    inFlight = (async () => {
      let entries;
      try { entries = await fs.readdir(requests); } catch { return; }
      for (const entry of entries) {
        if (!current()) return;
        // Only this module's own filenames, so a stray path can never be
        // followed out of the queue directory.
        if (!entry.endsWith('.json') || !ID.test(entry.slice(0, -5))) continue;
        await handle(sock, path.join(requests, entry), current);
      }
      await sweep();
    })().catch(() => {
      // Group actions must never reject into the channel's lifecycle, and must
      // never log raw provider errors.
      if (current()) warn(`[whatsapp-group-actions] ${accountId}: request handling unavailable`);
    }).finally(() => { inFlight = null; });
    return inFlight;
  }

  function start(sock) {
    stop();
    if (!enabled) return;
    if (typeof sock?.groupLeave !== 'function') {
      // The load-time patch guards the lifecycle anchors, not the socket shape.
      warn(`[whatsapp-group-actions] ${accountId}: account socket cannot leave groups; actions inactive`);
      return;
    }
    socket = sock;
    owners.set(directory, owner);
    void fs.mkdir(requests, { recursive: true, mode: 0o700 })
      .then(() => fs.mkdir(results, { recursive: true, mode: 0o700 }))
      .then(() => { void poll(); })
      .catch(() => { warn(`[whatsapp-group-actions] ${accountId}: queue unavailable`); });
    timer = setIntervalFn(() => { void poll(); }, intervalMs);
    timer?.unref?.();
  }
  return { start, stop, poll };
}

/** Single random ad: never a deferred gateway send and never a transport retry. */
export async function sendCampaignAd(sock, request, { root, active, now = () => new Date() }) {
  if (!GROUP.test(request.jid ?? '') || typeof request.text !== 'string' || request.text.length > 60000 ||
      !Number.isFinite(request.expiresAt) || request.expiresAt > now().getTime() + 18 * 3600_000) return { error: 'invalid_request' };
  if (!active() || typeof sock.sendMessage !== 'function') return { error: 'line_unavailable' };
  let content = { text: request.text };
  if (request.image !== null && request.image !== undefined) {
    try {
      const actualRoot = await fs.realpath(root);
      const filename = await fs.realpath(request.image);
      if (!filename.startsWith(actualRoot + path.sep)) return { error: 'invalid_image' };
      const stat = await fs.stat(filename);
      if (stat.size > 16 * 1024 * 1024) return { error: 'invalid_image' };
      content = { image: await fs.readFile(filename), caption: request.text };
    } catch { return { error: 'invalid_image' }; }
  }
  // All asynchronous preparation precedes the final socket/deadline checks.
  if (!active()) return { error: 'line_unavailable' };
  if (now().getTime() >= request.expiresAt) return { error: 'expired' };
  try {
    const answer = await sock.sendMessage(request.jid, content);
    return answer?.key?.id ? { messageId: answer.key.id } : { error: 'uncertain' };
  } catch (error) {
    const status = error?.output?.statusCode ?? error?.data?.statusCode ?? error?.status;
    const message = String(error?.message ?? '').toLowerCase();
    if ([429, 463].includes(status) || /rate[-_ ]overlimit|reach[-_ ]?out.*timelock|account\s+(?:\w+\s+){0,3}restrict/.test(message)) {
      return { error: 'rate-overlimit' };
    }
    return { error: 'uncertain' };
  }
}
