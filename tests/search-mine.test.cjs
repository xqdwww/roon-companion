'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');

const index = fs.readFileSync(
  path.join(__dirname, '../src/roon_companion/static/index.html'),
  'utf8',
);

function mineMarkup() {
  const start = index.indexOf('<section id="tab-mine"');
  const end = index.indexOf('</section>', start);
  assert.ok(start >= 0 && end > start);
  return index.slice(start, end);
}

test('library discovery keeps the requested search limits and previews', () => {
  assert.match(index, /let _recentAddedLimit = 30;/);
  assert.match(index, /recent_albums\?limit=' \+ lim/);
  assert.match(index, /nextLim = _recentAddedLimit < 60 \? 60 : 30/);
  assert.match(index, /_filterHitAlbums\.slice\(0, 48\)/);
  assert.match(index, /omni_search\?q=\$\{encodeURIComponent\(q\)\}&limit=80/);
  assert.match(index, /albs\.slice\(0, 12\)/);
  assert.match(index, /albs\.length > 12/);
});

test('mine keeps all OSS cards and places guard/actions in the balanced columns', () => {
  const mine = mineMarkup();
  for (const id of [
    'layeredFavCard', 'mineSettingsCard', 'listeningBookmarkItems',
    'mineGuardCard', 'mineQrCard', 'alarmList', 'shortcutList',
    'mineGlobalActions',
  ]) {
    assert.equal((mine.match(new RegExp(`id="${id}"`, 'g')) || []).length, 1, id);
  }

  const guard = mine.indexOf('id="mineGuardCard"');
  const qr = mine.indexOf('id="mineQrCard"');
  const actions = mine.indexOf('id="mineGlobalActions"');
  const shortcuts = mine.indexOf('id="shortcutWrap"');
  assert.ok(guard < qr);
  assert.ok(actions > shortcuts);
  assert.doesNotMatch(mine, /id="mineGuardCard" class="card mine-flex-grow"/);
  assert.match(mine, /id="mineQrCard" class="card mine-flex-grow"/);

  const left = mine.slice(0, mine.indexOf('<!-- RIGHT COLUMN'));
  assert.match(left, /id="mineSettingsCard"/);
  assert.doesNotMatch(left, /id="mineGlobalActions"/);
});
