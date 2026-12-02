'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const root = path.join(__dirname, '../src/roon_companion/static');
const read = name => fs.readFileSync(path.join(root, name), 'utf8');
const index = read('index.html');
const display = read('display.html');

function extract(source, start, end) {
  const left = source.indexOf(start);
  const right = source.indexOf(end, left + start.length);
  assert.ok(left >= 0 && right > left);
  return source.slice(left, right);
}

for (const [name, page, apply, end, sequence, render] of [
  ['remote', index, 'applyIncomingState', 'function pollStateOnce', '_lastStateSeq', 'renderState'],
  ['display', display, 'applyState', 'function pollState', 'lastStateSeq', 'render'],
]) {
  test(name + ' rejects older and duplicate HTTP and WebSocket snapshots', () => {
    const seen = [];
    const context = {
      state: null, performance: {now: () => 1},
      [sequence]: -1, lastStateTs: 0, lastSyncWallTs: 0,
      lastWsAppliedAt: 0, _lastWsAppliedAt: 0,
      [render]: () => seen.push(context.state.current),
    };
    vm.runInNewContext(extract(page, 'function ' + apply + '(', end), context);
    context[apply]({state_seq: 12, current: 'new'}, 'ws', 0);
    context[apply]({state_seq: 11, current: 'old-http'}, 'http', 1);
    context[apply]({state_seq: 12, current: 'duplicate'}, 'ws', 2);
    context[apply]({state_seq: 13, current: 'next'}, 'http', 3);
    assert.deepEqual(seen, ['new', 'next']);
  });
}

test('queue removes only the duplicated current row, keeping repeats and other editions', () => {
  const context = {};
  vm.runInNewContext(read('assets.js'), context);
  const playing = {queue_item_id: 3, title: 'Same', artist: 'Example', album: 'Album A'};
  const head = {...playing};
  const repeat = {...playing, queue_item_id: 4};
  const otherEdition = {title: playing.title, artist: playing.artist, album: 'Album B'};
  assert.deepEqual(Array.from(context.upcomingQueue([head, repeat], playing)), [repeat]);
  assert.deepEqual(Array.from(context.upcomingQueue([repeat], playing)), [repeat]);
  assert.deepEqual(Array.from(context.upcomingQueue([otherEdition], playing)), [otherEdition]);
  assert.equal(context.upcomingQueue([{...playing, queue_item_id: null}], playing).length, 0);
});

test('successful translation updates the currently visible lyrics without another state response', async () => {
  const zone = {
    zone_id: 'example', now_playing: {title: 'Song', artist: 'Artist', album: 'Album'},
    lyrics: {can_translate: true, original_hash: 'original', selection_revision: 1,
      lines: [{t: 5, text: 'Hello'}]},
  };
  const translated = {translated: true, selection_revision: 2, lines: [{t: 5, text: 'Hello', trans: '你好'}]};
  const calls = [];
  const renders = [];
  const context = {
    getZone: () => zone, translatingLyrics: new Set(),
    _lyrLocalOverrides: {}, lastLyricKey: 'previous',
    lyricsTrackSignature: np => np.title, lyricsRevision: lyric => lyric.selection_revision,
    api: async (endpoint, payload) => {
      calls.push([endpoint, payload]);
      return translated;
    },
    renderLyricsContent: (current, force) => renders.push([current.lyrics.lines[0].trans, force]),
    lyricsTranslationSuccessText: () => 'Translated',
    toast: () => {},
  };
  vm.runInNewContext(extract(index, 'function applyUpdatedLyrics(', 'async function saveLyricTiming'), context);
  vm.runInNewContext(extract(index, 'async function translatePlayingLyrics', 'async function ensureLyricsFallback'), context);
  await context.translatePlayingLyrics();
  assert.equal(calls[0][0], '/api/lyrics/assist');
  assert.equal(calls[0][1].selection_revision, 1);
  assert.equal(calls.length, 1);
  assert.equal(zone.lyrics.lines[0].trans, '你好');
  assert.equal(context._lyrLocalOverrides.Song, zone.lyrics);
  assert.deepEqual(renders.at(-1), ['你好', true]);
  assert.equal(context.translatingLyrics.size, 0);
});

test('Concert Hall pauses its status timer while inactive and resumes on the parent message', async () => {
  const source = fs.readFileSync(path.join(root, '../hall.py'), 'utf8');
  const script = (start, end) => extract(source, start, end).replace(/{{/g, '{').replace(/}}/g, '}');
  const origin = 'http://localhost';
  const timers = new Map();
  const listeners = {};
  const requests = [];
  let nextTimer = 0;
  const context = {
    hallActive: true, statusTimer: null, statusRequestPending: false,
    authenticatedHeaders: headers => headers,
    document: {hidden: false, addEventListener: () => {}},
    window: {
      location: {origin},
      addEventListener: (name, fn) => { listeners[name] = fn; },
      setInterval: fn => { timers.set(++nextTimer, fn); return nextTimer; },
      clearInterval: id => timers.delete(id),
    },
    fetch: async url => { requests.push(url); return {ok: true, json: async () => ({})}; },
  };
  vm.runInNewContext(script('function canPollHallStatus()', 'function clearNode'), context);
  vm.runInNewContext(script('window.addEventListener("message"', 'var savedZone'), context);
  context.updateStatusPolling();
  assert.equal(timers.size, 1);
  const message = (active, from = origin) => listeners.message({
    origin: from, data: {type: 'companion-hall-active', active},
  });
  message(false, 'https://example.org');
  assert.equal(timers.size, 1);
  message(false);
  assert.equal(timers.size, 0);
  context.pollHallStatus();
  assert.deepEqual(requests, []);
  message(true);
  assert.equal(timers.size, 1);
  assert.deepEqual(requests, ['./api/status']);
});

test('lyrics timing shares paused and playing line boundaries across both screens', () => {
  const context = {};
  vm.runInNewContext(read('lyric-timing.js'), context);
  const lines = [{t: 2}, {t: 4}];
  assert.equal(context.syncedLyricIndex(lines, 3.6, false), 0);
  assert.equal(context.syncedLyricIndex(lines, 3.6, true), 1);
  assert.equal(context.syncedLyricIndex(lines, 3.6, true, 0.5), 0);
  for (const page of [index, display]) {
    assert.match(page, /src="\/static\/lyric-timing\.js"/);
    assert.match(page, /syncedLyricIndex\(/);
    assert.match(page, /src="\/static\/assets\.js"/);
  }
});

test('API failure formatter explains unavailable rooms and array validation errors', () => {
  const context = {L: (_zh, en) => en};
  vm.runInNewContext(extract(index, 'function formatApiErrorDetail', 'let _authPrompted'), context);
  assert.match(context.formatApiErrorDetail({detail:'zone_unavailable'}, 'error'), /choose a zone/i);
  assert.equal(context.formatApiErrorDetail({detail:[{loc:['body', 'title'], msg:'required'}]}, 'error'),
    'body.title: required');
});
