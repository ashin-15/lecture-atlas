'use strict';
const $ = selector => document.querySelector(selector);
const audio = $('audio');
const search = $('#search');
const seek = $('#seek');
const dialog = $('dialog');
const fields = $('#details').elements;
let chapters = [], chapter, rows = [], active, pendingSeek, request = 0;

function element(tag, text, style) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (style) item.className = style;
  return item;
}

function time(seconds) {
  const whole = Math.floor(seconds);
  return [Math.floor(whole / 60), whole % 60].map(n => String(n).padStart(2, '0')).join(':');
}

function day(date) {
  return new Date(`${date}T12:00:00`).toLocaleDateString('en-GB', {
    day: 'numeric', month: 'short', year: 'numeric'
  });
}

function count(n, label) {
  return `${n} ${label}${n === 1 ? '' : label === 'match' ? 'es' : 's'}`;
}

function notice(message, error = false, busy = false) {
  $('#notice').hidden = !message;
  $('#notice').classList.toggle('error', error);
  $('#notice span').textContent = message;
  $('#notice button').hidden = busy;
}

async function read(url) {
  const response = await fetch(url);
  if (!response.ok) throw new Error('Cannot read the local library.');
  return response.json();
}

function showError() {
  notice('Cannot read the local library. Reopen Lecture Atlas to try again.', true);
}

async function refreshCatalog() {
  const catalog = await read('catalog');
  // Imports only append. A late response must not drop a chapter already seen by search.
  if (catalog.length < chapters.length) return;
  chapters = catalog;
  $('#known').replaceChildren(...Array.from(new Set(chapters.map(c => c.course)), name => new Option(name)));
  $('#chapters').replaceChildren(...chapters.map(c => {
    const item = element('button', null, 'chapter');
    item.id = `chapter-${c.id}`;
    item.setAttribute('aria-current', c.id === chapter?.id);
    const meta = [day(c.day)];
    if (c.seconds) meta.push(time(c.seconds));
    if (c.gaps) meta.push(count(c.gaps, 'gap'));
    item.append(element('span', c.course, 'code'), element('span', c.title), element('small', meta.join(' · ')));
    item.onclick = () => openChapter(c.id).catch(showError);
    return item;
  }));
}

async function loadLibrary(selected) {
  const ticket = ++request;
  await refreshCatalog();
  if (ticket === request) await openChapter(selected ?? chapters[0].id);
  search.disabled = false;
  $('#choose').disabled = false;
}

async function openChapter(id, target) {
  const ticket = ++request;
  if (chapter?.id !== id) {
    const passages = await read(`passages/${id}`);
    if (ticket !== request) return;
    chapter = chapters.find(c => c.id === id);
    rows = passages;
    active = rows[0];
    audio.pause();
    pendingSeek = null;
    audio.removeAttribute('src');
    if (chapter.seconds) audio.src = `audio/${chapter.id}`;
    audio.load();
    updatePlay();
    $('#player').hidden = !chapter.seconds;
    $('#hint').textContent = chapter.seconds ? 'Select a passage or context point to seek local audio.' :
      'Transcript only · Select a context point to find its passage.';
    $('#duration').textContent = time(chapter.seconds);
    seek.max = chapter.seconds || 0;
    meter(0);
    for (const c of chapters) $(`#chapter-${c.id}`).setAttribute('aria-current', c.id === id);
    $(`#chapter-${id}`).scrollIntoView({ block: 'nearest' });
    renderTimeline();
  }
  search.value = '';
  showPassages();
  if (target) jump(rows.find(p => p.id === target));
  else $('#reader').scrollTop = 0;
}

function renderTimeline() {
  const items = [];
  let previous;
  rows.forEach((p, index) => {
    // For imports, group by time (or note order), never by a guessed relationship.
    const group = p.start == null ? Math.floor(index / 8) : Math.floor(p.start / 300);
    if (!chapter.sample && group !== previous && (rows.length > 8 || group > 0)) {
      items.push(element('div', p.start == null ? `Notes from ${index + 1}` : `From ${time(group * 300)}`, 'group'));
    }
    previous = group;
    const item = element('button', null, 'node' + (p.tag === 'Gap' ? ' gap' : ''));
    item.id = `node-${p.id}`;
    const label = p.label || (p.text.length > 52 ? p.text.slice(0, 52) + '…' : p.text);
    item.append(element('span', label), element('small', p.start == null ? `Note ${index + 1}` : time(p.start)));
    item.onclick = () => jump(p);
    items.push(item);
  });
  $('#timeline').replaceChildren(...items);
  $('#context').scrollTop = 0;
}

function showPassages() {
  $('#kicker').textContent = [chapter.course, day(chapter.day), chapter.sample ? 'Sample' : ''].filter(Boolean).join(' · ');
  $('main h1').textContent = chapter.title;
  $('#meta').textContent = [count(rows.length, 'passage'), 'English',
    chapter.seconds ? 'Local audio' : 'Transcript only', count(chapter.gaps, 'gap')].join(' · ');
  $('#passages').replaceChildren(...rows.map((p, i) => passage(p, i, false)));
  highlight(active);
}

function appendMarked(parent, parts) {
  // Odd parts are FTS matches. Even HTML-like transcript text stays plain text.
  parts.forEach((text, i) => parent.append(i % 2 ? element('mark', text) : text));
}

function passage(p, index, result) {
  const tag = result ? p.tag.join('') : p.tag;
  const item = element('button', null, 'passage' + (tag === 'Gap' ? ' gap' : ''));
  const top = element('span', null, 'row');
  if (p.start != null) top.append(element('time', time(p.start)));
  else top.append(element('small', result ? 'Untimed' : `Note ${index + 1}`));
  if (tag) {
    const badge = element('span', null, 'tag' + (/qualification|caveat|tentative/i.test(tag) ? ' caveat' : ''));
    appendMarked(badge, result ? p.tag : [tag]);
    top.append(badge);
  }
  if (result) {
    const c = chapters.find(c => c.id === p.lecture);
    top.append(element('small', `${c.course} · ${day(c.day)} · ${c.title}`));
    item.onclick = () => openChapter(p.lecture, p.id).catch(showError);
  } else {
    item.id = `passage-${p.id}`;
    item.onclick = () => jump(p);
  }
  item.append(top);
  appendMarked(item, result ? p.text : [p.text]);
  return item;
}

async function filter() {
  const ticket = ++request;
  const query = search.value.trim();
  if (!query) return showPassages();
  const matches = await read(`search?q=${encodeURIComponent(query)}`);
  if (ticket !== request) return;
  if (matches.some(hit => !chapters.some(c => c.id === hit.lecture))) {
    await refreshCatalog();
    if (ticket !== request) return;
  }
  $('#reader').scrollTop = 0;
  $('#kicker').textContent = 'Search · All courses';
  $('main h1').textContent = matches.length ? `Results for “${query}”` : 'No matching passages';
  $('#meta').textContent = matches.length ?
    `${matches.length === 100 ? 'Top ' : ''}${count(matches.length, 'match')} · Select a result to open in class order` :
    'Try another phrase or clear the search.';
  $('#passages').replaceChildren(...matches.map((p, i) => passage(p, i, true)));
}

function highlight(p) {
  for (const prefix of ['node', 'passage']) {
    $(`#${prefix}-${active.id}`)?.removeAttribute('aria-current');
    $(`#${prefix}-${p.id}`)?.setAttribute('aria-current', true);
  }
  active = p;
}

function jump(p) {
  ++request;
  if (search.value) {
    search.value = '';
    showPassages();
  }
  if (chapter.seconds) seekTo(p.start);
  highlight(p);
  $(`#passage-${p.id}`).scrollIntoView({ block: 'nearest' });
  $(`#node-${p.id}`).scrollIntoView({ block: 'nearest' });
}

function seekTo(seconds) {
  // A search hit can switch recordings before WebKit knows the new duration.
  if (audio.readyState === 0) pendingSeek = seconds;
  else audio.currentTime = seconds;
  meter(seconds);
}

audio.onloadedmetadata = () => {
  if (pendingSeek == null) return;
  audio.currentTime = pendingSeek;
  pendingSeek = null;
};

function meter(seconds) {
  $('#current').textContent = time(seconds);
  seek.value = seconds;
  seek.setAttribute('aria-valuetext', time(seconds));
}

function updatePlay() {
  $('#play').setAttribute('aria-label', audio.paused ? 'Play' : 'Pause');
  $('#play path').setAttribute('d', audio.paused ? 'M5 3v14l11-7z' : 'M5 3h3v14H5zM12 3h3v14h-3z');
}

audio.onpause = audio.onplay = audio.onended = updatePlay;
audio.onerror = () => {
  if (audio.hasAttribute('src')) notice('Unable to play local audio. Check the recording and GStreamer WAV support.', true);
};
audio.ontimeupdate = () => {
  if (!chapter?.seconds || audio.seeking || pendingSeek != null) return;
  meter(audio.currentTime);
  const p = rows.findLast(row => row.start <= audio.currentTime) || rows[0];
  if (p !== active) highlight(p);
};
$('#play').onclick = () => {
  if (audio.paused) audio.play().catch(() => notice('Playback could not start. Check your audio output.', true));
  else audio.pause();
};
seek.oninput = () => seekTo(seek.valueAsNumber);
search.oninput = () => filter().catch(showError);
for (const button of document.querySelectorAll('[aria-controls]')) {
  button.onclick = () => {
    const rail = document.getElementById(button.getAttribute('aria-controls'));
    rail.hidden = !rail.hidden;
    button.setAttribute('aria-pressed', !rail.hidden);
  };
}

function send(message) {
  window.webkit.messageHandlers.library.postMessage(JSON.stringify(message));
}

$('#notice button').onclick = () => notice('');
$('#choose').onclick = () => send({action: 'choose'});
$('#cancel').onclick = () => dialog.close();
$('#details').onsubmit = event => {
  event.preventDefault();
  dialog.close();
  $('#choose').disabled = true;
  notice('Importing locally… You can keep reading.', false, true);
  send({ action: 'import', course: fields.course.value, title: fields.title.value, day: fields.day.value });
};
window.receive = message => {
  $('#choose').disabled = false;
  if (message.event === 'selected') {
    $('#filename').textContent = message.name;
    fields.title.value = message.title;
    fields.course.value = chapter.sample ? '' : chapter.course;
    fields.day.value = message.day;
    $('#privacy').textContent = message.audio ?
      'Lecture Atlas saves a local audio copy and transcribes English with faster-whisper. Nothing is uploaded.' :
      'Lecture Atlas saves this transcript locally. Untimed notes keep their original order.';
    dialog.showModal();
  } else if (message.event === 'imported') {
    notice('');
    loadLibrary(message.value).catch(showError);
  } else notice(message.value, true);
};
loadLibrary().catch(showError);
