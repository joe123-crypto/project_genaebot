import test from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createDecryptionAudit } from './whatsapp-decryption-audit.mjs';
import { patchWhatsAppDecryptionAudit } from './whatsapp-lid-loader.mjs';

test('correlates recovery across restarts without retaining recipients or contents', t => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'decrypt-audit-'));
  t.after(() => fs.rmSync(root, { recursive: true, force: true }));
  const options = { root, accountId: 'default', now: () => Date.parse('2026-12-13T12:00:00Z') };
  const socket = { ev: new EventEmitter() };
  const key = { remoteJid: 'private-peer@s.whatsapp.net', id: 'message-123' };
  const first = createDecryptionAudit(options); first.start(socket);
  socket.ev.emit('messages.upsert', { messages: [{ key, messageStubType: 2 }] });
  socket.ev.emit('messages.upsert', { messages: [{ key, messageStubType: 2 }] });
  first.stop();
  const second = createDecryptionAudit(options); second.start(socket);
  socket.ev.emit('messages.upsert', { messages: [{ key, message: { conversation: 'private content' } }] });
  second.stop();
  const text = fs.readFileSync(path.join(root, 'runtime/whatsapp-health/decryption-2026-12-13.jsonl'), 'utf8');
  const rows = text.trim().split('\n').map(JSON.parse);
  assert.deepEqual(rows.map(r => r.event), ['decrypt_failed', 'decrypt_recovered']);
  assert.equal(rows[0].key, rows[1].key);
  assert.ok(!text.includes('private-peer')); assert.ok(!text.includes('private content')); assert.ok(!text.includes('message-123'));
  assert.equal(socket.ev.listenerCount('messages.upsert'), 0);
});

test('patch only attaches observers to the existing socket', () => {
  const source = fs.readFileSync(new URL('./fixtures/whatsapp-lifecycle-2026.9.9.js', import.meta.url), 'utf8');
  const result = patchWhatsAppDecryptionAudit(source);
  assert.match(result, /genaieDecryption.start\(sock\)/);
  assert.equal(result.split('genaieDecryption.stop()').length - 1, 2);
  assert.equal(patchWhatsAppDecryptionAudit(result), result);
});
