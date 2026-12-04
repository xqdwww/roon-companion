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
  return track ? JSON.stringify([zone.zone_id, track.title, track.artist, track.album, track.length]) : '';
}

function createPlaybackProgress() {
  var key = '';
  var position = 0;
  var at = 0;
  var pending = null;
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
    if (key !== nextKey || !playing || Math.abs(error) >= 2.2) {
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
