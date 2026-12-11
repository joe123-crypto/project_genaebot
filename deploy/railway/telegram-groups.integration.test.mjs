// The Telegram driver (workspace/lib/telegram_groups.mjs) against the image's
// pinned @mtcute/node. There is no fake Telegram server to talk to, so this
// holds the driver to the library's surface instead: every export and client
// method the driver calls exists, a client builds with the in-memory store
// (better-sqlite3 is installed without its native module and must never load),
// and the driver process answers in its JSON contract without reaching the
// network. The behaviour around those calls is in workspace/lib/telegram_groups.test.mjs.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';

const DRIVER = fileURLToPath(new URL('../../workspace/lib/telegram_groups.mjs', import.meta.url));
const CLIENT = process.env.GENAIE_TELEGRAM_CLIENT || '/usr/local/lib/genaie/telegram/node_modules/@mtcute/node/index.js';
let lib = null;
try {
  lib = await import(pathToFileURL(CLIENT).href);
} catch {
  lib = null;
}
if (process.env.GENAIE_REQUIRE_INTEGRATION === '1' && !lib) throw new Error(`@mtcute/node is required at ${CLIENT}.`);
const skip = lib ? false : '@mtcute/node is not installed';
const ENV = { TELEGRAM_API_ID: '12345', TELEGRAM_API_HASH: '0'.repeat(32) };

function drive(request, env = {}) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [DRIVER], { env: { ...process.env, GENAIE_TELEGRAM_CLIENT: CLIENT, ...env } });
    let out = '';
    let err = '';
    child.stdout.on('data', (chunk) => { out += chunk; });
    child.stderr.on('data', (chunk) => { err += chunk; });
    child.on('error', reject);
    child.on('close', () => {
      try {
        resolve(JSON.parse(out.trim().split('\n').at(-1)));
      } catch {
        reject(new Error(`driver printed ${JSON.stringify(out)}; stderr ${err}`));
      }
    });
    child.stdin.end(JSON.stringify(request));
  });
}

test('the library has everything the driver calls', { skip }, async () => {
  for (const name of ['TelegramClient', 'MemoryStorage', 'Long', 'thtml', 'InputMedia']) assert.ok(lib[name], name);
  assert.equal(typeof lib.Long.fromString, 'function');
  assert.equal(typeof lib.InputMedia.photo, 'function');
  // thtml keeps a caption's newlines and spaces as written (html would collapse them).
  const caption = lib.thtml('<b>Sale</b>\n\nCall  us &amp; save');
  assert.equal(caption.text, 'Sale\n\nCall  us & save');
  assert.equal(caption.entities.length, 1);
  const media = lib.InputMedia.photo('file:/tmp/x.jpg', { caption });
  assert.equal(media.type, 'photo');
  const client = new lib.TelegramClient({ apiId: 12345, apiHash: ENV.TELEGRAM_API_HASH, storage: new lib.MemoryStorage(),
    logLevel: 0, disableUpdates: true });
  try {
    for (const method of ['importSession', 'exportSession', 'connect', 'destroy', 'sendCode', 'resendCode', 'call', 'changePrimaryDc', 'notifyLoggedIn', 'signIn', 'checkPassword',
      'getPasswordHint', 'getMe', 'logOut', 'iterDialogs', 'sendText', 'sendMedia', 'sendMediaGroup']) {
      assert.equal(typeof client[method], 'function', method);
    }
  } finally {
    await client.destroy();
  }
  const peer = { _: 'inputPeerChannel', channelId: 1, accessHash: lib.Long.fromString('-9') };
  assert.equal(peer.accessHash.toString(), '-9');
});

test('the driver answers in its contract without reaching Telegram', { skip }, async () => {
  assert.deepEqual(await drive({ op: 'nope' }, ENV), { ok: false, kind: 'usage', error: 'op must be one of send_code, resend_code, qr_start, qr_poll, sign_in, password, status, groups, post, log_out.' });
  const missing = await drive({ op: 'send_code', phone: '+263771111111' }, { TELEGRAM_API_ID: '', TELEGRAM_API_HASH: '' });
  assert.equal(missing.kind, 'usage');
  assert.match(missing.error, /TELEGRAM_API_ID/);
  const badSession = await drive({ op: 'status', session: 'not-a-session' }, ENV);
  assert.equal(badSession.ok, false);
  assert.notEqual(badSession.kind, 'uncertain');
});

test('QR authorization initializes the pinned client and exposes Telegram account identity', { skip }, async () => {
  const client = new lib.TelegramClient({ apiId: 12345, apiHash: ENV.TELEGRAM_API_HASH, storage: new lib.MemoryStorage(),
    logLevel: 0, disableUpdates: true });
  const raw = { _: 'user', id: 777, accessHash: lib.Long.fromString('0'), self: true, firstName: 'Shop', phone: '263771111111' };
  try {
    const loggedIn = await client.notifyLoggedIn({ _: 'auth.authorization', user: raw });
    const user = new lib.User(loggedIn);
    assert.equal(user.id, 777);
    assert.equal(user.phoneNumber, '263771111111');
  } finally {
    await client.destroy();
  }
});
