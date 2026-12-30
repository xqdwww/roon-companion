/* Local media requests can carry the token entered in this browser tab. */
function assetUrl(value) {
  if (!value) return value;
  var token = getAuthToken();
  if (!token) return value;
  try {
    var url = new URL(value, window.location.href);
    if (url.origin === window.location.origin &&
        (/^\/api\/(cover|art|daily_album\/cover|booklet)\//.test(url.pathname) || url.pathname === '/api/qr' || url.pathname === '/api/track_cover')) {
      url.searchParams.set('token', token);
      return url.pathname + url.search + url.hash;
    }
  } catch (e) { return value; }
  return value;
}

function upcomingQueue(queue, playing) {
  var items = Array.isArray(queue) ? queue : [];
  var head = items[0];
  if (!head || !playing) return items;
  if (head.queue_item_id != null && playing.queue_item_id != null) {
    return String(head.queue_item_id) === String(playing.queue_item_id) ? items.slice(1) : items;
  }
  if (head.is_current === true) return items.slice(1);
  if (head.is_current === false) return items;
  if ((head.length && playing.length && head.length !== playing.length) ||
      (head.image_key && playing.image_key && head.image_key !== playing.image_key)) return items;
  var fields = ['title', 'artist', 'album'];
  var sameRecording = head.title && fields.every(function(field) {
    return String(head[field] || '').trim() === String(playing[field] || '').trim();
  });
  return sameRecording ? items.slice(1) : items;
}

// Safari can throw while resolving the storage object itself.
function readPreference(key) {
  try { return localStorage.getItem(key); } catch (error) { return null; }
}
function savePreference(key, value) {
  try { localStorage.setItem(key, value); } catch (error) {}
}

function isSinglesAlbum(album) {
  return ['单曲','單曲','杂锦单曲','雜錦單曲','Singles'].indexOf(album) !== -1;
}

function coverUrlForTrack(track, size) {
  if (!track) return '';
  var album = String(track.album || '').trim();
  var fallback = track.image_key || '';
  if (track.title && isSinglesAlbum(album)) {
    return assetUrl('/api/track_cover?album=' + encodeURIComponent(album) +
      '&title=' + encodeURIComponent(track.title) + '&artist=' + encodeURIComponent(track.artist || '') +
      '&fallback_key=' + encodeURIComponent(fallback) + '&size=' + size);
  }
  return fallback ? assetUrl('/api/cover/' + encodeURIComponent(fallback) + '?size=' + size) : '';
}
