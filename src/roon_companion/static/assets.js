/* Local media requests can carry the token entered in this browser tab. */
function assetUrl(value) {
  if (!value) return value;
  var token = getAuthToken();
  if (!token) return value;
  try {
    var url = new URL(value, window.location.href);
    if (url.origin === window.location.origin &&
        (/^\/api\/(cover|art|daily_album\/cover|booklet)\//.test(url.pathname) || url.pathname === '/api/qr')) {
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
  if (head.is_current === true) return items.slice(1);
  if (head.queue_item_id != null && playing.queue_item_id != null) {
    return String(head.queue_item_id) === String(playing.queue_item_id) ? items.slice(1) : items;
  }
  var fields = ['title', 'artist', 'album'];
  var sameRecording = head.title && fields.every(function(field) {
    return String(head[field] || '').trim() === String(playing[field] || '').trim();
  });
  return sameRecording ? items.slice(1) : items;
}
