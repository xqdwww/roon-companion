const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../src/roon_companion/static/assets.js'), 'utf8');
const origin = 'http://localhost:8899';
function withToken(token) {
  const context = {URL, window: {location: new URL(origin)}, getAuthToken: () => token};
  return vm.runInNewContext(source + '\nassetUrl', context);
}

test('links to local artwork keep the requested size and tab token', () => {
  const asset = withToken('sample');
  for (const pathname of ['/api/cover/demo', '/api/daily_album/cover/demo', '/api/art/demo']) {
    const url = new URL(asset(pathname + '?size=100'), origin);
    assert.equal(url.pathname, pathname);
    assert.equal(url.searchParams.get('size'), '100');
    assert.deepEqual(url.searchParams.getAll('token'), ['sample']);
    assert.equal(asset(url.href), url.pathname + url.search);
  }
});

test('ordinary links, external artwork and unpaired previews keep their original URLs', () => {
  const asset = withToken('sample');
  for (const link of ['https://example.org/cover.jpg', '//example.org/api/cover/demo', '/display', '']) {
    assert.equal(asset(link), link);
  }
  assert.equal(withToken('')('/api/cover/demo?size=80'), '/api/cover/demo?size=80');
});

test('active guide is referenced, included in packaging and parses as ES2018', () => {
  const root = path.join(__dirname, '..');
  const asset = fs.readFileSync(path.join(root, 'src/roon_companion/static/active-guide.js'), 'utf8');
  const manifest = fs.readFileSync(path.join(root, 'MANIFEST.in'), 'utf8');
  const project = fs.readFileSync(path.join(root, 'pyproject.toml'), 'utf8');
  const page = fs.readFileSync(path.join(root, 'src/roon_companion/static/index.html'), 'utf8');
  assert.match(manifest, /include src\/roon_companion\/static\/active-guide\.js/);
  assert.match(project, /roon_companion = \["static\/\*"\]/);
  assert.match(page, /src="\/static\/active-guide\.js"/);
  assert.doesNotMatch(asset, /\.\s*(replaceAll|flat|at|replaceChildren)\s*\(|Object\.fromEntries/);
  const run = require('node:child_process').spawnSync(process.execPath, ['--expose-internals', '-e',
    'require("internal/deps/acorn/acorn/dist/acorn").parse(require("fs").readFileSync(0, "utf8"), {ecmaVersion: 2018})',
  ], {input: asset, encoding: 'utf8'});
  assert.equal(run.status, 0, run.stderr);
});
