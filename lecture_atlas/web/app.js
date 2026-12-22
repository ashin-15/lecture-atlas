'use strict';
const $ = selector => document.querySelector(selector);
const audio = $('audio');
const search = $('#search');
const seek = $('#seek');
const importDialog = $('#import-dialog');
const accountsDialog = $('#accounts-dialog');
const consentDialog = $('#consent-dialog');
const packDialog = $('#pack-dialog');
const fields = $('#details').elements;
let chapters = [], chapter, rows = [], active, pendingSeek, request = 0;
let accountState = { vault_backend: '', selected_id: null, accounts: [], catalog: [] };
let currentMap = null, contextTab = 'timeline', consentPreview = null, activePackDigest = '';

function element(tag, text, style) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (style) item.className = style;
  return item;
}

function time(seconds) {
  if (seconds == null) return 'Untimed';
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

function selectedAccount() {
  if (!accountState.selected_id) return null;
  return accountState.accounts.find(a => a.id === accountState.selected_id) || null;
}

function updateAccountChip() {
  const acct = selectedAccount();
  const chip = $('#account-chip');
  if (!acct) {
    chip.textContent = 'No account';
    return;
  }
  const short = {
    chatgpt_plan: 'ChatGPT',
    local_model: 'Local LLM',
    prompt_pack: 'Prompt Pack',
    offline: 'Offline map'
  }[acct.provider] || acct.label;
  chip.textContent = short;
}

function renderAccounts() {
  updateAccountChip();
  $('#vault-badge').textContent = accountState.vault_backend ? `Vault: ${accountState.vault_backend}` : 'Vault ready';
  const list = $('#account-list');
  if (!accountState.accounts.length) {
    list.replaceChildren(element('p', 'No account connected or selected. Pick an option below to configure mapping.', 'empty-note'));
    return;
  }
  list.replaceChildren(...accountState.accounts.map(acct => {
    const row = element('div', null, 'account-row' + (acct.id === accountState.selected_id ? ' active' : ''));
    const info = element('div', null, 'account-info');
    const title = element('div', null, 'account-title');
    title.append(element('strong', acct.label));
    title.append(element('span', acct.status, 'tag' + (acct.status === 'error' ? ' caveat' : '')));
    info.append(title);
    info.append(element('small', [acct.usage_note, acct.billing_note].filter(Boolean).join(' · ')));
    if (acct.last_error) info.append(element('small', acct.last_error, 'warn-text'));
    const actions = element('div', null, 'account-actions');
    const useBtn = element('button', acct.id === accountState.selected_id ? 'Selected' : 'Use');
    useBtn.disabled = acct.id === accountState.selected_id;
    useBtn.onclick = () => send({ action: 'select_account', id: acct.id });
    const discBtn = element('button', 'Disconnect');
    discBtn.onclick = () => send({ action: 'disconnect_account', id: acct.id });
    actions.append(useBtn, discBtn);
    row.append(info, actions);
    return row;
  }));
}

async function refreshCatalog() {
  const catalog = await read('catalog');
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
  $('#open-accounts').disabled = false;
  $('#open-mapper').disabled = false;
  send({ action: 'accounts_state' });
}

async function openChapter(id, target) {
  const ticket = ++request;
  if (chapter?.id !== id) {
    const [passages, mapData] = await Promise.all([
      read(`passages/${id}`),
      read(`concept-map/${id}`).catch(() => null),
    ]);
    if (ticket !== request) return;
    chapter = chapters.find(c => c.id === id);
    rows = passages;
    currentMap = mapData;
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
    renderConceptMap();
  }
  search.value = '';
  showPassages();
  if (target) jump(rows.find(p => p.id === target));
  else $('#reader').scrollTop = 0;
}

function setContextTab(tab) {
  contextTab = tab;
  $('#tab-timeline').setAttribute('aria-selected', tab === 'timeline');
  $('#tab-map').setAttribute('aria-selected', tab === 'map');
  $('#timeline').hidden = tab !== 'timeline';
  $('#concept-map').hidden = tab !== 'map';
}

function renderTimeline() {
  const items = [];
  let previous;
  rows.forEach((p, index) => {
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

function renderConceptMap() {
  const container = $('#concept-map');
  if (!currentMap || !currentMap.nodes?.length) {
    container.replaceChildren(
      element('p', 'No concept map yet for this lecture. Use Map to review outgoing text and map with your chosen provider.', 'empty-note')
    );
    return;
  }
  const summary = element('div', null, 'map-summary');
  summary.append(element('small', `${currentMap.provider} · ${currentMap.verified_count} verified · ${currentMap.flagged_count} flagged`));
  const items = [summary];
  currentMap.nodes.forEach(node => {
    const card = element('div', null, 'map-node' + (!node.verified ? ' flagged' : node.kind === 'gap' ? ' gap' : ''));
    const top = element('div', null, 'map-node-top');
    top.append(element('strong', node.title));
    top.append(element('span', node.verified ? node.kind : 'unverified', 'tag' + (!node.verified || node.kind === 'caveat' || node.kind === 'gap' ? ' caveat' : '')));
    card.append(top);
    if (node.summary) card.append(element('p', node.summary));
    node.spans.forEach(span => {
      const target = rows.find(r => r.id === span.passage_id);
      const btn = element('button', null, 'span-link');
      btn.append(element('time', time(span.start)));
      btn.append(element('span', span.verified ? 'Verified source' : 'Flagged span'));
      btn.disabled = !target;
      if (target) btn.onclick = () => jump(target);
      card.append(btn);
    });
    (node.qualifications || []).forEach(q => {
      const target = rows.find(r => r.id === q.passage_id);
      const btn = element('button', null, 'span-link qual');
      btn.append(element('time', time(q.start)));
      btn.append(element('span', `Qualification: ${q.quote.slice(0, 44)}${q.quote.length > 44 ? '…' : ''}`));
      btn.disabled = !target;
      if (target) btn.onclick = () => jump(target);
      card.append(btn);
    });
    (node.gaps || []).forEach(g => {
      card.append(element('small', `Gap flag: ${g.note || 'Missing material'}`, 'warn-text'));
    });
    (node.issues || []).forEach(issue => {
      card.append(element('small', issue, 'warn-text'));
    });
    items.push(card);
  });
  container.replaceChildren(...items);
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
  if (chapter.seconds && p.start != null) seekTo(p.start);
  highlight(p);
  $(`#passage-${p.id}`)?.scrollIntoView({ block: 'nearest' });
  $(`#node-${p.id}`)?.scrollIntoView({ block: 'nearest' });
}

function seekTo(seconds) {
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

$('#tab-timeline').onclick = () => setContextTab('timeline');
$('#tab-map').onclick = () => setContextTab('map');

function redactionOptions() {
  return {
    redact_qa: $('#red-qa').checked,
    redact_emails: $('#red-emails').checked,
    redact_phones: $('#red-phones').checked,
    redact_urls: $('#red-urls').checked,
    redact_ids: $('#red-ids').checked,
    custom_terms: $('#red-custom').value,
  };
}

function requestPreview() {
  if (!chapter) return;
  const acct = selectedAccount();
  $('#consent-dest').textContent = acct ?
    `Destination: ${acct.label} · ${acct.billing_note}` :
    'No account selected. Choose an account or Offline grouping first.';
  $('#approve-map').disabled = !acct;
  $('#approve-map').textContent = acct?.provider === 'prompt_pack' ? 'Approve & export Prompt Pack' : 'Approve & map';
  send({ action: 'preview_consent', lecture: chapter.id, options: redactionOptions() });
}

for (const sel of ['#red-qa', '#red-emails', '#red-phones', '#red-urls', '#red-ids']) {
  $(sel).onchange = requestPreview;
}
$('#red-custom').oninput = requestPreview;

function send(message) {
  window.webkit.messageHandlers.library.postMessage(JSON.stringify(message));
}

$('#notice button').onclick = () => notice('');
$('#choose').onclick = () => send({ action: 'choose' });
$('#cancel').onclick = () => importDialog.close();
$('#open-accounts').onclick = () => {
  send({ action: 'accounts_state' });
  accountsDialog.showModal();
};
$('#close-accounts').onclick = () => accountsDialog.close();
$('#btn-connect-chatgpt').onclick = () => {
  notice('Waiting for Sign in with ChatGPT in your browser…', false, true);
  send({ action: 'connect_chatgpt' });
};
$('#btn-connect-local').onclick = () => {
  send({ action: 'connect_local', endpoint: $('#local-url').value, model: $('#local-model').value });
};
$('#btn-connect-pack').onclick = () => send({ action: 'connect_prompt_pack' });
$('#btn-select-offline').onclick = () => send({ action: 'select_account', id: 'offline' });

$('#open-mapper').onclick = () => {
  if (!chapter) return;
  requestPreview();
  consentDialog.showModal();
};
$('#cancel-consent').onclick = () => consentDialog.close();
$('#open-pack-import').onclick = () => {
  consentDialog.close();
  $('#pack-reply').value = '';
  packDialog.showModal();
};
$('#approve-map').onclick = () => {
  const acct = selectedAccount();
  if (!acct || !consentPreview) return;
  consentDialog.close();
  notice('Mapping approved text… Stopping on error with no automatic switching.', false, true);
  send({
    action: 'run_map',
    lecture: chapter.id,
    account_id: acct.id,
    options: redactionOptions(),
    approved_sha256: consentPreview.sha256,
  });
};

$('#copy-pack').onclick = () => send({ action: 'copy_text', text: $('#pack-prompt').value });
$('#close-pack').onclick = () => packDialog.close();
$('#submit-pack').onclick = () => {
  send({
    action: 'import_prompt_pack',
    lecture: chapter.id,
    raw_json: $('#pack-reply').value,
    consent_sha256: activePackDigest,
  });
};

$('#details').onsubmit = event => {
  event.preventDefault();
  importDialog.close();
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
    importDialog.showModal();
  } else if (message.event === 'imported') {
    notice('');
    loadLibrary(message.value).catch(showError);
  } else if (message.event === 'accounts') {
    accountState = message.value;
    renderAccounts();
  } else if (message.event === 'consent_preview') {
    consentPreview = message.value;
    const totalRedacted = Object.values(consentPreview.redacted_counts).reduce((a, b) => a + b, 0);
    $('#preview-stats').textContent = `${consentPreview.passage_count} passages · ${consentPreview.char_count} chars · ${totalRedacted} redacted`;
    $('#preview-digest').textContent = `sha256: ${consentPreview.sha256.slice(0, 16)}…`;
    $('#consent-preview').textContent = consentPreview.outgoing_text;
  } else if (message.event === 'prompt_pack_ready') {
    notice('');
    activePackDigest = message.value.lecture.consent_sha256;
    $('#pack-prompt').value = message.value.prompt_text;
    $('#pack-reply').value = '';
    packDialog.showModal();
  } else if (message.event === 'mapped') {
    notice(`Concept map saved (${message.value.verified_count} verified, ${message.value.flagged_count} flagged).`);
    currentMap = message.value;
    packDialog.close();
    renderConceptMap();
    setContextTab('map');
  } else if (message.event === 'copied') {
    notice('Approved Prompt Pack copied to clipboard.');
  } else if (message.event === 'map_error') {
    notice(message.value, true);
  } else {
    notice(message.value, true);
  }
};
loadLibrary().catch(showError);
