// Usage: node prune-optional-peers.mjs <deployed app dir> <peer>...
//
// pnpm resolves a dependency's optional peers from the importer's devDependencies, and
// `pnpm deploy --prod` keeps those links. better-auth declares vitest as an optional peer (only
// its test-utils import it), so the test toolchain, vite included, ended up in the runtime image.
// This removes the named peer links, refusing any that is not an optional peer, and then deletes
// every store entry the app's own dependencies no longer reach.
import fs from 'node:fs';
import path from 'node:path';

const [appDir, ...peers] = process.argv.slice(2);
if (!appDir || peers.length === 0) throw new Error('usage: prune-optional-peers.mjs <app dir> <peer>...');
const root = path.join(appDir, 'node_modules');
const store = path.join(root, '.pnpm');

function packageNames(dir) {
  return fs.readdirSync(dir).filter(name => !name.startsWith('.')).flatMap(name =>
    name.startsWith('@') ? fs.readdirSync(path.join(dir, name)).map(scoped => `${name}/${scoped}`) : [name]);
}

function entryOf(target) {
  const relative = path.relative(store, target);
  return relative.startsWith('..') || path.isAbsolute(relative) ? null : relative.split(path.sep)[0];
}

const entries = fs.readdirSync(store).filter(entry => entry !== 'node_modules' && !entry.startsWith('.')
  && fs.statSync(path.join(store, entry)).isDirectory());

// Walk from the app's top-level links without following the peers. A store entry's own package is
// its only real directory; the others are links to its dependencies.
function checkOptional(modules, peer) {
  const owners = modules === root ? [appDir] : packageNames(modules)
    .filter(name => !fs.lstatSync(path.join(modules, name)).isSymbolicLink())
    .map(name => path.join(modules, name));
  for (const owner of owners) {
    const manifest = JSON.parse(fs.readFileSync(path.join(owner, 'package.json'), 'utf8'));
    if (manifest.dependencies?.[peer] || manifest.optionalDependencies?.[peer]
      || (manifest.peerDependencies?.[peer] && !manifest.peerDependenciesMeta?.[peer]?.optional)) {
      throw new Error(`${manifest.name} needs ${peer} at runtime; it is not an optional peer`);
    }
  }
  return owners.map(owner => path.relative(store, owner));
}
const reached = new Set();
const cut = [];
const pending = [root];
while (pending.length) {
  const modules = pending.pop();
  for (const name of packageNames(modules)) {
    const link = path.join(modules, name);
    if (peers.includes(name)) {
      cut.push([link, checkOptional(modules, name)]);
      continue;
    }
    let target;
    try { target = fs.realpathSync(link); } catch { continue; }
    const entry = entryOf(target);
    if (entry && !reached.has(entry)) {
      reached.add(entry);
      pending.push(path.join(store, entry, 'node_modules'));
    }
  }
}
for (const [link, owners] of cut) {
  fs.unlinkSync(link);
  console.log(`Cut ${path.basename(link)} from ${owners.join(', ')}`);
}
for (const entry of entries.filter(entry => !reached.has(entry))) {
  fs.rmSync(path.join(store, entry), { recursive: true });
  console.log(`Removed ${entry}`);
}

// Drop hoisted links into removed entries.
const hoisted = path.join(store, 'node_modules');
if (fs.existsSync(hoisted)) {
  for (const name of packageNames(hoisted)) {
    if (!fs.existsSync(path.join(hoisted, name))) fs.unlinkSync(path.join(hoisted, name));
  }
}
