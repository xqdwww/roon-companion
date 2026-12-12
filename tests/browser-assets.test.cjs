const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const test = require('node:test');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../src/roon_companion/static/assets.js'), 'utf8');
const volumeSource = fs.readFileSync(path.join(__dirname, '../src/roon_companion/static/volume-controls.js'), 'utf8');
const origin = 'http://localhost:8899';
function withToken(token) {
  const context = {URL, window: {location: new URL(origin)}, getAuthToken: () => token};
  return vm.runInNewContext(source + '\nassetUrl', context);
}

test('links to local artwork keep the requested size and tab token', () => {
  const asset = withToken('sample');
  for (const pathname of ['/api/cover/demo', '/api/daily_album/cover/demo', '/api/art/demo']) {
    const url = new URL(asset(pathname + '?size=100'), origin);
    assert.equal(url.pathname, pathname);
    assert.equal(url.searchParams.get('size'), '100');
    assert.deepEqual(url.searchParams.getAll('token'), ['sample']);
    assert.equal(asset(url.href), url.pathname + url.search);
  }
});

test('ordinary links, external artwork and unpaired previews keep their original URLs', () => {
  const asset = withToken('sample');
  for (const link of ['https://example.org/cover.jpg', '//example.org/api/cover/demo', '/display', '']) {
    assert.equal(asset(link), link);
  }
  assert.equal(withToken('')('/api/cover/demo?size=80'), '/api/cover/demo?size=80');
});

test('active guide is referenced, included in packaging and parses as ES2018', () => {
  const root = path.join(__dirname, '..');
  const asset = fs.readFileSync(path.join(root, 'src/roon_companion/static/active-guide.js'), 'utf8');
  const manifest = fs.readFileSync(path.join(root, 'MANIFEST.in'), 'utf8');
  const project = fs.readFileSync(path.join(root, 'pyproject.toml'), 'utf8');
  const page = fs.readFileSync(path.join(root, 'src/roon_companion/static/index.html'), 'utf8');
  assert.match(manifest, /include src\/roon_companion\/static\/active-guide\.js/);
  assert.match(project, /roon_companion = \["static\/\*"\]/);
  assert.match(page, /src="\/static\/active-guide\.js"/);
  assert.doesNotMatch(asset, /\.\s*(replaceAll|flat|at|replaceChildren)\s*\(|Object\.fromEntries/);
  const run = require('node:child_process').spawnSync(process.execPath, ['--expose-internals', '-e',
    'require("internal/deps/acorn/acorn/dist/acorn").parse(require("fs").readFileSync(0, "utf8"), {ecmaVersion: 2018})',
  ], {input: asset, encoding: 'utf8'});
  assert.equal(run.status, 0, run.stderr);
});

class FakeRange {
  constructor() {
    this.listeners = Object.create(null);
    this.listenerOptions = Object.create(null);
    this.min = '0';
    this.max = '100';
    this.step = '1';
    this.value = '0';
    this.disabled = false;
    this.rect = {left: 0, width: 100};
  }

  addEventListener(type, listener, options) {
    (this.listeners[type] || (this.listeners[type] = [])).push(listener);
    this.listenerOptions[type] = options;
  }

  dispatch(type, details) {
    const event = Object.assign({
      type,
      preventDefault() { this.defaultPrevented = true; },
    }, details || {});
    for (const listener of (this.listeners[type] || [])) listener(event);
    return event;
  }

  getBoundingClientRect() {
    return this.rect;
  }
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => { resolve = res; reject = rej; });
  return {promise, resolve, reject};
}

function makeVolumeController(send, extra) {
  const slider = new FakeRange();
  const paints = [];
  const errors = [];
  const context = {window: {}, setTimeout, clearTimeout, Promise};
  vm.runInNewContext(volumeSource, context);
  const create = context.createVolumeControls || context.window.createVolumeControls;
  assert.equal(typeof create, 'function');
  const controller = create(Object.assign({
    slider,
    paint(value, output) { paints.push({value, output}); },
    send,
    onError(error) { errors.push(error); },
  }, extra || {}));
  return {controller, slider, paints, errors};
}

function output(outputId, volume, overrides) {
  return Object.assign({
    output_id: outputId,
    volume,
    min: 0,
    max: 100,
    step: 5,
    max_guard: 80,
    is_muted: false,
  }, overrides || {});
}

async function flushPromises() {
  await Promise.resolve();
  await Promise.resolve();
}

test('volume controls quantize, accumulate taps, serialize sends and ignore stale polling', async () => {
  const requests = [];
  const first = deferred();
  const second = deferred();
  const result = makeVolumeController((id, value) => {
    requests.push({id, value});
    return requests.length === 1 ? first.promise : second.promise;
  }, {confirmTimeout: 1000});
  const {controller, slider, paints} = result;

  controller.sync(output('one', 10));
  assert.equal(slider.disabled, false);
  assert.equal(slider.max, '80');
  assert.equal(slider.value, '10');
  controller.step(7);
  controller.step(10);
  assert.deepEqual(requests, [{id: 'one', value: 15}]);
  assert.equal(paints.at(-1).value, 25);

  first.resolve({ok: true, volume: 15});
  await flushPromises();
  assert.deepEqual(requests, [{id: 'one', value: 15}, {id: 'one', value: 25}]);
  second.resolve({ok: true, volume: 25});
  await flushPromises();

  controller.sync(output('one', 10));
  assert.equal(slider.value, '25');
  controller.sync(output('one', 25));
  assert.equal(slider.value, '25');
  controller.step(5);
  assert.deepEqual(requests, [{id: 'one', value: 15}, {id: 'one', value: 25}, {id: 'one', value: 30}]);
});

test('switching outputs drops queued work and stale responses, including an id switch-back', async () => {
  const first = deferred();
  const requests = [];
  const result = makeVolumeController((id, value) => {
    requests.push({id, value});
    return requests.length === 1 ? first.promise : Promise.resolve({ok: true, volume: value});
  });
  const {controller, slider, paints} = result;

  controller.sync(output('one', 10));
  controller.step(5);
  controller.sync(output('two', 40));
  controller.sync(output('one', 70));
  assert.equal(slider.value, '70');
  first.resolve({ok: true, volume: 15});
  await flushPromises();
  assert.equal(slider.value, '70');
  assert.equal(paints.at(-1).value, 70);

  controller.step(5);
  assert.deepEqual(requests, [{id: 'one', value: 15}, {id: 'one', value: 75}]);
});

test('touch dragging is single-finger, non-passive and sends the final position', async () => {
  const requests = [];
  const result = makeVolumeController((id, value) => {
    requests.push({id, value});
    return Promise.resolve({ok: true, volume: value});
  });
  const {controller, slider} = result;
  controller.sync(output('touch', 0, {step: 1, max_guard: 100}));
  assert.equal(slider.listenerOptions.touchmove.passive, false);
  assert.equal(slider.listenerOptions.touchend.passive, false);

  slider.dispatch('touchstart', {touches: [{identifier: 4, clientX: 0}]});
  const move = slider.dispatch('touchmove', {
    touches: [{identifier: 4, clientX: 50}],
  });
  assert.equal(move.defaultPrevented, true);
  slider.dispatch('touchend', {
    touches: [],
    changedTouches: [{identifier: 4, clientX: 80}],
  });
  await flushPromises();
  assert.deepEqual(requests, [{id: 'touch', value: 50}, {id: 'touch', value: 80}]);

  slider.dispatch('touchstart', {
    touches: [{identifier: 5, clientX: 0}, {identifier: 6, clientX: 100}],
  });
  slider.dispatch('touchmove', {
    touches: [{identifier: 5, clientX: 90}, {identifier: 6, clientX: 100}],
  });
  assert.equal(requests.length, 2);
});

test('native input/change and rejected requests remain recoverable', async () => {
  const requests = [];
  let rejectNext = true;
  const errors = [];
  const result = makeVolumeController((id, value) => {
    requests.push({id, value});
    if (rejectNext) {
      rejectNext = false;
      return Promise.reject(new Error('temporary failure'));
    }
    return Promise.resolve({ok: true, volume: value});
  }, {onError(error) { errors.push(error); }});
  const {controller, slider} = result;
  controller.sync(output('keyboard', 20));
  slider.value = '33';
  slider.dispatch('input');
  slider.dispatch('change');
  await flushPromises();
  assert.deepEqual(requests, [{id: 'keyboard', value: 35}]);
  assert.equal(errors.length, 1);
  assert.equal(slider.value, '20');

  controller.step(15);
  await flushPromises();
  assert.deepEqual(requests, [{id: 'keyboard', value: 35}, {id: 'keyboard', value: 35}]);
  assert.equal(errors.length, 1);
});

test('volume control source parses as ES2018', () => {
  assert.doesNotMatch(volumeSource, /\?\.|\?\?|\.\s*(replaceAll|flat|at|replaceChildren)\s*\(|Object\.fromEntries/);
  const run = require('node:child_process').spawnSync(process.execPath, ['--expose-internals', '-e',
    'require("internal/deps/acorn/acorn/dist/acorn").parse(require("fs").readFileSync(0, "utf8"), {ecmaVersion: 2018})',
  ], {input: volumeSource, encoding: 'utf8'});
  assert.equal(run.status, 0, run.stderr);
});

test('touch is bound to the original output and stale polls expire without a matching reply', async () => {
  const writes = [];
  const {controller, slider} = makeVolumeController(async (id, value) => {
    writes.push([id, value]);
    return {ok:true, volume:value};
  }, {confirmTimeout:0});
  controller.sync(output('a', 20));
  slider.dispatch('touchstart', {touches:[{identifier:1, clientX:50}]});
  await flushPromises();
  controller.sync(output('a', 20));
  assert.equal(slider.value, '40');
  await new Promise(resolve => setTimeout(resolve, 10));
  assert.equal(slider.value, '20');
  controller.sync(output('b', 5));
  slider.dispatch('touchend', {changedTouches:[{identifier:1, clientX:75}]});
  assert.deepEqual(writes, [['a',40]]);
  assert.equal(slider.value, '5');
  controller.sync(null);
  assert.equal(slider.disabled, true);
  controller.step(5);
  assert.equal(writes.length, 1);
});
