(function () {
  'use strict';
  var zones = document.getElementById('zones');
  var status = document.getElementById('status');
  var accessBox = document.getElementById('accessBox');
  var tokenInput = document.getElementById('accessToken');
  var token = sessionStorage.getItem('roonCompanionToken') || '';
  var selected = sessionStorage.getItem('roonCompanionZone') || '';
  var artCache = {};
  function request(path, options) {
    options = options || {};
    options.headers = Object.assign({'Authorization': 'Bearer ' + token}, options.headers || {});
    return fetch(path, options).then(function (response) {
      if (response.status === 401) { accessBox.hidden = false; throw new Error('请输入访问令牌'); }
      if (!response.ok) { throw new Error('请求失败（' + response.status + '）'); }
      return response.json();
    });
  }
  function element(tag, className, value) {
    var node = document.createElement(tag);
    if (className) node.className = className;
    if (value !== undefined) node.textContent = value;
    return node;
  }
  function send(zoneId, action) {
    return request('/api/control', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({zone_id:zoneId,action:action})}).then(refresh).catch(function (err) {status.textContent=err.message;});
  }
  function renderZone(zone) {
    var card = element('article', 'zone');
    card.appendChild(element('div', 'name', zone.name || '未命名音区'));
    var art = element('img', 'art');
    art.alt = '';
    if (zone.image_key) {
      if (artCache[zone.image_key]) art.src = artCache[zone.image_key];
      else fetch('/api/art/' + encodeURIComponent(zone.image_key), {headers:{Authorization:'Bearer '+token}})
        .then(function(response){if(!response.ok) throw new Error('art');return response.blob();})
        .then(function(blob){artCache[zone.image_key]=URL.createObjectURL(blob);art.src=artCache[zone.image_key];})
        .catch(function(){});
    }
    card.appendChild(art);
    card.appendChild(element('h2', '', zone.title || '未播放'));
    card.appendChild(element('p', '', zone.artist || ''));
    card.appendChild(element('p', '', zone.album || ''));
    var buttons = element('div', 'controls');
    [['previous','⏮'],['playpause',zone.state === 'playing' ? '⏸' : '▶'],['next','⏭']].forEach(function (entry) {
      var button = element('button', '', entry[1]);
      button.type = 'button'; button.setAttribute('aria-label', entry[0]);
      button.addEventListener('click', function () { send(zone.id, entry[0]); });
      buttons.appendChild(button);
    });
    card.appendChild(buttons);
    if (zone.outputs && zone.outputs.length) {
      var output = zone.outputs[0];
      if (output.volume !== null && output.volume !== undefined) {
        var label = element('label', 'meta', '音量 · ' + (output.name || zone.name));
        var slider = element('input', 'volume');
        slider.type='range';slider.min='0';slider.max='100';slider.value=String(output.volume);slider.setAttribute('aria-label','音量');
        slider.addEventListener('change', function () {
          request('/api/volume', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({output_id:output.id,percent:Number(slider.value)})}).catch(function (err) {status.textContent=err.message;refresh();});
        });
        label.appendChild(slider); card.appendChild(label);
      }
    }
    card.addEventListener('click', function () { selected=zone.id;sessionStorage.setItem('roonCompanionZone', selected); });
    return card;
  }
  function refresh() {
    return request('/api/state').then(function (data) {
      status.textContent = data.connected ? (data.zones.length ? '' : 'Roon 已连接，暂无音区') : (data.message || '尚未连接 Roon');
      while (zones.firstChild) zones.removeChild(zones.firstChild);
      (data.zones || []).forEach(function (zone) { zones.appendChild(renderZone(zone)); });
      document.getElementById('hallLink').hidden = !data.hall_enabled;
      if (selected) sessionStorage.setItem('roonCompanionZone', selected);
    }).catch(function (err) {status.textContent=err.message;});
  }
  document.getElementById('saveToken').addEventListener('click', function () {
    token=tokenInput.value.trim();sessionStorage.setItem('roonCompanionToken',token);accessBox.hidden=true;refresh();
  });
  refresh();setInterval(refresh,3000);
}());
