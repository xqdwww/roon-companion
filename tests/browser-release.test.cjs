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

for (const [name, page, apply, end, render] of [
  ['remote', index, 'applyIncomingState', 'function pollStateOnce', 'renderState'],
  ['display', display, 'applyState', 'function pollState', 'render'],
]) {
  test(name + ' orders snapshots and resets state on a new server boot', () => {
    const seen = [];
    let clock = 10;
    let resets = 0;
    const context = {
      state: null, performance: {now: () => clock},
      lastStateTs: 0, lastSyncWallTs: 0,
      isSeeking: true, displaySeekDrag: 'track', activeTab: 'play',
      playbackProgress: {reset: () => resets++},
      [render]: () => seen.push(context.state.current),
    };
    vm.runInNewContext(read('playback-state.js'), context);
    context.acceptPlaybackState = context.createPlaybackStateOrder();
    vm.runInNewContext(extract(page, 'function ' + apply + '(', end), context);
    context[apply]({server_boot_id: 'old', state_seq: 12, current: 'new'}, 'ws', 0);
    context[apply]({server_boot_id: 'old', state_seq: 11, current: 'old-http'}, 'http', 1);
    context[apply]({server_boot_id: 'old', state_seq: 12, current: 'duplicate'}, 'ws', 2);
    context[apply]({server_boot_id: 'old', state_seq: 13, current: 'next'}, 'http', 3);
    context[apply]({server_boot_id: 'never-seen', state_seq: 90, current: 'late-poll'}, 'http', 5);
    clock = 20;
    context[apply]({server_boot_id: 'replacement', state_seq: 1, current: 'rebooted'}, 'ws', 0);
    context[apply]({server_boot_id: 'old', state_seq: 14, current: 'old-server'}, 'http', 21);
    context[apply]({server_boot_id: 'replacement', state_seq: 2, current: 'continued'}, 'http', 22);
    assert.deepEqual(seen, ['new', 'next', 'rebooted', 'continued']);
    assert.equal(resets, 1);
    assert.equal(name === 'remote' ? context.isSeeking : context.displaySeekDrag, name === 'remote' ? false : '');
  });
}

test('shared progress holds a deliberate seek and ignores backwards jitter', () => {
  const context = {};
  vm.runInNewContext(read('playback-state.js'), context);
  const clock = context.createPlaybackProgress();
  const zone = {
    zone_id: 'room', state: 'playing',
    now_playing: {title: 'Track', artist: 'Artist', album: 'Mix', length: 180, seek_position: 40},
  };
  assert.equal(clock.positionAt(zone, 0, 0), 40);
  assert.equal(clock.positionAt(zone, 0, 750), 40.75);
  assert.ok(clock.positionAt(zone, 800, 800) >= 40.75);
  zone.now_playing.seek_position = 41;
  assert.ok(clock.positionAt(zone, 1000, 1200) >= 40.75);

  const old = clock.seek(zone, 72, 1250);
  assert.equal(clock.positionAt(zone, 1000, 1250), 72);
  clock.seek(zone, 12, 1350);
  clock.fail(old);
  assert.ok(clock.positionAt(zone, 1400, 1500) >= 12);
  assert.ok(clock.positionAt(zone, 1400, 1500) < 13);
  zone.now_playing.seek_position = 12;
  const confirmed = clock.positionAt(zone, 1500, 1520);
  assert.ok(confirmed >= 12 && confirmed < 13);
  zone.now_playing.seek_position = 100;
  assert.equal(clock.positionAt(zone, 1600, 1600), 100);
  zone.now_playing.album = 'Different Mix';
  zone.now_playing.seek_position = 0;
  assert.equal(clock.positionAt(zone, 1700, 1700), 0);
  for (const page of [index, display]) {
    assert.match(page, /src="\/static\/playback-state\.js"/);
    assert.match(page, /playbackProgress\.seek\(/);
    assert.match(page, /playbackProgress\.positionAt\(/);
  }
});

test('numeric lyric timing previews normalized seconds and retains a valid draft', () => {
  const zone = {lyrics: {lines: [{t: 60}, {t: 70}]}};
  const toasts = [];
  const context = {
    timingDraft: {key: 'track', ms: 0, busy: false},
    getZone: () => zone, timingContext: () => 'track',
    renderTimingControls: () => {}, syncLyricsHighlight: () => {},
    toast: text => toasts.push(text), L: (_, en) => en,
  };
  vm.runInNewContext(extract(index, 'function formatTimingSeconds(', 'function timingOffset('), context);
  const input = {value: '＋２．５２'};
  context.commitLyricTimingInput(input);
  assert.equal(context.timingDraft.ms, 2520);
  assert.equal(input.value, '+2.52');
  input.value = '-75';
  context.commitLyricTimingInput(input);
  assert.equal(context.timingDraft.ms, 2520);
  assert.equal(toasts.length, 1);
});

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

test('a new favorites revision supersedes the playing track heart lookup', async () => {
  const requests = [];
  const context = {
    state: {server_boot_id: 'boot', favorites_rev: 1},
    _favTrackSig: '', _favTrackState: false,
    updateFavBtnUI: () => {},
    api: () => new Promise(resolve => requests.push(resolve)),
  };
  vm.runInNewContext(extract(index, "let _favTrackInFlightSig", 'async function toggleNowFavorite'), context);
  const track = {title: 'Song', artist: 'Artist', album: 'Album'};
  const old = context.syncNowFavorite(track);
  context.state.favorites_rev = 2;
  const current = context.syncNowFavorite(track);
  assert.equal(requests.length, 2);
  requests[1]({favorited: true});
  await current;
  requests[0]({favorited: false});
  await old;
  assert.equal(context._favTrackState, true);
});
