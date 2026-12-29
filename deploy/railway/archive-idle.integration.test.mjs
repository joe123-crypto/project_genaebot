import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import test from 'node:test';

if (process.env.GENAIE_REQUIRE_INTEGRATION === '1' && !process.env.GENAIE_OPENCLAW_ROOT) {
  throw new Error('required archive integration cannot skip');
}

test('retained archive owners join native exit, preserve SQLite and recreate safely',
  { skip: !process.env.GENAIE_OPENCLAW_ROOT, timeout: 90_000 }, async (t) => {
    const state = await fs.mkdtemp(path.join(os.tmpdir(), 'archive-idle-'));
    const previousEnvironment = { ...process.env };
    process.env.OPENCLAW_STATE_DIR = state;
    delete process.env.OPENCLAW_HOME;
    process.env.GENAIE_ARCHIVE_IDLE_RETIREMENT = '1';
    const originalSet = globalThis.setTimeout;
    const originalClear = globalThis.clearTimeout;
    const timers = new Map();
    const delays = new WeakMap();
    // Only advance the new idle deadline. SQLite, admission/commit coordination,
    // native close acknowledgements and worker exit/join execute unchanged.
    globalThis.setTimeout = (callback, ms, ...args) => {
      const handle = ms === 300_000 ? originalSet(() => {}, 3_600_000)
        : originalSet(callback, ms, ...args);
      delays.set(handle, ms);
      if (ms === 300_000) timers.set(handle, () => callback(...args));
      return handle;
    };
    globalThis.clearTimeout = (handle) => { timers.delete(handle); return originalClear(handle); };
    let db;
    let lifecycle;
    let stateCache;
    let retained;
    const owned = new Set();
    const releases = new Set();
    t.after(async () => {
      for (const release of releases) release.resolve();
      for (const worker of owned) await worker.close();
      if (retained) for (const worker of [...retained.values()]) await worker.close();
      if (lifecycle) await lifecycle.s();
      if (stateCache) await stateCache.a();
      if (db) await db.r();
      for (const handle of timers.keys()) originalClear(handle);
      globalThis.setTimeout = originalSet;
      globalThis.clearTimeout = originalClear;
      for (const key of Object.keys(process.env)) if (!(key in previousEnvironment)) delete process.env[key];
      Object.assign(process.env, previousEnvironment);
      await fs.rm(state, { recursive: true, force: true });
    });
    const root = path.join(process.env.GENAIE_OPENCLAW_ROOT, 'dist');
    const files = await fs.readdir(root);
    async function load(prefix, evidence) {
      for (const name of files.filter((file) => file.startsWith(prefix) && file.endsWith('.mjs'))) {
        if ((await fs.readFile(path.join(root, name), 'utf8')).includes(evidence)) {
          return import(pathToFileURL(path.join(root, name)));
        }
      }
      throw new Error(`missing installed owner ${prefix}`);
    }
    db = await load('openclaw-agent-db-', 'function openOpenClawAgentDatabase(');
    lifecycle = await load('openclaw-agent-db-lifecycle-', 'async function closeOpenClawAgentDatabasesAsync(');
    stateCache = await load('openclaw-state-db-cache-', 'async function closeOpenClawStateDatabaseAsync(');
    const archives = await load('session-accessor.sqlite-reclamation-worker-', 'var SqliteReclamationWorker = class {');
    const certification = await load('session-canonical-validation-readiness-', 'async function certifySessionCanonicalValidationPending(');
    const entries = await load('session-accessor.sqlite-entry-', 'async function replaceSessionEntry(');
    const archiveSchema = await load('openclaw-agent-session-transcript-archive-schema-', 'function ensureSessionTranscriptArchiveSchema(');
    const options = { agentId: 'main', env: { ...process.env } };
    const scope = { ...options, sessionKey: 'agent:main:archive-idle-fixture' };
    await db.p(options, (database) => database.db.exec(
      "CREATE TABLE archive_idle_fixture(value BLOB); INSERT INTO archive_idle_fixture VALUES (x'000102ff')"));
    await entries.y(scope, { sessionId: 'archive-idle-session', updatedAt: Date.now(), label: 'Preserved conversation' },
      { skipMaintenance: true });
    const archiveBytes = Buffer.from([
      { type: 'session', version: 3, id: 'archived-session', timestamp: '2026-01-01T00:00:00Z' },
      { type: 'message', id: 'archived-reply', message: { role: 'assistant', stopReason: 'stop',
        content: [{ type: 'text', text: 'Archived conversation survived' }],
        __openclaw: { runId: 'archived-run' } } },
    ].map((row) => JSON.stringify(row)).join('\n') + '\n');
    const archiveHash = createHash('sha256').update(archiveBytes).digest('hex');
    let databasePath;
    await db.p(options, (database) => {
      databasePath = database.path;
      archiveSchema.n(database.db);
      database.db.prepare(`INSERT INTO session_transcript_archives
        (session_id,generation,session_key,reason,encoding,archive_blob,archive_sha256,archive_name,created_at,published_at)
        VALUES (?,?,?,?,?,?,?,?,?,?)`).run('archived-session', 'fixture-generation', scope.sessionKey,
        'reset', 'identity', archiveBytes, archiveHash, 'archived-session.reset.jsonl', 1, 1);
    });
    retained = globalThis[Symbol.for('openclaw.sessionReclamationWorkers')];
    assert.ok(retained instanceof Map);

    async function dirty(agentOptions = options, sessionKey = scope.sessionKey) {
      await db.p(agentOptions, (database) => database.db.prepare(
        'INSERT OR IGNORE INTO session_canonical_validation_pending(session_key) VALUES (?)').run(sessionKey));
    }
    async function admit() {
      await dirty();
      await certification.certifySessionCanonicalValidationPending(options);
      const worker = [...retained.values()].find((candidate) => candidate.options.agentId === 'main');
      assert.ok(worker?.transport, 'canonical validation uses the actual archive worker');
      owned.add(worker);
      assert.equal(worker.transport.kind, 'dedicated');
      assert.ok(timers.has(worker.idle), 'five-minute deadline arms after operation settlement');
      return worker;
    }
    async function checkData() {
      await db.p(options, (database) => {
        assert.deepEqual(Buffer.from(database.db.prepare('SELECT value FROM archive_idle_fixture').get().value),
          Buffer.from([0, 1, 2, 255]));
        assert.equal(database.db.prepare('PRAGMA quick_check').get().quick_check, 'ok');
        const archive = database.db.prepare('SELECT archive_blob,archive_sha256 FROM session_transcript_archives').get();
        assert.deepEqual(Buffer.from(archive.archive_blob), archiveBytes);
        assert.equal(archive.archive_sha256, archiveHash);
      });
      const restored = await archives.f(options, () => archives.l([
        { agentId: 'main', databasePath, sessionId: 'archived-session', runId: 'archived-run' },
      ]));
      assert.equal(restored.length, 1);
      assert.match(JSON.stringify(restored), /Archived conversation survived/,
        'the real archive worker still decodes the persisted conversation');
    }
    function fireIdle(worker) {
      const handle = worker.idle;
      const callback = timers.get(handle);
      assert.ok(callback);
      timers.delete(handle);
      originalClear(handle);
      callback();
      return worker.closing;
    }
    async function expire(worker) {
      await fireIdle(worker);
      assert.equal(worker.retired, true);
      assert.equal(worker.nativeExitProven, true, 'database custody is not released before native exit');
      assert.equal(worker.cleanup?.settled, true, 'native close acknowledged SQLite/lease cleanup');
      assert.equal([...retained.values()].includes(worker), false);
      await checkData();
    }
    const threadIds = new Set();
    let other;
    for (let cycle = 0; cycle < 2; cycle++) {
      const worker = await admit();
      if (!other) {
        const otherOptions = { agentId: 'other', env: options.env };
        await db.p(otherOptions, (database) => database.db.exec('CREATE TABLE unrelated_fixture(value TEXT)'));
        const otherKey = 'agent:other:archive-idle-fixture';
        await entries.y({ ...otherOptions, sessionKey: otherKey },
          { sessionId: 'other-archive-idle-session', updatedAt: Date.now(), label: 'Other conversation' },
          { skipMaintenance: true });
        await dirty(otherOptions, otherKey);
        await certification.certifySessionCanonicalValidationPending(otherOptions);
        other = [...retained.values()].find((candidate) => candidate.options.agentId === 'other');
        assert.ok(other?.transport);
        owned.add(other);
      }
      const threadId = worker.transport.channel.threadId;
      assert.ok(threadId > 0);
      assert.equal(threadIds.has(threadId), false, 'next request creates a new native worker');
      threadIds.add(threadId);
      await expire(worker);
      assert.equal(other.retired, false, 'retiring main does not retire another database owner');
      assert.ok([...retained.values()].includes(other));
    }

    const active = await admit();
    const oldTimer = active.idle;
    const started = Promise.withResolvers();
    const release = Promise.withResolvers();
    releases.add(release);
    const operation = active.use(async () => {
      started.resolve();
      await release.promise;
      return 'completed';
    });
    await started.promise;
    assert.equal(timers.has(oldTimer), false, 'admitted work cancels idle retirement');
    const closing = active.close('idle-ttl');
    await new Promise((resolve) => originalSet(resolve, 20));
    assert.equal(active.nativeExitProven, false, 'close waits for the in-flight owner operation');
    assert.equal(active.retired, false);
    assert.ok([...retained.values()].includes(active), 'retained ownership remains until native cleanup');
    release.resolve();
    releases.delete(release);
    assert.equal(await operation, 'completed');
    await closing;
    assert.equal(active.nativeExitProven, true);
    assert.equal(active.cleanup?.settled, true);
    assert.equal([...retained.values()].includes(active), false);
    await checkData();

    // A request arriving during native close must join that close before
    // installing a replacement owner. Delay only the close message in transit.
    const racing = await admit();
    await dirty();
    const racingTransport = racing.transport.channel;
    const racingPost = racingTransport.postMessage;
    const closeStarted = Promise.withResolvers();
    const closeRelease = Promise.withResolvers();
    releases.add(closeRelease);
    racingTransport.postMessage = function(message, ...args) {
      if (message.type === 'close') {
        closeStarted.resolve();
        closeRelease.promise.then(() => racingPost.call(this, message, ...args));
        return;
      }
      return racingPost.call(this, message, ...args);
    };
    const retirement = fireIdle(racing);
    await closeStarted.promise;
    const requestDuringClose = certification.certifySessionCanonicalValidationPending(options);
    try {
      await new Promise((resolve) => originalSet(resolve, 20));
      assert.equal(racing.retired, false);
      assert.ok([...retained.values()].includes(racing));
    } finally {
      closeRelease.resolve();
      releases.delete(closeRelease);
    }
    await Promise.all([retirement, requestDuringClose]);
    racingTransport.postMessage = racingPost;
    const replacement = [...retained.values()].find((candidate) => candidate.options.agentId === 'main');
    owned.add(replacement);
    assert.notEqual(replacement, racing);
    assert.equal(racing.nativeExitProven, true);
    assert.equal(replacement.retired, false, 'old retirement does not remove the replacement owner');
    await expire(replacement);

    // A finite canonical-validation scope owns its worker until its own close,
    // even with the archive flag on. It must not acquire the retained-map TTL.
    let scoped;
    await dirty();
    await archives.n(async (withWorker) => {
      await certification.certifySessionCanonicalValidationPending(options,
        (databaseOptions, claim, consume, assertCurrent) => withWorker(databaseOptions, claim, async (worker) => {
          scoped = worker;
          owned.add(worker);
          return consume(worker);
        }, assertCurrent));
      assert.ok(scoped);
      assert.equal(scoped.onRetired, undefined);
      assert.equal(delays.get(scoped.idle), 1_800_000);
    });
    assert.equal(scoped.retired, true);

    // A close-dispatch failure must retain the failed owner until native exit
    // and the existing retry path prove its lease can be released safely.
    const failed = await admit();
    const transport = failed.transport.channel;
    const postMessage = transport.postMessage;
    transport.postMessage = function(message, ...args) {
      if (message.type === 'close') throw new Error('fixture close dispatch failure');
      return postMessage.call(this, message, ...args);
    };
    try {
      await assert.rejects(fireIdle(failed), /fixture close dispatch failure/);
      assert.equal(failed.retired, false);
      assert.ok([...retained.values()].includes(failed), 'uncertain cleanup does not discard its owner');
    } finally {
      transport.postMessage = postMessage;
    }
    await failed.close('retry');
    assert.equal(failed.nativeExitProven, true);
    assert.equal(failed.retired, true);
    assert.equal([...retained.values()].includes(failed), false);
    await checkData();

    for (const flag of ['0', undefined]) {
      if (flag === undefined) delete process.env.GENAIE_ARCHIVE_IDLE_RETIREMENT;
      else process.env.GENAIE_ARCHIVE_IDLE_RETIREMENT = flag;
      await dirty();
      await certification.certifySessionCanonicalValidationPending(options);
      const worker = [...retained.values()].find((candidate) => candidate.options.agentId === 'main');
      owned.add(worker);
      assert.equal(delays.get(worker.idle), 1_800_000, 'opt-out restores upstream thirty-minute retention');
      assert.equal(timers.has(worker.idle), false);
      await worker.close();
    }
    await checkData();
  });
