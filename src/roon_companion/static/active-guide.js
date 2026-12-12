/* Shared listening guide renderer for Companion and Concert Hall. */
(function () {
  'use strict';

  var headings = {
    recording: ['录音评论', 'Recording review'],
    listening: ['聆听提示', 'Listening notes'],
    work: ['作品背景', 'About the work'],
    recommendations: ['版本对比', 'Compare recordings'],
    release: ['发行资料', 'Release notes']
  };

  function label(zh, en) {
    return document.documentElement.lang === 'en' ? en : zh;
  }

  function node(tag, text, className) {
    var el = document.createElement(tag);
    if (text) el.textContent = text;
    if (className) el.className = className;
    return el;
  }

  function styles() {
    if (document.getElementById('activeGuideStyles')) return;
    var style = node('style');
    style.id = 'activeGuideStyles';
    style.textContent = [
      '.active-guide{color:var(--text);text-align:start;font-size:1rem;line-height:1.6;overflow-wrap:break-word}',
      '.active-guide h3,.active-guide h4,.active-guide p{margin:0}',
      '.active-guide h3{font-size:1.25em;line-height:1.3}',
      '.active-guide h4{font-size:1em;color:var(--accent,var(--gold));margin-bottom:.5rem}',
      '.active-guide p+p,.active-guide details p{margin-top:.5rem}',
      '.active-guide p{white-space:pre-line}',
      '.active-guide section{border-top:1px solid var(--border);margin-top:1rem;padding-top:.8rem}',
      '.active-guide details{margin:.45rem 0}',
      '.active-guide .recording-card{border:1px solid var(--border);border-radius:.7rem;padding:.65rem .8rem}',
      '.active-guide summary{cursor:pointer;font-weight:600}',
      '.active-guide article+article{margin-top:.85rem}',
      '.active-guide-credit{color:var(--muted);font-size:.88em;margin-top:.35rem}',
      '.active-guide a{color:var(--accent,var(--gold))}',
      '.active-guide button{margin:.5rem .4rem 0 0;min-height:44px}'
    ].join('\n');
    document.head.appendChild(style);
  }

  function current(guard) {
    return typeof guard !== 'function' || guard();
  }

  function credit(source) {
    var row = node('div', '', 'active-guide-credit');
    var title = source.title || source.book_title || '';
    var link = null;
    try {
      var url = new URL(source.url);
      if ((url.protocol === 'https:' || url.protocol === 'http:') && !url.username && !url.password) {
        link = node('a', title || url.hostname);
        link.href = url.href;
        link.target = '_blank';
        link.rel = 'noopener noreferrer';
        row.appendChild(link);
      }
    } catch (error) {}
    if (!link && title) row.appendChild(node('span', title));
    var meta = [source.author || source.critic, source.printed].filter(Boolean).join(' · ');
    if (meta) row.appendChild(node('span', (title || link ? ' · ' : '') + meta));
    return row;
  }

  function actions(row, item, hooks) {
    if (!item.track_id) return;
    [
      [label('查看此版导聆', 'Read guide'), hooks.onOpenGuide],
      [label('播放此版', 'Play recording'), /曲库可播|\bplayable\b/i.test(item.collection || '') && hooks.onPlayTrack]
    ].forEach(function (action) {
      if (typeof action[1] !== 'function') return;
      var button = node('button', action[0], 'btn sm active-guide-action');
      button.type = 'button';
      button.addEventListener('click', function () { action[1](item.track_id, item.label, 'Play Now'); });
      row.appendChild(button);
    });
  }

  function appendItem(parent, item, comparison, hooks) {
    if (!item.text && !item.label && !item.summary && !item.track_id) return;
    var collapsible = comparison && (item.track_id || item.label);
    var row = node(collapsible ? 'details' : 'article');
    if (collapsible) row.className = 'recording-card';
    if (collapsible) row.appendChild(node('summary', item.label || label('对照版本', 'Comparison recording')));
    else if (item.label) row.appendChild(node('strong', item.label));
    if (item.summary) row.appendChild(node('p', item.summary));
    if (item.text && item.text !== item.summary) row.appendChild(node('p', item.text));
    (item.sources || []).forEach(function (source) { row.appendChild(credit(source)); });
    if (comparison) actions(row, item, hooks);
    parent.appendChild(row);
  }

  window.renderActiveMusicGuide = function (container, guide, guard, hooks) {
    if (!container || !current(guard)) return;
    styles();
    hooks = hooks || window.__ACTIVE_GUIDE_HOOKS__ || {};
    container.textContent = '';
    var root = node('div', '', 'active-guide');
    var track = guide.track || {};
    var work = guide.work || {};
    var title = work.title || track.movement;
    if (title && track.movement && title.indexOf(track.movement) < 0) title += ' · ' + track.movement;
    if (title) root.appendChild(node('h3', title));
    if (work.composer) root.appendChild(node('p', work.composer, 'active-guide-credit'));
    if (track.subtitle) root.appendChild(node('p', track.subtitle, 'active-guide-credit'));
    (guide.sections || []).forEach(function (section) {
      if (!Object.prototype.hasOwnProperty.call(headings, section.kind)) return;
      var group = node('section');
      var heading = headings[section.kind];
      group.appendChild(node('h4', label(heading[0], heading[1])));
      (section.items || []).forEach(function (item) {
        appendItem(group, item, section.kind === 'recommendations', hooks);
      });
      var extension = node('details');
      extension.appendChild(node('summary', label('相关乐章', 'Related movements')));
      (section.extension || []).forEach(function (item) { appendItem(extension, item, false, hooks); });
      if (extension.children.length > 1) group.appendChild(extension);
      if (group.children.length > 1) root.appendChild(group);
    });
    container.appendChild(root);
  };

  window.activeMusicGuide = async function (container, guideId, guard, hooks) {
    if (!container || !guideId || !current(guard)) return null;
    var loading = node('div', label('正在读取导聆…', 'Loading guide…'), 'active-guide-credit');
    loading.setAttribute('role', 'status');
    container.textContent = '';
    container.appendChild(loading);
    try {
      var headers = {Accept: 'application/json'};
      var token = '';
      try {
        token = typeof getAuthToken === 'function' ? getAuthToken() : sessionStorage.getItem('roonCompanionToken');
      } catch (error) {}
      if (token) headers.Authorization = 'Bearer ' + token;
      var response = await fetch('/api/music-library/active/' + encodeURIComponent(guideId), {headers: headers});
      if (!response.ok) throw new Error('Guide unavailable');
      var guide = await response.json();
      if (!current(guard) || loading.parentNode !== container) return null;
      window.renderActiveMusicGuide(container, guide, guard, hooks);
      return guide;
    } catch (error) {
      if (current(guard) && loading.parentNode === container) {
        loading.textContent = label('暂时无法读取这份导聆。', 'This guide is unavailable.');
      }
      return null;
    }
  };
}());
