'use strict';
const $ = selector => document.querySelector(selector);
const audio = $('audio');
const search = $('#search');
const seek = $('#seek');
const importDialog = $('#import-dialog');
const accountsDialog = $('#accounts-dialog');
const consentDialog = $('#consent-dialog');
const packDialog = $('#pack-dialog');
const notesConsentDialog = $('#notes-consent-dialog');
const renameDialog = $('#rename-dialog');
const renameForm = $('#rename-form');
const renameTitleInput = $('#rename-title-input');
const deleteDialog = $('#delete-dialog');
const fields = $('#details').elements;
const MAX_TITLE_UTF16 = 240;

let chapters = [], chapter, rows = [], active, pendingSeek, request = 0, catalogSeq = 0;
let accountState = { vault_backend: '', selected_id: null, accounts: [], catalog: [] };
let currentMap = null, currentNotes = null, contextTab = 'timeline';
let gemmaFiles = { present: false, bytes: 0 };
let readerMode = 'notes', activeConceptIndex = null, activeSectionId = null, returnTarget = null;
const hiddenReconstructions = new Set();
let previewRequest = 0, consentPreview = null, consentBinding = null;
let notesPreviewRequest = 0, notesPreview = null, notesBinding = null, activeNotesRequest = null;
let mapRequest = 0, activeModelRequest = null, activePackImportRequest = null;
let activePackLecture = null, activePackId = '', packDialogGen = 0;
let deleteBusy = false, deleteTarget = null, activeDeleteRequest = null, deleteRequestSeq = 0, deleteReturnFocusId = '';
let renameBusy = false, renameTarget = null, activeRenameRequest = null, renameRequestSeq = 0, renameReturnFocusId = '';
let importBusy = false, loginBusy = false, navEpoch = 0;
let pendingSigninAttemptId = '', activeSigninAttemptId = '', latestSigninSeq = 0, maxEndedSeq = 0;

function element(tag, text, style) {
  const item = document.createElement(tag);
  if (text != null) item.textContent = text;
  if (style) item.className = style;
  return item;
}

function makeIconSvg(pathD) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 20 20');
  svg.setAttribute('aria-hidden', 'true');
  const path = document.createElementNS('http://www.w3.org/2000/svg', 'path');
  path.setAttribute('d', pathD);
  svg.append(path);
  return svg;
}

function isClassChangeBusy() {
  return deleteBusy || renameBusy;
}

function isSearching() {
  return Boolean(search.value.trim());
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
  const short = acct.retired ? 'Retired account' : {
    chatgpt_plan: acct.model ? `ChatGPT · ${acct.model}` : 'ChatGPT',
    claude_api: acct.model ? `Claude · ${acct.model}` : 'Claude',
    prompt_pack: 'Prompt Pack',
  }[acct.provider] || acct.label;
  chip.textContent = short;
}

function formatBytes(bytes) {
  const n = Number(bytes || 0);
  if (n >= 1e9) return `${(n / 1e9).toFixed(2)} GB`;
  if (n >= 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MiB`;
  if (n >= 1024) return `${(n / 1024).toFixed(0)} KiB`;
  return `${n} B`;
}

let claudeKeyDraft = '';

function renderGemmaCleanup() {
  const box = $('#gemma-cleanup');
  if (!gemmaFiles.present) {
    box.hidden = true;
    box.replaceChildren();
    return;
  }
  box.hidden = false;
  const btn = element('button', `Delete downloaded Gemma files (${formatBytes(gemmaFiles.bytes)})`);
  btn.type = 'button';
  btn.id = 'delete-gemma-files';
  let armed = false;
  btn.onclick = () => {
    if (!armed) {
      armed = true;
      btn.textContent = 'Click again to delete the Gemma model files for good';
      return;
    }
    btn.disabled = true;
    send({ action: 'delete_gemma_files' });
  };
  const odd = Array.isArray(gemmaFiles.unexpected) ? gemmaFiles.unexpected : [];
  box.replaceChildren(
    element('p', 'Gemma is retired and no longer used. Its downloaded files stay on disk until you delete them here.', 'muted-small'),
    ...(odd.length ? [element('p', `These entries are not plain Gemma files, so deletion will stop until you remove them yourself: ${odd.join(', ')}`, 'warn-text')] : []),
    btn
  );
}

function renderProviderGrid() {
  const grid = $('#provider-grid');
  const catalog = accountState.catalog || [];
  renderGemmaCleanup();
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
    } else if (entry.id === 'claude_api') {
      const keyLabel = element('label', 'Anthropic API key');
      const keyInput = element('input');
      keyInput.id = 'claude-key';
      keyInput.type = 'password';
      keyInput.autocomplete = 'off';
      keyInput.spellcheck = false;
      keyInput.placeholder = 'sk-ant-…';
      keyInput.value = claudeKeyDraft;
      keyInput.oninput = () => { claudeKeyDraft = keyInput.value; };
      keyLabel.append(keyInput);
      const btn = element('button', 'Check and save key');
      btn.type = 'button';
      btn.onclick = () => {
        const key = claudeKeyDraft;
        claudeKeyDraft = '';
        keyInput.value = '';
        dialogFeedback('#account-feedback', 'Checking the key with Anthropic. No lecture text is sent.', false);
        send({ action: 'connect_claude', api_key: key, model: '' });
      };
      card.append(keyLabel, btn);
    } else if (entry.id === 'prompt_pack') {
      const btn = element('button', 'Use manual Prompt Pack');
      btn.type = 'button';
      btn.onclick = () => send({ action: 'connect_prompt_pack' });
      card.append(btn);
    }
    return card;
  }));
}

let sampleTest = null;

// Two clicks: the first shows what the bundled sample test would cost, the second sends it. No lecture of yours is read or changed.
function sampleTestButton(acct) {
  const armed = sampleTest && sampleTest.account_id === acct.id && sampleTest.sha256;
  const btn = element('button', armed ? `Send bundled sample (${sampleTest.cost}) · click to confirm` : 'Test with bundled sample');
  btn.type = 'button';
  btn.id = 'sample-test';
  btn.onclick = () => {
    if (!armed) {
      sampleTest = { account_id: acct.id, sha256: '', cost: '' };
      btn.disabled = true;
      send({ action: 'preview_sample_test', account_id: acct.id });
      return;
    }
    const approved = sampleTest;
    sampleTest = null;
    btn.disabled = true;
    dialogFeedback('#account-feedback', 'Sending the bundled sample to your selected provider…', false);
    send({ action: 'run_sample_test', account_id: approved.account_id, approved_sha256: approved.sha256, max_cost_usd: '' });
  };
  return btn;
}

function renderAccounts() {
  updateAccountChip();
  $('#vault-badge').textContent = accountState.vault_backend ? `Vault: ${accountState.vault_backend}` : 'Vault ready';
  if (accountState.error) dialogFeedback('#account-feedback', accountState.error, true);
  renderProviderGrid();

  const list = $('#account-list');
  if (!accountState.accounts.length) {
    list.replaceChildren(element('p', 'No account connected or selected. Pick ChatGPT plan or Claude below to write study notes.', 'empty-note'));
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
    if (acct.retired) info.append(element('small', 'Retired: this account type is no longer used. Choose ChatGPT plan or Claude.', 'warn-text'));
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
      usageBtn.onclick = () => send({ action: 'open_usage', provider: 'chatgpt_plan' });
      actions.append(reconBtn, usageBtn);
    }
    if (acct.provider === 'claude_api') {
      const usageBtn = element('button', 'Usage');
      usageBtn.type = 'button';
      usageBtn.onclick = () => send({ action: 'open_usage', provider: 'claude_api' });
      actions.append(usageBtn);
    }
    if (NOTES_PROVIDERS.includes(acct.provider) && !acct.retired && acct.id === accountState.selected_id) {
      actions.append(sampleTestButton(acct));
    }
    const useBtn = element('button', acct.id === accountState.selected_id ? 'Selected' : 'Use');
    useBtn.type = 'button';
    useBtn.disabled = acct.retired || acct.id === accountState.selected_id;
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
  const ticket = ++catalogSeq;
  const [catalog, courses] = await Promise.all([
    read('catalog'),
    read('courses').catch(() => null),
  ]);
  if (ticket !== catalogSeq) return false;
  chapters = catalog;
  const known = new Set([...(Array.isArray(courses) ? courses : []), ...chapters.map(c => c.course)]);
  $('#known').replaceChildren(...Array.from(known, name => new Option(name)));
  renderChapterList();
  return true;
}

function renderChapterList() {
  if (!chapters.length) {
    $('#chapters').replaceChildren(element('p', 'No classes in this library yet.', 'empty-note'));
    return;
  }
  const searching = isSearching();
  const busy = isClassChangeBusy();
  $('#chapters').replaceChildren(...chapters.map(c => {
    const isCurrent = c.id === chapter?.id;
    const row = element('div', null, 'chapter-row' + (isCurrent ? ' is-current' : '') + (isCurrent && !searching ? ' has-actions' : ''));
    row.dataset.lectureId = String(c.id);

    const item = element('button', null, 'chapter');
    item.type = 'button';
    item.id = `chapter-${c.id}`;
    item.disabled = busy;
    item.setAttribute('aria-current', isCurrent);
    const meta = [day(c.day)];
    if (c.seconds) meta.push(time(c.seconds));
    if (c.gaps) meta.push(count(c.gaps, 'gap'));
    const top = element('div', null, 'chapter-top');
    top.append(element('span', c.course, 'code'));
    item.append(top, element('span', c.title, 'chapter-title'), element('small', meta.join(' · ')));
    item.onclick = () => {
      if (isClassChangeBusy()) return;
      openChapter(c.id).catch(showError);
    };
    row.append(item);

    if (isCurrent && !searching) {
      const actions = element('div', null, 'chapter-actions');
      const editBtn = element('button', null, 'chapter-action');
      editBtn.type = 'button';
      editBtn.id = `sidebar-rename-${c.id}`;
      editBtn.title = 'Rename class';
      editBtn.setAttribute('aria-label', `Rename class ${c.title}`);
      editBtn.disabled = busy;
      editBtn.append(makeIconSvg('M13.5 3.5l3 3L6.5 16.5H3.5v-3L13.5 3.5z'));
      editBtn.onclick = () => {
        if (isClassChangeBusy()) return;
        openRenameDialog(editBtn.id);
      };

      const delBtn = element('button', null, 'chapter-action danger-icon');
      delBtn.type = 'button';
      delBtn.id = `sidebar-delete-${c.id}`;
      delBtn.title = 'Delete class';
      delBtn.setAttribute('aria-label', `Delete class ${c.title}`);
      delBtn.disabled = busy;
      delBtn.append(makeIconSvg('M3.5 5.5h13M7.5 5.5V3.5h5v2M5.5 5.5l.8 11h7.4l.8-11'));
      delBtn.onclick = () => {
        if (isClassChangeBusy()) return;
        openDeleteDialog(delBtn.id);
      };

      actions.append(editBtn, delBtn);
      row.append(actions);
    }
    return row;
  }));
}

function syncClassActionVisibility() {
  const show = Boolean(chapter && !isSearching());
  const busy = isClassChangeBusy();
  $('#rename-class').hidden = !show;
  $('#rename-class').disabled = !show || busy;
  $('#delete-class').hidden = !show;
  $('#delete-class').disabled = !show || busy;
  for (const row of document.querySelectorAll('#chapters .chapter-row')) {
    const isCurrent = Number(row.dataset.lectureId) === chapter?.id;
    row.classList.toggle('is-current', isCurrent);
    row.querySelector('.chapter')?.setAttribute('aria-current', isCurrent);
    const existing = row.querySelector('.chapter-actions');
    if (isCurrent && show && !existing) {
      renderChapterList();
      return;
    }
    if ((!isCurrent || !show) && existing) {
      existing.remove();
      row.classList.remove('has-actions');
    }
  }
}

function patchChapterLabels(updated) {
  const row = document.querySelector(`#chapters .chapter-row[data-lecture-id="${updated.id}"]`);
  if (row) {
    const codeEl = row.querySelector('.code');
    if (codeEl) codeEl.textContent = updated.course;
    const titleEl = row.querySelector('.chapter-title');
    if (titleEl) titleEl.textContent = updated.title;
    const metaEl = row.querySelector('small');
    if (metaEl) {
      const meta = [day(updated.day)];
      if (updated.seconds) meta.push(time(updated.seconds));
      if (updated.gaps) meta.push(count(updated.gaps, 'gap'));
      metaEl.textContent = meta.join(' · ');
    }
    const editBtn = row.querySelector(`#sidebar-rename-${updated.id}`);
    if (editBtn) editBtn.setAttribute('aria-label', `Rename class ${updated.title}`);
    const delBtn = row.querySelector(`#sidebar-delete-${updated.id}`);
    if (delBtn) delBtn.setAttribute('aria-label', `Delete class ${updated.title}`);
  }
  if (chapter?.id === updated.id && !isSearching()) {
    $('#kicker').textContent = [updated.course, day(updated.day), updated.sample ? 'Sample' : ''].filter(Boolean).join(' · ');
    $('main h1').textContent = updated.title;
    $('#meta').textContent = [count(rows.length, 'passage'), 'English',
      updated.seconds ? 'Local audio' : 'Transcript only', count(updated.gaps, 'gap')].join(' · ');
  }
}

function hasActiveHandoff() {
  return packDialog.open || activePackImportRequest != null || consentDialog.open || notesConsentDialog.open || renameDialog.open || deleteDialog.open;
}

function busyReasonForDelete() {
  if (deleteBusy) return 'Another class deletion is already in progress.';
  if (renameBusy) return 'Wait for the class rename to finish before deleting a class.';
  if (importBusy) return 'Wait for the current import and transcription to finish before deleting a class.';
  if (activeModelRequest != null) return 'Wait for mapping to finish before deleting a class.';
  if (activePackImportRequest != null) return 'Wait for Prompt Pack validation to finish before deleting a class.';
  if (activeNotesRequest != null) return 'Wait for study notes generation or cancellation to finish before deleting a class.';
  if (consentDialog.open || packDialog.open || notesConsentDialog.open || renameDialog.open) {
    return 'Finish or close the open dialog before deleting a class.';
  }
  return '';
}

function busyReasonForRename() {
  if (renameBusy) return 'Another class rename is already in progress.';
  if (deleteBusy) return 'Wait for class deletion to finish before renaming a class.';
  if (importBusy) return 'Wait for the current import and transcription to finish before renaming a class.';
  if (activeModelRequest != null) return 'Wait for mapping to finish before renaming a class.';
  if (activePackImportRequest != null) return 'Wait for Prompt Pack validation to finish before renaming a class.';
  if (activeNotesRequest != null) return 'Wait for study notes generation or cancellation to finish before renaming a class.';
  if (consentDialog.open || packDialog.open || notesConsentDialog.open || deleteDialog.open) {
    return 'Finish or close the open dialog before renaming a class.';
  }
  return '';
}

function pickFallbackChapter(deleted, list) {
  const surviving = list.filter(c => c.id !== deleted.id);
  if (!surviving.length) return null;
  const sameCourse = list.filter(c => c.course === deleted.course);
  const idx = sameCourse.findIndex(c => c.id === deleted.id);
  if (idx >= 0) {
    if (idx + 1 < sameCourse.length) return sameCourse[idx + 1].id;
    if (idx - 1 >= 0) return sameCourse[idx - 1].id;
  }
  return surviving[0].id;
}

function detachPlayback() {
  audio.pause();
  pendingSeek = null;
  audio.removeAttribute('src');
  audio.load();
  updatePlay();
  meter(0);
}

function clearReaderState() {
  chapter = undefined;
  rows = [];
  active = undefined;
  currentMap = null;
  currentNotes = null;
  activeConceptIndex = null;
  activeSectionId = null;
  returnTarget = null;
  $('#return-bar').hidden = true;
  detachPlayback();
  $('#player').hidden = true;
  $('#duration').textContent = '';
  seek.max = 0;
  $('#hint').textContent = '';
  $('#timeline').replaceChildren();
  $('#concept-map').replaceChildren();
  $('#study-notes').replaceChildren();
  $('#explanation').replaceChildren();
  $('#passages').replaceChildren();
  $('#kicker').textContent = '';
  $('main h1').textContent = '';
  $('#meta').textContent = '';
  $('#rename-class').hidden = true;
  $('#rename-class').disabled = true;
  $('#delete-class').hidden = true;
  $('#delete-class').disabled = true;
}

function showEmptyLibrary(refreshFailed = false) {
  clearReaderState();
  search.value = '';
  search.disabled = true;
  $('#open-mapper').disabled = true;
  $('#choose').disabled = importBusy;
  $('#open-accounts').disabled = false;
  $('#reader .heading').hidden = true;
  $('#study-notes').hidden = true;
  $('#explanation').hidden = true;
  $('#passages').hidden = true;
  const empty = $('#empty-library');
  empty.hidden = false;
  const titleEl = empty.querySelector('h3');
  const bodyEl = empty.querySelector('p');
  const refreshBtn = $('#empty-refresh-btn');
  if (refreshFailed) {
    titleEl.textContent = 'Library needs a refresh';
    bodyEl.textContent = 'The class was deleted, but the library list could not be refreshed. Refresh to inspect the remaining classes.';
    refreshBtn.hidden = false;
    refreshBtn.focus();
  } else {
    titleEl.textContent = 'Your library is empty';
    bodyEl.textContent = 'Import a local audio recording or transcript to start a new class. Previously used course names stay available in Import.';
    refreshBtn.hidden = true;
    $('#empty-import-btn').focus();
  }
  renderChapterList();
}

function setNavigationFrozen(frozen) {
  for (const btn of document.querySelectorAll('#chapters .chapter, #chapters .chapter-action')) btn.disabled = frozen;
  for (const sel of ['#view-notes', '#view-explanation', '#view-transcript', '#tab-timeline', '#tab-map', '#open-mapper', '#choose', '#search']) {
    const el = $(sel);
    if (el) el.disabled = frozen || (sel === '#search' && !chapters.length) || (sel === '#open-mapper' && !chapter);
  }
  $('#rename-class').disabled = frozen || !chapter || isSearching();
  $('#delete-class').disabled = frozen || !chapter || isSearching();
}

async function loadLibrary(selected, auto = false) {
  const ticket = ++request;
  const fresh = await refreshCatalog();
  if (!fresh || ticket !== request) return;
  if (auto && hasActiveHandoff()) {
    notice('Lecture imported. Finish your open dialog before opening it.');
    return;
  }
  if (!chapters.length) {
    showEmptyLibrary(false);
    send({ action: 'accounts_state' });
    return;
  }
  $('#empty-library').hidden = true;
  $('#reader .heading').hidden = false;
  const targetId = (selected != null && chapters.some(c => c.id === selected)) ? selected : chapters[0].id;
  if (ticket === request) await openChapter(targetId, undefined, auto);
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
  if (!chapters.some(c => c.id === id)) return;
  if (chapter?.id !== id) {
    if (auto && hasActiveHandoff()) return;
    if (!auto) navEpoch++;
    const prevNav = navEpoch;
    const [passages, mapData, notesData] = await Promise.all([
      read(`passages/${id}`),
      read(`concept-map/${id}`).catch(() => null),
      read(`study-notes/${id}`).catch(() => null),
    ]);
    if (ticket !== request) return;
    if (hasActiveHandoff() || navEpoch !== prevNav) {
      if (auto) notice('Lecture imported. Finish your open dialog before opening it.');
      return;
    }
    const nextChapter = chapters.find(c => c.id === id);
    if (!nextChapter) return;
    navEpoch++;
    clearPackState();
    invalidateConsentDialog();
    if (packDialog.open) packDialog.close();
    $('#empty-library').hidden = true;
    $('#reader .heading').hidden = false;
    chapter = nextChapter;
    rows = passages;
    currentMap = mapData;
    currentNotes = notesData;
    activeConceptIndex = null;
    activeSectionId = null;
    returnTarget = null;
    $('#return-bar').hidden = true;
    active = rows[0];
    detachPlayback();
    if (chapter.seconds) audio.src = `audio/${chapter.id}`;
    audio.load();
    $('#player').hidden = !chapter.seconds;
    $('#hint').textContent = chapter.seconds ? 'Select a passage or context point to seek local audio.' :
      'Transcript only · Select a context point to find its passage.';
    $('#duration').textContent = time(chapter.seconds);
    seek.max = chapter.seconds || 0;
    meter(0);
    renderChapterList();
    $(`#chapter-${id}`)?.scrollIntoView({ block: 'nearest' });
    renderTimeline();
    renderConceptMap();
    renderStudyNotes();
    renderExplanation();
    setReaderMode('notes');
  }
  search.value = '';
  showPassages();
  if (target) {
    setReaderMode('transcript');
    jump(rows.find(p => p.id === target));
  } else {
    $('#reader').scrollTop = 0;
  }
}

function setContextTab(tab) {
  contextTab = tab;
  $('#tab-timeline').setAttribute('aria-selected', tab === 'timeline');
  $('#tab-map').setAttribute('aria-selected', tab === 'map');
  $('#timeline').hidden = tab !== 'timeline';
  $('#concept-map').hidden = tab !== 'map';
}

function setReaderMode(mode) {
  readerMode = (mode === 'explanation' || mode === 'transcript') ? mode : 'notes';
  $('#view-notes').setAttribute('aria-selected', readerMode === 'notes');
  $('#view-explanation').setAttribute('aria-selected', readerMode === 'explanation');
  $('#view-transcript').setAttribute('aria-selected', readerMode === 'transcript');
  $('#study-notes').hidden = readerMode !== 'notes';
  $('#explanation').hidden = readerMode !== 'explanation';
  $('#passages').hidden = readerMode !== 'transcript';
  if (readerMode !== 'transcript') {
    $('#return-bar').hidden = true;
  }
  document.querySelectorAll('.map-read-btn').forEach(btn => {
    const idx = Number(btn.dataset.conceptIndex);
    const isActive = readerMode === 'explanation' && activeConceptIndex === idx;
    btn.classList.toggle('active', isActive);
    btn.textContent = isActive ? 'Reading explanation' : 'Read explanation';
  });
}

function openNotesSection(sectionId) {
  activeSectionId = sectionId;
  search.value = '';
  setReaderMode('notes');
  document.querySelectorAll('.notes-section').forEach(sec => {
    sec.classList.toggle('active', sec.dataset.sectionId === sectionId);
  });
  const targetSec = document.getElementById(`notes-sec-${sectionId}`);
  if (targetSec) {
    targetSec.scrollIntoView({ block: 'nearest' });
    const heading = targetSec.querySelector('h3');
    if (heading) heading.focus({ preventScroll: true });
  }
}

function openExplanationForConcept(index) {
  activeConceptIndex = index;
  search.value = '';
  setReaderMode('explanation');
  document.querySelectorAll('.exp-section').forEach(sec => {
    sec.classList.toggle('active', Number(sec.dataset.conceptIndex) === index);
  });
  const targetSec = document.getElementById(`exp-concept-${index}`);
  if (targetSec) {
    targetSec.scrollIntoView({ block: 'nearest' });
    const heading = targetSec.querySelector('h3');
    if (heading) heading.focus({ preventScroll: true });
  }
}

function viewSource(target, exactStart, origin) {
  const fromMode = origin.fromMode || readerMode || 'notes';
  returnTarget = {
    mode: fromMode,
    conceptIndex: origin.conceptIndex,
    sectionId: origin.sectionId,
    scrollTop: $('#reader').scrollTop,
    focusId: origin.focusId,
    title: origin.title,
  };
  setReaderMode('transcript');
  $('#return-label').textContent = `Checking source for: ${origin.title}`;
  $('#back-to-notes').textContent = fromMode === 'explanation' ? 'Back to explanation' : 'Back to notes';
  $('#return-bar').hidden = false;
  jump(target, exactStart);
  const passageEl = document.getElementById(`passage-${target.id}`);
  if (passageEl) passageEl.focus({ preventScroll: true });
}

function returnToSourceOrigin() {
  if (!returnTarget) return setReaderMode('notes');
  const saved = returnTarget;
  returnTarget = null;
  if (saved.mode === 'explanation') {
    activeConceptIndex = saved.conceptIndex;
    setReaderMode('explanation');
    $('#reader').scrollTop = saved.scrollTop;
    document.querySelectorAll('.exp-section').forEach(sec => {
      sec.classList.toggle('active', Number(sec.dataset.conceptIndex) === saved.conceptIndex);
    });
  } else {
    activeSectionId = saved.sectionId;
    setReaderMode('notes');
    $('#reader').scrollTop = saved.scrollTop;
    if (saved.sectionId) {
      document.querySelectorAll('.notes-section').forEach(sec => {
        sec.classList.toggle('active', sec.dataset.sectionId === saved.sectionId);
      });
    }
  }
  const btn = saved.focusId ? document.getElementById(saved.focusId) : null;
  if (btn) btn.focus({ preventScroll: true });
}

const MATH_NS = 'http://www.w3.org/1998/Math/MathML';
const SAFE_MATH_OPS = new Set([
  '=', '≠', '≈', '≡', '<', '>', '≤', '≥', '+', '-', '−', '±', '∓',
  '×', '·', '÷', '/', '(', ')', '[', ']', '{', '}', ',', '.', ';', ':',
  '∫', '∑', '∏', '∞', '→', '⇒', '⇔', '∂', '∇', '√', '∈', '∉', '⊂', '⊆',
  '|', '‖', '!', '′', "'", '⋯', '…', '∼', '⟨', '⟩', '∠'
]);

function mEl(tag, text) {
  const node = document.createElementNS(MATH_NS, tag);
  if (text != null) node.textContent = text;
  return node;
}

function buildMathNode(ast, depth = 0) {
  if (!ast || typeof ast !== 'object' || depth > 12) return mEl('mtext', '');
  switch (ast.type) {
    case 'mi': return mEl('mi', String(ast.value ?? ''));
    case 'mn': return mEl('mn', String(ast.value ?? ''));
    case 'mtext': return mEl('mtext', String(ast.value ?? ''));
    case 'mo': {
      const op = String(ast.value ?? '').trim();
      return mEl('mo', SAFE_MATH_OPS.has(op) ? op : '');
    }
    case 'mrow': {
      const row = mEl('mrow');
      (Array.isArray(ast.items) ? ast.items : []).forEach(child => row.append(buildMathNode(child, depth + 1)));
      return row;
    }
    case 'mfrac': {
      const frac = mEl('mfrac');
      frac.append(buildMathNode(ast.num, depth + 1), buildMathNode(ast.den, depth + 1));
      return frac;
    }
    case 'msub': {
      const sub = mEl('msub');
      sub.append(buildMathNode(ast.base, depth + 1), buildMathNode(ast.sub, depth + 1));
      return sub;
    }
    case 'msup': {
      const sup = mEl('msup');
      sup.append(buildMathNode(ast.base, depth + 1), buildMathNode(ast.sup, depth + 1));
      return sup;
    }
    case 'msubsup': {
      const ss = mEl('msubsup');
      ss.append(buildMathNode(ast.base, depth + 1), buildMathNode(ast.sub, depth + 1), buildMathNode(ast.sup, depth + 1));
      return ss;
    }
    case 'parens': {
      const row = mEl('mrow');
      const open = mEl('mo', '(');
      open.setAttribute('stretchy', 'true');
      const close = mEl('mo', ')');
      close.setAttribute('stretchy', 'true');
      row.append(open, buildMathNode(ast.inner, depth + 1), close);
      return row;
    }
    case 'int':
    case 'sum':
    case 'prod': {
      const row = mEl('mrow');
      const op = mEl('mo', { int: '∫', sum: '∑', prod: '∏' }[ast.type]);
      op.setAttribute('largeop', 'true');
      op.setAttribute('symmetric', 'true');
      const tag = ast.type === 'int' ? { both: 'msubsup', lo: 'msub', hi: 'msup' } : { both: 'munderover', lo: 'munder', hi: 'mover' };
      if (ast.lower && ast.upper) {
        const limits = mEl(tag.both);
        limits.append(op, buildMathNode(ast.lower, depth + 1), buildMathNode(ast.upper, depth + 1));
        row.append(limits);
      } else if (ast.lower) {
        const sub = mEl(tag.lo);
        sub.append(op, buildMathNode(ast.lower, depth + 1));
        row.append(sub);
      } else if (ast.upper) {
        const sup = mEl(tag.hi);
        sup.append(op, buildMathNode(ast.upper, depth + 1));
        row.append(sup);
      } else {
        row.append(op);
      }
      row.append(buildMathNode(ast.body, depth + 1));
      return row;
    }
    case 'cases': {
      const row = mEl('mrow');
      const brace = mEl('mo', '{');
      brace.setAttribute('stretchy', 'true');
      const table = mEl('mtable');
      table.setAttribute('columnalign', 'left left');
      (Array.isArray(ast.rows) ? ast.rows : []).forEach(r => {
        const tr = mEl('mtr');
        const td1 = mEl('mtd');
        td1.append(buildMathNode(r.expr, depth + 1));
        const td2 = mEl('mtd');
        td2.append(buildMathNode(r.cond, depth + 1));
        tr.append(td1, td2);
        table.append(tr);
      });
      row.append(brace, table);
      return row;
    }
    default:
      return mEl('mtext', '');
  }
}

function renderMathBlock(mathObj) {
  const wrap = element('div', null, 'exp-math-wrap');
  const box = element('div', null, mathObj.boxed ? 'exp-math-box' : '');
  const math = mEl('math');
  math.setAttribute('display', 'block');
  math.setAttribute('aria-label', mathObj.spoken || mathObj.text || 'Equation');
  math.append(buildMathNode(mathObj.expr, 0));
  box.append(math);
  wrap.append(box);

  if (mathObj.text) {
    const details = element('details', null, 'exp-math-fallback');
    details.append(element('summary', 'Plain text'), element('code', mathObj.text));
    wrap.append(details);
  }
  return wrap;
}

function sourceTimeLabel(span, target) {
  if (span.start != null) return time(span.start);
  if (target) {
    const idx = rows.findIndex(r => r.id === target.id);
    if (idx >= 0) return `Note ${idx + 1}`;
  }
  return 'Untimed';
}

function makeSourceButton(span, { id, labelPrefix = 'View source', isQual = false, origin }) {
  const target = rows.find(r => r.id === span.passage_id);
  const btn = element('button', null, 'exp-source-btn' + (isQual ? ' qual' : ''));
  btn.type = 'button';
  if (id) btn.id = id;
  const label = span.verified ? labelPrefix : 'Flagged source';
  btn.append(element('span', label), element('time', sourceTimeLabel(span, target)));
  btn.disabled = !span.verified || !target;
  if (span.verified && target) {
    btn.onclick = () => viewSource(target, span.start, origin);
  }
  return btn;
}

function attrLabel(attr) {
  return {
    paraphrase: 'AI paraphrase of lecture',
    verbatim: 'Verbatim quote',
    excerpt: 'Source excerpt',
    gap: 'Missing explanation',
    unclear: 'Notation unclear',
    conflict: 'Audio vs transcript mismatch',
  }[attr] || 'AI paraphrase of lecture';
}

function appendReconstructions(secEl, sec) {
  const recs = Array.isArray(sec.reconstructions) ? sec.reconstructions : [];
  recs.forEach(rec => {
    if (!rec.allowed || !Array.isArray(rec.steps) || !rec.steps.length) {
      const withheldBox = element('div', null, 'notes-rec-withheld');
      withheldBox.append(element('span', 'Gap preserved · AI reconstruction withheld', 'notes-rec-scope'));
      secEl.append(withheldBox);
      return;
    }
    const key = `${chapter ? chapter.id : 0}:${rec.id}`;
    const isHidden = hiddenReconstructions.has(key);
    const card = element('aside', null, 'notes-reconstruction' + (isHidden ? ' collapsed' : ''));
    card.setAttribute('aria-label', rec.label || 'AI reconstruction · not spoken');
    card.dataset.recId = rec.id;

    const rHead = element('div', null, 'notes-rec-head');
    const badges = element('div', null, 'notes-rec-badges');
    badges.append(element('span', rec.label || 'AI reconstruction · not spoken', 'notes-rec-badge'));
    badges.append(element('span', 'Structural check only · math not verified', 'notes-rec-scope'));
    const toggle = element('button', isHidden ? 'Show reconstruction' : 'Hide reconstruction', 'notes-rec-toggle');
    toggle.type = 'button';
    toggle.setAttribute('aria-expanded', String(!isHidden));
    toggle.onclick = () => {
      if (hiddenReconstructions.has(key)) hiddenReconstructions.delete(key);
      else hiddenReconstructions.add(key);
      renderStudyNotes();
    };
    rHead.append(badges, toggle);
    card.append(rHead);

    const ki = rec.known_inputs || {};
    if (ki.start?.expression || ki.end?.expression) {
      const inputsBox = element('div', null, 'notes-rec-inputs');
      inputsBox.append(element('strong', 'Known source inputs'));
      if (ki.start?.expression) {
        inputsBox.append(element('div', `From: ${ki.start.expression}`, 'notes-rec-input-line'));
      }
      if (ki.end?.expression) {
        inputsBox.append(element('div', `To: ${ki.end.expression}`, 'notes-rec-input-line'));
      }
      card.append(inputsBox);
    }

    if (!isHidden) {
      const stepList = element('ol', null, 'notes-rec-steps');
      rec.steps.forEach(st => {
        const li = element('li', st.expression);
        li.dataset.stepId = st.step_id || '';
        stepList.append(li);
      });
      card.append(stepList);
    }
    secEl.append(card);
  });
}

function buildRevisionCards(doc) {
  const formulas = Array.isArray(doc.formula_sheet) ? doc.formula_sheet : [];
  const checklist = Array.isArray(doc.learning_checklist) ? doc.learning_checklist : [];
  if (formulas.length || checklist.length) {
    const revGrid = element('div', null, 'notes-revision');
    if (formulas.length) {
      const fCard = element('section', null, 'notes-rev-card');
      fCard.id = 'notes-formula-sheet';
      fCard.append(element('h3', 'Formula sheet'));
      formulas.forEach(f => {
        const row = element('div', null, 'notes-formula-item');
        row.append(element('strong', f.label));
        if (f.math && f.math.expr) row.append(renderMathBlock(f.math));
        if (f.conditions) row.append(element('small', `Conditions: ${f.conditions}`));
        const linkRow = element('div', null, 'exp-sources');
        if (f.section_id) {
          const jumpSec = element('button', 'Go to section', 'exp-source-btn');
          jumpSec.type = 'button';
          jumpSec.onclick = () => openNotesSection(f.section_id);
          linkRow.append(jumpSec);
        }
        (f.sources || []).slice(0, 1).forEach(src => {
          const btnId = `notes-fsrc-${f.id}`;
          linkRow.append(makeSourceButton(src, {
            id: btnId,
            labelPrefix: 'Source',
            origin: { fromMode: 'notes', sectionId: f.section_id, focusId: btnId, title: f.label },
          }));
        });
        row.append(linkRow);
        fCard.append(row);
      });
      revGrid.append(fCard);
    }
    if (checklist.length) {
      const cCard = element('section', null, 'notes-rev-card');
      cCard.id = 'notes-checklist';
      cCard.append(element('h3', 'Learning checklist'));
      const tickState = currentNotes.checklist_state || {};
      checklist.forEach(ch => {
        const row = element('label', null, 'notes-check-item');
        const box = element('input');
        box.type = 'checkbox';
        box.checked = Boolean(tickState[ch.id]);
        box.onchange = () => send({ action: 'toggle_checklist', lecture: chapter.id, item_id: ch.id, checked: box.checked });
        const body = element('div', null, 'notes-check-body');
        body.append(element('span', ch.text));
        const linkRow = element('div', null, 'exp-sources');
        if (ch.section_id) {
          const jumpSec = element('button', 'Go to section', 'exp-source-btn');
          jumpSec.type = 'button';
          jumpSec.onclick = e => {
            e.preventDefault();
            openNotesSection(ch.section_id);
          };
          linkRow.append(jumpSec);
        }
        (ch.sources || []).slice(0, 1).forEach(src => {
          const btnId = `notes-csrc-${ch.id}`;
          linkRow.append(makeSourceButton(src, {
            id: btnId,
            labelPrefix: 'Source',
            origin: { fromMode: 'notes', sectionId: ch.section_id, focusId: btnId, title: 'Learning checklist' },
          }));
        });
        body.append(linkRow);
        row.append(box, body);
        cCard.append(row);
      });
      revGrid.append(cCard);
    }
    return revGrid;
  }
  return null;
}

function inlineMath(mathObj) {
  const math = mEl('math');
  math.setAttribute('display', 'inline');
  math.setAttribute('aria-label', mathObj.spoken || mathObj.text || 'Equation');
  math.append(buildMathNode(mathObj.expr, 0));
  return math;
}

function appendRuns(parent, runs) {
  (Array.isArray(runs) ? runs : [runs]).forEach(part => {
    if (typeof part === 'string') parent.append(document.createTextNode(part));
    else if (part && part.math && part.math.expr) parent.append(inlineMath(part.math));
  });
  return parent;
}

function runsWithBoldLabel(parent, runs) {
  const list = Array.isArray(runs) ? runs.slice() : [runs];
  const first = list[0];
  const match = typeof first === 'string' ? first.match(/^([^:]{1,40}):\s+([\s\S]*)$/) : null;
  if (match) {
    parent.append(element('strong', `${match[1]}: `));
    list[0] = match[2];
  }
  return appendRuns(parent, list);
}

function rangeLabel(range) {
  if (!range || range.start == null) return 'Untimed';
  const from = time(range.start);
  return range.end != null && range.end > range.start ? `${from}–${time(range.end)}` : from;
}

function renderFormulaBlock(block) {
  const wrap = element('div', null, 'nv2-formula' + (block.boxed ? ' boxed' : '') + ((block.lines || []).length > 1 ? ' multiline' : ''));
  (block.lines || []).forEach(line => {
    const math = mEl('math');
    math.setAttribute('display', 'block');
    math.setAttribute('aria-label', line.spoken || line.text || 'Equation');
    math.append(buildMathNode(line.expr, 0));
    wrap.append(math);
  });
  const plain = (block.lines || []).map(l => l.text).filter(Boolean);
  if (plain.length) {
    const details = element('details', null, 'exp-math-fallback');
    details.append(element('summary', 'Plain text'), element('code', plain.join('\n')));
    wrap.append(details);
  }
  if (Array.isArray(block.caption) && block.caption.length) {
    wrap.append(appendRuns(element('p', null, 'nv2-caption'), block.caption));
  }
  return wrap;
}

const NOTE_LABELS = { caveat: 'Note', gap: 'Gap in the lecture', unclear: 'Unclear wording' };

function renderBlockV2(block, sec, index) {
  let node;
  switch (block.type) {
    case 'paragraph':
      node = appendRuns(element('p', null, 'nv2-p'), block.text);
      break;
    case 'main_idea':
      node = element('div', null, 'nv2-main-idea');
      node.append(element('strong', 'Main idea'), appendRuns(element('p'), block.text));
      break;
    case 'note':
      node = element('div', null, 'nv2-note ' + (block.kind || 'caveat'));
      node.append(element('span', NOTE_LABELS[block.kind] || 'Note', 'nv2-note-label'), appendRuns(element('span'), block.text));
      break;
    case 'formula':
      node = renderFormulaBlock(block);
      break;
    case 'bullets':
    case 'numbered': {
      node = element('div', null, 'nv2-list-block');
      if (Array.isArray(block.title) && block.title.length) node.append(appendRuns(element('p', null, 'nv2-list-title'), block.title));
      const list = element(block.type === 'bullets' ? 'ul' : 'ol', null, block.style === 'letters' ? 'letters' : '');
      (block.items || []).forEach(item => list.append(runsWithBoldLabel(element('li'), item)));
      node.append(list);
      break;
    }
    case 'subheading': {
      node = element('h4', null, 'nv2-subheading');
      if (block.label) node.append(element('span', block.label, 'nv2-sub-label'));
      appendRuns(node, block.text);
      break;
    }
    case 'table': {
      const table = element('table', null, 'nv2-table');
      const head = element('tr');
      (block.headers || []).forEach(h => head.append(appendRuns(element('th'), h)));
      const thead = element('thead');
      thead.append(head);
      const tbody = element('tbody');
      (block.rows || []).forEach(row => {
        const tr = element('tr');
        row.forEach(cell => tr.append(appendRuns(element('td'), cell)));
        tbody.append(tr);
      });
      table.append(thead, tbody);
      node = element('div', null, 'nv2-table-wrap');
      node.append(table);
      break;
    }
    case 'cards': {
      node = element('div', null, 'nv2-cards');
      (block.cards || []).forEach(card => {
        const box = element('div', null, 'nv2-coef');
        box.append(element('h5', card.title));
        if (card.math && card.math.expr) {
          const holder = element('div', null, 'nv2-formula boxed');
          const math = mEl('math');
          math.setAttribute('display', 'block');
          math.setAttribute('aria-label', card.math.spoken || card.math.text || 'Equation');
          math.append(buildMathNode(card.math.expr, 0));
          holder.append(math);
          box.append(holder);
        }
        if (Array.isArray(card.text) && card.text.length) box.append(appendRuns(element('p'), card.text));
        node.append(box);
      });
      break;
    }
    default:
      return null;
  }
  const wrap = element('div', null, 'nv2-block' + (block.verified === false && block.type !== 'note' ? ' unverified' : ''));
  wrap.append(node);
  const verified = (block.sources || []).filter(s => s.verified);
  const failed = (block.sources || []).filter(s => !s.verified);
  if (verified.length || failed.length) {
    const row = element('div', null, 'exp-sources');
    verified.slice(0, 2).forEach((src, sIdx) => {
      const btnId = `notes-src-${sec.id}-${index}-${sIdx}`;
      row.append(makeSourceButton(src, {
        id: btnId,
        labelPrefix: 'Source',
        origin: { fromMode: 'notes', sectionId: sec.id, focusId: btnId, title: sec.title },
      }));
    });
    failed.slice(0, 2).forEach((src, fIdx) => {
      row.append(makeSourceButton(src, { id: `notes-bad-${sec.id}-${index}-${fIdx}`, labelPrefix: 'Source', origin: null }));
    });
    wrap.append(row);
    if (failed.length) wrap.append(element('small', `${failed.length} cited quote${failed.length === 1 ? '' : 's'} failed the check against the transcript.`, 'warn-text'));
  }
  if (!verified.length && block.verified === false && block.type !== 'note' && block.type !== 'subheading') {
    wrap.append(element('small', 'Unverified: no exact lecture quote backs this block.', 'warn-text'));
  }
  (block.issues || []).forEach(issue => wrap.append(element('small', issue, 'warn-text')));
  return wrap;
}

function sectionHeading(number, title, range, timeNote) {
  const head = element('div', null, 'nv2-section-head');
  const h = element('h2');
  h.tabIndex = -1;
  h.append(element('span', `${number}.`, 'nv2-num'), document.createTextNode(` ${title}`));
  head.append(h);
  const when = [range && range.start != null ? rangeLabel(range) : '', timeNote || ''].filter(Boolean).join(' · ');
  if (when) head.append(element('span', when, 'nv2-when'));
  return head;
}

function renderMapV2(doc) {
  const map = doc.map || {};
  const levels = Array.isArray(map.levels) ? map.levels : [];
  const wrap = element('div', null, 'nv2-map');
  if (map.intro) wrap.append(element('p', map.intro, 'muted-small'));
  levels.forEach((level, lIdx) => {
    const row = element('div', null, 'nv2-level' + (level.cards.length > 1 ? ' branch' : ''));
    level.cards.forEach(card => {
      const box = element(card.topic_id ? 'button' : 'div', null, `nv2-card tone-${card.tone || 'plain'} size-${card.size || 'wide'}`);
      if (card.topic_id) {
        box.type = 'button';
        box.onclick = () => openNotesSection(card.topic_id);
        box.setAttribute('aria-label', `${card.title}: go to its topic`);
      }
      box.append(element('strong', card.title));
      if (card.subtitle) box.append(element('span', card.subtitle, 'nv2-card-sub'));
      if (card.math && card.math.expr) {
        const math = mEl('math');
        math.setAttribute('display', 'block');
        math.setAttribute('aria-label', card.math.spoken || card.math.text || 'Equation');
        math.append(buildMathNode(card.math.expr, 0));
        box.append(math);
      }
      row.append(box);
    });
    wrap.append(row);
    if (lIdx < levels.length - 1) wrap.append(element('div', '↓', 'nv2-arrow'));
  });
  const connections = Array.isArray(doc.connections) ? doc.connections : [];
  if (connections.length) {
    wrap.append(element('h3', 'How the concepts connect', 'nv2-subtitle'));
    const ol = element('ol', null, 'nv2-connect');
    connections.forEach(text => ol.append(element('li', text)));
    wrap.append(ol);
  }
  return wrap;
}

function renderTimelineV2(doc) {
  const wrap = element('div');
  const list = element('ol', null, 'nv2-timeline');
  (doc.timeline || []).forEach(row => {
    const li = element('li');
    li.append(element('span', rangeLabel(row.range), 'nv2-time'), element('strong', row.title));
    if ((row.points || []).length) {
      const ul = element('ul');
      row.points.forEach(p => ul.append(appendRuns(element('li'), p)));
      li.append(ul);
    }
    list.append(li);
  });
  wrap.append(list);
  const gaps = Array.isArray(doc.timeline_gaps) ? doc.timeline_gaps : [];
  if (gaps.length) {
    wrap.append(element('p', `Not covered by the timeline: ${gaps.map(g => rangeLabel(g)).join(', ')}`, 'muted-small'));
  }
  return wrap;
}

function renderTopicV2(sec, number) {
  const el = element('section', null, 'nv2-topic' + (activeSectionId === sec.id ? ' active' : ''));
  el.id = `notes-sec-${sec.id}`;
  el.dataset.sectionId = sec.id;
  const head = element('div', null, 'nv2-topic-head');
  const h = element('h3');
  h.tabIndex = -1;
  h.append(element('span', `Topic ${number}`, 'nv2-topic-num'), document.createTextNode(` — ${sec.title}`));
  head.append(h);
  const when = [rangeLabel(sec.range), sec.time_note || ''].filter(Boolean).join(' · ');
  if (sec.range || sec.time_note) head.append(element('span', when, 'nv2-when'));
  el.append(head);
  if (sec.emphasis) el.append(element('p', sec.emphasis, 'nv2-emphasis'));
  (sec.issues || []).forEach(issue => el.append(element('small', issue, 'warn-text')));
  (sec.blocks || []).forEach((block, idx) => {
    const node = renderBlockV2(block, sec, idx);
    if (node) el.append(node);
  });
  if ((sec.revise || []).length) {
    const box = element('div', null, 'nv2-revise');
    box.append(element('h4', 'Concepts to revise'));
    const ul = element('ul');
    sec.revise.forEach(item => ul.append(appendRuns(element('li'), item)));
    box.append(ul);
    el.append(box);
  }
  appendReconstructions(el, sec);
  return el;
}

function renderHighlightV2(sec, number) {
  const el = element('section', null, 'nv2-highlight' + (activeSectionId === sec.id ? ' active' : ''));
  el.id = `notes-sec-${sec.id}`;
  el.dataset.sectionId = sec.id;
  el.append(sectionHeading(number, sec.title, sec.range, sec.time_note));
  (sec.issues || []).forEach(issue => el.append(element('small', issue, 'warn-text')));
  (sec.blocks || []).forEach((block, idx) => {
    const node = renderBlockV2(block, sec, idx);
    if (node) el.append(node);
  });
  appendReconstructions(el, sec);
  return el;
}

function renderDocumentV2(doc) {
  const out = [];
  const head = element('header', null, 'nv2-head');
  head.append(element('h1', doc.title));
  const chips = element('div', null, 'nv2-chips');
  chips.append(element('span', 'Lecture mapped', 'nv2-chip ok'));
  if (doc.day) chips.append(element('span', day(doc.day), 'nv2-chip'));
  if (doc.course) chips.append(element('span', doc.course, 'nv2-chip'));
  head.append(chips);
  if (doc.main_topic) {
    const main = element('p', null, 'nv2-main-topic');
    main.append(element('strong', 'Main topic: '), document.createTextNode(doc.main_topic));
    head.append(main);
  }
  if ((doc.progression || []).length) {
    const ol = element('ol', null, 'nv2-progression');
    doc.progression.forEach(step => ol.append(appendRuns(element('li'), step)));
    head.append(ol);
  }
  if (doc.closing_note) head.append(element('p', doc.closing_note, 'nv2-closing'));
  if (doc.overview) head.append(element('p', doc.overview, 'nv2-overview'));
  head.append(element('p', doc.source_note, 'nv2-source-note'));
  out.push(head);

  let number = 0;
  if ((doc.timeline || []).length) {
    const sec = element('section', null, 'nv2-section');
    sec.id = 'notes-timeline';
    sec.append(sectionHeading(++number, 'Timeline of the lecture'), renderTimelineV2(doc));
    out.push(sec);
  }
  if (((doc.map || {}).levels || []).length) {
    const sec = element('section', null, 'nv2-section');
    sec.id = 'notes-map';
    sec.append(sectionHeading(++number, 'Concept map'), renderMapV2(doc));
    out.push(sec);
  }
  if ((doc.topics || []).length) {
    const sec = element('section', null, 'nv2-section');
    sec.append(sectionHeading(++number, 'Topics in detail'));
    doc.topics.forEach((topic, idx) => sec.append(renderTopicV2(topic, idx + 1)));
    out.push(sec);
  }
  (doc.highlights || []).forEach(h => out.push(renderHighlightV2(h, ++number)));
  const rev = buildRevisionCards(doc);
  if (rev) out.push(rev);
  const withheld = Array.isArray(doc.withheld) ? doc.withheld : [];
  if (withheld.length) {
    const details = element('details', null, 'nv2-withheld');
    details.append(element('summary', `${withheld.length} item${withheld.length === 1 ? '' : 's'} withheld by the checks`));
    const ul = element('ul');
    withheld.forEach(w => ul.append(element('li', `${w.what}: ${w.reason}${w.text ? ` (${w.text})` : ''}`)));
    details.append(ul);
    out.push(details);
  }
  return out;
}

function renderStudyNotes() {
  const container = $('#study-notes');
  if (!currentNotes || !currentNotes.document) {
    const empty = element('div', null, 'notes-empty');
    empty.append(element('h3', 'No study notes yet for this lecture'));
    empty.append(element('p', 'Create structured study notes from the transcript text (no audio is sent), or open Transcript to read the original passages. Analysis never starts automatically on import.'));
    const btnRow = element('div', null, 'notes-banner-actions');
    const createBtn = element('button', 'Create study notes', 'primary');
    createBtn.type = 'button';
    createBtn.id = 'create-notes-btn';
    createBtn.onclick = openNotesConsentDialog;
    const openTx = element('button', 'Open transcript');
    openTx.type = 'button';
    openTx.onclick = () => setReaderMode('transcript');
    btnRow.append(createBtn, openTx);
    empty.append(btnRow);
    container.replaceChildren(empty);
    return;
  }

  const doc = currentNotes.document;
  const cov = currentNotes.coverage || doc.coverage || {};
  const isPartial = Boolean(cov.missing_ranges && cov.missing_ranges.length > 0);
  const exclCount = (cov.excluded_ranges || []).length;
  const parts = [
    element('span', `${doc.label || 'Audio + transcript'} · v${currentNotes.version} · ${currentNotes.provider}`),
  ];
  if (isPartial) {
    parts.push(element('span', `Partial coverage (${Math.round(cov.covered_seconds || 0)}s / ${Math.round(cov.allowed_seconds || 0)}s)`, 'warn-text'));
  } else if (exclCount) {
    parts.push(element('span', `${exclCount} excluded audio range${exclCount === 1 ? '' : 's'}`));
  }
  const banner = element('div', null, 'notes-banner' + (isPartial ? ' partial' : ''));
  const left = element('div', null, 'notes-banner-actions');
  left.append(...parts);
  const right = element('div', null, 'notes-banner-actions');
  const regen = element('button', 'Update notes');
  regen.type = 'button';
  regen.onclick = openNotesConsentDialog;
  const openTx = element('button', 'Open transcript');
  openTx.type = 'button';
  openTx.onclick = () => setReaderMode('transcript');
  right.append(regen, openTx);
  banner.append(left, right);

  const items = [banner];
  if (doc.version === 2) {
    items.push(...renderDocumentV2(doc));
    container.replaceChildren(...items);
    return;
  }

  const relations = Array.isArray(doc.concept_relations) ? doc.concept_relations : [];
  if (relations.length) {
    const relCard = element('section', null, 'notes-relations');
    relCard.append(element('h3', 'Concept progression (class order)'));
    relations.forEach(rel => {
      const row = element('div', null, 'notes-rel-row');
      row.append(
        element('span', rel.from),
        element('span', rel.relation.replace('_', ' '), 'notes-rel-badge' + (rel.relation === 'sequence' ? ' sequence' : '')),
        element('span', rel.to)
      );
      if (rel.note) row.append(element('small', `· ${rel.note}`));
      relCard.append(row);
    });
    items.push(relCard);
  }

  const sections = Array.isArray(doc.sections) ? doc.sections : [];
  sections.forEach(sec => {
    const secEl = element('section', null, 'notes-section' + (activeSectionId === sec.id ? ' active' : ''));
    secEl.id = `notes-sec-${sec.id}`;
    secEl.dataset.sectionId = sec.id;
    const head = element('div', null, 'notes-section-head');
    const h3 = element('h3', sec.title);
    h3.tabIndex = -1;
    head.append(h3);
    if (sec.depends_on && sec.depends_on.length) {
      head.append(element('span', `Follows: ${sec.depends_on.join(', ')}`, 'notes-section-link'));
    }
    secEl.append(head);
    if (sec.summary) secEl.append(element('p', sec.summary));

    (sec.items || []).forEach((it, idx) => {
      const isWithheld = Boolean(it.withheld);
      const cls = 'notes-item ' + (isWithheld ? 'withheld' : (it.kind || 'explanation'));
      const box = element('div', null, cls);
      const top = element('div', null, 'exp-step-top');
      top.append(element('span', it.kind || 'note', 'tag' + ((it.kind === 'gap' || it.kind === 'unclear' || it.kind === 'conflict' || it.kind === 'caveat' || isWithheld) ? ' caveat' : '')));
      top.append(element('span', isWithheld ? 'Source unverified · withheld' : attrLabel(it.attribution), 'exp-attr ' + (isWithheld ? 'gap' : (it.attribution || 'paraphrase'))));
      box.append(top);
      if (isWithheld) {
        box.append(element('p', 'This note item was withheld because its source link could not be verified against this lecture.'));
      } else {
        if (it.text) box.append(element('p', it.text));
        if (it.conflict && (it.conflict.transcript_reading || it.conflict.audio_reading)) {
          const grid = element('div', null, 'notes-conflict-grid');
          const txBox = element('div', null, 'notes-conflict-box');
          txBox.append(element('strong', 'Transcript: '), document.createTextNode(it.conflict.transcript_reading || '—'));
          const auBox = element('div', null, 'notes-conflict-box');
          auBox.append(element('strong', 'Audio candidate: '), document.createTextNode(it.conflict.audio_reading || '—'));
          grid.append(txBox, auBox);
          box.append(grid);
        }
        if (it.math && it.math.expr) box.append(renderMathBlock(it.math));
      }
      (it.sources || []).forEach((src, sIdx) => {
        if (src.verified && src.quote && !isWithheld && it.attribution !== 'verbatim' && it.attribution !== 'excerpt') {
          box.append(element('blockquote', `“${src.quote}”`, 'exp-quote'));
        }
        const row = element('div', null, 'exp-sources');
        const btnId = `notes-src-${sec.id}-${idx}-${sIdx}`;
        row.append(makeSourceButton(src, {
          id: btnId,
          labelPrefix: it.kind === 'conflict' ? 'Replay & check source' : 'View source',
          origin: { fromMode: 'notes', sectionId: sec.id, focusId: btnId, title: sec.title },
        }));
        box.append(row);
      });
      (it.issues || []).forEach(issue => box.append(element('small', issue, 'warn-text')));
      secEl.append(box);
    });

    appendReconstructions(secEl, sec);

    items.push(secEl);
  });

  const revGrid = buildRevisionCards(doc);
  if (revGrid) items.push(revGrid);

  container.replaceChildren(...items);
}

function legacyMapButton() {
  const btn = element('button', 'Plain map or Prompt Pack…');
  btn.type = 'button';
  btn.id = 'open-legacy-map';
  btn.onclick = openLegacyMapDialog;
  return btn;
}

function renderExplanation() {
  const container = $('#explanation');
  if (!currentMap || !currentMap.nodes?.length) {
    container.replaceChildren(
      element('p', 'No explanation saved for this lecture yet. The Map button writes the full study document; for a plain map with lecture-only steps use the button below.', 'empty-note'),
      legacyMapButton()
    );
    return;
  }
  const hasSteps = currentMap.nodes.some(n => Array.isArray(n.steps) && n.steps.length > 0);
  const isOffline = currentMap.provider === 'offline';
  const summaryText = hasSteps
    ? `${currentMap.provider} · ${currentMap.model} · ${currentMap.verified_count} verified · ${currentMap.flagged_count} flagged · Lecture-only steps (jumps flagged)`
    : `${currentMap.provider} · ${currentMap.model} · Older map without worked steps. Re-run the plain map below to add lecture-only steps.`;
  const items = [element('div', summaryText, 'exp-summary'), legacyMapButton()];

  currentMap.nodes.forEach((node, cIdx) => {
    const sec = element('section', null, 'exp-section' + (!node.verified ? ' flagged' : node.kind === 'gap' ? ' gap' : '') + (activeConceptIndex === cIdx ? ' active' : ''));
    sec.id = `exp-concept-${cIdx}`;
    sec.dataset.conceptIndex = String(cIdx);

    const head = element('div', null, 'exp-section-head');
    const h3 = element('h3', node.title);
    h3.tabIndex = -1;
    head.append(h3);
    head.append(element('span', node.verified ? node.kind : 'unverified', 'tag' + (!node.verified || node.kind === 'caveat' || node.kind === 'gap' ? ' caveat' : '')));
    sec.append(head);

    const steps = Array.isArray(node.steps) ? node.steps : [];
    if (steps.length > 0) {
      steps.forEach((step, sIdx) => {
        const isWithheld = Boolean(step.withheld);
        const stepCls = 'exp-step'
          + (isWithheld ? ' withheld' : step.kind === 'result' ? ' result' : (step.kind === 'gap' || step.kind === 'unclear') ? ' ' + step.kind : '');
        const stepEl = element('div', null, stepCls);
        const top = element('div', null, 'exp-step-top');
        if (step.kind === 'result' && !isWithheld) {
          top.append(element('span', 'RESULT', 'exp-result-kicker'));
        }
        const aClass = isWithheld ? 'gap' : (step.attribution || 'paraphrase');
        const aLabel = isWithheld ? 'Source unverified · withheld' : attrLabel(step.attribution);
        top.append(element('span', aLabel, 'exp-attr ' + aClass));
        stepEl.append(top);

        if (isWithheld) {
          stepEl.append(element('p', 'This claim or result was withheld because its source link could not be verified against this lecture.'));
        } else {
          if (step.text) stepEl.append(element('p', step.text));
          if (step.math && step.math.expr) stepEl.append(renderMathBlock(step.math));
        }

        const sources = Array.isArray(step.sources) ? step.sources : [];
        sources.forEach((src, srcIdx) => {
          if (src.verified && src.quote && !isWithheld && step.attribution !== 'verbatim' && step.attribution !== 'excerpt') {
            stepEl.append(element('blockquote', `“${src.quote}”`, 'exp-quote'));
          }
          const srcRow = element('div', null, 'exp-sources');
          srcRow.append(makeSourceButton(src, {
            id: `exp-src-${cIdx}-${sIdx}-${srcIdx}`,
            labelPrefix: 'View source',
            origin: { fromMode: 'explanation', conceptIndex: cIdx, focusId: `exp-src-${cIdx}-${sIdx}-${srcIdx}`, title: node.title },
          }));
          stepEl.append(srcRow);
        });

        (step.issues || []).forEach(issue => stepEl.append(element('small', issue, 'warn-text')));
        sec.append(stepEl);
      });
    } else {
      if (node.summary) {
        const meta = element('div', null, 'exp-step-top');
        meta.append(element('span', isOffline ? 'Source excerpt' : 'AI paraphrase of lecture', 'exp-attr ' + (isOffline ? 'excerpt' : 'paraphrase')));
        sec.append(meta, element('p', node.summary));
      }
      const srcRow = element('div', null, 'exp-sources');
      (node.spans || []).forEach((span, sIdx) => {
        srcRow.append(makeSourceButton(span, {
          id: `exp-span-${cIdx}-${sIdx}`,
          labelPrefix: 'View source',
          origin: { fromMode: 'explanation', conceptIndex: cIdx, focusId: `exp-span-${cIdx}-${sIdx}`, title: node.title },
        }));
      });
      if (srcRow.childNodes.length) sec.append(srcRow);
    }

    (node.qualifications || []).forEach((q, qIdx) => {
      const qualWrap = element('div', null, 'exp-sources');
      qualWrap.append(makeSourceButton(q, {
        id: `exp-qual-${cIdx}-${qIdx}`,
        labelPrefix: `Later qualification: ${q.quote.slice(0, 40)}${q.quote.length > 40 ? '…' : ''}`,
        isQual: true,
        origin: { fromMode: 'explanation', conceptIndex: cIdx, focusId: `exp-qual-${cIdx}-${qIdx}`, title: node.title },
      }));
      sec.append(qualWrap);
    });

    (node.gaps || []).forEach(g => {
      sec.append(element('small', `Gap flag: ${g.note || 'Missing material'}${g.verified === false ? ' (unverified)' : ''}`, 'warn-text'));
    });

    (node.issues || []).forEach(issue => {
      if (!steps.some(st => (st.issues || []).includes(issue))) {
        sec.append(element('small', issue, 'warn-text'));
      }
    });

    items.push(sec);
  });

  container.replaceChildren(...items);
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
  currentMap.nodes.forEach((node, idx) => {
    const card = element('div', null, 'map-node' + (!node.verified ? ' flagged' : node.kind === 'gap' ? ' gap' : ''));
    const top = element('div', null, 'map-node-top');
    top.append(element('strong', node.title));
    top.append(element('span', node.verified ? node.kind : 'unverified', 'tag' + (!node.verified || node.kind === 'caveat' || node.kind === 'gap' ? ' caveat' : '')));
    card.append(top);
    if (node.summary) card.append(element('p', node.summary));
    if (currentNotes && currentNotes.document && Array.isArray(currentNotes.document.sections)) {
      const matchSec = currentNotes.document.sections[idx]
        || currentNotes.document.sections.find(s => s.title.toLowerCase() === String(node.title || '').toLowerCase());
      if (matchSec) {
        const notesBtn = element('button', 'Open in notes', 'map-read-btn');
        notesBtn.type = 'button';
        notesBtn.onclick = () => openNotesSection(matchSec.id);
        card.append(notesBtn);
      }
    }
    const isReading = readerMode === 'explanation' && activeConceptIndex === idx;
    const readBtn = element('button', isReading ? 'Reading explanation' : 'Read explanation', 'map-read-btn' + (isReading ? ' active' : ''));
    readBtn.type = 'button';
    readBtn.dataset.conceptIndex = String(idx);
    readBtn.onclick = () => openExplanationForConcept(idx);
    card.append(readBtn);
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
  if (!chapter) {
    syncClassActionVisibility();
    return;
  }
  $('#kicker').textContent = [chapter.course, day(chapter.day), chapter.sample ? 'Sample' : ''].filter(Boolean).join(' · ');
  const heading = $('main h1');
  heading.textContent = chapter.title;
  heading.tabIndex = -1;
  $('#meta').textContent = [count(rows.length, 'passage'), 'English',
    chapter.seconds ? 'Local audio' : 'Transcript only', count(chapter.gaps, 'gap')].join(' · ');
  syncClassActionVisibility();
  $('#passages').replaceChildren(...rows.map((p, i) => passage(p, i, false)));
  if (active) highlight(active);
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
  setReaderMode('transcript');
  $('#return-bar').hidden = true;
  syncClassActionVisibility();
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
$('#view-notes').onclick = () => setReaderMode('notes');
$('#view-explanation').onclick = () => setReaderMode('explanation');
$('#view-transcript').onclick = () => {
  returnTarget = null;
  $('#return-bar').hidden = true;
  setReaderMode('transcript');
};
$('#back-to-notes').onclick = returnToSourceOrigin;

const NOTES_PROVIDERS = ['chatgpt_plan', 'claude_api'];

function notesRedactionOptions() {
  return {
    redact_qa: $('#nred-qa').checked,
    redact_emails: $('#nred-emails').checked,
    redact_phones: $('#nred-phones').checked,
    redact_urls: $('#nred-urls').checked,
    redact_ids: $('#nred-ids').checked,
    custom_terms: $('#nred-custom').value,
  };
}

// Only a visible Claude cap is sent. An invalid or empty entry becomes 0, which the app rejects, so it never silently resets to the default.
function notesCapValue() {
  const acct = selectedAccount();
  if (!acct || acct.provider !== 'claude_api') return '';
  const input = $('#notes-cap');
  const n = input.valueAsNumber;
  return input.validity.valid && Number.isFinite(n) && n > 0 ? String(n) : '0';
}

function updateNotesApproveButton() {
  const ready = Boolean(notesBinding && notesPreview && notesBinding.lecture === chapter?.id && activeNotesRequest == null);
  $('#approve-notes').disabled = !ready || !$('#confirm-notes-sharing').checked;
}

function requestNotesPreview() {
  if (!chapter) return;
  const acct = selectedAccount();
  const usable = Boolean(acct && NOTES_PROVIDERS.includes(acct.provider) && !acct.retired && acct.status !== 'disconnected');
  notesPreview = null;
  $('#confirm-notes-sharing').checked = false;
  $('#notes-preview-stats').textContent = '';
  $('#notes-preview-digest').textContent = '';
  $('#notes-cost-retention').textContent = '';
  $('#notes-open-accounts').hidden = usable;
  $('#notes-cap-row').hidden = !(usable && acct.provider === 'claude_api');
  $('#reconstruction-gate').hidden = !usable;
  dialogFeedback('#notes-feedback', '');
  if (!usable) {
    notesBinding = null;
    $('#notes-dest').textContent = 'Choose ChatGPT plan or Claude in AI Accounts. One selected provider writes the whole document and map.';
    $('#notes-consent-preview').textContent = 'No provider selected yet.';
    updateNotesApproveButton();
    return;
  }
  $('#notes-consent-preview').textContent = 'Loading preview…';
  const includeReconstruction = $('#include-reconstruction').checked;
  const reqId = ++notesPreviewRequest;
  notesBinding = {
    lecture: chapter.id,
    account_id: acct.id,
    provider: acct.provider,
    model: acct.model || '',
    acct,
    include_reconstruction: includeReconstruction,
  };
  $('#notes-dest').textContent = `Destination: ${acct.label}${acct.model ? ` · ${acct.model}` : ''} · transcript text only, no audio. Nothing is sent until you approve.`;
  const replaceWarn = $('#notes-replace-warning');
  if (currentNotes) {
    replaceWarn.textContent = 'This lecture already has saved study notes. Replacement happens only after validation succeeds; previous notes are kept on failure or cancel.';
    replaceWarn.hidden = false;
  } else {
    replaceWarn.hidden = true;
  }
  updateNotesApproveButton();
  send({
    action: 'preview_notes_consent',
    lecture: chapter.id,
    options: notesRedactionOptions(),
    request_id: reqId,
    account_id: acct.id,
    provider: acct.provider,
    model: acct.model || '',
    include_reconstruction: includeReconstruction,
    max_cost_usd: notesCapValue(),
  });
}

function openNotesConsentDialog() {
  if (!chapter || isClassChangeBusy()) return;
  $('#confirm-notes-sharing').checked = false;
  $('#include-reconstruction').checked = false;
  $('#notes-progress-bar').hidden = true;
  requestNotesPreview();
  notesConsentDialog.showModal();
}

for (const sel of ['#nred-qa', '#nred-emails', '#nred-phones', '#nred-urls', '#nred-ids', '#include-reconstruction']) {
  $(sel).onchange = requestNotesPreview;
}
$('#nred-custom').oninput = requestNotesPreview;
$('#notes-cap').oninput = requestNotesPreview;
$('#confirm-notes-sharing').onchange = updateNotesApproveButton;
$('#notes-open-accounts').onclick = () => {
  notesPreviewRequest++;
  notesPreview = null;
  notesBinding = null;
  notesConsentDialog.close();
  dialogFeedback('#account-feedback', '');
  clearPendingSigninDom();
  accountsDialog.showModal();
  send({ action: 'accounts_state' });
};
$('#cancel-notes-consent').onclick = () => {
  notesPreviewRequest++;
  notesPreview = null;
  notesBinding = null;
  notesConsentDialog.close();
};
$('#cancel-notes-run').onclick = () => send({ action: 'cancel_notes' });
$('#approve-notes').onclick = () => {
  if (!notesBinding || !notesPreview || activeNotesRequest != null || notesBinding.lecture !== chapter?.id) return;
  const reqId = ++mapRequest;
  activeNotesRequest = { id: reqId, lecture: notesBinding.lecture, nav: navEpoch };
  const bound = notesBinding;
  const preview = notesPreview;
  $('#notes-progress-bar').hidden = false;
  $('#notes-progress-text').textContent = 'Starting study notes generation…';
  updateNotesApproveButton();
  send({
    action: 'run_study_notes',
    lecture: bound.lecture,
    account_id: bound.account_id,
    expected_provider: bound.provider,
    expected_model: bound.model,
    options: notesRedactionOptions(),
    approved_sha256: preview.sha256,
    sharing_confirmed: $('#confirm-notes-sharing').checked,
    include_reconstruction: Boolean(bound.include_reconstruction),
    max_cost_usd: notesCapValue(),
    request_id: reqId,
  });
};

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
  return acct && (acct.provider === 'chatgpt_plan' || acct.provider === 'claude_api' || acct.provider === 'prompt_pack');
}

function updateApproveButton() {
  const ready = Boolean(consentBinding && consentPreview && consentBinding.lecture === chapter?.id && activeModelRequest == null);
  $('#confirm-sharing').disabled = !ready;
  const shareOk = !needsSharingConfirm(consentBinding?.acct) || $('#confirm-sharing').checked;
  $('#approve-map').disabled = !ready || !shareOk;
}

const PLAIN_MAP_PROVIDERS = ['chatgpt_plan', 'prompt_pack'];

function requestPreview() {
  if (!chapter) return;
  const acct = selectedAccount();
  consentPreview = null;
  if (!acct || acct.retired || !PLAIN_MAP_PROVIDERS.includes(acct.provider)) {
    // The plain map only runs on ChatGPT plan or a Prompt Pack; a Claude key writes the full notes from Create study notes.
    consentBinding = null;
    previewRequest++;
    $('#confirm-sharing').checked = false;
    $('#confirm-sharing').disabled = true;
    $('#sharing-gate').hidden = true;
    $('#preview-stats').textContent = '';
    $('#preview-digest').textContent = '';
    $('#replace-warning').hidden = true;
    $('#consent-dest').textContent = acct && !acct.retired
      ? `${acct.label} writes the full study notes. The plain map needs ChatGPT plan or a Claude Prompt Pack.`
      : 'The plain map needs ChatGPT plan or a Claude Prompt Pack. Choose one in AI Accounts.';
    $('#consent-preview').textContent = 'Nothing to preview for this account.';
    dialogFeedback('#consent-feedback', '');
    updateApproveButton();
    return;
  }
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
    'No account selected. Choose ChatGPT plan or a Prompt Pack first.';
  const showGate = needsSharingConfirm(acct);
  $('#sharing-gate').hidden = !showGate;
  const includeExp = $('#include-explanations').checked;
  const replaceWarn = $('#replace-warning');
  if (currentMap && currentMap.has_explanations) {
    replaceWarn.textContent = 'This lecture already has saved explanations. Remapping will replace them only after a valid reply is saved.';
    replaceWarn.hidden = false;
  } else {
    replaceWarn.hidden = true;
    replaceWarn.textContent = '';
  }
  $('#approve-map').textContent = acct?.provider === 'prompt_pack' ? 'Approve & export Prompt Pack' : 'Approve & map';
  dialogFeedback('#consent-feedback', '');
  updateApproveButton();
  send({
    action: 'preview_consent',
    lecture: chapter.id,
    options: redactionOptions(),
    include_explanations: includeExp,
    request_id: reqId,
    account_id: acct?.id || '',
    provider: acct?.provider || '',
    endpoint: acct?.endpoint || '',
    model: acct?.model || '',
  });
}

for (const sel of ['#red-qa', '#red-emails', '#red-phones', '#red-urls', '#red-ids', '#include-explanations']) {
  $(sel).onchange = requestPreview;
}
$('#red-custom').oninput = requestPreview;
$('#confirm-sharing').onchange = updateApproveButton;

function send(message) {
  window.webkit.messageHandlers.library.postMessage(JSON.stringify(message));
}

$('#notice button').onclick = () => notice('');
$('#choose').onclick = () => {
  if (isClassChangeBusy()) return;
  send({ action: 'choose' });
};
$('#empty-import-btn').onclick = () => {
  if (isClassChangeBusy()) return;
  send({ action: 'choose' });
};
$('#empty-refresh-btn').onclick = () => {
  loadLibrary().catch(() => showEmptyLibrary(true));
};
$('#cancel').onclick = () => importDialog.close();

function restoreFocusTo(elementId, fallbackId) {
  const candidate = elementId ? document.getElementById(elementId) : null;
  if (candidate && !candidate.hidden && !candidate.disabled) {
    candidate.focus({ preventScroll: true });
    return;
  }
  const fallback = fallbackId ? document.getElementById(fallbackId) : null;
  if (fallback && !fallback.hidden && !fallback.disabled) {
    fallback.focus({ preventScroll: true });
  }
}

function validateRenameTitle(rawTitle) {
  if (typeof rawTitle !== 'string') return { error: 'Enter a class title.' };
  if (/[\r\n]/.test(rawTitle)) return { error: 'Class title must be a single line.' };
  const trimmed = rawTitle.trim();
  if (!trimmed) return { error: 'Enter a class title.' };
  // JS string length counts UTF-16 code units, matching HTML maxlength and Python's UTF-16 check.
  if (trimmed.length > MAX_TITLE_UTF16) {
    return { error: `Class title must be ${MAX_TITLE_UTF16} characters or fewer.` };
  }
  return { title: trimmed };
}

function openRenameDialog(triggerId = 'rename-class') {
  if (!chapter || isSearching()) return;
  const reason = busyReasonForRename();
  if (reason) {
    notice(reason, true);
    return;
  }
  renameTarget = {
    id: chapter.id,
    course: chapter.course,
    title: chapter.title,
    day: chapter.day,
    sample: Boolean(chapter.sample),
  };
  renameReturnFocusId = triggerId;
  const targetParts = [renameTarget.course, day(renameTarget.day)];
  if (renameTarget.sample) targetParts.push('Sample');
  $('#rename-dialog-target').textContent = targetParts.join(' · ');
  renameTitleInput.value = renameTarget.title;
  renameTitleInput.disabled = false;
  dialogFeedback('#rename-feedback', '');
  $('#cancel-rename').disabled = false;
  $('#confirm-rename').disabled = false;
  $('#confirm-rename').textContent = 'Rename';
  renameDialog.showModal();
  renameTitleInput.focus();
  renameTitleInput.select();
}

function closeRenameDialogHarmless() {
  if (renameBusy) return;
  const returnId = renameReturnFocusId;
  renameTarget = null;
  dialogFeedback('#rename-feedback', '');
  renameDialog.close();
  if (chapter && !isSearching()) restoreFocusTo(returnId, 'rename-class');
}

$('#rename-class').onclick = () => openRenameDialog('rename-class');
$('#cancel-rename').onclick = closeRenameDialogHarmless;
renameDialog.addEventListener('cancel', event => {
  if (renameBusy) {
    event.preventDefault();
    return;
  }
  renameTarget = null;
  dialogFeedback('#rename-feedback', '');
});
renameDialog.addEventListener('close', () => {
  if (!renameBusy && chapter && !isSearching()) {
    restoreFocusTo(renameReturnFocusId, 'rename-class');
  }
});
renameForm.onsubmit = event => {
  event.preventDefault();
  if (renameBusy || !renameTarget) return;
  const reason = busyReasonForRename();
  if (reason) {
    dialogFeedback('#rename-feedback', reason, true);
    return;
  }
  const checked = validateRenameTitle(renameTitleInput.value);
  if (checked.error) {
    dialogFeedback('#rename-feedback', checked.error, true);
    renameTitleInput.focus();
    return;
  }
  if (checked.title === renameTarget.title) {
    dialogFeedback('#rename-feedback', 'Enter a different class title.', true);
    renameTitleInput.focus();
    return;
  }
  const target = renameTarget;
  const reqId = `ren-${Date.now()}-${++renameRequestSeq}`;
  renameBusy = true;
  activeRenameRequest = { id: reqId, target };
  setNavigationFrozen(true);
  renameTitleInput.disabled = true;
  $('#cancel-rename').disabled = true;
  $('#confirm-rename').disabled = true;
  $('#confirm-rename').textContent = 'Renaming…';
  dialogFeedback('#rename-feedback', 'Renaming class…', false);
  send({
    action: 'rename_lecture',
    lecture: target.id,
    course: target.course,
    title: target.title,
    day: target.day,
    sample: target.sample,
    new_title: checked.title,
    request_id: reqId,
  });
};

function finishRenameSuccess(target, savedTitle) {
  const idx = chapters.findIndex(c => c.id === target.id);
  let updated = null;
  if (idx >= 0) {
    updated = { ...chapters[idx], title: savedTitle };
    chapters[idx] = updated;
  }
  if (chapter?.id === target.id) {
    chapter = { ...chapter, title: savedTitle };
    updated = updated || chapter;
  }
  // Drop any stale in-window preview or transient pack for this class only after commit.
  if (activePackLecture === target.id) clearPackState();
  if (consentBinding?.lecture === target.id) invalidateConsentDialog();
  if (notesBinding?.lecture === target.id) {
    notesPreviewRequest++;
    notesPreview = null;
    notesBinding = null;
  }
  const returnId = renameReturnFocusId;
  renameTarget = null;
  renameTitleInput.disabled = false;
  $('#cancel-rename').disabled = false;
  $('#confirm-rename').disabled = false;
  $('#confirm-rename').textContent = 'Rename';
  dialogFeedback('#rename-feedback', '');
  if (renameDialog.open) renameDialog.close();
  setNavigationFrozen(false);
  if (updated) patchChapterLabels(updated);
  if (chapter && !isSearching()) restoreFocusTo(returnId, 'rename-class');
  notice(`Renamed class to “${savedTitle}”.`);
}

async function reconcileStaleTarget(target, kind, messageText) {
  if (kind === 'rename') {
    renameTarget = null;
    renameTitleInput.disabled = false;
    $('#cancel-rename').disabled = false;
    $('#confirm-rename').disabled = false;
    $('#confirm-rename').textContent = 'Rename';
    dialogFeedback('#rename-feedback', '');
    if (renameDialog.open) renameDialog.close();
  } else {
    deleteTarget = null;
    $('#cancel-delete').disabled = false;
    $('#confirm-delete').disabled = false;
    $('#confirm-delete').textContent = 'Delete class';
    dialogFeedback('#delete-feedback', '');
    if (deleteDialog.open) deleteDialog.close();
  }
  setNavigationFrozen(false);
  notice(messageText, true);
  let refreshed = false;
  try {
    refreshed = await refreshCatalog();
  } catch {
    notice(`${messageText} Could not refresh the library list.`, true);
    return;
  }
  if (!refreshed) return;
  if (!chapters.length) {
    showEmptyLibrary(false);
    return;
  }
  const fresh = chapters.find(c => c.id === target.id);
  if (!fresh) {
    if (chapter?.id === target.id) {
      await finishDeleteSuccess(target, { value: { cleanup_status: 'none' } });
      notice('This class was already removed from the library.', true);
    }
    return;
  }
  if (chapter?.id === target.id) {
    chapter = { ...chapter, course: fresh.course, title: fresh.title, day: fresh.day, sample: fresh.sample, seconds: fresh.seconds, gaps: fresh.gaps };
  }
  patchChapterLabels(fresh);
  if (chapter && !isSearching()) {
    restoreFocusTo(kind === 'rename' ? renameReturnFocusId : deleteReturnFocusId, kind === 'rename' ? 'rename-class' : 'delete-class');
  }
}

function openDeleteDialog(triggerId = 'delete-class') {
  if (!chapter || isSearching()) return;
  const reason = busyReasonForDelete();
  if (reason) {
    notice(reason, true);
    return;
  }
  deleteReturnFocusId = triggerId;
  deleteTarget = {
    id: chapter.id,
    course: chapter.course,
    title: chapter.title,
    day: chapter.day,
    sample: Boolean(chapter.sample),
    seconds: chapter.seconds,
  };
  $('#delete-dialog-title').textContent = `Delete “${deleteTarget.title}”?`;
  const targetParts = [deleteTarget.course, day(deleteTarget.day)];
  if (deleteTarget.sample) targetParts.push('Sample');
  $('#delete-dialog-target').textContent = targetParts.join(' · ');
  if (deleteTarget.sample) {
    $('#delete-dialog-desc').textContent =
      'This removes this built-in sample and any saved notes, checklist, concept map and explanations from this library and search. It will not reappear on the next launch.';
    $('#delete-dialog-keep').textContent =
      'Installed sample files, other libraries, course name and other classes stay intact. This cannot be undone.';
  } else if (deleteTarget.seconds) {
    $('#delete-dialog-desc').textContent =
      'This permanently deletes the transcript, saved study notes, checklist, concept map, explanations and local replay copy for this class.';
    $('#delete-dialog-keep').textContent =
      'Your original file, course name and other classes stay intact. This cannot be undone.';
  } else {
    $('#delete-dialog-desc').textContent =
      'This permanently deletes the transcript, saved study notes, checklist, concept map and explanations for this class.';
    $('#delete-dialog-keep').textContent =
      'Your original file, course name and other classes stay intact. This cannot be undone.';
  }
  dialogFeedback('#delete-feedback', '');
  $('#cancel-delete').disabled = false;
  $('#confirm-delete').disabled = false;
  $('#confirm-delete').textContent = 'Delete class';
  deleteDialog.showModal();
  $('#cancel-delete').focus();
}

function closeDeleteDialogHarmless() {
  if (deleteBusy) return;
  const returnId = deleteReturnFocusId;
  deleteTarget = null;
  dialogFeedback('#delete-feedback', '');
  deleteDialog.close();
  if (chapter && !isSearching()) restoreFocusTo(returnId, 'delete-class');
}

$('#delete-class').onclick = () => openDeleteDialog('delete-class');
$('#cancel-delete').onclick = closeDeleteDialogHarmless;
deleteDialog.addEventListener('cancel', event => {
  if (deleteBusy) {
    event.preventDefault();
    return;
  }
  deleteTarget = null;
  dialogFeedback('#delete-feedback', '');
});
deleteDialog.addEventListener('close', () => {
  if (!deleteBusy && chapter && !isSearching()) {
    restoreFocusTo(deleteReturnFocusId, 'delete-class');
  }
});
$('#confirm-delete').onclick = () => {
  if (deleteBusy || !deleteTarget) return;
  const reason = busyReasonForDelete();
  if (reason) {
    dialogFeedback('#delete-feedback', reason, true);
    return;
  }
  const target = deleteTarget;
  const reqId = `del-${Date.now()}-${++deleteRequestSeq}`;
  deleteBusy = true;
  activeDeleteRequest = { id: reqId, target };
  setNavigationFrozen(true);
  $('#cancel-delete').disabled = true;
  $('#confirm-delete').disabled = true;
  $('#confirm-delete').textContent = 'Deleting…';
  dialogFeedback('#delete-feedback', 'Deleting class…', false);
  send({
    action: 'delete_lecture',
    lecture: target.id,
    course: target.course,
    title: target.title,
    day: target.day,
    sample: target.sample,
    request_id: reqId,
  });
};

async function finishDeleteSuccess(deleted, message) {
  const previousList = chapters.slice();
  const preferredId = pickFallbackChapter(deleted, previousList);
  const previousSelectedId = chapter?.id;
  const newerSurvivingSelected = previousSelectedId != null && previousSelectedId !== deleted.id;

  // Invalidate older catalog, navigation, search, consent, map and notes generations.
  request++;
  navEpoch++;
  previewRequest++;
  notesPreviewRequest++;
  mapRequest++;
  activeNotesRequest = null;
  activeModelRequest = null;
  activePackImportRequest = null;
  clearPackState();
  invalidateConsentDialog();
  if (notesConsentDialog.open) notesConsentDialog.close();
  if (packDialog.open) packDialog.close();
  if (deleteDialog.open) deleteDialog.close();
  deleteTarget = null;
  for (const key of Array.from(hiddenReconstructions)) {
    if (key.startsWith(`${deleted.id}:`)) hiddenReconstructions.delete(key);
  }
  if (!newerSurvivingSelected) {
    clearReaderState();
  }
  search.value = '';
  setNavigationFrozen(false);

  const cleanupStatus = message.value?.cleanup_status;
  const cleanupError = message.value?.cleanup_error;
  if (cleanupStatus === 'pending') {
    notice(`Deleted “${deleted.title}” from the library, but removing the local replay copy is still pending. Space has not been freed yet.`, true);
  } else if (cleanupStatus === 'refused') {
    notice(`Deleted “${deleted.title}” from the library. ${cleanupError || 'The replay file was kept because it did not pass safety checks.'}`, true);
  } else {
    notice(`Deleted “${deleted.title}” from the library.`);
  }

  let refreshed = false;
  try {
    refreshed = await refreshCatalog();
  } catch {
    showEmptyLibrary(true);
    notice(`Deleted “${deleted.title}”, but the library list could not be refreshed. Refresh to continue.`, true);
    return;
  }
  if (!refreshed) return;
  if (!chapters.length) {
    showEmptyLibrary(false);
    return;
  }
  $('#empty-library').hidden = true;
  $('#reader .heading').hidden = false;
  search.disabled = false;
  $('#choose').disabled = importBusy;
  $('#open-mapper').disabled = false;
  if (newerSurvivingSelected && chapters.some(c => c.id === previousSelectedId)) {
    renderChapterList();
    return;
  }
  const targetId = (preferredId != null && chapters.some(c => c.id === preferredId))
    ? preferredId
    : chapters[0].id;
  await openChapter(targetId);
  const heading = $('main h1');
  if (heading) {
    heading.tabIndex = -1;
    heading.focus({ preventScroll: true });
  }
}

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

$('#open-mapper').onclick = openNotesConsentDialog;
function openLegacyMapDialog() {
  if (!chapter || isClassChangeBusy()) return;
  $('#confirm-sharing').checked = false;
  $('#include-explanations').checked = true;
  requestPreview();
  consentDialog.showModal();
}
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
    include_explanations: $('#include-explanations').checked,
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
    fields.course.value = (!chapter || chapter.sample) ? '' : chapter.course;
    fields.day.value = message.day;
    $('#privacy').textContent = message.audio ?
      'Lecture Atlas saves a local audio copy and transcribes English with faster-whisper. Nothing is uploaded.' :
      'Lecture Atlas saves this transcript locally. Untimed notes keep their original order.';
    importDialog.showModal();
  } else if (message.event === 'lecture_renamed') {
    if (!activeRenameRequest || message.request_id !== activeRenameRequest.id || message.lecture !== activeRenameRequest.target.id) {
      return;
    }
    const target = activeRenameRequest.target;
    activeRenameRequest = null;
    renameBusy = false;
    const savedTitle = typeof message.value?.title === 'string' ? message.value.title : target.title;
    finishRenameSuccess(target, savedTitle);
  } else if (message.event === 'rename_error') {
    if (!activeRenameRequest || message.request_id !== activeRenameRequest.id) {
      return;
    }
    const target = activeRenameRequest.target;
    activeRenameRequest = null;
    renameBusy = false;
    if (message.status === 'not_found') {
      finishDeleteSuccess(target, { value: { cleanup_status: 'none' } }).catch(() => showEmptyLibrary(true));
      return;
    }
    if (message.status === 'stale') {
      reconcileStaleTarget(
        target,
        'rename',
        message.value || 'This class changed before it was renamed. Review the updated title and try again.'
      ).catch(() => {});
      return;
    }
    setNavigationFrozen(false);
    renameTitleInput.disabled = false;
    $('#cancel-rename').disabled = false;
    $('#confirm-rename').disabled = false;
    $('#confirm-rename').textContent = 'Rename';
    if (renameDialog.open) {
      dialogFeedback('#rename-feedback', message.value || 'Could not rename this class.', true);
      renameTitleInput.focus();
    } else {
      notice(message.value || 'Could not rename this class.', true);
    }
  } else if (message.event === 'lecture_deleted') {
    if (!activeDeleteRequest || message.request_id !== activeDeleteRequest.id || message.lecture !== activeDeleteRequest.target.id) {
      return;
    }
    const deleted = activeDeleteRequest.target;
    activeDeleteRequest = null;
    deleteBusy = false;
    finishDeleteSuccess(deleted, message).catch(() => {
      showEmptyLibrary(true);
      notice(`Deleted “${deleted.title}”, but the library list could not be refreshed. Refresh to continue.`, true);
    });
  } else if (message.event === 'delete_error') {
    if (!activeDeleteRequest || message.request_id !== activeDeleteRequest.id) {
      return;
    }
    const target = activeDeleteRequest.target;
    activeDeleteRequest = null;
    deleteBusy = false;
    setNavigationFrozen(false);
    if (message.status === 'not_found') {
      finishDeleteSuccess(target, { value: { cleanup_status: 'none' } }).catch(() => showEmptyLibrary(true));
      return;
    }
    if (message.status === 'stale') {
      reconcileStaleTarget(
        target,
        'delete',
        message.value || 'This class changed before deletion. Refresh and try again.'
      ).catch(() => {});
      return;
    }
    $('#cancel-delete').disabled = false;
    $('#confirm-delete').disabled = false;
    $('#confirm-delete').textContent = 'Delete class';
    if (deleteDialog.open) {
      dialogFeedback('#delete-feedback', message.value || 'Could not delete this class.', true);
      $('#cancel-delete').focus();
    } else {
      notice(message.value || 'Could not delete this class.', true);
    }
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
  } else if (message.event === 'gemma_files') {
    gemmaFiles = message.value || gemmaFiles;
    if (accountsDialog.open) renderGemmaCleanup();
  } else if (message.event === 'notes_consent_preview') {
    if (message.value.request_id !== notesPreviewRequest || message.value.lecture_id !== chapter?.id) return;
    notesPreview = message.value;
    const totalRedacted = Object.values(notesPreview.redacted_counts || {}).reduce((a, b) => a + b, 0);
    $('#notes-preview-stats').textContent = `${notesPreview.passage_count} passages · ${notesPreview.char_count} chars · ${totalRedacted} redacted`;
    $('#notes-preview-digest').textContent = `sha256: ${notesPreview.sha256.slice(0, 16)}…`;
    $('#notes-consent-preview').textContent = notesPreview.outgoing_text;
    $('#notes-cost-retention').textContent = [notesPreview.estimated_cost, notesPreview.retention_note].filter(Boolean).join(' ');
    updateNotesApproveButton();
  } else if (message.event === 'notes_consent_error') {
    if (notesConsentDialog.open) dialogFeedback('#notes-feedback', message.value, true);
    else notice(message.value, true);
  } else if (message.event === 'notes_progress') {
    if (notesConsentDialog.open && message.value) {
      $('#notes-progress-bar').hidden = false;
      $('#notes-progress-text').textContent = message.value.message || 'Working…';
    }
  } else if (message.event === 'notes_saved') {
    if (!activeNotesRequest || message.request_id !== activeNotesRequest.id) return;
    activeNotesRequest = null;
    $('#notes-progress-bar').hidden = true;
    if (notesConsentDialog.open) notesConsentDialog.close();
    if (message.lecture === chapter?.id && message.value) {
      currentNotes = message.value.notes;
      if (message.value.concept_map) currentMap = message.value.concept_map;
      renderStudyNotes();
      renderConceptMap();
      renderExplanation();
      setReaderMode('notes');
      notice('Study notes saved locally. Open them any time, offline.');
    } else if (chapters.some(c => c.id === message.lecture)) {
      notice('Study notes saved for another lecture.');
    }
    updateNotesApproveButton();
  } else if (message.event === 'notes_error') {
    if (message.request_id != null && activeNotesRequest && message.request_id !== activeNotesRequest.id) return;
    activeNotesRequest = null;
    $('#notes-progress-bar').hidden = true;
    if (notesConsentDialog.open) dialogFeedback('#notes-feedback', message.value, true);
    else notice(message.value, true);
    updateNotesApproveButton();
  } else if (message.event === 'checklist_updated') {
    if (message.lecture === chapter?.id && message.value && chapters.some(c => c.id === message.lecture)) {
      currentNotes = message.value;
    }
  } else if (message.event === 'accounts') {
    accountState = message.value;
    if (accountState.gemma_files) gemmaFiles = accountState.gemma_files;
    renderAccounts();
    if (notesConsentDialog.open) {
      const current = selectedAccount();
      if (!current || !notesBinding || current.id !== notesBinding.account_id || current.model !== notesBinding.model) requestNotesPreview();
    }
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
  } else if (message.event === 'sample_test_preview') {
    sampleTest = { account_id: message.value.account_id, sha256: message.value.sha256, cost: message.value.estimated_cost_short };
    renderAccounts();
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
      if (chapters.some(c => c.id === message.lecture)) {
        notice(`Concept map saved for another lecture (${message.value.verified_count} verified, ${message.value.flagged_count} flagged).`);
      }
      return;
    }
    notice(`Concept map saved (${message.value.verified_count} verified, ${message.value.flagged_count} flagged).`);
    currentMap = message.value;
    activeConceptIndex = null;
    renderConceptMap();
    renderExplanation();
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
