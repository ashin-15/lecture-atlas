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
let currentMap = null, contextTab = 'timeline';
let previewRequest = 0, consentPreview = null, consentBinding = null;
let mapRequest = 0, activeModelRequest = null, activePackImportRequest = null;
let activePackLecture = null, activePackId = '', packDialogGen = 0;
let importBusy = false, loginBusy = false, navEpoch = 0;
let pendingSigninAttemptId = '', activeSigninAttemptId = '', latestSigninSeq = 0, maxEndedSeq = 0;

function element(tag, text, style) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (style) item.className = style;
  return item;
}

function time(seconds) {
  if (seconds == null) return 'Untimed';
  const totalMs = Math.max(0, Math.round(seconds * 1000));
  const mins = Math.floor(totalMs / 60000);
  const rem = totalMs % 60000;
  const secs = Math.floor(rem / 1000);
  const ms = rem % 1000;
  const base = `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`;
  return ms ? `${base}.${String(ms).padStart(3, '0')}` : base;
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

function dialogFeedback(selector, message, error = false) {
  const el = $(selector);
  el.hidden = !message;
  el.textContent = message || '';
  el.classList.toggle('error', error);
}

function setPendingSigninStatus(message, error = false) {
  const el = $('#pending-signin-status');
  el.textContent = message || '';
  el.classList.toggle('error', error);
}

function clearPendingSigninDom() {
  pendingSigninAttemptId = '';
  $('#pending-signin-url').value = '';
  $('#pending-signin-open').disabled = true;
  $('#pending-signin-copy').disabled = true;
  $('#pending-signin-panel').hidden = true;
  setPendingSigninStatus('Waiting for sign-in in your browser.');
}

function showPendingSignin(data) {
  if (!data || !data.attempt_id || !data.auth_url || !accountsDialog.open) {
    clearPendingSigninDom();
    return;
  }
  pendingSigninAttemptId = String(data.attempt_id);
  $('#pending-signin-url').value = String(data.auth_url);
  $('#pending-signin-open').disabled = false;
  $('#pending-signin-copy').disabled = false;
  $('#pending-signin-panel').hidden = false;
  if (data.open_failed) {
    setPendingSigninStatus(
      'Could not open your browser automatically. Use Open the sign-in page or Copy address below to finish on this computer.',
      true
    );
  } else {
    setPendingSigninStatus('Waiting for sign-in in your browser.');
  }
  $('#pending-signin-panel').scrollIntoView({ block: 'nearest' });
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
    chatgpt_plan: acct.model ? `ChatGPT · ${acct.model}` : 'ChatGPT',
    local_model: acct.model ? `Local · ${acct.model}` : 'Local LLM',
    prompt_pack: 'Prompt Pack',
    offline: 'Offline map'
  }[acct.provider] || acct.label;
  chip.textContent = short;
}

function renderProviderGrid() {
  const grid = $('#provider-grid');
  const catalog = accountState.catalog || [];
  grid.replaceChildren(...catalog.map(entry => {
    const card = element('section', null, 'setup-card');
    card.append(element('h3', entry.name));
    card.append(element('p', `${entry.auth_kind} · ${entry.cost}`));
    card.append(element('p', entry.billing_note, 'muted-small'));
    card.append(element('p', entry.privacy_note, 'muted-small'));
    if (entry.id === 'chatgpt_plan') {
      const btn = element('button', loginBusy ? 'Waiting for browser…' : 'Sign in with ChatGPT');
      btn.type = 'button';
      btn.disabled = loginBusy;
      btn.onclick = () => {
        loginBusy = true;
        btn.disabled = true;
        btn.textContent = 'Waiting for browser…';
        dialogFeedback('#account-feedback', 'Waiting for Sign in with ChatGPT in your browser…', false);
        send({ action: 'connect_chatgpt' });
      };
      card.append(btn);
    } else if (entry.id === 'local_model') {
      const urlLabel = element('label', 'Loopback URL');
      const urlInput = element('input');
      urlInput.id = 'local-url';
      urlInput.type = 'url';
      urlInput.placeholder = 'http://127.0.0.1:11434/v1';
      urlLabel.append(urlInput);
      const modelLabel = element('label', 'Model name');
      const modelInput = element('input');
      modelInput.id = 'local-model';
      modelInput.type = 'text';
      modelInput.placeholder = 'llama3.2';
      modelLabel.append(modelInput);
      const btn = element('button', 'Save local model');
      btn.type = 'button';
      btn.onclick = () => send({ action: 'connect_local', endpoint: urlInput.value, model: modelInput.value });
      card.append(urlLabel, modelLabel, btn);
    } else if (entry.id === 'prompt_pack') {
      const btn = element('button', 'Use manual Prompt Pack');
      btn.type = 'button';
      btn.onclick = () => send({ action: 'connect_prompt_pack' });
      card.append(btn);
    } else if (entry.id === 'offline') {
      const btn = element('button', 'Use offline grouping');
      btn.type = 'button';
      btn.onclick = () => send({ action: 'select_account', id: 'offline' });
      card.append(btn);
    }
    return card;
  }));
}

function renderAccounts() {
  updateAccountChip();
  $('#vault-badge').textContent = accountState.vault_backend ? `Vault: ${accountState.vault_backend}` : 'Vault ready';
  if (accountState.error) dialogFeedback('#account-feedback', accountState.error, true);
  renderProviderGrid();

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
    if (acct.available_models && acct.available_models.length) {
      const selWrap = element('label', 'Model: ', 'inline-select');
      const sel = element('select');
      acct.available_models.forEach(slug => {
        const opt = new Option(slug, slug, false, slug === acct.model);
        sel.append(opt);
      });
      sel.onchange = () => send({ action: 'select_model', id: acct.id, model: sel.value });
      selWrap.append(sel);
      info.append(selWrap);
    }
    if (acct.last_error) info.append(element('small', acct.last_error, 'warn-text'));

    const actions = element('div', null, 'account-actions');
    if (acct.provider === 'chatgpt_plan') {
      const reconBtn = element('button', loginBusy ? 'Waiting…' : 'Reconnect');
      reconBtn.type = 'button';
      reconBtn.disabled = loginBusy;
      reconBtn.onclick = () => {
        loginBusy = true;
        reconBtn.disabled = true;
        dialogFeedback('#account-feedback', 'Reconnecting your ChatGPT plan registration in your browser…', false);
        send({ action: 'connect_chatgpt', account_id: acct.id });
      };
      const usageBtn = element('button', 'Usage');
      usageBtn.type = 'button';
      usageBtn.onclick = () => send({ action: 'open_usage' });
      actions.append(reconBtn, usageBtn);
    }
    const useBtn = element('button', acct.id === accountState.selected_id ? 'Selected' : 'Use');
    useBtn.type = 'button';
    useBtn.disabled = acct.id === accountState.selected_id;
    useBtn.onclick = () => send({ action: 'select_account', id: acct.id });
    const discBtn = element('button', 'Disconnect');
    discBtn.type = 'button';
    discBtn.onclick = () => send({ action: 'disconnect_account', id: acct.id });
    actions.append(useBtn, discBtn);
    row.append(info, actions);
    return row;
  }));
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

function hasActiveHandoff() {
  return packDialog.open || activePackImportRequest != null || consentDialog.open;
}

async function loadLibrary(selected, auto = false) {
  const ticket = ++request;
  await refreshCatalog();
  if (auto && hasActiveHandoff()) {
    notice('Lecture imported. Finish your open dialog before opening it.');
    return;
  }
  if (ticket === request) await openChapter(selected ?? chapters[0].id, undefined, auto);
  search.disabled = false;
  $('#choose').disabled = importBusy;
  $('#open-accounts').disabled = false;
  $('#open-mapper').disabled = false;
  send({ action: 'accounts_state' });
}

function clearPackState() {
  packDialogGen++;
  if (activePackLecture != null && activePackId) send({ action: 'clear_pack', lecture: activePackLecture, pack_id: activePackId });
  activePackLecture = null;
  activePackId = '';
  $('#pack-prompt').value = '';
  $('#pack-reply').value = '';
  if (activePackImportRequest == null) $('#submit-pack').disabled = false;
  dialogFeedback('#pack-feedback', '');
}

function invalidateConsentDialog() {
  previewRequest++;
  consentPreview = null;
  consentBinding = null;
  $('#confirm-sharing').checked = false;
  $('#confirm-sharing').disabled = true;
  if (consentDialog.open) consentDialog.close();
}

async function openChapter(id, target, auto = false) {
  const ticket = ++request;
  if (chapter?.id !== id) {
    if (auto && hasActiveHandoff()) return;
    if (!auto) navEpoch++;
    const prevNav = navEpoch;
    const [passages, mapData] = await Promise.all([
      read(`passages/${id}`),
      read(`concept-map/${id}`).catch(() => null),
    ]);
    if (ticket !== request) return;
    if (hasActiveHandoff() || navEpoch !== prevNav) {
      if (auto) notice('Lecture imported. Finish your open dialog before opening it.');
      return;
    }
    navEpoch++;
    clearPackState();
    invalidateConsentDialog();
    if (packDialog.open) packDialog.close();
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

function renderConceptMap() {
  const container = $('#concept-map');
  if (!currentMap || !currentMap.nodes?.length) {
    container.replaceChildren(
      element('p', 'No concept map yet for this lecture. Use Map to review outgoing text and map with your chosen provider.', 'empty-note')
    );
    return;
  }
  const summary = element('div', null, 'map-summary');
  summary.append(element('small', `${currentMap.provider} · ${currentMap.model} · ${currentMap.verified_count} verified · ${currentMap.flagged_count} flagged`));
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
      // Never activate invented/flagged links; seek exact displayed span time when verified.
      btn.disabled = !span.verified || !target;
      if (span.verified && target) btn.onclick = () => jump(target, span.start);
      card.append(btn);
    });
    (node.qualifications || []).forEach(q => {
      const target = rows.find(r => r.id === q.passage_id);
      const btn = element('button', null, 'span-link qual');
      btn.append(element('time', time(q.start)));
      btn.append(element('span', `Qualification: ${q.quote.slice(0, 44)}${q.quote.length > 44 ? '…' : ''}`));
      btn.disabled = !q.verified || !target;
      if (q.verified && target) btn.onclick = () => jump(target, q.start);
      card.append(btn);
    });
    (node.gaps || []).forEach(g => {
      card.append(element('small', `Gap flag: ${g.note || 'Missing material'}${g.verified === false ? ' (unverified)' : ''}`, 'warn-text'));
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

function jump(p, exactStart) {
  ++request;
  if (search.value) {
    search.value = '';
    showPassages();
  }
  const targetTime = exactStart !== undefined ? exactStart : p.start;
  if (chapter.seconds && targetTime != null) seekTo(targetTime);
  highlight(p);
  $(`#passage-${p.id}`)?.scrollIntoView({ block: 'nearest' });
  $(`#node-${p.id}`)?.scrollIntoView({ block: 'nearest' });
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

function needsSharingConfirm(acct) {
  return acct && (acct.provider === 'chatgpt_plan' || acct.provider === 'prompt_pack');
}

function updateApproveButton() {
  const ready = Boolean(consentBinding && consentPreview && consentBinding.lecture === chapter?.id && activeModelRequest == null);
  $('#confirm-sharing').disabled = !ready;
  const shareOk = !needsSharingConfirm(consentBinding?.acct) || $('#confirm-sharing').checked;
  $('#approve-map').disabled = !ready || !shareOk;
}

function requestPreview() {
  if (!chapter) return;
  const acct = selectedAccount();
  consentPreview = null;
  $('#confirm-sharing').checked = false;
  $('#confirm-sharing').disabled = true;
  $('#preview-stats').textContent = '';
  $('#preview-digest').textContent = '';
  $('#consent-preview').textContent = 'Loading preview…';
  const reqId = ++previewRequest;
  consentBinding = acct ? {
    lecture: chapter.id,
    account_id: acct.id,
    provider: acct.provider,
    endpoint: acct.endpoint || '',
    model: acct.model || '',
    acct,
  } : null;
  const destParts = acct ? [acct.label] : [];
  if (acct?.endpoint) destParts.push(acct.endpoint);
  if (acct?.model) destParts.push(`model ${acct.model}`);
  if (acct?.billing_note) destParts.push(acct.billing_note);
  $('#consent-dest').textContent = acct ?
    `Destination: ${destParts.join(' · ')}` :
    'No account selected. Choose an account or Offline grouping first.';
  const showGate = needsSharingConfirm(acct);
  $('#sharing-gate').hidden = !showGate;
  $('#approve-map').textContent = acct?.provider === 'prompt_pack' ? 'Approve & export Prompt Pack' : 'Approve & map';
  dialogFeedback('#consent-feedback', '');
  updateApproveButton();
  send({
    action: 'preview_consent',
    lecture: chapter.id,
    options: redactionOptions(),
    request_id: reqId,
    account_id: acct?.id || '',
    provider: acct?.provider || '',
    endpoint: acct?.endpoint || '',
    model: acct?.model || '',
  });
}

for (const sel of ['#red-qa', '#red-emails', '#red-phones', '#red-urls', '#red-ids']) {
  $(sel).onchange = requestPreview;
}
$('#red-custom').oninput = requestPreview;
$('#confirm-sharing').onchange = updateApproveButton;

function send(message) {
  window.webkit.messageHandlers.library.postMessage(JSON.stringify(message));
}

$('#notice button').onclick = () => notice('');
$('#choose').onclick = () => send({ action: 'choose' });
$('#cancel').onclick = () => importDialog.close();

$('#open-accounts').onclick = () => {
  dialogFeedback('#account-feedback', '');
  clearPendingSigninDom();
  accountsDialog.showModal();
  send({ action: 'accounts_state' });
};
$('#close-accounts').onclick = () => {
  clearPendingSigninDom();
  accountsDialog.close();
};
accountsDialog.addEventListener('cancel', () => clearPendingSigninDom());
accountsDialog.addEventListener('close', () => clearPendingSigninDom());
$('#pending-signin-open').onclick = () => {
  if (!pendingSigninAttemptId) return;
  send({ action: 'reopen_chatgpt_signin', attempt_id: pendingSigninAttemptId });
};
$('#pending-signin-copy').onclick = () => {
  if (!pendingSigninAttemptId) return;
  send({ action: 'copy_chatgpt_signin', attempt_id: pendingSigninAttemptId });
};

$('#open-mapper').onclick = () => {
  if (!chapter) return;
  $('#confirm-sharing').checked = false;
  requestPreview();
  consentDialog.showModal();
};
$('#cancel-consent').onclick = () => {
  previewRequest++;
  consentPreview = null;
  consentBinding = null;
  consentDialog.close();
};
$('#open-pack-import').onclick = () => {
  if (!chapter) return;
  navEpoch++;
  consentDialog.close();
  clearPackState();
  activePackLecture = chapter.id;
  activePackId = '';
  $('#copy-pack').disabled = true;
  $('#pack-reply').value = '';
  dialogFeedback('#pack-feedback', '');
  packDialog.showModal();
};
$('#approve-map').onclick = () => {
  if (
    !consentBinding ||
    !consentPreview ||
    activeModelRequest != null ||
    consentBinding.lecture !== chapter?.id ||
    consentPreview.lecture_id !== chapter?.id
  ) return;
  const reqId = ++mapRequest;
  activeModelRequest = { id: reqId, lecture: consentBinding.lecture, nav: navEpoch };
  const bound = consentBinding;
  const preview = consentPreview;
  consentDialog.close();
  notice('Mapping approved text… Stopping on error with no automatic switching.', false, true);
  send({
    action: 'run_map',
    lecture: bound.lecture,
    account_id: bound.account_id,
    expected_provider: bound.provider,
    expected_endpoint: bound.endpoint,
    expected_model: bound.model,
    options: redactionOptions(),
    approved_sha256: preview.sha256,
    sharing_confirmed: $('#confirm-sharing').checked,
    request_id: reqId,
  });
};

$('#copy-pack').onclick = () => {
  if (activePackLecture == null || !activePackId || activePackLecture !== chapter?.id) {
    dialogFeedback('#pack-feedback', 'No approved Prompt Pack is open for this lecture.', true);
    return;
  }
  send({ action: 'copy_pack', lecture: activePackLecture, pack_id: activePackId });
};
$('#close-pack').onclick = () => {
  clearPackState();
  packDialog.close();
};
packDialog.addEventListener('cancel', () => clearPackState());
packDialog.addEventListener('close', () => clearPackState());
$('#submit-pack').onclick = () => {
  if (!chapter || activePackLecture !== chapter.id || activePackImportRequest != null) return;
  const reqId = ++mapRequest;
  activePackImportRequest = { id: reqId, lecture: activePackLecture, pack_id: activePackId, gen: packDialogGen };
  $('#submit-pack').disabled = true;
  send({
    action: 'import_prompt_pack',
    lecture: activePackLecture,
    pack_id: activePackId,
    raw_json: $('#pack-reply').value,
    request_id: reqId,
  });
};

$('#details').onsubmit = event => {
  event.preventDefault();
  importDialog.close();
  importBusy = true;
  $('#choose').disabled = true;
  notice('Importing locally… You can keep reading.', false, true);
  send({ action: 'import', course: fields.course.value, title: fields.title.value, day: fields.day.value });
};

window.receive = message => {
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
    importBusy = false;
    $('#choose').disabled = false;
    if (hasActiveHandoff()) {
      notice('Lecture imported. Finish your open dialog before opening it.');
      refreshCatalog().catch(showError);
    } else {
      notice('');
      loadLibrary(message.value, true).catch(showError);
    }
  } else if (message.event === 'import_error') {
    importBusy = false;
    $('#choose').disabled = false;
    notice(message.value, true);
  } else if (message.event === 'accounts') {
    accountState = message.value;
    renderAccounts();
    if (consentDialog.open) {
      const current = selectedAccount();
      if (!consentBinding && current) {
        requestPreview();
      } else if (
        consentBinding &&
        (!current || current.id !== consentBinding.account_id || current.model !== consentBinding.model || current.endpoint !== consentBinding.endpoint)
      ) {
        requestPreview();
      }
    }
  } else if (message.event === 'account_notice') {
    dialogFeedback('#account-feedback', message.value, false);
    notice(message.value, false);
  } else if (message.event === 'account_error') {
    if (accountsDialog.open) dialogFeedback('#account-feedback', message.value, true);
    else notice(message.value, true);
  } else if (message.event === 'chatgpt_signin_state') {
    if (!message.value) {
      if (message.attempt_seq != null && Number(message.attempt_seq) < latestSigninSeq) return;
      clearPendingSigninDom();
      return;
    }
    const seq = Number(message.value.attempt_seq || 0);
    if (seq && (seq <= maxEndedSeq || seq < latestSigninSeq)) return;
    if (seq > latestSigninSeq) latestSigninSeq = seq;
    activeSigninAttemptId = String(message.value.attempt_id);
    loginBusy = true;
    renderAccounts();
    if (accountsDialog.open) showPendingSignin(message.value);
    else clearPendingSigninDom();
  } else if (message.event === 'chatgpt_signin_status') {
    const seq = message.attempt_seq != null ? Number(message.attempt_seq) : 0;
    if (seq && (seq <= maxEndedSeq || seq < latestSigninSeq)) return;
    if (!activeSigninAttemptId || message.attempt_id !== activeSigninAttemptId) return;
    if (message.status === 'stale') {
      clearPendingSigninDom();
      return;
    }
    if (pendingSigninAttemptId === activeSigninAttemptId && accountsDialog.open) {
      setPendingSigninStatus(message.value, Boolean(message.error));
    }
  } else if (message.event === 'chatgpt_signin_cleared') {
    const seq = message.attempt_seq != null ? Number(message.attempt_seq) : 0;
    if (seq && seq < latestSigninSeq) return;
    if (seq > maxEndedSeq) maxEndedSeq = seq;
    if (activeSigninAttemptId && message.attempt_id && message.attempt_id !== activeSigninAttemptId) return;
    clearPendingSigninDom();
  } else if (message.event === 'login_done') {
    const seq = message.attempt_seq != null ? Number(message.attempt_seq) : 0;
    if (seq && seq < latestSigninSeq) return;
    if (seq > maxEndedSeq) maxEndedSeq = seq;
    if (activeSigninAttemptId && message.attempt_id && message.attempt_id !== activeSigninAttemptId) return;
    loginBusy = false;
    activeSigninAttemptId = '';
    clearPendingSigninDom();
    renderAccounts();
  } else if (message.event === 'consent_preview') {
    if (message.value.request_id !== previewRequest || message.value.lecture_id !== chapter?.id) return;
    consentPreview = message.value;
    const totalRedacted = Object.values(consentPreview.redacted_counts).reduce((a, b) => a + b, 0);
    $('#preview-stats').textContent = `${consentPreview.passage_count} passages · ${consentPreview.char_count} chars · ${totalRedacted} redacted`;
    $('#preview-digest').textContent = `sha256: ${consentPreview.sha256.slice(0, 16)}…`;
    $('#consent-preview').textContent = consentPreview.outgoing_text;
    updateApproveButton();
  } else if (message.event === 'consent_error') {
    if (consentDialog.open) dialogFeedback('#consent-feedback', message.value, true);
    else notice(message.value, true);
  } else if (message.event === 'prompt_pack_ready') {
    if (
      !activeModelRequest ||
      message.request_id !== activeModelRequest.id ||
      message.lecture !== chapter?.id ||
      activeModelRequest.nav !== navEpoch
    ) {
      if (activeModelRequest && message.request_id === activeModelRequest.id) activeModelRequest = null;
      if (message.value?.pack_id) {
        send({ action: 'clear_pack', lecture: message.lecture, pack_id: message.value.pack_id });
      }
      if (consentDialog.open) updateApproveButton();
      notice('');
      return;
    }
    activeModelRequest = null;
    if (consentDialog.open) updateApproveButton();
    notice('');
    activePackLecture = message.lecture;
    activePackId = message.value.pack_id || '';
    $('#copy-pack').disabled = !activePackId;
    $('#pack-prompt').value = message.value.prompt_text;
    $('#pack-reply').value = '';
    dialogFeedback('#pack-feedback', '');
    packDialog.showModal();
  } else if (message.event === 'mapped') {
    const isPackImport = message.source === 'pack_import';
    const matchesModel = activeModelRequest && message.request_id === activeModelRequest.id;
    const matchesPack = activePackImportRequest && message.request_id === activePackImportRequest.id;
    if (matchesModel) {
      activeModelRequest = null;
      if (consentDialog.open) updateApproveButton();
    }
    if (matchesPack) {
      const sameDialog = packDialogGen === activePackImportRequest.gen;
      activePackImportRequest = null;
      $('#submit-pack').disabled = false;
      if (isPackImport && sameDialog && packDialog.open) {
        clearPackState();
        packDialog.close();
      }
    }
    if (!matchesModel && !matchesPack) return;
    if (message.lecture !== chapter?.id) {
      notice(`Concept map saved for another lecture (${message.value.verified_count} verified, ${message.value.flagged_count} flagged).`);
      return;
    }
    notice(`Concept map saved (${message.value.verified_count} verified, ${message.value.flagged_count} flagged).`);
    currentMap = message.value;
    renderConceptMap();
    setContextTab('map');
  } else if (message.event === 'copied') {
    if (message.lecture === activePackLecture && message.pack_id && message.pack_id === activePackId) {
      dialogFeedback('#pack-feedback', 'Approved Prompt Pack copied to clipboard.', false);
    }
    notice('Approved Prompt Pack copied to clipboard.');
  } else if (message.event === 'pack_error') {
    const matchesImport = activePackImportRequest && message.request_id === activePackImportRequest.id;
    let sameDialog = false;
    if (matchesImport) {
      sameDialog = packDialogGen === activePackImportRequest.gen;
      activePackImportRequest = null;
      $('#submit-pack').disabled = false;
    } else if (!message.pack_id || message.pack_id !== activePackId || message.lecture !== activePackLecture) {
      return;
    } else {
      sameDialog = true;
    }
    if (sameDialog && packDialog.open) dialogFeedback('#pack-feedback', message.value, true);
    else notice(message.value, true);
  } else if (message.event === 'map_error') {
    if (activeModelRequest && message.request_id === activeModelRequest.id) {
      activeModelRequest = null;
      if (consentDialog.open) updateApproveButton();
    }
    notice(message.value, true);
  } else {
    notice(message.value, true);
  }
};
loadLibrary().catch(showError);
