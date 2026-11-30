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
