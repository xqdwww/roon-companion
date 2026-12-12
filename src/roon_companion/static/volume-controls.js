/* One absolute write at a time. A poll can confirm only a completed write. */
function createVolumeControls(options) {
  'use strict';
  var slider = options.slider;
  var output = null, touch = null;
  var generation = 0, sending = false;
  var desired = null, pending = null, timer = null;

  function limit(value) {
    var min = Number(slider.min), max = Number(slider.max), step = Number(slider.step);
    var rounded = min + Math.round((value - min) / step) * step;
    return Number(Math.max(min, Math.min(max, rounded)).toFixed(6));
  }

  function paint() {
    var value = output ? limit(desired == null ? output.volume : desired) : null;
    if (value != null && slider.value !== String(value)) slider.value = String(value);
    options.paint(value, output);
  }

  function release() {
    clearTimeout(timer);
    timer = null;
    desired = null;
    paint();
  }

  async function flush() {
    if (sending || pending == null || !output) return;
    var ticket = generation;
    var value = limit(pending);
    pending = null;
    sending = true;
    try {
      var result = await options.send(output.output_id, value);
      if (ticket !== generation || pending != null) return;
      if (!result || result.ok === false) throw result;
      desired = result.volume == null ? value : limit(result.volume);
      paint();
      timer = setTimeout(release, options.confirmTimeout == null ? 3000 : options.confirmTimeout);
    } catch (error) {
      if (ticket === generation && pending == null) {
        release();
        options.onError(error);
      }
    } finally {
      sending = false;
      if (pending != null) flush();
    }
  }

  function write(value) {
    if (!output || !Number.isFinite(value)) return;
    var next = limit(value);
    if (next === desired || (desired == null && next === limit(output.volume))) return;
    clearTimeout(timer);
    timer = null;
    desired = pending = next;
    paint();
    flush();
  }

  function sync(next) {
    if (!next || !next.output_id || next.volume == null || !Number.isFinite(Number(next.volume))) next = null;
    if (!next || !output || output.output_id !== next.output_id) {
      generation++;
      touch = pending = desired = null;
      clearTimeout(timer);
      timer = null;
    }
    output = next;
    slider.disabled = !next;
    if (!output) return paint();
    var min = output.min == null ? 0 : Number(output.min);
    var max = output.max == null ? 100 : Number(output.max);
    if (output.max_guard != null) max = Math.min(max, output.max_guard);
    slider.min = String(min);
    slider.max = String(Math.max(min, max));
    slider.step = String(output.step > 0 ? output.step : 1);
    if (timer != null && limit(output.volume) === desired) release();
    else paint();
  }

  function drag(event, points) {
    if (touch == null || !output) return;
    for (var i = 0; i < points.length; i++) {
      if (points[i].identifier !== touch) continue;
      event.preventDefault();
      var rect = slider.getBoundingClientRect();
      if (rect.width > 0) {
        var fraction = (points[i].clientX - rect.left) / rect.width;
        write(Number(slider.min) + fraction * (slider.max - slider.min));
      }
      return;
    }
  }

  var nonPassive = {passive: false};
  slider.addEventListener('touchstart', function(event) {
    if (!output || event.touches.length !== 1) return;
    touch = event.touches[0].identifier;
    drag(event, event.touches);
  }, nonPassive);
  slider.addEventListener('touchmove', function(event) {
    drag(event, event.touches);
  }, nonPassive);
  function endTouch(event) {
    var points = event.changedTouches;
    for (var i = 0; i < points.length; i++) {
      if (points[i].identifier === touch) {
        if (event.type === 'touchend') drag(event, points);
        touch = null;
        break;
      }
    }
  }
  slider.addEventListener('touchend', endTouch, nonPassive);
  slider.addEventListener('touchcancel', endTouch, nonPassive);
  function input() { if (touch == null) write(Number(slider.value)); }
  slider.addEventListener('input', input);
  slider.addEventListener('change', input);
  slider.disabled = true;
  return {
    sync: sync,
    step: function(delta) {
      if (output) write(Number(desired == null ? output.volume : desired) + delta);
    }
  };
}
