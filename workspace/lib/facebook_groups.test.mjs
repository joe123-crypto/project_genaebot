import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import test from 'node:test';
import { fileURLToPath } from 'node:url';
import { DriverError, groupsFromLinks, isSignInPage, parseRequest, post } from './facebook_groups.mjs';

const DRIVER = fileURLToPath(new URL('./facebook_groups.mjs', import.meta.url));
const usage = (request) => assert.throws(() => parseRequest(request), (error) => error instanceof DriverError && error.kind === 'usage');

test('an interrupted Post click is uncertain and cannot be treated as a safe refusal', async () => {
  const opener = { or() { return this; }, first() { return this; }, waitFor: async () => {}, click: async () => {} };
  const postButton = { ...opener, getAttribute: async () => null, isDisabled: async () => false,
    click: async () => { throw new Error('connection lost after click'); } };
  const dialog = { filter() { return this; }, last() { return this; }, getByRole(role) { return role === 'textbox' ? opener : postButton; } };
  const page = { goto: async () => {}, getByRole: role => role === 'dialog' ? dialog : opener,
    locator: () => opener, keyboard: { press: async () => {}, insertText: async () => {} } };
  await assert.rejects(post(page, { facebookUrl: 'https://fb.test', groupId: '111', text: 'sale', images: [] }, async () => {}),
    error => error.kind === 'uncertain');
});

test('parseRequest accepts the three operations and refuses everything else', () => {
  assert.deepEqual(parseRequest({ op: 'status', statePath: '/v/state.json' }),
    { op: 'status', statePath: '/v/state.json', screenshotDir: null, facebookUrl: 'https://www.facebook.com' });
  assert.equal(parseRequest({ op: 'groups', statePath: '/v/s.json' }).limit, 500);
  assert.equal(parseRequest({ op: 'verify', statePath: '/v/s.json', groupId: 'business.789' }).op, 'verify');
  usage({ op: 'verify', statePath: '/v/s.json', groupId: '../private' });
  const post = parseRequest({ op: 'post', statePath: '/v/s.json', groupId: 'harare.cars', text: 'Sale',
    images: [{ path: '/v/a.jpg', contentType: 'image/jpeg', filename: 'a.jpg' }], dryRun: true });
  assert.equal(post.groupId, 'harare.cars');
  assert.equal(post.dryRun, true);
  usage(null);
  usage({ op: 'delete', statePath: '/v/s.json' });
  usage({ op: 'status', statePath: 'relative.json' });
  usage({ op: 'groups', statePath: '/v/s.json', limit: 0 });
  usage({ op: 'post', statePath: '/v/s.json', groupId: '../x', text: 'Sale' });
  usage({ op: 'post', statePath: '/v/s.json', groupId: '111', text: '  ' });
  usage({ op: 'post', statePath: '/v/s.json', groupId: '111', text: 'Sale', images: [{ path: '/v/a.gif', contentType: 'image/gif', filename: 'a.gif' }] });
});

test('groupsFromLinks drops the activity line Facebook runs into a name', () => {
  const groups = groupsFromLinks([
    { href: 'https://www.facebook.com/groups/1586622471665058/', text: 'Jobs HarareLast active about an hour ago' },
    { href: 'https://www.facebook.com/groups/780873994192395/', text: 'Zimbabwe jobs\nLast active 3 hours ago' },
  ]);
  assert.deepEqual(groups.map((g) => g.name), ['Jobs Harare', 'Zimbabwe jobs']);
});

test('groupsFromLinks keeps real groups once, under their best name', () => {
  const groups = groupsFromLinks([
    { href: 'https://www.facebook.com/groups/111/', text: 'View group' },
    { href: 'https://www.facebook.com/groups/111/', text: 'Harare Deals\nPublic · 3K members' },
    { href: '/groups/harare.cars/?ref=bookmarks', text: 'Harare Cars' },
    { href: '/groups/joins/', text: 'Your groups' },
    { href: '/groups/feed/', text: 'Feed' },
    { href: '/groups/222/posts/9', text: 'A post' },
    { href: '/groups/333/', text: '' },
  ], 'https://fb.test');
  assert.deepEqual(groups, [
    { id: '111', name: 'Harare Deals', url: 'https://fb.test/groups/111/' },
    { id: 'harare.cars', name: 'Harare Cars', url: 'https://fb.test/groups/harare.cars/' },
  ]);
});

test('isSignInPage spots login and security checks', () => {
  assert.equal(isSignInPage('https://www.facebook.com/login/?next=x'), true);
  assert.equal(isSignInPage('https://www.facebook.com/checkpoint/1501092823525282/'), true);
  assert.equal(isSignInPage('https://www.facebook.com/groups/111/'), false);
  assert.equal(isSignInPage('not a url'), false);
});

test('the command answers a bad request with one JSON usage error', () => {
  const result = spawnSync(process.execPath, [DRIVER], { input: '{"op":"nope"}', encoding: 'utf8' });
  const answer = JSON.parse(result.stdout);
  assert.equal(answer.ok, false);
  assert.equal(answer.kind, 'usage');
  const garbage = JSON.parse(spawnSync(process.execPath, [DRIVER], { input: 'nope', encoding: 'utf8' }).stdout);
  assert.equal(garbage.kind, 'usage');
});

test('random delivery expiry is checked after preparation and before clicking Post', async () => {
  let clicked = false;
  const opener = { or() { return this; }, first() { return this; }, waitFor: async () => {}, click: async () => {} };
  const postButton = { ...opener, getAttribute: async () => null, isDisabled: async () => false,
    click: async () => { clicked = true; } };
  const dialog = { filter() { return this; }, last() { return this; }, getByRole(role) { return role === 'textbox' ? opener : postButton; } };
  const page = { goto: async () => {}, getByRole: role => role === 'dialog' ? dialog : opener,
    locator: () => opener, keyboard: { press: async () => {}, insertText: async () => {} } };
  const expiresAt = Date.now() - 1;
  assert.equal(parseRequest({ op: 'post', statePath: '/v/s.json', groupId: '111', text: 'sale', expiresAt }).expiresAt, expiresAt);
  await assert.rejects(post(page, { facebookUrl: 'https://fb.test', groupId: '111', text: 'sale', images: [], expiresAt }, async () => {}),
    error => error.kind === 'page');
  assert.equal(clicked, false);
});
