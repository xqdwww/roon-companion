/* Shared by the remote and display. Keep compatible with ES2018 browsers. */
function createPlaybackStateOrder() {
  var boot = '';
  var sequence = -Infinity;
  var lastWebSocketAt = -Infinity;
  var retired = new Set();
  return function accept(snapshot, source, requestedAt, now) {
    if (!snapshot) return '';
    var nextBoot = String(snapshot.server_boot_id || '');
    var restart = Boolean(boot && nextBoot && boot !== nextBoot);
    var stalePoll = source === 'http' && lastWebSocketAt >= requestedAt;
    if (restart) {
      if (retired.has(nextBoot) || stalePoll) return '';
      retired.add(boot);
      sequence = -Infinity;
      lastWebSocketAt = -Infinity;
    }
    if (nextBoot) boot = nextBoot;
    var nextSeq = snapshot.state_seq == null ? NaN : Number(snapshot.state_seq);
    if (Number.isFinite(nextSeq)) {
      if (nextSeq <= sequence) return '';
      sequence = nextSeq;
    } else if (stalePoll) {
      return '';
    }
    if (source === 'ws') lastWebSocketAt = now;
    return restart ? 'restart' : 'accepted';
  };
}

function playbackTrackKey(zone) {
  var track = zone && zone.now_playing;
  return track ? JSON.stringify([zone.zone_id, track.title, track.artist, track.album, track.length, track.queue_item_id]) : '';
}

function createPlaybackProgress() {
  var key = '';
  var position = 0;
  var at = 0;
  var pending = null;
  var wasPlaying = false;
  function reset() {
    key = '';
    position = 0;
    at = 0;
    pending = null;
  }
  function seek(zone, target, now) {
    pending = {key: playbackTrackKey(zone), target: target, at: now};
    return pending;
  }
  function fail(ticket) {
    if (pending !== ticket) return;
    reset();
  }
  function positionAt(zone, receivedAt, now) {
    var track = zone && zone.now_playing;
    var nextKey = playbackTrackKey(zone);
    if (!track || !track.length) {
      reset();
      return 0;
    }
    function clamp(value) {
      return Math.max(0, Math.min(track.length, value));
    }
    var playing = zone.state === 'playing';
    var resumed = playing && !wasPlaying;
    wasPlaying = playing;
    var elapsed = playing ? Math.max(0, (now - receivedAt) / 1000) : 0;
    var raw = clamp((Number(track.seek_position) || 0) + elapsed);
    if (pending) {
      var age = Math.max(0, (now - pending.at) / 1000);
      var held = clamp(pending.target + (playing ? age : 0));
      if (nextKey !== pending.key || age > 4 || (receivedAt >= pending.at && Math.abs(raw - held) <= 1.5)) {
        pending = null;
      } else {
        key = nextKey;
        at = now;
        position = held;
        return position;
      }
    }
    var dt = Math.max(0, (now - at) / 1000);
    var error = raw - (position + dt);
    if (key !== nextKey || !playing || resumed || Math.abs(error) >= 2.2) {
      position = raw;
    } else {
      // Quantized Core ticks can lag the clock slightly. Ease back to them without moving backwards.
      position = clamp(position + dt * Math.max(0, 1 + error / 1.5));
    }
    key = nextKey;
    at = now;
    return position;
  }
  return {reset: reset, seek: seek, fail: fail, positionAt: positionAt};
}

// A queue row is confirmed only by a unique recording or a transport ID.
function hallQueueIndex(tracks, now) {
  if (!now || !now.title) return -1;
  var hit = -1;
  for (var i = 0; i < tracks.length; i++) {
    var row = tracks[i];
    if (row.queue_item_id != null && now.queue_item_id != null) {
      if (row.queue_item_id !== now.queue_item_id) continue;
    } else {
      if (row.title !== now.title || (row.album && row.album !== now.album) ||
          (row.artist && now.artist && row.artist !== now.artist)) continue;
      var seconds = row.duration_seconds || row.length;
      if (seconds && now.length && Math.abs(seconds - now.length) > 2) continue;
    }
    if (hit !== -1) return -1;
    hit = i;
  }
  return hit;
}

function createHallPlayback(options) {
  var target = '';
  var active = null;
  var media = null;
  var revision = 0;

  function clear() {
    revision++;
    active = null;
    if (media) {
      media.onended = media.onerror = null;
      media.pause();
      media.removeAttribute('src');
      media.load();
      media = null;
    }
    options.highlight(null, -1);
  }
  function select(next) {
    if (next === target) return;
    clear();
    target = next;
  }
  function failed(ticket) {
    if (revision !== ticket) return;
    clear();
    options.report('播放未启动，请检查所选输出和录音。');
  }
  async function play(album, index) {
    clear();
    var ticket = revision;
    try {
      if (target !== 'local') {
        await options.remote(target, album, index);
        if (revision !== ticket) return;
        // Status requests sent before this acknowledgement describe the preceding queue.
        revision++;
        active = album;
        options.report('已请求播放。');
        return;
      }
      var position = index == null ? 0 : index;
      var source = options.prepare(album, position);
      if (source && typeof source.then === 'function') source = await source;
      if (revision !== ticket) return;
      var audio = media = options.open(source);
      audio.onerror = function () { failed(ticket); };
      audio.onended = function () {
        if (revision !== ticket || media !== audio) return;
        if (position + 1 < album.tracks.length) {
          play(album, position + 1);
        } else {
          clear();
          options.report('播放结束。');
        }
      };
      await audio.play();
      if (revision === ticket && !audio.paused) {
        options.highlight(album, position);
        options.report(album.tracks[position].title);
      }
    } catch (error) { failed(ticket); }
  }
  async function toggle() {
    var ticket = revision;
    if (!media) return;
    if (!media.paused) return media.pause();
    try { await media.play(); } catch (error) { failed(ticket); }
  }
  function observe(ticket, zone) {
    if (ticket !== revision || target === 'local' || !active) return;
    if (!zone || zone.zone_id !== target || zone.state === 'stopped') {
      clear();
      return;
    }
    var now = zone.now_playing;
    var index = now && now.album === active.title ? hallQueueIndex(active.tracks, now) : -1;
    options.highlight(active, index);
  }
  return {select: select, play: play, clear: clear, toggle: toggle, observe: observe,
    revision: function () { return revision; }, audio: function () { return media; }};
}
