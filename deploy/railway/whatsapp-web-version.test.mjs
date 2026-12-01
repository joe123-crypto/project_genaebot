import assert from 'node:assert/strict';
import fs from 'node:fs';
import test from 'node:test';
import { createWhatsAppWebVersionResolver } from './whatsapp-web-version.mjs';
import { patchWhatsAppWebVersion } from './whatsapp-lid-loader.mjs';

const upstream = fs.readFileSync(new URL('./fixtures/whatsapp-socket-version-2026.9.9.js', import.meta.url), 'utf8');
const BUNDLED = [2, 3000, 1043857760];
const fallback = async () => ({ version: BUNDLED });
const sw = (revision) => ({ ok: true, text: async () => `{\\"client_revision\\":${revision},\\"x\\":1}` });

function resolver(responses, overrides = {}) {
  const calls = [];
  const fetchImpl = async (url, options) => {
    calls.push({ url, options });
    const next = responses.shift();
    if (next instanceof Error) throw next;
    return next;
  };
  const warnings = [], notices = [];
  return { calls, warnings, notices,
    resolve: createWhatsAppWebVersionResolver({ fetchImpl, warn: (m) => warnings.push(m),
      info: (m) => notices.push(m), ...overrides }) };
}

test('the live client revision reaches the socket', async () => {
  const { resolve, calls } = resolver([sw(1056685290)]);
  assert.deepEqual(await resolve(fallback), { version: [2, 3000, 1056685290] });
  assert.equal(calls[0].url, 'https://web.whatsapp.com/sw.js');
  assert.equal(calls[0].options.headers['sec-fetch-site'], 'none');
});

test('the revision in use is stated once, so a silent patch is not mistaken for none', async () => {
  let clock = 0;
  const { resolve, notices } = resolver([sw(1056685290), sw(1056685290), sw(1056685291)], { now: () => clock });
  await resolve(fallback);
  assert.deepEqual(notices, ['[whatsapp-version] opening WhatsApp Web sockets with revision 1056685290.']);
  clock += 7 * 3_600_000;
  await resolve(fallback);
  assert.equal(notices.length, 1, 'the same revision must not be repeated');
  clock += 7 * 3_600_000;
  await resolve(fallback);
  assert.match(notices[1], /revision 1056685291\./);
});

test('a resolved revision is reused until its TTL expires', async () => {
  let clock = 0;
  const { resolve, calls } = resolver([sw(1056685290), sw(1056685291)], { now: () => clock });
  assert.deepEqual(await resolve(fallback), { version: [2, 3000, 1056685290] });
  clock += 3_600_000;
  assert.deepEqual(await resolve(fallback), { version: [2, 3000, 1056685290] });
  assert.equal(calls.length, 1, 'a cached revision must not refetch');
  clock += 6 * 3_600_000;
  assert.deepEqual(await resolve(fallback), { version: [2, 3000, 1056685291] });
});

test('the bundled version still connects when WhatsApp cannot be read', async () => {
  for (const response of [new Error('network down'), { ok: false, status: 503 },
    { ok: true, text: async () => 'no revision here' },
    { ok: true, text: async () => '{\\"client_revision\\":0}' }]) {
    const { resolve, warnings } = resolver([response]);
    assert.deepEqual(await resolve(fallback), { version: BUNDLED });
    assert.match(warnings[0], /using the bundled version/);
  }
});

test('a failed lookup is held back through a reconnect storm', async () => {
  let clock = 0;
  const { resolve, calls } = resolver([new Error('down'), sw(1056685290)], { now: () => clock });
  assert.deepEqual(await resolve(fallback), { version: BUNDLED });
  clock += 30_000;
  assert.deepEqual(await resolve(fallback), { version: BUNDLED });
  assert.equal(calls.length, 1, 'a dozen retries must not mean a dozen lookups');
  clock += 60_000;
  assert.deepEqual(await resolve(fallback), { version: [2, 3000, 1056685290] });
});

test('the patch replaces the stale lookup upstream still ships', () => {
  assert.match(upstream, /const \{ version \} = await fetchLatestBaileysVersion\(\);/);
  const patched = patchWhatsAppWebVersion(upstream);
  assert.doesNotMatch(patched, /const \{ version \} = await fetchLatestBaileysVersion\(\);/);
  assert.match(patched, /await genaieResolveWhatsAppWebVersion\(fetchLatestBaileysVersion\)/);
  assert.match(patched, /version,/, 'the resolved version must still reach makeWASocket');
  assert.equal(patchWhatsAppWebVersion(patched), patched);
});

test('the image ships the helper the patched adapter imports', () => {
  const docker = fs.readFileSync(new URL('./Dockerfile', import.meta.url), 'utf8');
  assert.match(docker, /COPY [^\n]*deploy\/railway\/whatsapp-web-version\.mjs[^\n]* \/usr\/local\/lib\/genaie\//,
    'a missing copy would break every WhatsApp connection at import time');
});

test('an upstream rewrite is refused rather than silently skipped', () => {
  assert.throws(() => patchWhatsAppWebVersion(upstream.replace('await fetchLatestBaileysVersion();', 'await somethingElse();')),
    /WhatsApp web version contract changed/);
});
