import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { randomUUID } from 'node:crypto';
import test from 'node:test';
import { createWhatsAppGroupActions, sendCampaignAd } from './whatsapp-group-actions.mjs';

const request = () => ({ jid: '123456@g.us', text: 'Hello', image: null, expiresAt: Date.now() + 60_000 });
test('a random WhatsApp ad uses the selected live socket once', async () => {
  const calls = [];
  const result = await sendCampaignAd({ sendMessage: async (...args) => { calls.push(args); return { key: { id: 'm1' } }; } },
    request(), { root: '/unused', active: () => true });
  assert.deepEqual(result, { messageId: 'm1' });
  assert.deepEqual(calls, [['123456@g.us', { text: 'Hello' }]]);
});
test('expiry, account changes, and unknown acknowledgements are never retried', async () => {
  let calls = 0;
  const sock = { sendMessage: async () => { calls++; throw new Error('private provider error'); } };
  assert.equal((await sendCampaignAd(sock, { ...request(), expiresAt: Date.now() - 1 }, { root: '/unused', active: () => true })).error, 'expired');
  assert.equal((await sendCampaignAd(sock, request(), { root: '/unused', active: () => false })).error, 'line_unavailable');
  assert.equal(calls, 0);
  assert.equal((await sendCampaignAd(sock, request(), { root: '/unused', active: () => true })).error, 'uncertain');
  assert.equal(calls, 1);
});
test('deadline and availability are checked again after image preparation', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'random-media-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const image = path.join(root, 'ad.jpg'); await fs.writeFile(image, 'image');
  let checks = 0, sent = false;
  const answer = await sendCampaignAd({ sendMessage: async () => { sent = true; } }, { ...request(), image },
    { root, active: () => ++checks === 1 });
  assert.equal(answer.error, 'line_unavailable'); assert.equal(sent, false);
});
test('durable socket barriers survive lost or expired result receipts', async t => {
  const root = await fs.mkdtemp(path.join(os.tmpdir(), 'random-socket-'));
  t.after(() => fs.rm(root, { recursive: true, force: true }));
  const directory = path.join(root, 'runtime/whatsapp-group-actions/default');
  await fs.mkdir(path.join(directory, 'requests'), { recursive: true });
  await fs.mkdir(path.join(directory, 'results'), { recursive: true });
  let calls = 0;
  const actions = createWhatsAppGroupActions({ root, accountId: 'default', canJoin: () => true,
    setIntervalFn: () => ({ unref() {} }), clearIntervalFn: () => {} });
  t.after(() => actions.stop());
  const id = randomUUID(), filename = path.join(directory, 'requests', `${id}.json`);
  const payload = { ...request(), id, operation: 'campaign-ad' };
  await fs.writeFile(filename, JSON.stringify(payload));
  actions.start({ ws: { isOpen: true }, groupLeave: async () => {}, sendMessage: async () => { calls++; return { key: { id: 'sent' } }; } });
  await actions.poll();
  const receipt = path.join(directory, 'results', `${id}.json`);
  assert.equal(JSON.parse(await fs.readFile(receipt)).messageId, 'sent');
  await fs.rm(receipt); await fs.writeFile(filename, JSON.stringify(payload)); await actions.poll();
  assert.equal(JSON.parse(await fs.readFile(receipt)).error, 'uncertain');
  assert.equal(calls, 1);
});
test('account restrictions retain the existing marketing recovery fence', async () => {
  const result = await sendCampaignAd({ sendMessage: async () => { throw { output: { statusCode: 463 }, message: 'private account restriction detail' }; } },
    request(), { root: '/unused', active: () => true });
  assert.deepEqual(result, { error: 'rate-overlimit' });
});
