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
