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
    playback: {revision: () => 0}, acceptHallStatus() {},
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
  vm.runInNewContext(script('window.addEventListener("message"', 'var fixedOptions'), context);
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

function guideNode(tag) {
  const attrs = new Map();
  const classes = new Set();
  const listeners = new Map();
  const node = {
    tag, hidden: false, children: [],
    classList: {
      toggle: (name, force) => force ? classes.add(name) : classes.delete(name),
      contains: name => classes.has(name),
    },
    setAttribute: (name, value) => attrs.set(name, value),
    getAttribute: name => attrs.get(name),
    addEventListener: (type, fn) => listeners.set(type, fn),
    click: () => listeners.get('click')(),
    appendChild: child => { node.children.push(child); child.parentNode = node; },
  };
  Object.defineProperty(node, 'textContent', {
    get: () => node.value || node.children.map(child => child.textContent).join(' '),
    set: value => { node.value = value; node.children.splice(0); },
  });
  return node;
}

test('Play lyrics and guide modes preserve vocal tools after inspecting a comparison', async () => {
  const zone = {
    zone_id: 'room', now_playing: {title: 'Vocal movement', artist: 'Singer', album: 'Evening', length: 181},
    lyrics: {can_translate: true, lines: [{t: 5, text: 'Original lyrics'}]},
  };
  const lyricControls = [];
  const elements = {lyrPill: guideNode('button'), lyrPillTxt: guideNode('span')};
  for (const id of ['lyricsScroll', 'ipadLyricsScroll']) {
    const panel = guideNode('div');
    const lyrics = guideNode('div');
    const guide = guideNode('div');
    const toggle = guideNode('div');
    const tools = guideNode('div');
    const buttons = ['lyrics', 'guide'].map(mode => {
      const button = guideNode('button');
      button.setAttribute('data-guide-mode', mode);
      toggle.appendChild(button);
      return button;
    });
    ['translate', 'timing', 'correct'].forEach(name => {
      const button = guideNode('button');
      button.name = name;
      tools.appendChild(button);
      lyricControls.push(button);
    });
    panel.appendChild(tools);
    panel.appendChild(lyrics);
    panel.appendChild(guide);
    panel.querySelector = selector => selector === '.guide-pane' ? guide : toggle;
    toggle.querySelectorAll = () => buttons;
    elements[id] = lyrics;
    elements[id + 'Guide'] = guide;
    elements[id + 'Toggle'] = toggle;
  }
  const calls = [];
  const document = {
    documentElement: {lang: 'en'},
    head: guideNode('head'),
    getElementById: id => elements[id],
    createElement: guideNode,
    querySelectorAll: sel => sel === '.lyr-translate' ? lyricControls.filter(btn => btn.name === 'translate') : [],
  };
  const context = {
    document, window: {}, URL,
    sessionStorage: {getItem: () => 'browser-auth'},
    fetch: async (endpoint, options) => {
      calls.push([endpoint, options.headers.Authorization]);
      return {ok: true, json: async () => ({work: {title: 'Comparison recording'}})};
    },
    $: id => elements[id], getZone: () => zone, L: (_, en) => en,
    state: {classical_guides_enabled: true, server_boot_id: 'server'},
    api: async endpoint => {
      calls.push([endpoint]);
      return {matched: true, guide: {
        work: {title: 'Current guide'},
        sections: [{kind: 'recommendations', items: [{track_id: 'alternate', label: 'Alternate'}]}],
      }};
    },
    guardLyricsCorrectionContext: () => {}, lyricsTrackSignature: np => np.title,
    lyricsRevision: () => 0, _lyrLocalOverrides: {}, renderTimingControls: () => {},
    translatingLyrics: new Set(), lastLyricKey: '', activeLyricIdx: -1, esc: x => x,
    syncLyricsHighlight: () => {},
  };
  vm.runInNewContext(
    read('active-guide.js') + '\n' + extract(index, 'let nowGuide =', "$('lyricsScroll').addEventListener"),
    context,
  );
  context.renderLyricsContent(zone);
  await new Promise(resolve => setImmediate(resolve));
  assert.match(calls[0][0], /now_guide.*length=181/);
  context.setNowGuideMode('guide');
  for (const id of ['lyricsScroll', 'ipadLyricsScroll']) {
    assert.equal(elements[id].hidden, true);
    assert.match(elements[id + 'Guide'].textContent, /Current guide/);
    assert.equal(elements[id + 'Toggle'].hidden, false);
  }
  function descendants(el) { return [el, ...el.children.flatMap(descendants)]; }
  descendants(elements.lyricsScrollGuide).find(el => el.textContent === 'Read guide' && el.tag === 'button').click();
  await new Promise(resolve => setImmediate(resolve));
  assert.match(elements.lyricsScrollGuide.textContent, /Comparison recording/);
  assert.deepEqual(calls[1], ['/api/music-library/active/alternate', 'Bearer browser-auth']);
  context.setNowGuideMode('lyrics');
  for (const id of ['lyricsScroll', 'ipadLyricsScroll']) {
    assert.equal(elements[id].hidden, false);
    assert.equal(elements[id].parentNode.classList.contains('showing-guide'), false);
    assert.equal(elements[id + 'Guide'].hidden, true);
    assert.match(elements[id].innerHTML, /Original lyrics/);
  }
  assert.equal(lyricControls.filter(btn => btn.name === 'translate' && !btn.hidden).length, 2);
  context.setNowGuideMode('guide');
  assert.match(elements.lyricsScrollGuide.textContent, /Current guide/);
  const pane = elements.ipadLyricsScrollGuide;
  const mounted = pane.children[0];
  pane.scrollTop = 71;
  context.ensureLyricsFallback = () => {};
  context.syncLyricsHighlight = () => assert.fail('guide mode must not scroll the lyrics');
  for (const loading of [true, false, true]) {
    zone.lyrics = {loading, lines:[]};
    context.renderLyricsContent(zone, true);
    assert.equal(pane.children[0], mounted);
    assert.equal(pane.scrollTop, 71);
    assert.equal(elements.ipadLyricsScroll.hidden, true);
    assert.match(elements.ipadLyricsScroll.innerHTML, /Original lyrics/);
  }
});

test('Display hides the kicker on a cue and suppresses failed or repeated requests by recording length', async () => {
  const kicker = {hidden: false};
  const slot = {innerHTML: ''};
  const calls = [];
  const zoneTrack = {title: 'Movement', artist: 'Ensemble', album: 'Release', length: 100};
  const context = {
    instrumentalRequest: null,
    $: id => ({instCueSlot: slot, instKicker: kicker}[id]),
    esc: v => v.replace(/</g, '&lt;'),
    authHeaders: () => ({Authorization: 'Bearer sample'}),
    fetch: async (endpoint, options) => {
      calls.push([endpoint, options.headers.Authorization]);
      if (endpoint.endsWith('100')) return {ok: false, json: () => { throw new Error('failed GET'); }};
      return {ok: true, json: async () => ({cue: 'Listen for <strings>', source_label: 'Guide'})};
    },
  };
  assert.match(display, /id="instKicker"/);
  vm.runInNewContext(extract(display, 'function instrumentalRevision(', "$('dLyrics').addEventListener"), context);
  await context.fetchInstrumentalCue(zoneTrack, 'room');
  await context.fetchInstrumentalCue(zoneTrack, 'room');
  assert.equal(calls.length, 1);
  assert.equal(kicker.hidden, false);
  await context.fetchInstrumentalCue({...zoneTrack, length: 180}, 'room');
  assert.deepEqual(calls[1], ['/api/display/instrumental_cue?title=Movement&artist=Ensemble&album=Release&length=180', 'Bearer sample']);
  assert.equal(kicker.hidden, true);
  assert.match(slot.innerHTML, /Listen for &lt;strings>/);
});

test('visible queue clicks keep their target through the last row and expire with the room', async () => {
  const requests = [], nodes = {};
  const zone = {zone_id:'one'};
  const context = {
    queueRevision:0, queueZone:'', _queueTracks:[], getZone:() => zone,
    $: id => (nodes[id] ||= {}), toast() {}, fmtTime:String, trackHeartButton:() => '', esc:String,
    api: async (path, body) => { requests.push([path, body.queue_item_id]); return {ok:true}; },
  };
  vm.runInNewContext(read('assets.js') + extract(index, 'function renderQueue(', 'function formatParas'), context);
  const playing = {title:'Opening', artist:'Group', album:'Suite', length:150};
  const repeat = {...playing, queue_item_id:0, is_current:false};
  const last = {title:'Last', queue_item_id:74};
  for (const items of [[repeat, last], [{...playing, queue_item_id:4}, repeat, last]]) {
    context.renderQueue(items, playing, 'one');
    const clicks = [...nodes.qList.innerHTML.matchAll(/class="q-item" onclick="([^"]+)"/g)];
    requests.length = 0;
    for (const [, click] of clicks) await vm.runInContext(click, context);
    assert.deepEqual(requests, [['/api/queue/play', 0], ['/api/queue/play', 74]]);
    context.renderQueue([last], playing, 'one');
    await vm.runInContext(clicks[0][1], context);
    zone.zone_id = 'two';
    await context.playQueueIdx(0, context.queueRevision);
    assert.equal(requests.length, 2);
    zone.zone_id = 'one';
  }
  context.renderQueue([], null, '');
  assert.equal(context._queueTracks.length, 0);
  assert.doesNotMatch(nodes.qList.innerHTML, /onclick/);
  assert.match(index, /if \(!cur\) \{\s*renderLyricsContent\(\{\}\);[^}]*renderQueue\(\[\], null, ""\)/);
  assert.equal(context.upcomingQueue([{...repeat, is_current:false}], repeat).length, 0);
  assert.equal(context.upcomingQueue([{...playing, length:220}], playing).length, 1);
});

test('sheet, search, recent history and both daily lists retain the native track variant and edition', async () => {
  const tracks = ['First','Last'].map((title,i) => ({
    title, play_track:(i+1)+'. '+title, album:'Album', album_artist:'Group', track_variant:'v'+i,
    release_key:'edition', image_key:'image',
  }));
  const album = {album:'Album', tracks, highlights:[...tracks].reverse()};
  const sent = [];
  const context = {
    _sheetTracks:tracks, sheetAlbumTitle:'Album', sheetAlbumArtist:'Group',
    sheetAlbumImageKey:'image', sheetReleaseKey:'edition',
    omniData:{tracks}, _recentHistoryItems:tracks, dailyData:album, dailySheetAlbum:album,
    getZone:() => ({zone_id:'one'}), playbackZoneId:() => 'one', toast() {}, saveRecentSearch() {},
    requestLibraryPlay:async (kind, body) => { sent.push(body); return {ok:true}; },
  };
  for (const [start,end] of [
    ['function playSheetTrackIdx','async function requestLibraryPlay'],
    ['async function playSheetTrack(', 'async function setSleep'],
    ['function playDailyHlIdx', 'function renderDailyCards'],
    ['async function playDailyTrack', 'async function loadLiveRadio'],
    ['async function playOmniTrackIdx','async function openOmniArtistIdx'],
    ['function replayRecentTrackIdx','function openRecentHistAlbumIdx'],
    ['async function replayRecentTrack(', 'async function replayRecent('],
  ]) vm.runInNewContext(extract(index, start, end), context);
  context.playSheetTrackIdx(1,'Play Now');
  context.playOmniTrackIdx(1,'Play Now');
  context.replayRecentTrackIdx(1);
  context.playDailyHlIdx(0,true);
  context.playDailyAllTrackIdx(1);
  assert.equal(sent.length, 5);
  for (const row of sent) {
    assert.deepEqual([row.zone_id,row.album_artist,row.album_image_key,row.album_release_key,row.track,row.track_variant],
      ['one','Group','image','edition','2. Last','v1']);
  }
});

test('the transport clock rebases on resume and on a repeated recording with a new queue id', () => {
  const context = {};
  vm.runInNewContext(read('playback-state.js'), context);
  const clock = context.createPlaybackProgress();
  const zone = {zone_id:'a',state:'paused',now_playing:{title:'Track',length:80,seek_position:24,queue_item_id:3}};
  assert.equal(clock.positionAt(zone,0,0),24);
  zone.state = 'playing';
  assert.equal(clock.positionAt(zone,1300,1300),24);
  clock.seek(zone,50,1300);
  zone.now_playing.queue_item_id = 4;
  zone.now_playing.seek_position = 0;
  assert.equal(clock.positionAt(zone,1600,1600),0);
});

function hold() {
  let resolve;
  const promise = new Promise(yes => { resolve = yes; });
  return {promise, resolve};
}

function hallFixture() {
  const context = {};
  vm.runInNewContext(read('playback-state.js'), context);
  const album = {id:'one',title:'Evening',tracks:[{title:'Start'},{title:'Last'}]};
  const opened = [], reports = [], highlights = [], requests = [];
  const options = {
    prepare: (record, i) => record.tracks[i].title,
    open: url => {
      const audio = {url, paused:true, play() { this.paused=false; }, pause() { this.paused=true; },
        removeAttribute() {}, load() {}};
      opened.push(audio);
      return audio;
    },
    remote: async (id, record, start) => { requests.push([id,record.id,start]); },
    report: text => reports.push(text), highlight: (_, i) => highlights.push(i),
  };
  const playback = context.createHallPlayback(options);
  playback.select('local');
  return {playback, options, album, opened, reports, highlights, requests, context};
}

test('superseded Hall prepare, play and status replies cannot restart an older selection', async () => {
  const {playback, options, album, opened, reports, highlights} = hallFixture();
  const prepare = hold(), remote = hold();
  options.prepare = () => prepare.promise;
  const first = playback.play(album,0);
  options.prepare = () => 'new';
  await playback.play(album,0);
  prepare.resolve('old');
  await first;
  assert.deepEqual(opened.map(media => media.url), ['new']);
  playback.select('room');
  assert.equal(opened[0].paused, true);
  options.remote = () => remote.promise;
  const pending = playback.play(album,1);
  const stamp = playback.revision();
  playback.select('local');
  await playback.play(album,0);
  remote.resolve();
  await pending;
  playback.observe(stamp, {zone_id:'room', state:'playing', now_playing:{album:'Evening',title:'Last'}});
  assert.equal(highlights.at(-1), 0);
  assert.equal(reports.at(-1), 'Start');
  assert.equal(opened.length, 2);
});

test('Hall ignores an old ended event, advances once and can replay after the finite end', async () => {
  const {playback, album, opened, highlights} = hallFixture();
  await playback.play(album,0);
  const ended = opened[0].onended;
  playback.select('local');
  assert.equal(opened[0].paused, false);
  await playback.toggle();
  assert.equal(opened[0].paused, true);
  await playback.toggle();
  assert.equal(opened[0].paused, false);
  ended();
  ended();
  await Promise.resolve();
  assert.deepEqual(opened.map(media => media.url), ['Start','Last']);
  opened[1].onended();
  assert.equal(playback.audio(), null);
  assert.equal(highlights.at(-1),-1);
  await playback.play(album,1);
  assert.equal(typeof opened[2].onended, 'function');
  playback.select('room');
  assert.equal(playback.audio(),null);
  assert.equal(opened[2].paused,true);
});

test('Hall selection follows only a confirmed remote track and clears on switchback', async () => {
  const {playback, album, requests, highlights, context} = hallFixture();
  playback.select('room');
  await playback.play(album,1);
  assert.deepEqual(requests,[['room','one',1]]);
  const zone = {zone_id:'room',state:'playing', now_playing:{title:'Last',album:'Evening'}};
  playback.observe(playback.revision(),zone);
  assert.equal(highlights.at(-1),1);
  album.tracks.push({title:'Last'});
  playback.observe(playback.revision(),zone);
  assert.equal(highlights.at(-1),-1);
  const copies = [8,9].map(queue_item_id => ({title:'Repeat',queue_item_id}));
  assert.equal(context.hallQueueIndex(copies, copies[1]),1);
  playback.select('local');
  assert.equal(highlights.at(-1),-1);
});

test('storage denial preserves preferences defaults, volume scripts and bilingual offline guidance', () => {
  const context = {L:(_,en) => en};
  for (const name of ['localStorage','sessionStorage']) {
    Object.defineProperty(context, name, {get() {throw new Error('SecurityError');}});
  }
  vm.runInNewContext(read('assets.js') + extract(index, 'function formatApiErrorDetail', 'let _authPrompted'), context);
  assert.equal(context.readPreference('room'),null);
  context.savePreference('room','one');
  assert.match(context.formatApiErrorDetail({error:'library_offline'}),/configured music library/);
  context.L = zh => zh;
  assert.match(context.formatApiErrorDetail({error:'library_offline'}),/配置的音乐库目录/);
  const hall = fs.readFileSync(path.join(root,'../hall.py'),'utf8');
  for (const source of [index, display, hall]) {
    assert.match(source,/src="\/static\/volume-controls.js"/);
    assert.match(source,/createVolumeControls\(/);
  }
  assert.doesNotMatch(index + display, /localStorage\.(getItem|setItem)/);
  assert.match(fs.readFileSync(path.join(root,'../../../MANIFEST.in'),'utf8'), /include src\/roon_companion\/static\/volume-controls\.js/);
});

test('track sheet renders composer values as escaped text and station actions carry a stable id', async () => {
  const body = {}, sent = [];
  const context = {
    $:() => body, L:(_,en) => en, esc:value => String(value).replace(/</g,'&lt;'),
    renderTrackAiBriefBox() {}, playbackZoneId:() => 'room', toast() {},
    _nativeStations:[{id:'lights_out',name:'Lights Out'}],
    api:async (path, data) => { sent.push(data); return {ok:true}; },
  };
  vm.runInNewContext(extract(index,'function renderSpecsSheetBody', 'async function loadTrailSheetData') +
    extract(index,'async function playNativeStationIdx','function setRadioMode'),context);
  context.renderSpecsSheetBody({file_specs:{composer:'Example <A>'}});
  assert.match(body.innerHTML,/Composer.*Example &lt;A>/);
  await context.playNativeStationIdx(0);
  assert.equal(sent[0].station_id,'lights_out');
});

test('Hall ignores stopped polls taken before the new Roon play was acknowledged', async () => {
  const {playback, options, album, highlights} = hallFixture();
  const remote = hold();
  options.remote = () => remote.promise;
  playback.select('room');
  const pending = playback.play(album, 1);
  const old = playback.revision();
  const stopped = {zone_id:'room', state:'stopped'};
  playback.observe(old, stopped);
  remote.resolve();
  await pending;
  playback.observe(old, stopped);
  const current = playback.revision();
  const playing = {zone_id:'room', state:'playing', now_playing:{title:'Last',album:'Evening'}};
  playback.observe(current, playing);
  assert.equal(highlights.at(-1), 1);
  playback.observe(current, stopped);
  playback.observe(current, playing);
  assert.equal(highlights.at(-1), -1);
});

test('the remote can retry a protected request in memory when tab storage throws', async () => {
  const headers = [];
  const context = {
    window:{prompt:() => 'sample'},
    fetch: async (_, options) => {
      const auth = options.headers.Authorization;
      headers.push(auth);
      return {status:auth ? 200 : 401, ok:!!auth, json:async () => ({ok:true})};
    },
  };
  Object.defineProperty(context, 'sessionStorage', {get() { throw new Error('SecurityError'); }});
  vm.runInNewContext(extract(index, 'let tabAuthToken', 'function getZone()'), context);
  assert.equal((await context.api('/api/state')).ok, true);
  assert.equal((await context.api('/api/state')).ok, true);
  assert.deepEqual(headers, [undefined, 'Bearer sample', 'Bearer sample']);
});

function liveRadioFixture(lang) {
  const nodes = {liveRadioCnt:{}, liveRadioGrid:{}, liveRadioHint:{hidden:true}};
  const posts = [], copied = [], toasts = [], prompts = [];
  const context = vm.createContext({
    $:id => nodes[id], L:(zh,en) => lang === 'zh' ? zh : en,
    getZone:() => null, playbackZoneId:() => 'room', assetUrl:value => value,
    document:{querySelectorAll:() => []},
    navigator:{clipboard:{writeText:async text => { copied.push(text); }}},
    window:{prompt:(text, value) => prompts.push([text, value])},
    toast:text => toasts.push(text),
    api:async (url, body) => {
      if (url === '/api/live_radio/current') return context.response;
      posts.push([url, body.zone_id, body.title]);
      return {ok:true};
    },
  });
  vm.runInContext(
    extract(index, 'const esc =', 'const fmtTime =') +
    extract(index, 'let _liveStations =', 'let _nativeStations =') +
    extract(index, 'function actionIconSvg(', 'function stationIcon(') +
    extract(index, 'async function loadLiveRadio(', 'function toggleNativeStations(') +
    extract(index, 'async function writeClipboardText(', 'async function refreshLib('), context);
  async function load(response) {
    context.response = response;
    await context.loadLiveRadio(false);
  }
  function click(i) {
    const handlers = nodes.liveRadioGrid.innerHTML.match(/onclick="[^"]+"/g);
    assert.equal(handlers[i], 'onclick="playLiveRadioIdx(' + i + ')"');
    return vm.runInContext(handlers[i].slice(9, -1), context);
  }
  return {nodes, posts, copied, toasts, prompts, context, load, click};
}

test('Live Radio clicks play the Roon title, the saved title or a legacy entry in the active room', async () => {
  const radio = liveRadioFixture('en');
  const title = 'Mix "A" & <B>';
  await radio.load({stations:[
    {title:'Main', roon_title:title, display_title:title, in_roon:true},
    {title:'BBC Radio 3', in_roon:true},
    {title:'Legacy'},
  ]});
  assert.match(radio.nodes.liveRadioGrid.innerHTML, /Mix &quot;A&quot; &amp; &lt;B&gt;/);
  for (let i = 0; i < 3; i++) await radio.click(i);
  assert.deepEqual(radio.posts, [title, 'BBC Radio 3', 'Legacy'].map(name =>
    ['/api/live_radio/play', 'room', name]));
  assert.deepEqual(radio.copied, []);
  assert.equal(radio.nodes.liveRadioHint.hidden, true);
});

const livePreset = {title:'Mellow Mix', url:'https://example.invalid/live?a=1&b=2', in_roon:false};

test('Live Radio highlights only the saved mix when station names overlap', async () => {
  const radio = liveRadioFixture('en');
  const playing = [];
  const stations = [
    {title:'Radio Paradise', in_roon:true},
    {title:'Main', roon_title:'Main Mix · Radio Paradise', brand:'RADIO PARADISE', in_roon:true},
    {title:'Mellow', brand:'RADIO PARADISE', in_roon:false},
  ];
  radio.context.getZone = () => ({now_playing:{artist:'Main Mix · Radio Paradise'}});
  radio.context.document.querySelectorAll = () => stations.map((_, i) => ({
    getAttribute:() => String(i), classList:{toggle:(name, on) => { if (on) playing.push(i); }},
  }));
  await radio.load({stations, ready_count:2});
  assert.deepEqual(playing, [1]);
});

for (const lang of ['en', 'zh']) {
  test('Live Radio copies unadded presets and hides the first-use hint on refresh (' + lang + ')', async () => {
    const radio = liveRadioFixture(lang);
    const hint = radio.nodes.liveRadioHint;
    await radio.load({ready_count:0, stations:[livePreset]});
    assert.equal(hint.hidden, false);
    assert.match(hint.textContent, /My Live Radio/);
    assert.match(hint.textContent, lang === 'zh' ? /复制/ : /copy/);
    assert.match(radio.nodes.liveRadioGrid.innerHTML, /radio-st-card unadded/);
    assert.match(radio.nodes.liveRadioGrid.innerHTML, lang === 'zh' ? /待添加/ : /Add in Roon/);
    await radio.click(0);
    assert.deepEqual(radio.posts, []);
    assert.deepEqual(radio.copied, [livePreset.url]);
    assert.deepEqual(radio.prompts, []);
    const message = radio.toasts[0];
    assert.ok(message.includes(livePreset.title) && message.includes(livePreset.url));
    assert.match(message, /My Live Radio → \+ Add station/);
    assert.match(message, lang === 'zh' ? /已复制.*刷新/s : /Copied.*Refresh/s);
    await radio.load({ready_count:1, stations:[{title:'BBC Radio 3', in_roon:true}, livePreset]});
    assert.equal(hint.hidden, true);
    await radio.load({ready_count:0, stations:[]});
    assert.equal(hint.hidden, true);
  });
}

test('Live Radio uses a temporary selection without Clipboard API and offers manual copy on denial', async () => {
  const radio = liveRadioFixture('en');
  const doc = radio.context.document;
  let field;
  doc.createElement = () => ({style:{}, select() {}, setSelectionRange() {}});
  doc.body = {
    appendChild:el => { field = el; },
    removeChild:el => { assert.equal(field, el); field = null; },
  };
  const commands = [];
  doc.execCommand = name => { commands.push([name, field.value]); return true; };
  delete radio.context.navigator.clipboard;
  await radio.load({ready_count:0, stations:[livePreset]});
  await radio.click(0);
  assert.deepEqual(commands, [['copy', livePreset.url]]);
  assert.equal(field, null);
  assert.match(radio.toasts[0], /Copied/);
  radio.context.navigator.clipboard = {writeText:async () => { throw new Error('denied'); }};
  doc.execCommand = () => false;
  await radio.click(0);
  assert.equal(field, null);
  assert.equal(radio.prompts[0][1], livePreset.url);
  assert.match(radio.toasts[1], /manually/);
  assert.ok(radio.toasts[1].includes(livePreset.url));
  assert.deepEqual(radio.posts, []);
});
