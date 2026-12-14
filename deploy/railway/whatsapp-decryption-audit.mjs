// Passive correlation only. Never retries, changes keys, or alters encryption.
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';

export function createDecryptionAudit({ accountId, root = process.env.OPENCLAW_STATE_DIR || path.join(os.homedir(), '.openclaw'),
  now = Date.now, enabled = process.env.GENAIE_WHATSAPP_HEALTH_AUDIT !== '0' } = {}) {
  const directory = path.join(root, 'runtime/whatsapp-health');
  const pending = new Set();
  let socket;
  function append(event, key) {
    try {
      fs.mkdirSync(directory, { recursive: true, mode: 0o700 });
      const timestamp = new Date(now()).toISOString();
      const file = path.join(directory, `decryption-${timestamp.slice(0, 10)}.jsonl`);
      const descriptor = fs.openSync(file, 'a', 0o600);
      try {
        if (fs.fstatSync(descriptor).size < 1024 * 1024) fs.writeSync(descriptor, JSON.stringify({ timestamp, accountId, event, key }) + '\n');
      } finally { fs.closeSync(descriptor); }
    } catch { /* Health collection must never break message reception. */ }
  }
  function restore() {
    try {
      const cutoff = new Date(now() - 48 * 3600_000).toISOString().slice(0, 10);
      for (const name of fs.readdirSync(directory).sort()) {
        const match = /^decryption-(\d{4}-\d{2}-\d{2})\.jsonl$/.exec(name);
        if (!match) continue;
        if (match[1] < cutoff) { fs.unlinkSync(path.join(directory, name)); continue; }
        for (const line of fs.readFileSync(path.join(directory, name), 'utf8').split('\n')) {
          try {
            const item = JSON.parse(line);
            if (item.accountId !== accountId || !/^[a-f0-9]{64}$/.test(item.key)) continue;
            if (item.event === 'decrypt_failed' && pending.size < 1000) pending.add(item.key);
            if (item.event === 'decrypt_recovered') pending.delete(item.key);
          } catch {}
        }
      }
    } catch {}
  }
  function observe(message) {
    const key = message?.key;
    if (!key || key.fromMe || typeof key.id !== 'string' || typeof key.remoteJid !== 'string') return;
    const digest = createHash('sha256').update(JSON.stringify([accountId, key.remoteJid, key.id])).digest('hex');
    // CIPHERTEXT=2 in the pinned Baileys WebMessageInfo protocol. An ordinary
    // message with the same key is evidence that its resend recovered it.
    if (message.messageStubType === 2 && !message.message) {
      if (!pending.has(digest) && pending.size < 1000) { pending.add(digest); append('decrypt_failed', digest); }
    } else if (message.message && pending.delete(digest)) append('decrypt_recovered', digest);
  }
  const upsert = batch => { for (const message of batch?.messages || []) observe(message); };
  const updates = rows => { for (const row of rows || []) observe({ key: row.key, ...row.update }); };
  function stop() {
    socket?.ev?.off?.('messages.upsert', upsert);
    socket?.ev?.off?.('messages.update', updates);
    socket = undefined;
  }
  function start(sock) {
    stop();
    if (!enabled || typeof sock?.ev?.on !== 'function') return;
    restore();
    socket = sock;
    socket.ev.on('messages.upsert', upsert);
    socket.ev.on('messages.update', updates);
  }
  return { start, stop };
}
