(function () {
  'use strict';
  var token = sessionStorage.getItem('roonCompanionToken') || '';
  function refresh() {
    fetch('/api/state', {headers:{Authorization:'Bearer '+token}}).then(function (response) {
      if (!response.ok) throw new Error('请在主控页输入访问令牌');
      return response.json();
    }).then(function (data) {
      var wanted = sessionStorage.getItem('roonCompanionZone');
      var zone = (data.zones || []).filter(function (item) {return item.id === wanted;})[0] || (data.zones || [])[0];
      document.getElementById('title').textContent=zone ? (zone.title || '等待播放') : '等待播放';
      document.getElementById('artist').textContent=zone ? (zone.artist || '') : '';
      document.getElementById('album').textContent=zone ? (zone.album || '') : '';
      document.getElementById('status').textContent=data.connected ? '' : (data.message || '尚未连接 Roon');
      document.getElementById('record').classList.toggle('playing',!!zone && zone.state === 'playing');
    }).catch(function (error) {document.getElementById('status').textContent=error.message;});
  }
  document.getElementById('brightness').addEventListener('click',function(){document.body.classList.toggle('dim');});
  document.getElementById('size').addEventListener('click',function(){document.body.classList.toggle('large');});
  refresh();setInterval(refresh,3000);
}());
