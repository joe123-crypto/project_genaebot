// Metadata inventory only. Never opens a connection or changes ad targeting.
// `pruneGroupFromInventory` is the one operator-driven edit: it removes a single
// group after the account has actually left it, so the inventory stops claiming a
// membership that no longer exists. It goes through this module, rather than the
// caller writing the file, because `owners` and `writes` below are module-scoped:
// a write from anywhere else would not be ordered against a scan in flight.
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { createHash, randomUUID } from 'node:crypto';
import { observeWhatsAppGroups } from './whatsapp-group-activity.mjs';

export const DISCOVERY_INTERVAL_MS = 60 * 60 * 1000;
export const DISCOVERY_TIMEOUT_MS = 45_000;
// The full participating-groups query is the heaviest group call a linked
// device makes, and WhatsApp answers `rate-overlimit` when it comes too often.
// Apart from the scan at connect, no two start closer than this...
export const MIN_SCAN_GAP_MS = 10 * 60 * 1000;
// ...and after a failure the next waits longer each time, until a success.
export const FAILURE_BACKOFF_MS = [15 * 60 * 1000, 30 * 60 * 1000, 60 * 60 * 1000];
const ACCOUNT = /^[a-z0-9][a-z0-9_-]{0,63}$/;
const GROUP = /^\d+(?:-\d+)?@g\.us$/;
// A reconnect may replace the monitor before its old request finishes.
const owners = new Map();
const writes = new Map();
// A complete scan can still have started before a leave. Keep pruning marks
// until every lookup that might contain the departed membership has settled.
const pruneMarks = new Map();

function markPruned(filename, jid, at) {
  let marks = pruneMarks.get(filename);
  if (!marks) pruneMarks.set(filename, marks = new Map());
  marks.set(jid, at);
}

/** True when `jid` was pruned after a lookup that started at `startedAt`, so
 *  that lookup's view of it predates the leave and must not be written back. */
function prunedSince(filename, jid, startedAt) {
  const at = pruneMarks.get(filename)?.get(jid);
  return at !== undefined && at >= startedAt;
}

/** Marks can only affect a lookup still in flight, so anything older than the
 *  longest one may go. Keeps the map from growing with every leave. */
function forgetOldMarks(filename, before) {
  const marks = pruneMarks.get(filename);
  if (!marks) return;
  for (const [jid, at] of marks) if (at < before) marks.delete(jid);
  if (marks.size === 0) pruneMarks.delete(filename);
}

/** Where an account's inventory lives. Shared so a caller that prunes an entry
 *  cannot name a different file than the scan that writes it. */
export function inventoryPath(root, accountId) {
  return path.join(root, 'runtime', 'whatsapp-groups', `${accountId}.json`);
}

async function serialWrite(key, task) {
  const pending = (writes.get(key) ?? Promise.resolve()).catch(() => {}).then(task);
  writes.set(key, pending);
  try { return await pending; }
  finally { if (writes.get(key) === pending) writes.delete(key); }
}

async function readInventory(filename, accountId) {
  try {
    const value = JSON.parse(await fs.readFile(filename, 'utf8'));
    if (value?.version !== 1 || value.accountId !== accountId || !value.groups ||
        typeof value.groups !== 'object' || Array.isArray(value.groups)) throw new Error('Invalid inventory');
    for (const [jid, group] of Object.entries(value.groups)) {
      if (!GROUP.test(jid) || !group ||
          !(group.name === null || typeof group.name === 'string') ||
          typeof group.firstSeenAt !== 'string' || typeof group.lastSeenAt !== 'string' ||
          !Number.isFinite(Date.parse(group.firstSeenAt)) ||
          !Number.isFinite(Date.parse(group.lastSeenAt))) throw new Error('Invalid inventory group');
    }
    return value;
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return { version: 1, accountId, lastAttemptAt: null, lastSuccessAt: null, lastError: null, groups: {} };
  }
}

async function atomicSave(filename, value, current) {
  const directory = path.dirname(filename);
  await fs.mkdir(directory, { recursive: true, mode: 0o700 });
  const temporary = `${filename}.${randomUUID()}.tmp`;
  let handle;
  try {
    handle = await fs.open(temporary, 'wx', 0o600);
    await handle.writeFile(JSON.stringify(value) + '\n');
    await handle.sync();
    await handle.close();
    handle = null;
    if (current()) await fs.rename(temporary, filename);
  } finally {
    await handle?.close();
    await fs.rm(temporary, { force: true });
  }
}

/**
 * Drop one group from an account's inventory. Returns true when an entry was
 * actually removed, false when the inventory had none (already pruned, never
 * scanned, or unreadable -- none of which is an error worth failing a leave
 * over).
 *
 * A lookup that resolved before the leave can still be on its way to the file.
 * It must not put the group back. The prune is recorded here so a complete
 * snapshot taken before the leave cannot restore the departed membership.
 */
export async function pruneGroupFromInventory(filename, accountId, jid,
                                              now = () => Date.now()) {
  if (!GROUP.test(jid ?? '')) throw new Error('Invalid group id');
  return serialWrite(filename, async () => {
    // Recorded first, and whatever the file turns out to say: an unreadable or
    // absent inventory is exactly the case where a lookup in flight is about to
    // write one, and that lookup must still be refused this group.
    markPruned(filename, jid, now());
    let inventory;
    try {
      inventory = await readInventory(filename, accountId);
    } catch {
      return false;
    }
    if (!Object.prototype.hasOwnProperty.call(inventory.groups, jid)) return false;
    delete inventory.groups[jid];
    await atomicSave(filename, inventory, () => true);
    return true;
  });
}

/** WhatsApp's answer when the line asks too often (Baileys: Boom 'rate-overlimit', data 429). */
function rateLimited(error) {
  return error?.data === 429 || error?.output?.statusCode === 429 || error?.message === 'rate-overlimit';
}

export function createWhatsAppGroupDiscovery({ accountId,
  root = process.env.OPENCLAW_STATE_DIR || path.join(os.homedir(), '.openclaw'),
  environment = process.env, now = () => new Date(), warn = console.warn,
  intervalMs = DISCOVERY_INTERVAL_MS, timeoutMs = DISCOVERY_TIMEOUT_MS,
  setIntervalFn = setInterval, clearIntervalFn = clearInterval,
  setTimeoutFn = setTimeout, clearTimeoutFn = clearTimeout,
} = {}) {
  const enabled = environment.GENAIE_GROUP_DISCOVERY !== '0' && ACCOUNT.test(accountId ?? '') &&
    !['__proto__', 'constructor', 'prototype'].includes(accountId);
  const filename = inventoryPath(root, accountId);
  const owner = {};
  let socket, timer, heartbeatTimer, retryTimer, generation = 0, inFlight, session;
  // When the last lookup started, and how many in a row have failed. Kept
  // across reconnects: a reconnect does not reset WhatsApp's rate limit.
  let lastStartedAt = null, failures = 0;
  const listeners = [];

  function publishConnection(connected) {
    const expected = session;
    if (!expected) return Promise.resolve();
    return serialWrite(filename, async () => {
      if (session !== expected || (connected && owners.get(filename) !== owner)) return;
      const inventory = await readInventory(filename, accountId);
      // A retiring monitor must never overwrite a replacement session.
      if (!connected && inventory.connection?.generation !== expected.generation) return;
      if (connected && inventory.connection?.identity !== expected.identity) {
        inventory.groups = {};
        inventory.scanGeneration = null;
        inventory.lastSuccessAt = null;
      }
      inventory.connection = { ...expected, connected, heartbeatAt: now().toISOString() };
      await atomicSave(filename, inventory, () => session === expected && (!connected || owners.get(filename) === owner));
    }).catch(() => warn(`[whatsapp-groups] ${accountId}: connection state unavailable`));
  }

  /** True when a participant entry, in any shape Baileys uses, is this line. */
  function namesUs(participants) {
    const normalize = value => String(value ?? '').replace(/:\d+@/, '@');
    const identities = new Set([socket?.user?.id, socket?.user?.lid].filter(Boolean).map(normalize));
    return Array.isArray(participants) && participants.some(participant =>
      [participant?.id, participant?.phoneNumber, participant?.lid, typeof participant === 'string' ? participant : null]
        .some(value => value && identities.has(normalize(value))));
  }

  // Only changes to this line's own membership matter here. Everything else --
  // renames, other people joining or leaving, and the `groups.update` that
  // Baileys emits for every group a participating lookup returns -- waits for
  // the hourly scan. Rescanning on those turned each lookup into the trigger
  // for the next one, until WhatsApp rate-limited the line.
  function participantsChanged(update) {
    if (!GROUP.test(update?.id ?? '') || !namesUs(update.participants)) return;
    if (update.action === 'remove') {
      void pruneGroupFromInventory(filename, accountId, update.id, () => now().getTime());
    } else if (update.action === 'add') {
      requestScan();
    }
  }

  function groupsCreated() { requestScan(); }

  function nextAllowedAt() {
    if (lastStartedAt === null) return 0;
    const wait = failures ? FAILURE_BACKOFF_MS[Math.min(failures, FAILURE_BACKOFF_MS.length) - 1] : MIN_SCAN_GAP_MS;
    return lastStartedAt + wait;
  }

  /** Every scan after the one at connect comes through here. Requests made too
   *  soon are folded into one deferred scan, never dropped and never stacked. */
  function requestScan() {
    if (!enabled || !socket || owners.get(filename) !== owner || retryTimer !== undefined) return;
    // A lookup in flight has already moved lastStartedAt, so this also defers
    // a request made while one is running.
    const wait = nextAllowedAt() - now().getTime();
    if (wait <= 0) { void scan(); return; }
    const epoch = generation;
    retryTimer = setTimeoutFn(() => {
      retryTimer = undefined;
      if (generation === epoch) requestScan();
    }, wait);
    retryTimer?.unref?.();
  }

  function stop() {
    if (owners.get(filename) === owner) void publishConnection(false);
    for (const [events, event, listener] of listeners.splice(0)) events.off?.(event, listener);
    if (retryTimer !== undefined) clearTimeoutFn(retryTimer);
    retryTimer = undefined;
    if (heartbeatTimer !== undefined) clearIntervalFn(heartbeatTimer);
    heartbeatTimer = undefined;
    generation++;
    socket = null;
    inFlight = null;
    if (timer !== undefined) clearIntervalFn(timer);
    timer = undefined;
    if (owners.get(filename) === owner) owners.delete(filename);
  }

  function scan() {
    if (!enabled || !socket || owners.get(filename) !== owner) return Promise.resolve();
    if (inFlight) return inFlight.done;
    const epoch = generation, sock = socket;
    const current = () => generation === epoch && owners.get(filename) === owner && socket === sock;
    const attempt = { settled: false, finished: false, done: null };
    inFlight = attempt;
    const release = () => {
      if (attempt.settled && attempt.finished && inFlight === attempt) inFlight = null;
    };
    // Taken before the lookup, so a leave that happens while it is in flight
    // is newer than everything this lookup saw.
    const startedAt = now().getTime();
    lastStartedAt = startedAt;
    const fetch = Promise.resolve().then(() => sock.groupFetchAllParticipating());
    // A timed-out query may still be pending on Baileys. Do not pile another
    // request onto that socket until it settles (or the connection is replaced).
    fetch.then(() => { attempt.settled = true; release(); }, () => { attempt.settled = true; release(); });
    attempt.done = (async () => {
      let deadline;
      let groups, failure = null;
      try {
        groups = await Promise.race([fetch, new Promise((_, reject) => {
          deadline = setTimeout(() => reject(Object.assign(new Error(), { discoveryTimeout: true })), timeoutMs);
          deadline.unref?.();
        })]);
        if (!groups || typeof groups !== 'object' || Array.isArray(groups)) failure = 'invalid_metadata';
      } catch (error) {
        failure = error?.discoveryTimeout ? 'lookup_timeout' : rateLimited(error) ? 'lookup_rate_limited' : 'lookup_failed';
      } finally { clearTimeout(deadline); }
      if (!current()) return;
      failures = failure ? failures + 1 : 0;
      const stamp = now().toISOString();
      try {
        await serialWrite(filename, async () => {
          if (!current()) return;
          const inventory = await readInventory(filename, accountId);
          if (!current()) return;
          inventory.lastAttemptAt = stamp;
          inventory.lastError = failure;
          if (!failure) {
            const previousGroups = inventory.connection?.identity === session.identity ? inventory.groups : {};
            inventory.groups = {};
            inventory.scanGeneration = session.generation;
            observeWhatsAppGroups(accountId, groups, root);
            inventory.lastSuccessAt = stamp;
            for (const [jid, metadata] of Object.entries(groups)) {
              if (!GROUP.test(jid) || jid.length > 128) continue;
              // The account left this group after the lookup began, so this
              // observation is of a membership that has since ended.
              if (prunedSince(filename, jid, startedAt)) continue;
              const previous = previousGroups[jid];
              const name = typeof metadata?.subject === 'string'
                ? Array.from(metadata.subject.trim().toWellFormed()).slice(0, 512).join('') : '';
              const memberCount = Number.isSafeInteger(metadata?.size) && metadata.size >= 0 ? metadata.size
                : Array.isArray(metadata?.participants) ? metadata.participants.length : null;
              inventory.groups[jid] = { name: name || previous?.name || null,
                firstSeenAt: previous?.firstSeenAt ?? stamp, lastSeenAt: stamp,
                memberCount: memberCount ?? previous?.memberCount ?? null,
                memberCountObservedAt: memberCount !== null ? stamp : previous?.memberCountObservedAt ?? null };
            }
          }
          inventory.connection = { ...session, connected: true, heartbeatAt: stamp };
          forgetOldMarks(filename, startedAt - timeoutMs);
          await atomicSave(filename, inventory, current);
        });
        if (failure && current()) {
          const minutes = Math.round((nextAllowedAt() - now().getTime()) / 60_000);
          warn(`[whatsapp-groups] ${accountId}: ${failure}; previous observations retained; next lookup in ${minutes} min`);
        }
      } catch {
        if (current()) warn(`[whatsapp-groups] ${accountId}: inventory unavailable; targeting unchanged`);
      }
    })().catch(() => {
      // Discovery must never reject into the channel's lifecycle or log raw
      // provider errors (which may include private transport details).
      if (current()) warn(`[whatsapp-groups] ${accountId}: discovery unavailable`);
    }).finally(() => {
      attempt.finished = true; release();
      // A failed scan schedules its own retry: the hourly timer alone would
      // leave the roster stale past its two-hour window after two failures.
      if (failures && current()) requestScan();
    });
    return attempt.done;
  }

  function start(sock) {
    stop();
    if (!enabled) return;
    if (typeof sock?.groupFetchAllParticipating !== 'function') {
      // The load-time patch guards the lifecycle anchors, not the socket shape.
      // Say so rather than going quiet, so an adapter change is diagnosable.
      warn(`[whatsapp-groups] ${accountId}: account socket has no group lookup; discovery inactive`);
      return;
    }
    socket = sock;
    const identity = String(sock.user?.id ?? '').replace(/:\d+@/, '@');
    session = { generation: randomUUID(), identity: identity ? createHash('sha256').update(identity).digest('hex') : null,
      startedAt: now().toISOString() };
    owners.set(filename, owner);
    void publishConnection(true);
    if (sock.ev?.on) {
      for (const [event, listener] of [['groups.upsert', groupsCreated], ['group-participants.update', participantsChanged]]) {
        sock.ev.on(event, listener);
        listeners.push([sock.ev, event, listener]);
      }
    }
    // The scan at connect is never deferred: only a scan in this connection
    // lets the roster treat the line as live.
    void scan();
    timer = setIntervalFn(() => { requestScan(); }, intervalMs);
    timer?.unref?.();
    heartbeatTimer = setIntervalFn(() => { void publishConnection(true); }, 30_000);
    heartbeatTimer?.unref?.();
  }
  return { start, stop, scan };
}
