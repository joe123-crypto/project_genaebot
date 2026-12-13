// The Facebook driver (workspace/lib/facebook_groups.mjs) against a local fake
// Facebook, with the image's pinned playwright-core and headless Chromium.
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { fakeFacebook } from './fixtures/fake-facebook.mjs';

const DRIVER = fileURLToPath(new URL('../../workspace/lib/facebook_groups.mjs', import.meta.url));
const PLAYWRIGHT = process.env.GENAIE_PLAYWRIGHT_CORE || '/usr/local/lib/genaie/playwright/node_modules/playwright-core/index.mjs';
let available = true;
try {
  await import(pathToFileURL(PLAYWRIGHT).href);
} catch {
  available = false;
}
if (process.env.GENAIE_REQUIRE_INTEGRATION === '1' && !available) throw new Error(`playwright-core is required at ${PLAYWRIGHT}.`);
const skip = available ? false : 'playwright-core is not installed';
// A tiny valid PNG: the composer only needs a real image file to preview.
const PNG = Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==', 'base64');

function drive(request) {
  return new Promise((resolve, reject) => {
    const child = spawn(process.execPath, [DRIVER], { env: { ...process.env, GENAIE_PLAYWRIGHT_CORE: PLAYWRIGHT } });
    let out = '';
    let err = '';
    child.stdout.on('data', (chunk) => { out += chunk; });
    child.stderr.on('data', (chunk) => { err += chunk; });
    child.on('error', reject);
    child.on('close', () => {
      try {
        resolve(JSON.parse(out));
      } catch {
        reject(new Error(`driver printed ${JSON.stringify(out)}; stderr ${err}`));
      }
    });
    child.stdin.end(JSON.stringify(request));
  });
}

test('status, groups and posts against a fake Facebook', { skip, timeout: 180_000 }, async (t) => {
  const server = fakeFacebook();
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => server.close());
  const facebookUrl = `http://127.0.0.1:${server.address().port}`;
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'facebook-groups-'));
  t.after(() => fs.rm(dir, { recursive: true, force: true }));
  const statePath = path.join(dir, 'state.json');
  const cookie = { name: 'c_user', value: '4242', domain: '127.0.0.1', path: '/', expires: -1, httpOnly: false, secure: false, sameSite: 'Lax' };
  await fs.writeFile(statePath, JSON.stringify({ cookies: [cookie], origins: [] }));
  const image = path.join(dir, 'ad.png');
  await fs.writeFile(image, PNG);
  const base = { statePath, screenshotDir: path.join(dir, 'shots'), facebookUrl };
  const post = (groupId, extra = {}) => drive({ ...base, op: 'post', groupId, text: 'Big sale this week',
    images: [{ path: image, contentType: 'image/png', filename: 'ad.png' }], ...extra });

  const status = await drive({ ...base, op: 'status' });
  assert.deepEqual(status, { ok: true, result: { signedIn: true, userId: '4242' } });

  const groups = await drive({ ...base, op: 'groups' });
  assert.equal(groups.ok, true, JSON.stringify(groups));
  assert.deepEqual(groups.result.groups.map((group) => [group.id, group.name]),
    [['111', 'Harare Deals'], ['harare.cars', 'Harare Cars & Parts'], ['333', 'Bulawayo Market'], ['444', 'Announcements Only']]);

  assert.equal((await post('111', { dryRun: true })).result.status, 'dry-run');
  assert.deepEqual(await (await fetch(`${facebookUrl}/posts`)).json(), []);

  const verified = await drive({ ...base, op: 'verify', groupId: '111' });
  assert.equal(verified.result?.validated, true, JSON.stringify(verified));
  assert.equal(verified.result?.membershipConfirmed, true);
  assert.deepEqual(await (await fetch(`${facebookUrl}/posts`)).json(), []);
  const held = await drive({ ...base, op: 'verify', groupId: '444' });
  assert.equal(held.result?.validated, false, JSON.stringify(held));
  assert.deepEqual(await (await fetch(`${facebookUrl}/posts`)).json(), []);

  const posted = await post('111');
  assert.equal(posted.result?.status, 'posted', JSON.stringify(posted));
  const pending = await post('333');
  assert.equal(pending.result?.status, 'pending', JSON.stringify(pending));
  const recorded = await (await fetch(`${facebookUrl}/posts`)).json();
  assert.deepEqual(recorded.map((entry) => [entry.group, entry.text, entry.files]),
    [['/groups/111/', 'Big sale this week', [`ad.png:${PNG.length}`]], ['/groups/333/', 'Big sale this week', [`ad.png:${PNG.length}`]]]);

  const closed = await post('444');
  assert.equal(closed.kind, 'page', JSON.stringify(closed));
  const checkpoint = await post('222');
  assert.equal(checkpoint.kind, 'session', JSON.stringify(checkpoint));
  assert.ok(checkpoint.screenshot === null || checkpoint.screenshot.startsWith(base.screenshotDir));
  assert.equal((await fs.stat(statePath)).mode & 0o777, 0o600);
});
