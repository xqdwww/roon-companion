// Lead the sung line slightly while playing. A paused or scrubbed screen uses its exact position.
function syncedLyricIndex(lines, position, playing, previewOffset) {
  var displayTime = position + (playing ? 0.55 : 0);
  var index = -1;
  while (index + 1 < lines.length && Math.max(0, lines[index + 1].t + (previewOffset || 0)) <= displayTime) index++;
  return index;
}
