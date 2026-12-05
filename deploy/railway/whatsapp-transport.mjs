// Only this image-owned dependency is used by the pinned WhatsApp adapter.
import fs from 'node:fs';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { fileURLToPath, pathToFileURL } from 'node:url';

export const TRANSPORT_ROOT = '/usr/local/lib/genaie/whatsapp-transport';
export const TRANSPORT_VERSIONS = Object.freeze({ baileys: '7.0.2', libsignal: '6.0.1' });
const CRITICAL_FILES = ['baileys/package.json', 'baileys/lib/Socket/messages-recv.js',
  'baileys/lib/Socket/messages-send.js', 'baileys/lib/Defaults/index.js',
  'libsignal/package.json', 'libsignal/src/session_cipher.js'];
const digest = (file) => createHash('sha256').update(fs.readFileSync(file)).digest('hex');
const read = (file) => JSON.parse(fs.readFileSync(file, 'utf8'));
const OFFICIAL_INTEGRITY = {
  baileys: 'sha512-p3U5hZlzzCcKwz2HC6kMv467Kfl51iUzQoGz1epvjCz2VwJHIOYp4O2EIc/L6yybR77fSLXvbfOCuHWsrk/tdg==',
  libsignal: 'sha512-xnxA3ao6z8KPZXtlvWigCWMxq5HCU+TcR8yJqmpDfn3IjU0kgd/6PNhOf465DbyNaeNvxcoeytFlFpSjiwYW7w==',
};

export function inspectWhatsAppTransport(root = TRANSPORT_ROOT, { seal = false } = {}) {
  const lock = read(path.join(root, 'package-lock.json'));
  const versions = {}, integrity = {}, hashes = {};
  for (const [name, expected] of Object.entries(TRANSPORT_VERSIONS)) {
    const installed = read(path.join(root, 'node_modules', name, 'package.json'));
    const locked = lock.packages?.[`node_modules/${name}`];
    if (installed.name !== name || installed.version !== expected || locked?.version !== expected ||
        locked.resolved !== `https://registry.npmjs.org/${name}/-/${name}-${expected}.tgz` || locked.integrity !== OFFICIAL_INTEGRITY[name]) {
      throw new Error('WhatsApp transport package verification failed');
    }
    versions[name] = expected;
    integrity[name] = locked.integrity;
  }
  const signalRequire = createRequire(path.join(root, 'node_modules/baileys/lib/Socket/messages-send.js'));
  if (fs.realpathSync(signalRequire.resolve('libsignal')) !== fs.realpathSync(path.join(root, 'node_modules/libsignal', 'index.js'))) {
    throw new Error('WhatsApp Signal dependency resolves outside the verified image package');
  }
  for (const rel of CRITICAL_FILES) hashes[rel] = digest(path.join(root, 'node_modules', rel));
  const packageFiles = directory => fs.readdirSync(path.join(root, 'node_modules', directory), { withFileTypes: true })
    .sort((a, b) => a.name.localeCompare(b.name)).flatMap(entry => {
      const relative = `${directory}/${entry.name}`;
      if (entry.name === 'node_modules') return [];
      if (entry.isSymbolicLink()) throw new Error('WhatsApp transport package contains an unexpected symlink');
      return entry.isDirectory() ? packageFiles(relative) : entry.isFile() ? [relative] : [];
    });
  for (const name of Object.keys(TRANSPORT_VERSIONS)) {
    for (const rel of packageFiles(name)) hashes[rel] = digest(path.join(root, 'node_modules', rel));
  }
  const profile = { version: 1, versions, integrity, hashes };
  const filename = path.join(root, 'verified-transport.json');
  if (seal) {
    fs.writeFileSync(filename, JSON.stringify(profile) + '\n', { mode: 0o444 });
    fs.chmodSync(filename, 0o444);
  }
  else if (JSON.stringify(read(filename)) !== JSON.stringify(profile)) throw new Error('WhatsApp transport integrity verification failed');
  return profile;
}

export function createWhatsAppTransportResolver({ root = TRANSPORT_ROOT, verified = () => {} } = {}) {
  let profile, require;
  return (specifier, context, nextResolve) => {
    const adapter = context.parentURL?.includes('/@openclaw/whatsapp/');
    if (!adapter || !(specifier === 'baileys' || specifier.startsWith('baileys/'))) return nextResolve(specifier, context);
    if (!profile) {
      profile = inspectWhatsAppTransport(root);
      require = createRequire(path.join(root, 'package.json'));
      verified(profile);
      process.stderr.write(`[whatsapp-transport] verified baileys=${profile.versions.baileys} libsignal=${profile.versions.libsignal}\n`);
    }
    const resolved = require.resolve(specifier);
    const expected = path.join(fs.realpathSync(root), 'node_modules/baileys') + path.sep;
    if (!fs.realpathSync(resolved).startsWith(expected)) throw new Error('WhatsApp transport resolved outside the verified image package');
    return { url: pathToFileURL(resolved).href, shortCircuit: true };
  };
}

export function rejectUnverifiedBaileysLoad(url, root = TRANSPORT_ROOT) {
  if (!url.startsWith('file:') || !url.includes('/node_modules/baileys/')) return;
  const expected = path.join(fs.realpathSync(root), 'node_modules/baileys') + path.sep;
  if (!fs.realpathSync(fileURLToPath(url)).startsWith(expected)) throw new Error('Refusing an unverified WhatsApp transport');
}

if (process.argv[1] && pathToFileURL(path.resolve(process.argv[1])).href === import.meta.url) {
  const profile = inspectWhatsAppTransport(process.argv[2] || TRANSPORT_ROOT, { seal: process.argv.includes('--seal') });
  console.log(JSON.stringify({ versions: profile.versions, integrity: profile.integrity }));
}
