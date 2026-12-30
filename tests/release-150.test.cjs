const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const read = file => fs.readFileSync(path.join(__dirname, '../src/roon_companion/static', file), 'utf8');
const page = read('index.html');
const assets = read('assets.js');
const display = read('display.html');

function source(start, end) {
  const a = page.indexOf(start), b = page.indexOf(end, a);
  assert.ok(a >= 0 && b > a, start);
  return page.slice(a, b);
}
function fixture() {
  const nodes = {}, calls = [], toasts = [];
  function node() {
    const classes = new Set();
    return {
      style:{}, children:[], textContent:'', scrollTop:0,
      classList:{contains:v => classes.has(v), add:v => classes.add(v),
        remove:v => classes.delete(v), toggle:(v,b) => b ? classes.add(v) : classes.delete(v)},
      setAttribute(k,v) { this[k] = v; }, appendChild(c) { this.children.push(c); }, focus() {}
    };
  }
  const zone = {zone_id:'one', now_playing:{title:'Dawn', artist:'A', album:'Sky', length:90, image_key:'art'}};
  const context = {
    URL, window:{location:new URL('https://example.test/')}, getAuthToken:() => 'sample',
    document:{createElement:node}, $:id => (nodes[id] ||= node()),
    queueRevision:0, queueZone:'', _queueTracks:[], getZone:() => zone,
    L:zh => zh, actionIconSvg:() => '', fmtTime:String, trackHeartButton:() => '', esc:s => String(s).replace(/</g,'&lt;'),
    toast:msg => toasts.push(msg), _isRadioStationLabel:() => false,
    api:async (url,data) => { calls.push([url,data]); return {ok:true}; }
  };
  vm.createContext(context);
  vm.runInContext(assets, context);
  return {c:context,zone,calls,toasts,nodes};
}

test('single art preserves selectors, size and same-origin credentials on both screens', () => {
  const {c} = fixture();
  const row = {album:'杂锦单曲', title:'1. A & B', artist:'C + D', image_key:'k'};
  const url = new URL(c.coverUrlForTrack(row, 180), c.window.location);
  assert.equal(url.pathname, '/api/track_cover');
  assert.deepEqual(Array.from(url.searchParams).reduce((obj,[k,v]) => ({...obj,[k]:v}), {}), {
    album:row.album,title:row.title,artist:row.artist,fallback_key:'k',size:'180',token:'sample'
  });
  assert.equal(c.coverUrlForTrack({...row, album:'Album'}, 120), '/api/cover/k?size=120&token=sample');
  assert.equal(c.assetUrl('https://elsewhere.test/api/track_cover'), 'https://elsewhere.test/api/track_cover');
  assert.equal(c.assetUrl('/api/track_cover_extra'), '/api/track_cover_extra');
  assert.doesNotMatch(page, /<img[^>]*src="\/api\/qr/);
  assert.match(page, /qrImg'\).src = assetUrl\(/);
  for (const html of [page,display]) assert.match(html,/coverUrlForTrack\(np,/);
});

test('Listen Later retains an idle entry, separate groups and reversible changes across track switches', async () => {
  const {c,zone,nodes,calls} = fixture();
  vm.runInContext(source('var _wantlistItems', 'function renderNeProvBar'),c);
  let finish;
  c.api = async (url,data,method) => {
    if (!method && !data) return new Promise(resolve => { finish = resolve; });
    calls.push([url,data,method]);
    if (method === 'DELETE') return {ok:true,items:[]};
    const item = {...data,id:7};
    return {ok:true,item,items:[item]};
  };
  const old = c.loadWantlist();
  await c.toggleNowWantlist();
  assert.equal(calls[0][1].track_title, 'Dawn');
  assert.equal(calls[0][1].image_key, 'art');
  assert.equal(nodes.btnWantList.textContent, '稍后听 1 ›');
  await c.toggleNowWantlist();
  assert.equal(calls[1][0], '/api/wantlist/7');
  finish({items:[{title:'Stale'}]});
  await old;
  assert.equal(c._wantlistItems.length,0);
  zone.now_playing = null;
  nodes.toast.children[1].onclick();
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(calls[2][1].title,'Sky');
  assert.ok(nodes.npActions.classList.contains('idle'));
  assert.equal(nodes.btnWantNow.disabled,true);
  c._wantlistItems = [{title:'<external>',local_match:{matched:false}},
    {title:'Library',local_match:{matched:true,ambiguous:true}}];
  c.renderWantlist();
  const html = nodes.wantRows.innerHTML;
  assert.match(html,/本地可听 1.*playWantlistIdx\(1\).*待查找 1.*&lt;external>/);
  assert.doesNotMatch(html,/<external>|playWantlistIdx\(0\)/);
  assert.doesNotMatch(page,/mineWantBtn|三层收藏|音乐厅稍后听|待查清单/);
  assert.match(page,/id="layeredFavCard"[\s\S]*id="mineWantList"[\s\S]*id="mineWantSummary"[\s\S]*id="layeredFavBody"/);
  assert.match(source('function switchTab(', '/* --- WebSocket'), /mine.*loadWantlist/);
  assert.match(source("document.addEventListener('visibilitychange'", 'function actionIconSvg'), /loadWantlist/);
});

test('precise Listen Later playback, ambiguous picker and no blind play', async () => {
  const {c,calls} = fixture();
  vm.runInContext(source('var _wantlistItems', 'function renderNeProvBar'), c);
  const release = {matched:true,title:'A',subtitle:'B',image_key:'C',release_key:'rk'};
  c._wantlistItems = [
    {kind:'album',local_match:release},
    {kind:'song',local_match:{...release,play_track:'2. Tune',track_variant:'tv',track_artist:'Guest'}},
    {kind:'album',local_match:{matched:true,ambiguous:true,versions:[release]}},
    {kind:'song',local_match:{matched:false,status:'unverified'}}
  ];
  c.requestLibraryPlay = c.api;
  c.openAlbumSheet = (a, versions) => calls.push(['picker', versions]);
  for (let i=0;i<4;i++) await c.playWantlistIdx(i);
  assert.deepEqual(calls.map(x => x[0]),['album','track','picker']);
  assert.equal(calls[1][1].album_release_key,'rk');
  assert.equal(calls[1][1].track_variant,'tv');
  assert.equal(calls[1][1].track,'2. Tune');
  assert.equal(calls[2][1][0],release);
});

test('queue tap order, deselection, expiry and switch-back ignore stale completions', async () => {
  const {c,zone,calls,toasts} = fixture();
  vm.runInContext(source('function renderQueue(', 'function formatParas'), c);
  let finish;
  c.api = (url,body) => { calls.push([url,body]); return new Promise(resolve => { finish = resolve; }); };
  const rows = Array.from({length:22},(_,i) => ({queue_item_id:i+1,title:String(i)}));
  const render = () => c.renderQueue(rows,null,zone.zone_id,'current');
  render();
  c.toggleQueuePicking();
  assert.ok(c.$('qList').classList.contains('open'));
  const pick = i => c.pickQueueIdx(i,c.queueRevision);
  [2,0,1,0,0].forEach(pick);
  assert.deepEqual([...c.queuePick.selected],[3,2,1]);
  c.renderQueue(rows.slice(1),null,'one','current');
  assert.deepEqual([...c.queuePick.selected],[3,2]);
  const pending = c.submitQueueNext();
  assert.equal(calls[0][0],'/api/queue/add_next');
  assert.deepEqual([...calls[0][1].queue_item_ids],[3,2]);
  assert.equal(calls[0][1].queue_session,'current');
  zone.zone_id='two'; render();
  zone.zone_id='one'; render();
  finish({ok:true,added_ids:[2,3]});
  await pending;
  assert.equal(c.queuePick.added.length,0);
  assert.equal(toasts.length,0);
  const single = pick(2);
  assert.equal(calls[1][1].queue_item_id,3);
  finish({ok:true,added_ids:[3]});
  await single;
  assert.deepEqual([...c.queuePick.added],[3]);
  c.toggleQueuePicking();
  rows.forEach((_,i) => pick(i));
  assert.equal(c.queuePick.selected.length,20);
  const next = c.submitQueueNext();
  finish({ok:false,added_ids:[]});
  await next;
  assert.equal(c.queuePick.selected.length,20);
  assert.equal(c.queuePick.busy,false);
});

test('DJ preview, explicit save and exact playback use separate endpoints', async () => {
  const {c,calls,nodes} = fixture();
  vm.runInContext(source('var djSerial', 'function quickDJ'), c);
  c.$('djInput').value='Jazz';
  c.api = async (url, data) => {
    calls.push([url,data]);
    return {ok:true,kind:'mix',items:[{id:'one',type:'track',title:'<Jazz>'}]};
  };
  c.closeDjModal = () => {};
  c.window.prompt = () => 'Test';
  await c.sendDJ();
  assert.equal(calls.length,1);
  assert.match(nodes.djResult.innerHTML,/&lt;Jazz>/);
  await c.playDj();
  await c.saveDj();
  assert.deepEqual(calls.map(row => row[0]),['/api/dj/resolve','/api/dj/play','/api/dj/save']);
  assert.deepEqual([...calls[2][1].ids],['one']);
  assert.equal(calls[1][1].zone_id,'one');
});

test('layout and lyric signatures include long titles and changes beyond line one', () => {
  assert.match(page,/\.album-open-name \{ width: 100%; min-width: 0/);
  assert.match(page,/\.recent-grid \{[^}]*minmax\(0, 1fr\)/);
  assert.match(display,/\.meta-title, [^}]*overflow-wrap:break-word/);
  assert.match(page,/translatingLyrics.has\(sig\), hasAny && lyr.lines/);
  assert.match(display,/transCount, firstTrans, hasLines && lyr.lines/);
  assert.doesNotMatch(page,/onclick="[^"]*JSON\.stringify/);
});


test('two singles in the same folder have independent bookmarks', async () => {
  const {c,zone} = fixture();
  vm.runInContext(source('var _wantlistItems','function renderNeProvBar'),c);
  const np = zone.now_playing;
  Object.assign(np,{album:'单曲', album_artist:'Various',album_image_key:'parent',release_key:'rk'});
  c.api = async (url,item) => ({ok:true,item:{...item,id:9},items:[item]});
  await c.toggleNowWantlist();
  const row = c.findNowPlayingWantItem(np);
  assert.equal(row.kind,'song');
  assert.equal(row.image_key,'parent');
  assert.equal(row.title,'Dawn');
  assert.equal(c.findNowPlayingWantItem({...np,title:'Dusk'}),null);
  assert.equal(c.findNowPlayingWantItem({...np,artist:'B'}),null);
  assert.equal(c.findNowPlayingWantItem({...np,release_key:'rk2'}),null);
});
