// Vercel's Node loader does not support require() of ES modules, which
// @waline/vercel 1.45 and its dependencies rely on. After install, convert every
// ESM-only package in node_modules to CommonJS, file by file, in place.
const fs = require('fs');
const path = require('path');
const esbuild = require('esbuild');

const root = path.join(__dirname, 'node_modules');
const SKIP = new Set(['esbuild']);

function packages(dir) {
  const out = [];
  for (const e of fs.readdirSync(dir, { withFileTypes: true })) {
    if (!e.isDirectory() || e.name.startsWith('.')) continue;
    const p = path.join(dir, e.name);
    if (e.name.startsWith('@')) out.push(...packages(p));
    else {
      if (fs.existsSync(path.join(p, 'package.json'))) out.push(p);
      const nested = path.join(p, 'node_modules');
      if (fs.existsSync(nested)) out.push(...packages(nested));
    }
  }
  return out;
}

function jsFiles(dir) {
  return fs.readdirSync(dir, { withFileTypes: true }).flatMap((e) => {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) return e.name === 'node_modules' ? [] : jsFiles(p);
    return /\.(js|mjs)$/.test(e.name) ? [p] : [];
  });
}

// Let require() use every path that import uses.
function addRequire(x) {
  if (!x || typeof x !== 'object' || Array.isArray(x)) return;
  const target = x.import ?? x.node ?? x.default;
  if (x.require === undefined && target !== undefined && ('import' in x || 'default' in x)) {
    x.require = typeof target === 'object' ? JSON.parse(JSON.stringify(target)) : target;
  }
  for (const v of Object.values(x)) addRequire(v);
}

let n = 0;
for (const dir of packages(root)) {
  const pkgFile = path.join(dir, 'package.json');
  const pkg = JSON.parse(fs.readFileSync(pkgFile, 'utf8'));
  if (pkg.type !== 'module' || SKIP.has(pkg.name)) continue;
  for (const file of jsFiles(dir)) {
    const code = fs.readFileSync(file, 'utf8');
    const res = esbuild.transformSync(code, {
      format: 'cjs', platform: 'node', target: 'node22', loader: 'js', sourcefile: file,
      define: { 'import.meta.url': '__importMetaUrl', 'import.meta.dirname': '__dirname', 'import.meta.filename': '__filename' },
      banner: "const __importMetaUrl = require('url').pathToFileURL(__filename).href;",
      logLevel: 'silent',
    });
    fs.writeFileSync(file, res.code);
  }
  pkg.type = 'commonjs';
  addRequire(pkg.exports);
  fs.writeFileSync(pkgFile, JSON.stringify(pkg, null, 2));
  n++;
}
console.log(`fix-esm: converted ${n} ESM packages to CommonJS`);
