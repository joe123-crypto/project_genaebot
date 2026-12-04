import assert from 'node:assert/strict';
import { createHash, randomUUID } from 'node:crypto';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { createWhatsAppGroupActions } from './whatsapp-group-actions.mjs';
import { patchWhatsAppGroupActions } from './whatsapp-lid-loader.mjs';

const code = 'AbCdEfGhIjKlMnOpQrStUv';
const jid = '120363123456789@g.us';

test('injected eligibility callback uses the monitor scope and current configuration', async () => {
  const source = await fs.readFile(new URL('./fixtures/whatsapp-lifecycle-2026.9.9.js', import.meta.url), 'utf8');
  const line = patchWhatsAppGroupActions(source).split('\n').find(line => line.includes('const genaieGroupActions ='));
  const build = new Function('genaieCreateWhatsAppGroupActions', 'account', 'loadCurrentMonitorConfig', `${line}\nreturn genaieGroupActions;`);
  let config = { channels: { whatsapp: { accounts: { ads: { enabled: true } } } } };
  const options = build(value => value, { accountId: 'ads' }, () => config);
  assert.equal(options.canJoin(), true);
  config.channels.whatsapp.accounts.ads.enabled = false;
  assert.equal(options.canJoin(), false);
  delete config.channels.whatsapp.accounts.ads;
  assert.equal(options.canJoin(), false);
  config = {};
  assert.equal(options.canJoin(), false);
});
async function fixture(t, options = {}) {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'group-join-'));
  const directory = path.join(root, 'runtime/whatsapp-group-actions/ads');
  await fs.mkdir(path.join(directory, 'requests'), { recursive: true });
  await fs.mkdir(path.join(directory, 'results'), { recursive: true });
  const actions = createWhatsAppGroupActions({ root, accountId: 'ads', canJoin: () => true,
    setIntervalFn: () => ({ unref() {} }), clearIntervalFn: () => {}, ...options });
  t.after(() => actions.stop());
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  let accepted = 0;
  const socket = { ws: { isOpen: true }, user: { id: '26370000001:3@s.whatsapp.net' },
    groupLeave: async () => {}, groupGetInviteInfo: async () => ({ id: jid, participants: [] }),
    groupAcceptInvite: async supplied => { assert.equal(supplied, code); accepted++; return jid; } };
  const enqueue = async (changes = {}) => {
    const request = { id: randomUUID(), operation: 'join', code,
      inviteHash: createHash('sha256').update(code).digest('hex'), expiresAt: Date.now() + 19_000, ...changes };
    await fs.writeFile(path.join(directory, 'requests', `${request.id}.json`), JSON.stringify(request));
    return request.id;
  };
  const result = async id => JSON.parse(await fs.readFile(path.join(directory, 'results', `${id}.json`), 'utf8'));
  return { root, actions, socket, enqueue, result, accepted: () => accepted };
}

test('joins only through the selected socket and leaves group discovery untouched', async t => {
  const f = await fixture(t);
  const id = await f.enqueue();
  f.actions.start(f.socket);
  await f.actions.poll();
  assert.equal((await f.result(id)).state, 'submitted');
  assert.equal(f.accepted(), 1);
  await assert.rejects(fs.access(path.join(f.root, 'runtime/whatsapp-groups')));
});

test('approval-related acknowledgement is submitted, never confirmed membership', async t => {
  const f = await fixture(t);
  f.socket.groupAcceptInvite = async () => { throw { output: { statusCode: 202 } }; };
  const id = await f.enqueue();
  f.actions.start(f.socket);
  await f.actions.poll();
  assert.equal((await f.result(id)).state, 'submitted');
  assert.equal((await f.result(id)).jid, null);
});

test('an absent acknowledgement and a lost transport response are unconfirmed', async t => {
  for (const accept of [async () => undefined, async () => { throw new Error('PRIVATE PROVIDER CREDENTIAL'); }]) {
    const f = await fixture(t);
    f.socket.groupAcceptInvite = accept;
    const id = await f.enqueue();
    f.actions.start(f.socket);
    await f.actions.poll();
    const answer = await f.result(id);
    assert.equal(answer.state, 'unconfirmed');
    assert.doesNotMatch(JSON.stringify(answer), /PRIVATE|CREDENTIAL/);
  }
});

test('recognizes existing membership without another join', async t => {
  const f = await fixture(t);
  f.socket.groupGetInviteInfo = async () => ({ id: jid, participants: [{ id: '26370000001@s.whatsapp.net' }] });
  const id = await f.enqueue();
  f.actions.start(f.socket);
  await f.actions.poll();
  assert.equal((await f.result(id)).state, 'already_member');
  assert.equal(f.accepted(), 0);
});

test('expired, disconnected, disabled and malformed requests cannot join', async t => {
  for (const kind of ['expired', 'disconnected', 'disabled', 'malformed']) {
    const f = await fixture(t, kind === 'disabled' ? { canJoin: () => false } : {});
    if (kind === 'disconnected') f.socket.ws.isOpen = false;
    const id = await f.enqueue(kind === 'expired' ? { expiresAt: Date.now() - 1 }
      : kind === 'malformed' ? { code: '../unsafe' } : {});
    f.actions.start(f.socket);
    await f.actions.poll();
    assert.ok((await f.result(id)).error);
    assert.equal(f.accepted(), 0);
  }
});

test('rechecks availability after resolving the invitation', async t => {
  const f = await fixture(t);
  f.socket.groupGetInviteInfo = async () => { f.socket.ws.isOpen = false; return { id: jid }; };
  const id = await f.enqueue();
  f.actions.start(f.socket);
  await f.actions.poll();
  assert.equal((await f.result(id)).error, 'line_unavailable');
  assert.equal(f.accepted(), 0);
  f.socket.ws.isOpen = true;
  f.socket.groupGetInviteInfo = async () => ({ id: jid, participants: [] });
  const retry = await f.enqueue();
  await f.actions.poll();
  assert.equal((await f.result(retry)).state, 'submitted');
  assert.equal(f.accepted(), 1);
});

test('replayed IDs and repeated invitations do not repeat a completed join', async t => {
  const f = await fixture(t);
  const id = await f.enqueue();
  f.actions.start(f.socket);
  await f.actions.poll();
  await f.enqueue({ id });
  const second = await f.enqueue();
  await f.actions.poll();
  assert.equal((await f.result(second)).state, 'submitted');
  assert.equal(f.accepted(), 1);
});

test('a timed-out provider call blocks another attempt for the same invitation', async t => {
  const f = await fixture(t, { timeoutMs: 5 });
  let calls = 0;
  let settle;
  f.socket.groupAcceptInvite = () => { calls++; return new Promise(resolve => { settle = resolve; }); };
  const id = await f.enqueue();
  f.actions.start(f.socket);
  await f.actions.poll();
  assert.equal((await f.result(id)).state, 'unconfirmed');
  const second = await f.enqueue();
  await f.actions.poll();
  assert.equal((await f.result(second)).state, 'unconfirmed');
  assert.equal(calls, 1);
  settle(jid);
});
