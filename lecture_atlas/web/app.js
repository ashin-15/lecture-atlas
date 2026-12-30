'use strict';
const $ = selector => document.querySelector(selector);
const audio = $('audio');
const search = $('#search');
const seek = $('#seek');
const importDialog = $('#import-dialog');
const youtubeDialog = $('#youtube-dialog');
const accountsDialog = $('#accounts-dialog');
const consentDialog = $('#consent-dialog');
const notesConsentDialog = $('#notes-consent-dialog');
const renameDialog = $('#rename-dialog');
const renameForm = $('#rename-form');
const renameTitleInput = $('#rename-title-input');
const renameCourseInput = $('#rename-course-input');
const deleteDialog = $('#delete-dialog');
const photoDialog = $('#photo-dialog');
const deletePhotoDialog = $('#delete-photo-dialog');
const speechDialog = $('#speech-dialog');
const fields = $('#details').elements;
const MAX_TITLE_UTF16 = 240;
const MAX_COURSE_UTF16 = 80;
const MAX_PHOTOS_PER_LECTURE = 20;

let chapters = [], chapter, rows = [], active, pendingSeek, request = 0, catalogSeq = 0;
// Keys of the course headings that are open. Memory only: each launch serves a new local origin,
// so browser storage would not survive a restart.
const openCourses = new Set();
let accountState = { vault_backend: '', selected_id: null, accounts: [], catalog: [] };
let currentMap = null, currentNotes = null, currentPhotos = [], contextTab = 'timeline';
let openPhotoId = null, pendingDeletePhoto = null, photoReturnFocusId = '';
let gemmaFiles = { present: false, bytes: 0 };
let readerMode = 'notes', activeConceptIndex = null, activeSectionId = null, returnTarget = null;
const hiddenReconstructions = new Set();
let previewRequest = 0, consentPreview = null, consentBinding = null;
let notesPreviewRequest = 0, notesPreview = null, notesBinding = null, activeNotesRequest = null;
let notesPreviewMessage = null;
let mapRequest = 0, activeModelRequest = null;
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

function setImportButtons(disabled) {
  $('#choose').disabled = disabled;
  $('#open-youtube').disabled = disabled;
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
  $('#notice-dismiss').hidden = busy;
  $('#notice-cancel').hidden = !(message && busy && activeModelRequest != null);
}

// Its own strip, so another message cannot replace a running import's percentage and Cancel.
function importNotice(message, cancellable = true) {
  $('#import-notice').hidden = !message;
  $('#import-notice span').textContent = message;
  $('#cancel-import').hidden = !cancellable;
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
  const name = { claude_code: 'Claude plan', chatgpt_plan: 'ChatGPT', codex: 'Codex', claude_api: 'Claude' }[acct.provider];
  if (acct.retired || !name) {
    chip.textContent = acct.retired ? 'Retired account' : acct.label;
    return;
  }
  chip.textContent = acct.model ? `${name} · ${modelName(acct)}` : name;
}

function modelName(acct, slug = acct.model) {
  return acct.model_names?.[slug] || slug;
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

// The window is rebuilt on every account update, so what the person has opened in it lives here.
let openAccount = null, addOpen = false, addChoice = null, knownAccounts = new Set();
const closedProblems = new Set();

function button(text, key, onclick, style) {
  const btn = element('button', text, style);
  btn.type = 'button';
  btn.dataset.key = key;
  btn.onclick = onclick;
  return btn;
}

function disclosure(key, label, open, onclick) {
  const btn = button(null, key, onclick, 'quiet disclosure');
  btn.setAttribute('aria-expanded', String(open));
  if (label) btn.setAttribute('aria-label', label);
  btn.insertAdjacentHTML('beforeend', '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M5 7.5l5 5 5-5"/></svg>');
  return btn;
}

function nameBlock(name, detail) {
  const box = element('span', null, 'account-name');
  box.append(element('strong', name));
  if (detail) box.append(element('small', detail));
  return box;
}

function factList(pairs) {
  const list = element('dl', null, 'account-facts');
  for (const [term, text] of pairs) if (text) list.append(element('dt', term), element('dd', text));
  return list;
}

function savedNote(backend) {
  return backend === 'file-0600'
    ? 'Your sign-in is in a private file in the app’s data folder, not the keyring.'
    : 'Your sign-in is in this computer’s keyring.';
}

function connectControls(entry) {
  if (entry.id === 'chatgpt_plan') {
    const btn = button(loginBusy ? 'Waiting for browser…' : 'Sign in with ChatGPT', 'connect:chatgpt_plan', () => {
      loginBusy = true;
      btn.disabled = true;
      btn.textContent = 'Waiting for browser…';
      dialogFeedback('#account-feedback', 'Waiting for Sign in with ChatGPT in your browser…', false);
      send({ action: 'connect_chatgpt' });
    }, 'primary');
    btn.disabled = loginBusy;
    return [btn];
  }
  if (entry.id === 'claude_api') {
    const keyLabel = element('label', 'Anthropic API key', 'key-field');
    const keyInput = element('input');
    keyInput.id = 'claude-key';
    keyInput.dataset.key = 'claude-key';
    keyInput.type = 'password';
    keyInput.autocomplete = 'off';
    keyInput.spellcheck = false;
    keyInput.placeholder = 'sk-ant-…';
    keyInput.value = claudeKeyDraft;
    keyInput.oninput = () => { claudeKeyDraft = keyInput.value; };
    keyLabel.append(keyInput);
    const btn = button('Check and save key', 'connect:claude_api', () => {
      const key = claudeKeyDraft;
      claudeKeyDraft = '';
      keyInput.value = '';
      dialogFeedback('#account-feedback', 'Checking the key with Anthropic. No lecture text is sent.', false);
      send({ action: 'connect_claude', api_key: key, model: '' });
    }, 'primary');
    return [keyLabel, btn];
  }
  const program = entry.id === 'codex' ? 'Codex' : 'Claude Code';
  const btn = button('Connect', `connect:${entry.id}`, () => {
    dialogFeedback('#account-feedback', `Asking ${program} whether it is signed in. No lecture text is sent.`, false);
    send({ action: `connect_${entry.id}` });
  }, 'primary');
  btn.id = `connect-${entry.id}`;
  return [btn];
}

function renderProviderGrid() {
  renderGemmaCleanup();
  const grid = $('#provider-grid');
  const first = !accountState.accounts.length;
  // Browser sign-in stays offered once connected: it is the one way that can hold several accounts.
  const offered = (accountState.catalog || []).filter(entry =>
    entry.id === 'chatgpt_plan' || !accountState.accounts.some(a => a.provider === entry.id));
  const parts = [];
  if (offered.length && (first || addOpen)) {
    if (first) parts.push(element('h2', 'Choose an account'));
    const list = element('div', null, 'account-list');
    list.append(...offered.map(entry => {
      const open = addChoice === entry.id;
      const item = element('div', null, 'account-item');
      const choose = disclosure(`choice:${entry.id}`, '', open, () => {
        addChoice = open ? null : entry.id;
        renderAccounts();
      });
      choose.classList.add('account-choice');
      choose.prepend(nameBlock(entry.title, `${entry.via}, ${entry.cost}`));
      item.append(choose);
      if (open) {
        const more = element('div', null, 'account-more');
        more.append(factList([['Needs', entry.needs], ['Cost', entry.cost_note], ['Privacy', entry.privacy_note], ['Saved', entry.saved_note]]),
          ...connectControls(entry));
        item.append(more);
      }
      return item;
    }));
    parts.push(list);
  }
  if (offered.length && !first) {
    const add = button(addOpen ? 'Cancel' : null, 'add', () => {
      addOpen = !addOpen;
      addChoice = null;
      renderAccounts();
    }, 'quiet');
    add.setAttribute('aria-expanded', String(addOpen));
    if (!addOpen) {
      add.insertAdjacentHTML('beforeend', '<svg viewBox="0 0 20 20" aria-hidden="true"><path d="M10 4.5v11M4.5 10h11"/></svg>');
      add.append('Add account');
    }
    parts.push(add);
  }
  grid.replaceChildren(...parts);
}

let sampleTest = null;
let sampleRunning = false;

// Two clicks: the first shows what the bundled sample test would cost, the second sends it. No lecture of yours is read or changed.
function sampleTestButton(acct) {
  if (sampleRunning) {
    const cancel = button('Cancel test', `sample:${acct.id}`, () => {
      cancel.disabled = true;
      send({ action: 'cancel_notes' });
    });
    cancel.id = 'cancel-sample-test';
    return cancel;
  }
  const armed = sampleTest && sampleTest.account_id === acct.id && sampleTest.sha256;
  const btn = button(armed ? `Send sample (${sampleTest.cost})` : 'Test with sample', `sample:${acct.id}`, () => {
    if (!armed) {
      sampleTest = { account_id: acct.id, sha256: '', cost: '' };
      send({ action: 'preview_sample_test', account_id: acct.id });
      return;
    }
    const approved = sampleTest;
    sampleTest = null;
    sampleRunning = true;
    dialogFeedback('#account-feedback', 'Sending the bundled sample to your selected provider…', false);
    send({ action: 'run_sample_test', account_id: approved.account_id, approved_sha256: approved.sha256, max_cost_usd: '' });
    renderAccounts();
  });
  btn.id = 'sample-test';
  return btn;
}

function accountItem(acct) {
  const entry = (accountState.catalog || []).find(e => e.id === acct.provider);
  const selected = acct.id === accountState.selected_id;
  const name = entry ? entry.title : acct.label;
  const detail = entry
    ? [entry.via, acct.provider === 'claude_api' && entry.cost, acct.provider === 'chatgpt_plan' && acct.identity].filter(Boolean).join(', ')
    : '';
  const spoken = [name, detail].filter(Boolean).join(', ');
  const problem = acct.retired
    ? 'Retired: this account type is no longer used.'
    : acct.last_error || (acct.status === 'connected' ? '' : `Status: ${acct.status}`);
  const open = problem ? !closedProblems.has(acct.id) : openAccount === acct.id;

  const item = element('div', null, 'account-item' + (selected ? ' active' : ''));
  const row = element('div', null, 'account-row');
  const pick = element('label', null, 'account-pick');
  const radio = element('input');
  radio.type = 'radio';
  radio.name = 'account-pick';
  radio.dataset.key = `pick:${acct.id}`;
  radio.checked = selected;
  radio.disabled = acct.retired;
  radio.onchange = () => send({ action: 'select_account', id: acct.id });
  pick.append(radio, nameBlock(name, detail));
  row.append(pick);
  if (acct.available_models && acct.available_models.length) {
    const sel = element('select');
    sel.dataset.key = `model:${acct.id}`;
    sel.setAttribute('aria-label', `Model for ${spoken}`);
    if (!acct.model) sel.append(new Option('Choose a model', '', true, true));
    acct.available_models.forEach(slug => {
      sel.append(new Option(modelName(acct, slug), slug, false, slug === acct.model));
    });
    sel.onchange = () => { if (sel.value) send({ action: 'select_model', id: acct.id, model: sel.value }); };
    row.append(sel);
  }
  row.append(disclosure(`details:${acct.id}`, `Details for ${spoken}`, open, () => {
    if (problem) closedProblems[open ? 'add' : 'delete'](acct.id);
    else openAccount = open ? null : acct.id;
    renderAccounts();
  }));
  item.append(row);
  if (problem) item.append(element('p', problem, 'account-problem'));
  if (!open) return item;

  const more = element('div', null, 'account-more');
  if (entry) {
    more.append(factList([
      ['Plan', acct.provider === 'claude_api' ? '' : acct.usage_note],
      ['Cost', entry.cost_note],
      ['Privacy', entry.privacy_note],
      ['Saved', acct.provider === 'claude_api' ? 'Your key is in this computer’s keyring.'
        : acct.credential_backend ? savedNote(acct.credential_backend) : ''],
    ]));
  }
  const actions = element('div', null, 'account-actions');
  if (entry) actions.append(button('Usage', `usage:${acct.id}`, () => send({ action: 'open_usage', provider: acct.provider })));
  if (['chatgpt_plan', 'codex', 'claude_api'].includes(acct.provider) && !acct.retired) {
    actions.append(button('Refresh models', `refresh:${acct.id}`, () => {
      dialogFeedback('#account-feedback', 'Asking the account which models it can use. No lecture text is sent.', false);
      send({ action: 'refresh_models', id: acct.id });
    }));
  }
  if (NOTES_PROVIDERS.includes(acct.provider) && !acct.retired && selected) actions.append(sampleTestButton(acct));
  if (acct.provider === 'chatgpt_plan') {
    const reconnect = button(loginBusy ? 'Waiting…' : 'Reconnect', `reconnect:${acct.id}`, () => {
      loginBusy = true;
      reconnect.disabled = true;
      dialogFeedback('#account-feedback', 'Reconnecting your ChatGPT plan registration in your browser…', false);
      send({ action: 'connect_chatgpt', account_id: acct.id });
    });
    reconnect.disabled = loginBusy;
    actions.append(reconnect);
  }
  actions.append(button('Disconnect', `disconnect:${acct.id}`, () => send({ action: 'disconnect_account', id: acct.id }), 'danger-ghost'));
  more.append(actions);
  item.append(more);
  return item;
}

function renderAccounts() {
  updateAccountChip();
  if (accountState.error) dialogFeedback('#account-feedback', accountState.error, true);
  const ids = accountState.accounts.map(a => a.id);
  // A newly connected account ends the Add account choice.
  if (ids.some(id => !knownAccounts.has(id))) { addOpen = false; addChoice = null; }
  knownAccounts = new Set(ids);

  const focused = accountsDialog.contains(document.activeElement) ? document.activeElement.dataset.key : '';
  const caret = focused === 'claude-key' ? [document.activeElement.selectionStart, document.activeElement.selectionEnd] : null;
  const list = $('#account-list');
  list.hidden = !ids.length;
  list.replaceChildren(...accountState.accounts.map(accountItem));
  renderProviderGrid();
  if (!focused) return;
  const again = accountsDialog.querySelector(`[data-key="${CSS.escape(focused)}"]`);
  // A control that is gone, such as a disconnected account's, would otherwise drop focus out of the window.
  (again || $('#close-accounts')).focus();
  if (again && caret) again.setSelectionRange(...caret);
}

function showAccountsWindow() {
  openAccount = null;
  addOpen = false;
  addChoice = null;
  closedProblems.clear();
  showAccountsInfo(false);
  dialogFeedback('#account-feedback', '');
  clearPendingSigninDom();
  renderAccounts();
  accountsDialog.showModal();
  send({ action: 'accounts_state' });
}

function showAccountsInfo(open) {
  $('#accounts-info').setAttribute('aria-expanded', String(open));
  $('#accounts-privacy').hidden = !open;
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
  const lectureRow = c => {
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
    item.append(element('span', c.title, 'chapter-title'), element('small', meta.join(' · ')));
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
      editBtn.title = 'Edit class';
      editBtn.setAttribute('aria-label', `Edit class ${c.title}`);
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
  };
  $('#chapters').replaceChildren(...courseGroups().map(group => {
    const box = element('details', null, 'course-group');
    box.open = openCourses.has(group.key);
    box.classList.toggle('has-current', group.lectures.some(c => c.id === chapter?.id));
    box.ontoggle = () => box.open ? openCourses.add(group.key) : openCourses.delete(group.key);
    const heading = element('summary');
    heading.append(makeIconSvg('M7.5 5l5 5-5 5'), element('span', group.name, 'course-name'),
      element('small', count(group.lectures.length, 'lecture')));
    box.append(heading, ...group.lectures.map(lectureRow));
    return box;
  }));
}

function courseKey(name) {
  return name.normalize('NFC').trim().replace(/\s+/g, ' ').toLowerCase();
}

// The catalog is already in class order, so each course's lectures stay oldest first.
function courseGroups() {
  const byKey = new Map();
  for (const c of chapters) {
    const key = courseKey(c.course);
    if (!byKey.has(key)) byKey.set(key, []);
    byKey.get(key).push(c);
  }
  // A course is spelt as on its first imported lecture, which has the lowest id.
  return Array.from(byKey, ([key, lectures]) => ({ key, lectures, name: lectures.reduce((a, b) => a.id < b.id ? a : b).course }))
    .sort((a, b) => a.name.localeCompare(b.name, undefined, { numeric: true, sensitivity: 'base' }));
}

function syncClassActionVisibility() {
  const show = Boolean(chapter && !isSearching());
  const busy = isClassChangeBusy();
  $('#rename-class').hidden = !show;
  $('#rename-class').disabled = !show || busy;
  $('#delete-class').hidden = !show;
  $('#delete-class').disabled = !show || busy;
  renderPhotoStrip();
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
    if (editBtn) editBtn.setAttribute('aria-label', `Edit class ${updated.title}`);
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
  return consentDialog.open || notesConsentDialog.open || renameDialog.open || deleteDialog.open || speechDialog.open || youtubeDialog.open || photoDialog.open || deletePhotoDialog.open;
}

function busyReasonForDelete() {
  if (deleteBusy) return 'Another class deletion is already in progress.';
  if (renameBusy) return 'Wait for the class edit to finish before deleting a class.';
  if (importBusy) return 'Wait for the current import and transcription to finish before deleting a class.';
  if (activeModelRequest != null) return 'Wait for mapping to finish before deleting a class.';
  if (activeNotesRequest != null) return 'Wait for study notes generation or cancellation to finish before deleting a class.';
  if (consentDialog.open || notesConsentDialog.open || renameDialog.open) {
    return 'Finish or close the open dialog before deleting a class.';
  }
  return '';
}

function busyReasonForRename() {
  if (renameBusy) return 'Another class edit is already in progress.';
  if (deleteBusy) return 'Wait for class deletion to finish before editing a class.';
  if (importBusy) return 'Wait for the current import and transcription to finish before editing a class.';
  if (activeModelRequest != null) return 'Wait for mapping to finish before editing a class.';
  if (activeNotesRequest != null) return 'Wait for study notes generation or cancellation to finish before editing a class.';
  if (consentDialog.open || notesConsentDialog.open || deleteDialog.open) {
    return 'Finish or close the open dialog before editing a class.';
  }
  return '';
}

function pickFallbackChapter(deleted, list) {
  const surviving = list.filter(c => c.id !== deleted.id);
  if (!surviving.length) return null;
  const sameCourse = list.filter(c => courseKey(c.course) === courseKey(deleted.course));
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
  currentPhotos = [];
  openPhotoId = null;
  pendingDeletePhoto = null;
  if (photoDialog.open) photoDialog.close();
  if (deletePhotoDialog.open) deletePhotoDialog.close();
  $('#photo-strip').replaceChildren();
  $('#photo-strip').hidden = true;
}

function showEmptyLibrary(refreshFailed = false) {
  clearReaderState();
  search.value = '';
  search.disabled = true;
  $('#open-mapper').disabled = true;
  setImportButtons(importBusy);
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
  for (const sel of ['#view-notes', '#view-explanation', '#view-transcript', '#tab-timeline', '#tab-map', '#open-mapper', '#choose', '#open-youtube', '#search']) {
    const el = $(sel);
    if (el) el.disabled = frozen || (sel === '#search' && !chapters.length) || (sel === '#open-mapper' && !chapter);
  }
  $('#rename-class').disabled = frozen || !chapter || isSearching();
  $('#delete-class').disabled = frozen || !chapter || isSearching();
  for (const btn of document.querySelectorAll('#photo-strip button')) btn.disabled = frozen;
}

async function loadLibrary(selected, auto = false, position = 0) {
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
  if (ticket === request) await openChapter(targetId, undefined, auto, targetId === selected ? position : 0);
  search.disabled = false;
  setImportButtons(importBusy);
  $('#open-accounts').disabled = false;
  $('#open-mapper').disabled = false;
  send({ action: 'accounts_state' });
}

function invalidateConsentDialog() {
  previewRequest++;
  consentPreview = null;
  consentBinding = null;
  $('#confirm-sharing').checked = false;
  $('#confirm-sharing').disabled = true;
  if (consentDialog.open) consentDialog.close();
}

async function openChapter(id, target, auto = false, position = 0) {
  const ticket = ++request;
  if (!chapters.some(c => c.id === id)) return;
  if (chapter?.id !== id) {
    if (auto && hasActiveHandoff()) return;
    if (!auto) navEpoch++;
    const prevNav = navEpoch;
    const [passages, mapData, notesData, photosData] = await Promise.all([
      read(`passages/${id}`),
      read(`concept-map/${id}`).catch(() => null),
      read(`study-notes/${id}`).catch(() => null),
      read(`photos/${id}`).catch(() => []),
    ]);
    if (ticket !== request) return;
    if (hasActiveHandoff() || navEpoch !== prevNav) {
      if (auto) notice('Lecture imported. Finish your open dialog before opening it.');
      return;
    }
    const nextChapter = chapters.find(c => c.id === id);
    if (!nextChapter) return;
    navEpoch++;
    invalidateConsentDialog();
    $('#empty-library').hidden = true;
    $('#reader .heading').hidden = false;
    chapter = nextChapter;
    rows = passages;
    currentMap = mapData;
    currentNotes = notesData;
    currentPhotos = Array.isArray(photosData) ? photosData : [];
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
    renderPhotoStrip();
    renderTimeline();
    renderConceptMap();
    renderStudyNotes();
    renderExplanation();
    setReaderMode('notes');
  }
  revealLecture(chapter);
  search.value = '';
  showPassages();
  if (target) {
    setReaderMode('transcript');
    jump(rows.find(p => p.id === target));
  } else {
    $('#reader').scrollTop = 0;
    if (position && chapter.seconds) {
      seekTo(position);
      highlight(passageAt(position));
    }
  }
  reportReading();
}

function revealLecture(lecture) {
  const item = $(`#chapter-${lecture.id}`);
  if (!item) return;
  openCourses.add(courseKey(lecture.course));
  item.closest('details').open = true;
  item.scrollIntoView({ block: 'nearest' });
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
  document.querySelectorAll('#study-notes .nt-topic').forEach(sec => {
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
  document.querySelectorAll('#explanation .nt-topic').forEach(sec => {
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
    document.querySelectorAll('#explanation .nt-topic').forEach(sec => {
      sec.classList.toggle('active', Number(sec.dataset.conceptIndex) === saved.conceptIndex);
    });
  } else {
    activeSectionId = saved.sectionId;
    setReaderMode('notes');
    $('#reader').scrollTop = saved.scrollTop;
    if (saved.sectionId) {
      document.querySelectorAll('#study-notes .nt-topic').forEach(sec => {
        sec.classList.toggle('active', sec.dataset.sectionId === saved.sectionId);
      });
    }
  }
  const btn = saved.focusId ? document.getElementById(saved.focusId) : null;
  if (btn) btn.focus({ preventScroll: true });
}

// Formulas are drawn by the bundled KaTeX, straight into DOM nodes: the page's policy blocks style attributes in HTML strings.
function drawMath(latex, { display = false, fallback = '' } = {}) {
  const node = element('span', null, display ? 'math math-block' : 'math');
  try {
    katex.render(latex, node, { displayMode: display, throwOnError: true, strict: 'ignore', trust: false, maxSize: 20, maxExpand: 500 });
  } catch {
    node.classList.add('math-source');
    node.replaceChildren(element('code', fallback || latex));
  }
  return node;
}

const LATEX_FUNCTIONS = new Set(['sin', 'cos', 'tan', 'cot', 'sec', 'csc', 'sinh', 'cosh', 'tanh', 'arcsin', 'arccos', 'arctan', 'log', 'ln', 'exp', 'lim', 'max', 'min', 'sup', 'inf', 'det', 'dim', 'ker', 'gcd']);
const LATEX_OPS = {
  '−': '-', '×': '\\times', '·': '\\cdot', '÷': '\\div', '{': '\\{', '}': '\\}', '‖': '\\|', '√': '\\surd', '⋯': '\\cdots',
  '…': '\\ldots', '∫': '\\int', '∑': '\\sum', '∏': '\\prod', '′': "'", '⟨': '\\langle', '⟩': '\\rangle',
};
const PRIMES = { '′': "'", '″': "''", '‴': "'''", '’': "'" };
const escapeLatex = value => String(value).replace(/[\\{}$%&#_^~]/g, c => (c === '\\' ? '\\backslash ' : `\\${c}`));
// KaTeX has no ≠ or ≤ inside \text, so only the words of a side note such as "(m ≠ n)" or "x > 0 otherwise" become text.
const latexText = value => String(value).split(/(\s*[A-Za-z]{2,}(?:[\s,]+[A-Za-z]{2,})*\s*)/).map((part, i) => (i % 2 ? `\\text{${part}}` : escapeLatex(part))).join('');

// Plain maps, and notes saved in the first two formats, hold formulas as a small tree. KaTeX reads LaTeX.
function treeToLatex(ast, depth = 0) {
  if (!ast || typeof ast !== 'object' || depth > 16) return '';
  const sub = node => treeToLatex(node, depth + 1);
  const script = node => (/^['′]+$/.test(String(node?.value ?? '')) ? '\\prime' : sub(node));
  // Braces around \cos would lose the space an operator name brings.
  const base = node => (['mi', 'mn', 'parens'].includes(node?.type) ? sub(node) : `{${sub(node)}}`);
  const limits = () => (ast.lower ? `_{${sub(ast.lower)}}` : '') + (ast.upper ? `^{${sub(ast.upper)}}` : '');
  const value = String(ast.value ?? '');
  switch (ast.type) {
    case 'mi': {
      const name = value.replace(/[′″‴’]/g, c => PRIMES[c]);
      if (LATEX_FUNCTIONS.has(name)) return `\\${name}`;
      if (/^d[a-zθφ]$/.test(name)) return `\\,${name}`;
      return /^[A-Za-z]{2,}$/.test(name) ? `\\mathrm{${name}}` : escapeLatex(name);
    }
    case 'mn': return escapeLatex(value);
    case 'mtext': return (/^\s/.test(value) ? '\\quad' : '') + latexText(value.trim());
    case 'mo': return LATEX_OPS[value.trim()] ?? value.trim().replace(/[\\$%&#_^~]/g, '\\$&');
    case 'mrow': return (Array.isArray(ast.items) ? ast.items : []).map(sub).join(' ');
    case 'mfrac': return `\\frac{${sub(ast.num)}}{${sub(ast.den)}}`;
    case 'msub': return `${base(ast.base)}_{${sub(ast.sub)}}`;
    case 'msup': return `${base(ast.base)}^{${script(ast.sup)}}`;
    case 'msubsup': return `${base(ast.base)}_{${sub(ast.sub)}}^{${script(ast.sup)}}`;
    case 'parens': {
      const inner = sub(ast.inner);
      // Growing brackets bring a space that a plain f(x) should not have.
      return /\\(?:frac|int|sum|prod|begin)/.test(inner) ? `\\left(${inner}\\right)` : `(${inner})`;
    }
    case 'int': case 'sum': case 'prod': return `\\${ast.type}${limits()} ${sub(ast.body)}`;
    case 'cases': return `\\begin{cases}${(Array.isArray(ast.rows) ? ast.rows : []).map(r => `${sub(r.expr)} & ${sub(r.cond)}`).join(' \\\\ ')}\\end{cases}`;
    default: return '';
  }
}

// One shape for a formula from any release: {latex, fallback}.
function readMath(math) {
  if (!math) return null;
  if (typeof math.latex === 'string') return { latex: math.latex, fallback: '', matched: math.matched };
  return math.expr ? { latex: treeToLatex(math.expr), fallback: math.text || math.spoken || '' } : null;
}

function mathBlock(math, boxed) {
  const wrap = element('div', null, 'nt-formula' + (boxed ? ' key-result' : ''));
  wrap.append(drawMath(math.latex, { display: true, fallback: math.fallback }));
  return wrap;
}

function rangeLabel(range) {
  if (!range || range.start == null) return 'Untimed';
  const from = time(range.start);
  return range.end != null && range.end > range.start ? `${from}–${time(range.end)}` : from;
}

const SCRIPT_DIGITS = '₀₁₂₃₄₅₆₇₈₉';
const SCRIPT_LETTERS = { 'ₙ': 'n', 'ₘ': 'm', 'ₖ': 'k', 'ᵢ': 'i', 'ⱼ': 'j' };

// Symbols typed into a sentence, such as a₀ or f′(x), are drawn like every other formula instead of in the text font.
function appendText(parent, text) {
  text.split(/((?<![A-Za-z])[A-Za-z][′″‴]?(?:[₀-₉ₙₘₖᵢⱼ]+|(?<=[′″‴])(?:\([^()\s]{1,6}\))?))/).forEach((part, i) => {
    if (i % 2 === 0) return parent.append(document.createTextNode(part));
    const latex = part.replace(/[₀-₉ₙₘₖᵢⱼ]+/g, s => `_{${[...s].map(c => SCRIPT_LETTERS[c] ?? SCRIPT_DIGITS.indexOf(c)).join('')}}`).replace(/[′″‴]/g, c => PRIMES[c]);
    parent.append(drawMath(latex, { fallback: part }));
  });
}

const appendTitle = (parent, item) => appendRuns(parent, item.title_runs || [item.title]);

function appendRuns(parent, runs) {
  (Array.isArray(runs) ? runs : [runs]).forEach(part => {
    if (typeof part === 'string') return appendText(parent, part);
    const math = readMath(part && part.math);
    if (!math) return;
    const node = drawMath(math.latex, math);
    if (math.matched === false) {
      node.classList.add('math-unmatched');
    }
    parent.append(node);
  });
  return parent;
}

function runsWithBoldLabel(parent, runs) {
  const list = Array.isArray(runs) ? runs.slice() : [runs];
  const match = typeof list[0] === 'string' ? list[0].match(/^([^:]{1,40}):\s+([\s\S]*)$/) : null;
  if (match) {
    parent.append(element('strong', `${match[1]}: `));
    list[0] = match[2];
  }
  return appendRuns(parent, list);
}

let showSources = false;

function applySourcesMode() {
  for (const sel of ['#study-notes', '#explanation']) $(sel).classList.toggle('show-sources', showSources);
  document.querySelectorAll('.sources-toggle').forEach(btn => {
    btn.setAttribute('aria-pressed', String(showSources));
    btn.textContent = showSources ? 'Hide sources' : 'Show sources';
  });
}

function sourcesToggle() {
  const btn = element('button', 'Show sources', 'sources-toggle');
  btn.type = 'button';
  btn.onclick = () => {
    showSources = !showSources;
    applySourcesMode();
  };
  return btn;
}

function makeSourceButton(span, { id, origin }) {
  const target = rows.find(r => r.id === span.passage_id);
  const btn = element('button', null, 'source-btn');
  btn.type = 'button';
  btn.id = id;
  const untimed = target ? `Note ${rows.indexOf(target) + 1}` : 'Untimed';
  btn.append(element('time', span.start != null ? time(span.start) : untimed));
  if (span.quote) btn.append(element('span', `“${span.quote}”`));
  btn.disabled = !span.verified || !target;
  if (!btn.disabled) btn.onclick = () => viewSource(target, span.start, { ...origin, focusId: id });
  return btn;
}

const HOVER_QUOTES = 4;

function makePhotoSourceButton(photoSrc, id) {
  const index = currentPhotos.findIndex(p => p.id === photoSrc.id);
  const exists = index !== -1;
  const label = exists ? `Photo ${index + 1}` : `Photo ${photoSrc.number} (removed)`;
  const btn = element('button', label, 'source-btn photo-source');
  btn.type = 'button';
  btn.id = id;
  btn.disabled = !exists;
  if (exists) btn.onclick = () => openPhotoDialog(photoSrc.id, id);
  return btn;
}

// The exact quotes behind a block: every one in place in Show sources, which keyboard and touch can reach. The hover box
// covers the text below it and closes when the pointer leaves, so it holds only the first few and counts the rest.
function attachSources(node, sources, idPrefix, origin, extra = [], photoSources = []) {
  const usable = (sources || []).filter(s => s.verified);
  const usablePhotos = (photoSources || []).filter(s => s && s.id);
  if (!usable.length && !usablePhotos.length && !extra.length) return node;
  const box = element('div', null, 'nt-sources');
  usablePhotos.forEach((p, i) => {
    box.append(makePhotoSourceButton(p, `${idPrefix}-photo-${i}`));
  });
  usable.forEach((src, i) => {
    const btn = makeSourceButton(src, { id: `${idPrefix}-${i}`, origin });
    btn.classList.toggle('past-hover', i >= HOVER_QUOTES);
    box.append(btn);
  });
  const left = usable.length - HOVER_QUOTES;
  if (left > 0) box.append(element('small', `${left} more ${left === 1 ? 'quote' : 'quotes'} in Show sources`, 'hover-rest'));
  extra.forEach(text => box.append(element('small', text)));
  node.classList.add('has-sources');
  node.append(box);
  return node;
}

// One button for the whole stretch of the lecture a topic covers.
function rangeButton(range, id, origin) {
  const target = rows.find(r => r.id === range?.start_passage_id);
  if (!target) return element('span', rangeLabel(range), 'nt-when');
  const btn = element('button', rangeLabel(range), 'nt-when');
  btn.type = 'button';
  btn.id = id;
  btn.setAttribute('aria-label', `Open the transcript at ${rangeLabel(range)}`);
  btn.onclick = () => viewSource(target, range.start, { ...origin, focusId: id });
  return btn;
}

function spansRange(spans) {
  const timed = (spans || []).filter(s => s.verified && rows.some(r => r.id === s.passage_id));
  if (!timed.length) return null;
  const first = timed.reduce((a, b) => ((b.start ?? 0) < (a.start ?? 0) ? b : a));
  return { start_passage_id: first.passage_id, start: first.start, end: Math.max(...timed.map(s => s.end ?? s.start ?? 0)) };
}

const ORIGIN_LABELS = {
  photo: 'From your photo, not heard in the lecture',
  standard: 'Added: standard knowledge, not said in the lecture',
  uncertain: 'Could not be recovered from the recording',
  unmatched: "Not matched to the lecture's words",
};

const originOf = item => (item.origin === 'lecture' && item.matched === false ? 'unmatched' : item.origin || 'lecture');

function photoCaption(photoSources) {
  const usable = (photoSources || []).filter(p => p && p.id);
  if (!usable.length) return ORIGIN_LABELS.photo;
  const names = usable.map(p => {
    const index = currentPhotos.findIndex(item => item.id === p.id);
    return index !== -1 ? `${index + 1}` : `${p.number} (removed)`;
  });
  const noun = usable.length === 1 ? 'photo' : 'photos';
  return `From your ${noun} ${names.join(', ')}, not heard in the lecture`;
}

function photoGroupKey(photoSources) {
  const usable = (photoSources || []).filter(p => p && p.id);
  if (!usable.length) return 'photo';
  return 'photo:' + usable.map(p => p.id).sort().join(',');
}

// Neighbours with one origin share one side rule, and only a topic's first rule of a kind shows its caption, so nothing is labelled line by line.
function groupByOrigin(pieces) {
  const out = [];
  const captioned = new Set();
  let group = null, current = '';
  pieces.forEach(({ origin, node, photoSources }) => {
    if (origin === 'lecture') {
      current = '';
      out.push(node);
      return;
    }
    const key = origin === 'photo' ? photoGroupKey(photoSources) : origin;
    if (key !== current) {
      current = key;
      group = element('div', null, `nt-origin ${origin}`);
      const label = origin === 'photo' ? photoCaption(photoSources) : ORIGIN_LABELS[origin];
      group.append(element('span', label, 'nt-origin-label' + (captioned.has(key) ? ' repeat' : '')));
      captioned.add(key);
      out.push(group);
    }
    group.append(node);
  });
  return out;
}

const REMARK_LABELS = { exam_hint: 'Exam hint: ', opinion: 'Opinion: ', announcement: 'Announcement: ', note: 'Note: ' };

function blockBody(block) {
  switch (block.type) {
    case 'idea': return appendRuns(element('p', null, 'nt-idea'), block.text);
    case 'paragraph': return appendRuns(element('p'), block.text);
    case 'remark': {
      const p = element('p');
      p.append(element('strong', REMARK_LABELS[block.kind] || ''));
      return appendRuns(p, block.text);
    }
    case 'heading': return appendRuns(element('h4'), block.text);
    case 'formula': {
      const node = element('div');
      if (block.name?.length) node.append(appendRuns(element('p', null, 'nt-formula-name'), block.name));
      node.append(mathBlock(block, block.key_result));
      if (block.conditions?.length) node.append(appendRuns(element('p', null, 'nt-conditions'), block.conditions));
      return node;
    }
    case 'bullets':
    case 'numbered': {
      const node = element('div');
      if (block.title?.length) node.append(appendRuns(element('p', null, 'nt-list-title'), block.title));
      const list = element(block.type === 'bullets' ? 'ul' : 'ol', null, block.style === 'letters' ? 'letters' : '');
      block.items.forEach(item => list.append(runsWithBoldLabel(element('li'), item)));
      node.append(list);
      return node;
    }
    case 'table': {
      const table = element('table');
      const line = (cells, tag) => {
        const tr = element('tr');
        cells.forEach(cell => tr.append(appendRuns(element(tag), cell)));
        return tr;
      };
      const head = element('thead'), body = element('tbody');
      head.append(line(block.headers, 'th'));
      block.rows.forEach(row => body.append(line(row, 'td')));
      table.append(head, body);
      const node = element('div', null, 'nt-table');
      node.append(table);
      return node;
    }
    default: return null;
  }
}

// A derivation or example is drawn step by step, because one step may be the lecture's and the next added.
function workingPieces(block) {
  const pieces = [];
  const lead = element('div');
  const title = block.title?.length ? block.title : [block.type === 'example' ? 'Example' : 'Derivation'];
  lead.append(appendRuns(element('h4'), title));
  if (block.setup?.length) lead.append(appendRuns(element('p'), block.setup));
  pieces.push({ origin: originOf(block), node: lead });
  block.steps.forEach((step, i) => {
    const node = element('div', null, 'nt-step');
    if (step.why?.length) node.append(appendRuns(element('p'), step.why));
    if (step.latex) node.append(mathBlock(step, block.key_result && i === block.steps.length - 1));
    // Speech breaks a step's words up, so many a sound step matches no quote: it goes with the added ones, and Show sources says why.
    const heard = originOf(step) !== 'unmatched';
    if (!heard) node.append(element('small', ORIGIN_LABELS.unmatched, 'nt-check'));
    pieces.push({ origin: heard ? originOf(step) : 'standard', node });
  });
  return pieces;
}

function topicPieces(blocks, id, origin) {
  const pieces = [];
  blocks.forEach((block, i) => {
    let mine;
    if (block.steps) mine = workingPieces(block);
    else {
      const body = blockBody(block);
      if (!body) return;
      const node = element('div', null, 'nt-block');
      node.append(body);
      mine = [{ origin: originOf(block), node }];
    }
    mine.forEach(p => {
      p.node.classList.add('nt-block');
      if (p.origin === 'photo' && block.photo_sources) p.photoSources = block.photo_sources;
    });
    // Attach timed transcript quotes only to a non-photo piece so a photo step never gets a lecture time.
    const timedTarget = [...mine].reverse().find(p => p.origin !== 'photo');
    const photoTarget = mine.find(p => p.origin === 'photo') || mine[mine.length - 1];
    if (timedTarget) {
      const sameTarget = timedTarget === photoTarget;
      attachSources(
        timedTarget.node,
        block.sources,
        `notes-src-${id}-${i}`,
        origin,
        block.checks,
        sameTarget ? block.photo_sources : [],
      );
      if (!sameTarget && block.photo_sources?.length) {
        attachSources(photoTarget.node, [], `notes-psrc-${id}-${i}`, origin, [], block.photo_sources);
      }
    } else if (block.photo_sources?.length || block.checks?.length) {
      attachSources(mine[mine.length - 1].node, [], `notes-src-${id}-${i}`, origin, block.checks, block.photo_sources);
    }
    pieces.push(...mine);
  });
  return pieces;
}

function appendReconstructions(secEl, sec) {
  (Array.isArray(sec.reconstructions) ? sec.reconstructions : []).forEach(rec => {
    if (!rec.allowed || !Array.isArray(rec.steps) || !rec.steps.length) {
      secEl.append(element('small', 'An AI reconstruction of a skipped step was left out by the checks.', 'nt-check'));
      return;
    }
    const key = `${chapter ? chapter.id : 0}:${rec.id}`;
    const isHidden = hiddenReconstructions.has(key);
    const card = element('aside', null, 'nt-origin reconstruction');
    card.setAttribute('aria-label', rec.label || 'AI reconstruction · not spoken');
    const head = element('div', null, 'nt-rec-head');
    head.append(element('span', `${rec.label || 'AI reconstruction · not spoken'} · structure checked, maths not verified`, 'nt-origin-label'));
    const toggle = element('button', isHidden ? 'Show reconstruction' : 'Hide reconstruction', 'nt-link');
    toggle.type = 'button';
    toggle.setAttribute('aria-expanded', String(!isHidden));
    toggle.onclick = () => {
      if (hiddenReconstructions.has(key)) hiddenReconstructions.delete(key);
      else hiddenReconstructions.add(key);
      renderStudyNotes();
    };
    head.append(toggle);
    card.append(head);
    if (!isHidden) {
      const ki = rec.known_inputs || {};
      if (ki.start?.expression) card.append(element('p', `From: ${ki.start.expression}`));
      const list = element('ol');
      rec.steps.forEach(st => list.append(element('li', st.expression)));
      card.append(list);
      if (ki.end?.expression) card.append(element('p', `To: ${ki.end.expression}`));
    }
    secEl.append(card);
  });
}

// Ids of the related topics, which the model added and the lecture never taught. Only they say what needs them.
function relatedIds(topics) {
  return new Set((topics || []).filter(t => t.needed_for).map(t => t.id));
}

// ---------------------------------------------------------------------------------------------------------------
// Every saved release of the notes becomes one shape here, so old notes open in the current look.
// ---------------------------------------------------------------------------------------------------------------

function viewV3(doc) {
  return {
    ...doc,
    topics: doc.topics.map(t => ({
      ...t,
      neededBy: t.needed_for?.map(id => doc.topics.find(other => other.id === id)),
      blocks: [
        ...(t.idea ? [{ type: 'idea', ...t.idea }] : []),
        ...(t.main_formula ? [t.main_formula] : []),
        ...t.meaning,
        ...t.working,
        ...(t.principle ? [
          { type: 'heading', text: ['Principle: ', ...t.principle.name], origin: t.principle.origin, matched: t.principle.matched },
          { type: 'paragraph', text: t.principle.why, origin: t.principle.origin, matched: t.principle.matched, sources: t.principle.sources, photo_sources: t.principle.photo_sources },
        ] : []),
        ...t.remarks,
      ],
    })),
    formulas: doc.formula_sheet,
    checks: [...doc.withheld.map(w => `Left out (${w.what}): ${w.text}. Reason: ${w.reason}.`), ...doc.shortfalls],
  };
}

function blocksV2(block) {
  const base = {
    origin: ['gap', 'unclear'].includes(block.kind) ? 'uncertain' : 'lecture',
    matched: block.type === 'subheading' || block.verified !== false,
    sources: block.sources,
    checks: block.issues,
  };
  const formula = (math, name, conditions) => ({ ...base, type: 'formula', ...readMath(math), matched: base.matched, name, conditions, key_result: Boolean(math.boxed) });
  switch (block.type) {
    case 'main_idea': return [{ ...base, type: 'idea', text: block.text }];
    case 'note': return [base.origin === 'uncertain' ? { ...base, type: 'paragraph', text: block.text } : { ...base, type: 'remark', kind: 'note', text: block.text }];
    case 'subheading': return [{ ...base, type: 'heading', text: [block.label ? `${block.label}: ` : '', ...block.text] }];
    case 'formula': return (block.lines || []).map((line, i, all) => ({
      ...formula(line, null, i === all.length - 1 ? block.caption : null),
      sources: i === all.length - 1 ? block.sources : [],
    }));
    case 'cards': return (block.cards || []).flatMap((card, i, all) => {
      const own = i === all.length - 1 ? base : { ...base, sources: [], checks: [] };
      return card.math ? [{ ...formula(card.math, [card.title], card.text), ...own }] : [{ ...own, type: 'paragraph', text: [`${card.title}: `, ...(card.text || [])] }];
    });
    default: return [{ ...block, ...base }];
  }
}

function viewV2(doc) {
  const section = sec => ({
    ...sec,
    blocks: [
      ...(sec.blocks || []).flatMap(blocksV2),
      ...((sec.revise || []).length ? [{ type: 'bullets', title: ['Concepts to revise'], items: sec.revise, origin: 'lecture' }] : []),
    ],
  });
  const nodes = ((doc.map || {}).levels || []).flatMap((level, row) => level.cards.map((card, i) => ({
    id: `${row}-${i}`, title: card.title, subtitle: card.subtitle, topic_id: card.topic_id, level: row, central: Boolean(card.math?.boxed), ...readMath(card.math),
  })));
  return {
    ...doc,
    main_topic: doc.main_topic ? [doc.main_topic] : [],
    overview: doc.overview ? [doc.overview] : [],
    topics: [...(doc.topics || []), ...(doc.highlights || [])].map(section),
    map: { nodes, links: [] },
    formulas: (doc.formula_sheet || []).map(f => ({ ...f, name: [f.label], conditions: f.conditions ? [f.conditions] : [], topic_id: f.section_id, origin: 'lecture', ...readMath(f.math) })),
    learning_checklist: (doc.learning_checklist || []).map(c => ({ ...c, text: [c.text], topic_id: c.section_id })),
    checks: (doc.withheld || []).map(w => `Left out (${w.what}): ${w.text}. Reason: ${w.reason}.`),
  };
}

function viewV1(doc) {
  const blocks = item => {
    if (item.withheld) return [];
    const base = {
      origin: ['gap', 'unclear', 'conflict'].includes(item.kind) ? 'uncertain' : 'lecture',
      sources: item.sources,
      checks: item.issues,
    };
    const out = [];
    if (item.text) out.push({ ...base, type: 'paragraph', text: [item.text] });
    const { transcript_reading: text, audio_reading: heard } = item.conflict || {};
    if (text || heard) out.push({ ...base, type: 'bullets', items: [[`Transcript: ${text || 'nothing'}`], [`Audio: ${heard || 'nothing'}`]] });
    const math = readMath(item.math);
    if (math) out.push({ ...base, type: 'formula', ...math, key_result: Boolean(item.math.boxed) });
    out.slice(0, -1).forEach(b => { b.sources = []; b.checks = []; });
    return out;
  };
  const sections = doc.sections || [];
  const titleOf = id => sections.find(s => s.id === id)?.title || id;
  return {
    ...doc,
    main_topic: [],
    overview: [],
    topics: sections.map(sec => ({
      ...sec,
      range: spansRange((sec.items || []).flatMap(it => it.sources || [])),
      blocks: [...(sec.summary ? [{ type: 'idea', text: [sec.summary], origin: 'lecture' }] : []), ...(sec.items || []).flatMap(blocks)],
    })),
    map: { nodes: [], links: [] },
    connections: (doc.concept_relations || []).map(r => `${titleOf(r.from)} → ${titleOf(r.to)}${r.note ? `: ${r.note}` : ''}`),
    formulas: (doc.formula_sheet || []).filter(f => f.math).map(f => ({ ...f, name: [f.label], conditions: f.conditions ? [f.conditions] : [], topic_id: f.section_id, origin: 'lecture', ...readMath(f.math) })),
    learning_checklist: (doc.learning_checklist || []).map(c => ({ ...c, text: [c.text], topic_id: c.section_id })),
    checks: sections.flatMap(s => s.items || []).filter(it => it.withheld).map(() => 'Left out: a note whose source could not be matched to this lecture.'),
  };
}

const notesView = doc => (doc.version === 3 ? viewV3 : doc.version === 2 ? viewV2 : viewV1)(doc);

function topicLink(topicId, label) {
  const btn = element('button', label, 'nt-link');
  btn.type = 'button';
  btn.onclick = e => {
    e.preventDefault();
    openNotesSection(topicId);
  };
  return btn;
}

const SVG_NS = 'http://www.w3.org/2000/svg';

// Lines run from the idea needed first to the one that depends on it. Drawn from where the text landed, so they are redrawn when it moves.
function drawMapLinks(canvas, links) {
  const svg = canvas.querySelector('svg');
  const area = canvas.getBoundingClientRect();
  svg.setAttribute('viewBox', `0 0 ${area.width || 1} ${area.height || 1}`);
  const boxes = new Map([...canvas.querySelectorAll('[data-node]')].map(cell => {
    const r = cell.getBoundingClientRect();
    return [cell.dataset.node, { left: r.left - area.left, right: r.right - area.left, top: r.top - area.top, bottom: r.bottom - area.top }];
  }));
  // A row that wraps is several lines of boxes; each is an obstacle for links passing it.
  const lines = [];
  [...boxes.values()].sort((a, b) => a.top - b.top).forEach(cell => {
    const line = lines.at(-1);
    if (line && cell.top < line.bottom) {
      line.cells.push(cell);
      line.bottom = Math.max(line.bottom, cell.bottom);
    } else lines.push({ top: cell.top, bottom: cell.bottom, cells: [cell] });
  });
  // The free spot on a line nearest to where the link would have crossed it.
  const passage = (line, x) => {
    const cells = [...line.cells].sort((a, b) => a.left - b.left);
    const edges = [0, ...cells.flatMap(c => [c.left, c.right]), area.width];
    let best = x, distance = Infinity;
    for (let i = 0; i < edges.length; i += 2) {
      const pad = Math.min(8, (edges[i + 1] - edges[i]) / 2);
      if (pad < 3) continue;
      const spot = Math.min(Math.max(x, edges[i] + pad), edges[i + 1] - pad);
      if (Math.abs(spot - x) < distance) [best, distance] = [spot, Math.abs(spot - x)];
    }
    return best;
  };
  const middle = cell => (cell.left + cell.right) / 2;
  svg.replaceChildren(...links.map(link => {
    const from = boxes.get(link.from), to = boxes.get(link.to);
    let x = middle(from), y = from.bottom + 2;
    const start = { x, y }, end = { x: middle(to), y: to.top - 4 };
    let d = `M${x} ${y}`;
    const curve = (nx, ny) => {
      const bend = (ny - y) / 2;
      d += `C${x} ${y + bend} ${nx} ${ny - bend} ${nx} ${ny}`;
      [x, y] = [nx, ny];
    };
    lines.filter(line => line.top >= from.bottom && line.bottom <= to.top).forEach(line => {
      const straight = start.x + (end.x - start.x) * ((line.top + line.bottom) / 2 - start.y) / (end.y - start.y);
      curve(passage(line, straight), line.top - 4);
      y = line.bottom + 4;
      d += `V${y}`;
    });
    curve(end.x, end.y);
    const path = document.createElementNS(SVG_NS, 'path');
    path.setAttribute('d', `${d}m-4 -6l4 6l4 -6`);
    return path;
  }));
}

function renderNotesMap(view) {
  const { nodes, links } = view.map;
  const wrap = element('div', null, 'nt-map');
  const added = relatedIds(view.topics);
  if (nodes.length) {
    const canvas = element('div', null, 'nt-map-canvas' + (links.length ? '' : ' unlinked'));
    const svg = document.createElementNS(SVG_NS, 'svg');
    svg.setAttribute('aria-hidden', 'true');
    canvas.append(svg);
    const depth = Math.max(...nodes.map(n => n.level));
    for (let row = 0; row <= depth; row++) {
      const line = element('div', null, 'nt-map-row');
      nodes.filter(n => n.level === row).forEach(node => {
        const cell = element(node.topic_id ? 'button' : 'div', null, 'nt-map-node' + (node.central ? ' key-result' : ''));
        if (node.topic_id) {
          cell.type = 'button';
          cell.onclick = () => openNotesSection(node.topic_id);
        }
        cell.dataset.node = node.id;
        const name = appendTitle(element('strong'), node);
        if (added.has(node.topic_id)) name.append(element('span', ' (added)', 'nt-muted'));
        cell.append(name);
        if (node.subtitle) cell.append(element('span', node.subtitle, 'nt-map-sub'));
        if (node.latex) cell.append(drawMath(node.latex, node));
        line.append(cell);
      });
      canvas.append(line);
      if (!links.length && row < depth) canvas.append(element('div', '↓', 'nt-map-arrow'));
    }
    wrap.append(canvas);
    if (links.length) new ResizeObserver(() => drawMapLinks(canvas, links)).observe(canvas);
  }
  const nodeOf = id => nodes.find(n => n.id === id);
  const reasons = links.filter(l => l.why.length).map(l => {
    const lead = appendTitle(element('strong'), nodeOf(l.from));
    lead.append(' → ');
    appendTitle(lead, nodeOf(l.to)).append(': ');
    return [lead, l.why];
  });
  const older = (view.connections || []).map(text => [null, [text]]);
  if (reasons.length || older.length) {
    wrap.append(element('h3', 'How the ideas connect'));
    const list = element('ul');
    [...reasons, ...older].forEach(([lead, runs]) => {
      const li = element('li');
      if (lead) li.append(lead);
      list.append(appendRuns(li, runs));
    });
    wrap.append(list);
  }
  return wrap;
}

function renderTopic(topic) {
  const el = element('section', null, 'nt-topic' + (activeSectionId === topic.id ? ' active' : ''));
  el.id = `notes-sec-${topic.id}`;
  el.dataset.sectionId = topic.id;
  const origin = { fromMode: 'notes', sectionId: topic.id, title: topic.title };
  const head = element('div', null, 'nt-topic-head');
  const h = appendTitle(element('h3'), topic);
  h.tabIndex = -1;
  head.append(h);
  if (topic.range) head.append(rangeButton(topic.range, `notes-when-${topic.id}`, origin));
  el.append(head);
  if (topic.neededBy) {
    const line = element('p', 'Needed for: ', 'nt-conditions');
    topic.neededBy.forEach((other, i) => {
      if (i) line.append(', ');
      appendTitle(line, other);
    });
    el.append(line);
  }
  el.append(...groupByOrigin(topicPieces(topic.blocks, topic.id, origin)));
  appendReconstructions(el, topic);
  return el;
}

function renderRevision(view) {
  const out = [];
  if (view.formulas.length) {
    const sec = element('section', null, 'nt-section');
    sec.id = 'notes-formula-sheet';
    sec.append(element('h2', 'Formula sheet'));
    view.formulas.forEach((f, i) => {
      const row = element('div', null, 'nt-sheet-row nt-block');
      const name = appendRuns(element('p'), f.name);
      if (f.origin === 'standard') name.append(element('span', ' (added)', 'nt-muted'));
      row.append(name, mathBlock(f, false));
      if (f.conditions.length) row.append(appendRuns(element('p', null, 'nt-conditions'), f.conditions));
      if (f.topic_id) row.append(topicLink(f.topic_id, 'Go to topic'));
      sec.append(attachSources(row, f.sources, `notes-fsrc-${i}`, { fromMode: 'notes', sectionId: f.topic_id, title: 'Formula sheet' }));
    });
    out.push(sec);
  }
  if (view.learning_checklist.length) {
    const sec = element('section', null, 'nt-section');
    sec.id = 'notes-checklist';
    sec.append(element('h2', 'Learning checklist'));
    const ticks = currentNotes.checklist_state || {};
    view.learning_checklist.forEach(ch => {
      const row = element('div', null, 'nt-check-row');
      const label = element('label');
      const box = element('input');
      box.type = 'checkbox';
      box.checked = Boolean(ticks[ch.id]);
      box.onchange = () => send({ action: 'toggle_checklist', lecture: chapter.id, item_id: ch.id, checked: box.checked });
      label.append(box, appendRuns(element('span'), ch.text));
      row.append(label);
      if (ch.topic_id) row.append(topicLink(ch.topic_id, 'Go to topic'));
      sec.append(row);
    });
    out.push(sec);
  }
  return out;
}

function renderNotesDocument(doc) {
  const view = notesView(doc);
  const out = [];
  const head = element('div', null, 'nt-head');
  if (doc.title && doc.title !== chapter?.title) head.append(element('h2', doc.title));
  if (!view.overview.length && view.main_topic.length) head.append(appendRuns(element('p', null, 'nt-idea'), view.main_topic));
  if (view.overview.length) head.append(appendRuns(element('p'), view.overview));
  if (head.childNodes.length) out.push(head);

  if (view.timeline?.length) {
    const sec = element('section', null, 'nt-section');
    sec.id = 'notes-timeline';
    sec.append(element('h2', 'Timeline of the lecture'));
    const list = element('ol', null, 'nt-timeline');
    view.timeline.forEach(row => {
      const li = element('li');
      li.append(element('span', rangeLabel(row.range), 'nt-when'), appendTitle(element('strong'), row));
      if (row.points?.length) {
        const ul = element('ul');
        row.points.forEach(p => ul.append(appendRuns(element('li'), p)));
        li.append(ul);
      }
      list.append(li);
    });
    sec.append(list);
    out.push(sec);
  }
  if (view.map.nodes.length || view.connections?.length) {
    const sec = element('section', null, 'nt-section');
    sec.id = 'notes-map';
    sec.append(element('h2', 'Concept map'), renderNotesMap(view));
    out.push(sec);
  }
  const topics = element('section', null, 'nt-section');
  topics.append(element('h2', 'Topics'), ...view.topics.map(renderTopic));
  out.push(topics, ...renderRevision(view));

  if (doc.source_note) out.push(element('p', doc.source_note, 'nt-about'));
  const gaps = (doc.timeline_gaps || []).map(rangeLabel).filter(label => label !== 'Untimed');
  const checks = [...view.checks, ...(gaps.length ? [`Not covered by any topic: ${gaps.join(', ')}.`] : [])];
  if (checks.length) {
    const box = element('section', null, 'nt-section nt-checks');
    box.append(element('h2', 'What the checks found'));
    const list = element('ul');
    checks.forEach(text => list.append(element('li', text)));
    box.append(list);
    out.push(box);
  }
  return out;
}

const PROVIDER_NAMES = { claude_code: 'Claude Code', codex: 'Codex', chatgpt_plan: 'ChatGPT plan', claude_api: 'Claude API key' };

function renderStudyNotes() {
  const container = $('#study-notes');
  if (!currentNotes || !currentNotes.document) {
    const empty = element('div', null, 'notes-empty');
    empty.append(element('h3', 'No study notes yet for this lecture'));
    empty.append(element('p', 'Create structured study notes from transcript text and, with Claude Code or Codex, the lecture’s note photos (no audio is sent), or open Transcript to read the original passages. Analysis never starts automatically on import.'));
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
  const banner = element('div', null, 'notes-banner');
  const left = element('span', `${doc.label || 'Audio + transcript'} · v${currentNotes.version} · ${PROVIDER_NAMES[currentNotes.provider] || currentNotes.provider}`);
  if (isPartial) left.append(element('span', ` · covers ${Math.round(cov.covered_seconds || 0)} of ${Math.round(cov.allowed_seconds || 0)} seconds`, 'warn-text'));
  const right = element('div', null, 'notes-banner-actions');
  const regen = element('button', 'Update notes');
  regen.type = 'button';
  regen.onclick = openNotesConsentDialog;
  right.append(sourcesToggle(), regen);
  banner.append(left, right);
  container.replaceChildren(banner, ...renderNotesDocument(doc));
  applySourcesMode();
}

function legacyMapButton() {
  const btn = element('button', 'Plain map…');
  btn.type = 'button';
  btn.id = 'open-legacy-map';
  btn.onclick = openLegacyMapDialog;
  return btn;
}

// What a saved explanation step is, once its internal labels are set aside.
function stepBlock(step) {
  return {
    origin: ['gap', 'unclear'].includes(step.kind) ? 'uncertain' : 'lecture',
    matched: !step.withheld,
    sources: step.sources,
    checks: step.issues,
  };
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
  const banner = element('div', null, 'notes-banner');
  const actions = element('div', null, 'notes-banner-actions');
  actions.append(sourcesToggle(), legacyMapButton());
  const who = currentMap.provider === 'offline' ? 'Excerpts from the lecture' : `Paraphrased from the lecture by ${currentMap.model}`;
  banner.append(element('span', hasSteps ? who : `${who} · for worked steps, run the plain map`), actions);

  const topics = currentMap.nodes.map((node, cIdx) => {
    const sec = element('section', null, 'nt-topic' + (activeConceptIndex === cIdx ? ' active' : ''));
    sec.id = `exp-concept-${cIdx}`;
    sec.dataset.conceptIndex = String(cIdx);
    const origin = { fromMode: 'explanation', conceptIndex: cIdx, title: node.title };
    const head = element('div', null, 'nt-topic-head');
    const h3 = appendTitle(element('h3'), node);
    h3.tabIndex = -1;
    head.append(h3);
    const steps = Array.isArray(node.steps) ? node.steps : [];
    const range = spansRange([...(node.spans || []), ...steps.flatMap(s => s.sources || [])]);
    if (range) head.append(rangeButton(range, `exp-when-${cIdx}`, origin));
    sec.append(head);

    const blocks = [];
    if (steps.length) {
      steps.forEach(step => {
        const base = stepBlock(step);
        if (step.withheld) {
          blocks.push({ ...base, type: 'paragraph', text: ['One step is left out here: its source could not be matched to this lecture.'] });
          return;
        }
        const math = readMath(step.math);
        if (step.text) blocks.push({ ...base, type: 'paragraph', text: [step.text], ...(math ? { sources: [], checks: [] } : {}) });
        if (math) blocks.push({ ...base, type: 'formula', ...math, matched: base.matched, key_result: step.kind === 'result' || Boolean(step.math.boxed) });
      });
    } else if (node.summary) {
      const isPhoto = node.origin === 'photo';
      blocks.push({
        type: 'paragraph',
        text: node.summary_runs || [node.summary],
        origin: node.origin || 'lecture',
        matched: isPhoto ? false : node.verified,
        sources: isPhoto ? [] : node.spans,
        photo_sources: node.photo_sources,
        checks: node.issues,
      });
    }
    (node.qualifications || []).filter(q => q.verified).forEach(q => {
      blocks.push({ type: 'remark', kind: 'note', text: [`the lecture qualifies this later: “${q.quote}”`], origin: 'lecture', sources: [q] });
    });
    (node.gaps || []).filter(g => g.verified !== false && g.note).forEach(g => blocks.push({ type: 'paragraph', text: [g.note], origin: 'uncertain' }));
    sec.append(...groupByOrigin(topicPieces(blocks, `exp-${cIdx}`, origin)));
    return sec;
  });
  container.replaceChildren(banner, ...topics);
  applySourcesMode();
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

// The side map beside notes that carry dependencies: each idea and what it needs first.
function renderDependencyList(map) {
  return [...map.nodes].sort((a, b) => a.level - b.level).map(node => {
    const item = element('div', null, 'map-node');
    const title = appendTitle(element(node.topic_id ? 'button' : 'strong', null, node.topic_id ? 'nt-link' : ''), node);
    if (node.topic_id) {
      title.type = 'button';
      title.onclick = () => openNotesSection(node.topic_id);
    }
    item.append(title);
    if (node.latex) item.append(drawMath(node.latex, node));
    const needs = map.links.filter(l => l.to === node.id).map(l => map.nodes.find(n => n.id === l.from));
    if (needs.length) {
      const line = element('small', 'Needs: ');
      needs.forEach((need, i) => {
        if (i) line.append(', ');
        appendTitle(line, need);
      });
      item.append(line);
    }
    return item;
  });
}

function renderConceptMap() {
  const container = $('#concept-map');
  if (!currentMap || !currentMap.nodes?.length) {
    container.replaceChildren(
      element('p', 'No concept map yet for this lecture. Use Map to review outgoing text and map with your chosen provider.', 'empty-note')
    );
    return;
  }
  const doc = currentNotes?.document;
  // A plain map made after the notes is the newer one, so it is shown instead.
  if (doc?.version === 3 && currentNotes.consent_sha256 === currentMap.consent_sha256) {
    // The side map stays the lecture's own topics.
    const added = relatedIds(doc.topics);
    const nodes = doc.map.nodes.filter(n => !added.has(n.topic_id));
    const kept = new Set(nodes.map(n => n.id));
    const links = doc.map.links.filter(l => kept.has(l.from) && kept.has(l.to));
    container.replaceChildren(...renderDependencyList({ nodes, links }));
    return;
  }
  const topics = doc ? [...(doc.topics || doc.sections || [])] : [];
  container.replaceChildren(...currentMap.nodes.map((node, idx) => {
    const card = element('div', null, 'map-node');
    card.append(appendTitle(element('strong'), node));
    if (node.summary) card.append(appendRuns(element('p'), node.summary_runs || [node.summary]));
    if (!node.verified) card.append(element('small', ORIGIN_LABELS.unmatched));
    const links = element('div', null, 'map-node-links');
    const topic = topics.find(t => t.title.toLowerCase() === String(node.title || '').toLowerCase());
    if (topic) links.append(topicLink(topic.id, 'Open in notes'));
    const isReading = readerMode === 'explanation' && activeConceptIndex === idx;
    const readBtn = element('button', isReading ? 'Reading explanation' : 'Read explanation', 'nt-link map-read-btn' + (isReading ? ' active' : ''));
    readBtn.type = 'button';
    readBtn.dataset.conceptIndex = String(idx);
    readBtn.onclick = () => openExplanationForConcept(idx);
    links.append(readBtn);
    const range = spansRange(node.spans);
    if (range) {
      const when = element('button', rangeLabel(range), 'nt-when');
      when.type = 'button';
      when.setAttribute('aria-label', `Open the transcript at ${rangeLabel(range)}`);
      when.onclick = () => jump(rows.find(r => r.id === range.start_passage_id), range.start);
      links.append(when);
    }
    card.append(links);
    return card;
  }));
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
    'Try other words or clear the search.';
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
  reportReading();
}

// The host keeps this for the next launch: browser storage does not outlive this launch's origin.
let reported = '';
function reportReading() {
  if (!chapter) return;
  // A seek still waiting for the recording is where the reader is, not the player's 0.
  const position = Math.floor(pendingSeek ?? audio.currentTime);
  if (reported === `${chapter.id}:${position}`) return;
  reported = `${chapter.id}:${position}`;
  send({ action: 'last_read', lecture: chapter.id, position });
}

const passageAt = seconds => rows.findLast(row => row.start <= seconds) || rows[0];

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
  if (audio.hasAttribute('src')) notice('Unable to play local audio. Check the recording and GStreamer audio support.', true);
};
audio.ontimeupdate = () => {
  if (!chapter?.seconds || audio.seeking || pendingSeek != null) return;
  meter(audio.currentTime);
  const p = passageAt(audio.currentTime);
  if (p !== active) highlight(p);
  reportReading();
};
$('#play').onclick = () => {
  if (audio.paused) audio.play().catch(() => notice('Playback could not start. Check your audio output.', true));
  else audio.pause();
};
seek.oninput = () => seekTo(seek.valueAsNumber);
function skip(seconds) {
  const from = pendingSeek ?? audio.currentTime;
  seekTo(Math.max(0, Math.min(from + seconds, chapter.seconds)));
}
$('#back').onclick = () => skip(-10);
$('#forward').onclick = () => skip(10);
// load() resets playbackRate to defaultPlaybackRate, so both are set for the speed to outlast a lecture change.
$('#speed').onchange = event => { audio.defaultPlaybackRate = audio.playbackRate = Number(event.target.value); };

// WebKitGTK leaves a clicked control focused. Space should then still play; a control reached with Tab keeps
// its own Space.
let tabbed = false;
document.addEventListener('pointerdown', () => { tabbed = false; }, true);
document.addEventListener('keydown', event => {
  if (event.key === 'Tab') tabbed = true;
  if (event.key !== ' ' || event.ctrlKey || event.altKey || event.metaKey || event.shiftKey) return;
  if ($('#player').hidden || document.querySelector('dialog[open]')) return;
  const target = event.target;
  if (target.matches('textarea, input:not([type=range], [type=checkbox])')) return;
  if (tabbed && target.matches('button, summary, a, select, input[type=checkbox]')) return;
  event.preventDefault();
  if (!event.repeat) $('#play').click();
});
search.oninput = () => filter().catch(showError);
for (const button of document.querySelectorAll('[aria-controls]')) {
  button.onclick = () => {
    const name = button.getAttribute('aria-controls');
    const open = !document.getElementById(name).classList.toggle('collapsed');
    button.setAttribute('aria-expanded', open);
    button.title = `${open ? 'Hide' : 'Show'} ${name}`;
    button.setAttribute('aria-label', button.title);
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

const NOTES_PROVIDERS = ['claude_code', 'chatgpt_plan', 'codex', 'claude_api'];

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
function capValue(selector) {
  const acct = selectedAccount();
  if (!acct || acct.provider !== 'claude_api') return '';
  const input = $(selector);
  const n = input.valueAsNumber;
  return input.validity.valid && Number.isFinite(n) && n > 0 ? String(n) : '0';
}

const PHOTO_PROVIDERS = ['claude_code', 'codex'];
const NOTES_DESTINATIONS = {
  claude_code: ['Anthropic', 'through Claude Code'],
  claude_api: ['Anthropic', 'with your Claude API key'],
  codex: ['OpenAI', 'through Codex'],
  chatgpt_plan: ['OpenAI', 'through your ChatGPT plan'],
};

// Every photo in the lecture goes with the notes, wherever the account can take photos.
function selectedNotesPhotoIds(acct = selectedAccount()) {
  if (!acct || !PHOTO_PROVIDERS.includes(acct.provider)) return [];
  return currentPhotos.map(p => p.id);
}

// The recipient line and the button take their photo count from the loaded preview, never from the strip.
function updateNotesFooter() {
  const running = activeNotesRequest != null;
  const ready = Boolean(notesBinding && notesPreview && notesBinding.lecture === chapter?.id && !running);
  const kept = Boolean(notesPreview?.first_reply_kept);
  const sent = kept ? 0 : (notesPreview?.photos?.length || 0);
  const verb = currentNotes ? 'Update' : 'Create';
  const approve = $('#approve-notes');
  approve.disabled = !ready;
  approve.hidden = !notesBinding && !running;
  approve.textContent = running ? 'Writing notes' : `${verb} notes${sent ? ` with ${sent} ${sent === 1 ? 'photo' : 'photos'}` : ''}`;
  $('#notes-title').textContent = `${verb} study notes`;
  $('#cancel-notes-consent').textContent = running ? 'Close' : 'Cancel';
  $('#cancel-notes-run').hidden = !running;
  $('#notes-progress-bar').hidden = !running;
  $('#notes-add-images').disabled = running;
  $('#include-reconstruction').disabled = running;
  $('#notes-terms').hidden = !notesBinding || running;
  $('#notes-replace-warning').hidden = !currentNotes;
  const dest = $('#notes-dest');
  dest.hidden = running;
  if (!notesBinding) {
    dest.textContent = 'Choose an AI account to write the notes.';
    return;
  }
  const [company, through] = NOTES_DESTINATIONS[notesBinding.provider];
  // With no preview (loading, or refused) there is no count to promise, only where the notes would go.
  const what = !notesPreview ? 'Notes would go to'
    : kept ? 'Sends only request 2 to'
    : sent ? `Sends the transcript and ${sent === 1 ? '1 photo' : `all ${sent} photos`} to`
    : 'Sends the transcript only, no photos, to';
  dest.replaceChildren(`${what} `, element('strong', company), ` ${through}.`);
}

let notesPickerKey = '';

// Adding only saves to the lecture, so every account gets it, including those that cannot send photos.
function renderNotesPhotoPicker(acct) {
  const picks = $('#notes-photo-picks');
  const addBtn = $('#notes-add-images');
  const note = $('#notes-photo-note');
  const count = currentPhotos.length;
  const full = count >= MAX_PHOTOS_PER_LECTURE;
  const addHadFocus = document.activeElement === addBtn;
  addBtn.hidden = full;
  $('#notes-photo-count').textContent = `Note photos: ${count}${full ? ` of ${MAX_PHOTOS_PER_LECTURE}` : ''}`;
  if (!count) {
    note.textContent = 'Add photos of your notes, or continue with the transcript only.';
  } else if (!acct) {
    note.textContent = 'Photos stay with the lecture. Choose Claude Code or Codex to include them.';
  } else if (!PHOTO_PROVIDERS.includes(acct.provider)) {
    note.textContent = 'Not sent: this account takes transcript text only. Choose Claude Code or Codex to include photos.';
  } else {
    note.textContent = `${count === 1 ? 'It is' : `All ${count} are`} included exactly as shown; hiding personal details works on text only. Select one to view or remove it.`;
  }
  const nextKey = currentPhotos.map(p => p.id).join(',');
  if (notesPickerKey === nextKey) return;
  notesPickerKey = nextKey;
  const cards = currentPhotos.map((photo, index) => {
    const viewBtn = element('button', null, 'notes-photo-view');
    viewBtn.type = 'button';
    viewBtn.id = `notes-photo-view-${photo.id}`;
    viewBtn.setAttribute('aria-label', `View photo ${index + 1} full size`);
    const img = document.createElement('img');
    img.src = `photo/${photo.id}`;
    img.alt = `Note photo ${index + 1}`;
    viewBtn.append(img, element('span', `Photo ${index + 1}`));
    viewBtn.onclick = () => openPhotoDialog(photo.id, viewBtn.id);
    return viewBtn;
  });
  picks.replaceChildren(...cards);
  // The last free slot hides the button that had focus.
  if (full && addHadFocus) picks.querySelector('button').focus();
}

// A held first reply means the same approval sends only request 2.
function showFirstReplyKept(kept) {
  const count = notesPreview?.photos?.length || 0;
  $('#notes-first-kept').hidden = !kept;
  $('#notes-two-requests').hidden = kept;
  $('#notes-first-title').textContent = kept
    ? 'Request 1: already sent, not sent again'
    : count
      ? `Request 1: instructions, transcript and ${count} ${count === 1 ? 'photo' : 'photos'}`
      : 'Request 1: instructions and transcript';
}

function requestNotesPreview() {
  if (!chapter) return;
  const acct = selectedAccount();
  const usable = Boolean(acct && NOTES_PROVIDERS.includes(acct.provider) && !acct.retired && acct.status !== 'disconnected');
  notesPreview = null;
  $('#notes-preview-stats').textContent = '';
  $('#notes-preview-digest').textContent = '';
  $('#notes-retention').textContent = '';
  $('#notes-cost').hidden = true;
  const redactions = ['#nred-qa', '#nred-emails', '#nred-phones', '#nred-urls', '#nred-ids'].filter(id => $(id).checked).length;
  $('#notes-redaction-summary').textContent = `${redactions === 5 ? 'all 5' : `${redactions} of 5`} kinds hidden in the text`;
  $('#notes-open-accounts').hidden = usable;
  $('#notes-cap-row').hidden = !(usable && acct.provider === 'claude_api');
  $('#reconstruction-gate').hidden = !usable;
  $('#notes-exact').hidden = !usable;
  dialogFeedback('#notes-feedback', '');
  showFirstReplyKept(false);
  renderNotesPhotoPicker(usable ? acct : null);
  if (!usable) {
    notesBinding = null;
    updateNotesFooter();
    return;
  }
  $('#notes-consent-preview').textContent = 'Loading preview…';
  $('#notes-second-preview').textContent = '';
  const includeReconstruction = $('#include-reconstruction').checked;
  const photoIds = selectedNotesPhotoIds(acct);
  const reqId = ++notesPreviewRequest;
  notesBinding = {
    lecture: chapter.id,
    account_id: acct.id,
    provider: acct.provider,
    model: acct.model || '',
    acct,
    include_reconstruction: includeReconstruction,
    photo_ids: photoIds,
  };
  updateNotesFooter();
  notesPreviewMessage = {
    action: 'preview_notes_consent',
    lecture: chapter.id,
    options: notesRedactionOptions(),
    request_id: reqId,
    account_id: acct.id,
    provider: acct.provider,
    model: acct.model || '',
    include_reconstruction: includeReconstruction,
    max_cost_usd: capValue('#notes-cap'),
    photo_ids: photoIds,
  };
  send(notesPreviewMessage);
}

function openNotesConsentDialog() {
  if (!chapter || isClassChangeBusy()) return;
  notesPickerKey = '';
  $('#nred-captions').hidden = !chapter.youtube;
  $('#include-reconstruction').checked = false;
  dialogFeedback('#notes-photo-feedback', '');
  requestNotesPreview();
  notesConsentDialog.showModal();
}

$('#notes-add-images').onclick = () => {
  if (!chapter || isClassChangeBusy()) return;
  send({ action: 'add_photos', lecture: chapter.id });
};

for (const sel of ['#nred-qa', '#nred-emails', '#nred-phones', '#nred-urls', '#nred-ids', '#include-reconstruction']) {
  $(sel).onchange = requestNotesPreview;
}
$('#nred-custom').oninput = requestNotesPreview;
$('#notes-cap').oninput = requestNotesPreview;
$('#notes-open-accounts').onclick = () => {
  notesPreviewRequest++;
  notesPreview = null;
  notesBinding = null;
  notesConsentDialog.close();
  showAccountsWindow();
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
  $('#notes-progress-text').textContent = 'Starting study notes generation…';
  updateNotesFooter();
  send({
    action: 'run_study_notes',
    lecture: bound.lecture,
    account_id: bound.account_id,
    expected_provider: bound.provider,
    expected_model: bound.model,
    options: notesRedactionOptions(),
    approved_sha256: preview.sha256,
    // Pressing the button is the confirmation; the line beside it says what the person is confirming.
    sharing_confirmed: true,
    include_reconstruction: Boolean(bound.include_reconstruction),
    max_cost_usd: capValue('#notes-cap'),
    photo_ids: bound.photo_ids || [],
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

function updateApproveButton() {
  const ready = Boolean(consentBinding && consentPreview && consentBinding.lecture === chapter?.id && activeModelRequest == null);
  $('#confirm-sharing').disabled = !ready;
  $('#approve-map').disabled = !ready || !$('#confirm-sharing').checked;
}

function requestPreview() {
  if (!chapter) return;
  const acct = selectedAccount();
  consentPreview = null;
  const usable = Boolean(acct && !acct.retired && NOTES_PROVIDERS.includes(acct.provider));
  $('#map-cap-row').hidden = !(usable && acct.provider === 'claude_api');
  if (!usable) {
    consentBinding = null;
    previewRequest++;
    $('#confirm-sharing').checked = false;
    $('#confirm-sharing').disabled = true;
    $('#sharing-gate').hidden = true;
    $('#preview-stats').textContent = '';
    $('#consent-cost-retention').textContent = '';
    $('#preview-digest').textContent = '';
    $('#replace-warning').hidden = true;
    $('#consent-dest').textContent = 'Choose a ChatGPT plan or Claude in AI Accounts.';
    $('#consent-preview').textContent = 'Nothing to preview for this account.';
    dialogFeedback('#consent-feedback', '');
    updateApproveButton();
    return;
  }
  $('#confirm-sharing').checked = false;
  $('#confirm-sharing').disabled = true;
  $('#preview-stats').textContent = '';
  $('#consent-cost-retention').textContent = '';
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
  if (acct?.model) destParts.push(`model ${modelName(acct)}`);
  if (acct?.billing_note) destParts.push(acct.billing_note);
  $('#consent-dest').textContent = `Destination: ${destParts.join(' · ')}`;
  $('#sharing-gate').hidden = false;
  const includeExp = $('#include-explanations').checked;
  const replaceWarn = $('#replace-warning');
  if (currentMap && currentMap.has_explanations) {
    replaceWarn.textContent = 'This lecture already has saved explanations. Remapping will replace them only after a valid reply is saved.';
    replaceWarn.hidden = false;
  } else {
    replaceWarn.hidden = true;
    replaceWarn.textContent = '';
  }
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
    max_cost_usd: capValue('#map-cap'),
  });
}

$('#map-cap').oninput = requestPreview;
for (const sel of ['#red-qa', '#red-emails', '#red-phones', '#red-urls', '#red-ids', '#include-explanations']) {
  $(sel).onchange = requestPreview;
}
$('#red-custom').oninput = requestPreview;
$('#confirm-sharing').onchange = updateApproveButton;

function send(message) {
  window.webkit.messageHandlers.library.postMessage(JSON.stringify(message));
}

function updateStatus(text, error = false) {
  $('#update-status').textContent = text;
  $('#update-status').classList.toggle('error', error);
}

const UPDATE_ANSWERS = {
  newer: latest => `Version ${latest} is available.`,
  current: latest => `Up to date. ${latest} is the latest release.`,
  ahead: latest => `This copy is newer than ${latest}, the latest release.`,
  offline: () => 'Could not reach GitHub. Check your internet connection and try again.',
  unavailable: () => 'GitHub could not name the latest release. Try again later.',
};

$('#check-updates').onclick = () => {
  $('#check-updates').disabled = true;
  $('#view-release').hidden = true;
  updateStatus('Checking GitHub…');
  send({ action: 'check_updates' });
};
$('#view-release').onclick = () => send({ action: 'open_release' });
fetch('version').then(response => response.json()).then(version => {
  $('#version-label').textContent = `Version ${version}`;
});

$('#notice-dismiss').onclick = () => notice('');
$('#notice-cancel').onclick = () => {
  notice('Cancelling…', false, true);
  $('#notice-cancel').hidden = true;
  send({ action: 'cancel_map' });
};
$('#cancel-import').onclick = () => {
  importNotice('Cancelling import…', false);
  send({ action: 'cancel_import' });
};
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

// The dialog keeps what was typed until a lecture is added or Cancel is pressed.
const youtubeForm = $('#youtube-form');
const youtubeFields = youtubeForm.elements;
let youtubeRequest = 0;

function youtubeStatus(text) {
  $('#youtube-found').textContent = text;
}

function showYoutubeSource() {
  for (const part of youtubeForm.querySelectorAll('[data-source]')) {
    part.hidden = part.dataset.source !== youtubeFields.source.value;
  }
  youtubeFields.text.required = youtubeFields.source.value === 'paste';
  $('#youtube-permitted').required = youtubeFields.source.value === 'ytdlp';
}

function resetYoutube() {
  youtubeRequest++;
  youtubeForm.reset();
  $('#youtube-filename').textContent = 'No file chosen';
  youtubeStatus('Look up fills in the title from YouTube.');
  dialogFeedback('#youtube-feedback', '');
  showYoutubeSource();
}

function openYoutube() {
  if (isClassChangeBusy() || importBusy) return;
  if (!youtubeFields.link.value) {
    resetYoutube();
    youtubeFields.course.value = (!chapter || chapter.sample) ? '' : chapter.course;
    youtubeFields.day.value = new Date().toLocaleDateString('en-CA');
  }
  // Permission is asked for every time.
  $('#youtube-permitted').checked = false;
  send({ action: 'youtube_open' });
  $('#youtube-filename').textContent = 'No file chosen';
  youtubeDialog.showModal();
}

$('#open-youtube').onclick = openYoutube;
$('#youtube-cancel').onclick = () => {
  youtubeDialog.close();
  resetYoutube();
};
youtubeDialog.addEventListener('cancel', resetYoutube);
youtubeFields.link.oninput = () => {
  youtubeRequest++;
  youtubeStatus('Look up fills in the title from YouTube.');
  dialogFeedback('#youtube-feedback', '');
};
$('#youtube-lookup').onclick = () => {
  dialogFeedback('#youtube-feedback', '');
  youtubeStatus('Asking YouTube…');
  send({ action: 'youtube_lookup', link: youtubeFields.link.value, request_id: ++youtubeRequest });
};
for (const radio of youtubeForm.querySelectorAll('[name="source"]')) radio.onchange = showYoutubeSource;
$('#youtube-choose').onclick = () => send({ action: 'youtube_file' });
youtubeForm.onsubmit = event => {
  event.preventDefault();
  dialogFeedback('#youtube-feedback', '');
  send({
    action: 'youtube_add',
    link: youtubeFields.link.value,
    course: youtubeFields.course.value,
    title: youtubeFields.title.value,
    day: youtubeFields.day.value,
    source: youtubeFields.source.value,
    text: youtubeFields.source.value === 'paste' ? youtubeFields.text.value : '',
    permitted: $('#youtube-permitted').checked,
  });
};

function receiveYoutube({ event, value, name, request_id }) {
  if (event === 'youtube_found' || event === 'youtube_lookup_error') {
    if (request_id !== youtubeRequest) return;
    if (event === 'youtube_found') {
      youtubeFields.title.value = value.title;
      youtubeStatus(value.channel ? `Found on YouTube · ${value.channel}` : 'Found on YouTube');
    } else {
      youtubeStatus('');
      dialogFeedback('#youtube-feedback', value, true);
    }
  } else if (event === 'youtube_file') {
    $('#youtube-filename').textContent = name;
  } else if (event === 'youtube_started') {
    youtubeDialog.close();
    importBusy = true;
    setImportButtons(true);
    notice('');
    importNotice('Adding the video… You can keep reading.');
  } else if (event === 'youtube_exists') {
    importBusy = false;
    setImportButtons(false);
    importNotice('');
    youtubeDialog.close();
    resetYoutube();
    notice('This video is already in your library.');
    if (!hasActiveHandoff()) loadLibrary(value).catch(showError);
  } else if (event === 'youtube_error') {
    importBusy = false;
    setImportButtons(false);
    importNotice('');
    if (!youtubeDialog.open && hasActiveHandoff()) {
      notice(`${value} Open YouTube link to try again.`, true);
    } else {
      if (!youtubeDialog.open) openYoutube();
      dialogFeedback('#youtube-feedback', value, true);
    }
  }
}

const SPEECH_STEPS = {
  uv: 'Downloading uv', python: 'Preparing Python 3.12', packages: 'Installing the Python packages',
  model: 'Downloading the speech model',
};
let speechRunning = false;

function showSpeechDialog({ downloads, dest, ffmpeg_missing }) {
  $('#speech-items').replaceChildren(...downloads.map(item => {
    const row = element('li');
    row.append(element('strong', `${item.name} · about ${item.size}`),
      element('small', `From ${item.host} · ${item.licence}`));
    return row;
  }));
  $('#speech-ffmpeg').hidden = !ffmpeg_missing;
  $('#speech-dest').textContent = `Installed in ${dest}. Needs 1 GB of free space.`;
  setSpeechRunning(false);
  dialogFeedback('#speech-feedback', '');
  $('#start-speech').textContent = 'Download and set up';
  speechDialog.showModal();
}

function setSpeechRunning(running) {
  speechRunning = running;
  $('#speech-progress').hidden = !running;
  $('#start-speech').hidden = running;
  $('#cancel-speech').disabled = false;
  $('#cancel-speech').textContent = running ? 'Cancel' : 'Not now';
}

function showSpeechProgress({ step, done, total, detail }) {
  if (detail) {
    $('#speech-detail').textContent = detail;
    return;
  }
  const bytes = total ? ` · ${Math.floor(done / 1e6)} of ${Math.round(total / 1e6)} MB` : '';
  const text = `${SPEECH_STEPS[step]}${bytes}`;
  if (!$('#speech-step').textContent.startsWith(SPEECH_STEPS[step])) $('#speech-detail').textContent = '';
  $('#speech-step').textContent = text;
  // A progress bar without a value draws as busy, for the steps uv does not report.
  if (total) {
    $('#speech-bar').max = total;
    $('#speech-bar').value = done;
  } else {
    $('#speech-bar').removeAttribute('value');
  }
}

$('#start-speech').onclick = () => {
  setSpeechRunning(true);
  dialogFeedback('#speech-feedback', '');
  $('#speech-step').textContent = 'Starting…';
  $('#speech-detail').textContent = '';
  $('#speech-bar').removeAttribute('value');
  send({ action: 'speech_setup' });
};

function cancelSpeech() {
  send({ action: 'cancel_speech_setup' });
  if (!speechRunning) {
    speechDialog.close();
    return;
  }
  // The dialog stays until the app confirms the processes are gone, so a second run cannot overlap.
  $('#cancel-speech').disabled = true;
  $('#speech-step').textContent = 'Cancelling…';
}
$('#cancel-speech').onclick = cancelSpeech;
speechDialog.addEventListener('cancel', event => {
  event.preventDefault();
  if (!$('#cancel-speech').disabled) cancelSpeech();
});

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

function validateCourseName(rawCourse) {
  const trimmed = rawCourse.trim();
  if (!trimmed) return { error: 'Enter a course name.' };
  if (trimmed.length > MAX_COURSE_UTF16) {
    return { error: `Course name must be ${MAX_COURSE_UTF16} characters or fewer.` };
  }
  return { course: trimmed };
}

// The dialog's fields and buttons are locked while a save is in flight.
function setRenameSaving(saving) {
  renameTitleInput.disabled = saving;
  renameCourseInput.disabled = saving;
  $('#cancel-rename').disabled = saving;
  $('#confirm-rename').disabled = saving;
  $('#confirm-rename').textContent = saving ? 'Saving…' : 'Save';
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
  const targetParts = [day(renameTarget.day)];
  if (renameTarget.sample) targetParts.push('Sample');
  $('#rename-dialog-target').textContent = targetParts.join(' · ');
  renameTitleInput.value = renameTarget.title;
  renameCourseInput.value = renameTarget.course;
  dialogFeedback('#rename-feedback', '');
  setRenameSaving(false);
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
  const checkedCourse = validateCourseName(renameCourseInput.value);
  if (checkedCourse.error) {
    dialogFeedback('#rename-feedback', checkedCourse.error, true);
    renameCourseInput.focus();
    return;
  }
  if (checked.title === renameTarget.title && checkedCourse.course === renameTarget.course) {
    dialogFeedback('#rename-feedback', 'Change the title or course before saving.', true);
    renameTitleInput.focus();
    return;
  }
  const target = renameTarget;
  const reqId = `ren-${Date.now()}-${++renameRequestSeq}`;
  renameBusy = true;
  activeRenameRequest = { id: reqId, target };
  setNavigationFrozen(true);
  setRenameSaving(true);
  dialogFeedback('#rename-feedback', 'Saving class…', false);
  send({
    action: 'rename_lecture',
    lecture: target.id,
    course: target.course,
    title: target.title,
    day: target.day,
    sample: target.sample,
    new_title: checked.title,
    new_course: checkedCourse.course,
    request_id: reqId,
  });
};

function finishRenameSuccess(target, savedTitle, savedCourse) {
  const idx = chapters.findIndex(c => c.id === target.id);
  let updated = null;
  if (idx >= 0) {
    updated = { ...chapters[idx], title: savedTitle, course: savedCourse };
    chapters[idx] = updated;
  }
  if (chapter?.id === target.id) {
    chapter = { ...chapter, title: savedTitle, course: savedCourse };
    updated = updated || chapter;
  }
  // Drop any stale in-window preview for this class only after commit.
  if (consentBinding?.lecture === target.id) invalidateConsentDialog();
  if (notesBinding?.lecture === target.id) {
    notesPreviewRequest++;
    notesPreview = null;
    notesBinding = null;
  }
  const returnId = renameReturnFocusId;
  renameTarget = null;
  setRenameSaving(false);
  dialogFeedback('#rename-feedback', '');
  if (renameDialog.open) renameDialog.close();
  setNavigationFrozen(false);
  if (updated) {
    if (![...$('#known').options].some(option => option.value === savedCourse)) {
      $('#known').append(new Option(savedCourse));
    }
    renderChapterList();
    patchChapterLabels(updated);
    if (chapter?.id === updated.id && !isSearching()) revealLecture(updated);
  }
  if (chapter && !isSearching()) restoreFocusTo(returnId, 'rename-class');
  notice(`Saved changes to “${savedTitle}”.`);
}

async function reconcileStaleTarget(target, kind, messageText) {
  if (kind === 'rename') {
    renameTarget = null;
    setRenameSaving(false);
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
    if (chapter.id === fresh.id) revealLecture(fresh);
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
  invalidateConsentDialog();
  if (notesConsentDialog.open) notesConsentDialog.close();
  if (deletePhotoDialog.open) deletePhotoDialog.close();
  if (photoDialog.open) photoDialog.close();
  if (deleteDialog.open) deleteDialog.close();
  deleteTarget = null;
  openPhotoId = null;
  pendingDeletePhoto = null;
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
  setImportButtons(importBusy);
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

$('#open-accounts').onclick = showAccountsWindow;
$('#accounts-info').onclick = () => showAccountsInfo($('#accounts-privacy').hidden);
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
    max_cost_usd: capValue('#map-cap'),
    request_id: reqId,
  });
};

$('#details').onsubmit = event => {
  event.preventDefault();
  importDialog.close();
  importBusy = true;
  setImportButtons(true);
  notice('');
  importNotice('Importing locally… You can keep reading.');
  send({ action: 'import', course: fields.course.value, title: fields.title.value, day: fields.day.value });
};

window.receive = message => {
  if (message.event.startsWith('youtube_')) {
    receiveYoutube(message);
  } else if (message.event === 'update_checked') {
    const { status, latest } = message.value;
    $('#check-updates').disabled = false;
    $('#view-release').hidden = status !== 'newer';
    updateStatus(UPDATE_ANSWERS[status](latest), status === 'offline' || status === 'unavailable');
  } else if (message.event === 'release_not_opened') {
    updateStatus(`Could not open your browser. Visit ${message.value}`, true);
  } else if (message.event === 'speech_needed') {
    showSpeechDialog(message.value);
  } else if (message.event === 'speech_progress') {
    if (speechRunning && !$('#cancel-speech').disabled) showSpeechProgress(message.value);
  } else if (message.event === 'speech_done' || message.event === 'speech_cancelled') {
    speechRunning = false;
    speechDialog.close();
  } else if (message.event === 'speech_error') {
    setSpeechRunning(false);
    $('#start-speech').textContent = 'Try again';
    dialogFeedback('#speech-feedback', message.value, true);
  } else if (message.event === 'selected') {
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
    const savedCourse = typeof message.value?.course === 'string' ? message.value.course : target.course;
    finishRenameSuccess(target, savedTitle, savedCourse);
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
        message.value || 'This class changed before your edit was saved. Review it and try again.'
      ).catch(() => {});
      return;
    }
    setNavigationFrozen(false);
    setRenameSaving(false);
    if (renameDialog.open) {
      dialogFeedback('#rename-feedback', message.value || 'Could not save this class.', true);
      renameTitleInput.focus();
    } else {
      notice(message.value || 'Could not save this class.', true);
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
  } else if (message.event === 'photos_updated') {
    if (message.lecture === chapter?.id && Array.isArray(message.value)) {
      currentPhotos = message.value;
      renderPhotoStrip();
      if (currentNotes) renderStudyNotes();
      // The preview is asked again so the button never sends photos other than the ones shown.
      if (notesConsentDialog.open) {
        dialogFeedback('#notes-photo-feedback', '');
        requestNotesPreview();
      }
      if (message.removed) {
        if (deletePhotoDialog.open) deletePhotoDialog.close();
        pendingDeletePhoto = null;
        if (photoDialog.open && openPhotoId === message.removed) {
          openPhotoId = null;
          photoDialog.close();
        }
        if (message.cleanup_status === 'pending') {
          notice('Removed the photo from the lecture, but removing its local copy is still pending.', true);
        } else if (message.cleanup_status === 'refused') {
          notice(message.cleanup_error || 'Removed the photo from the lecture. The local copy was kept because it did not pass safety checks.', true);
        } else {
          notice('Removed note photo from this lecture.');
        }
        // The title strip is inert behind the notes dialog.
        if (notesConsentDialog.open) restoreFocusTo('notes-add-images', 'approve-notes');
        else restoreFocusTo('photo-add-btn', 'rename-class');
      } else if (message.added) {
        const noun = message.added === 1 ? 'photo' : 'photos';
        notice(`Added ${message.added} note ${noun}.`);
      }
    }
  } else if (message.event === 'photo_error') {
    if (deletePhotoDialog.open) {
      $('#cancel-delete-photo').disabled = false;
      $('#confirm-delete-photo').disabled = false;
      $('#confirm-delete-photo').textContent = 'Remove photo';
      dialogFeedback('#delete-photo-feedback', message.value || 'Could not update photos.', true);
    } else if (notesConsentDialog.open && message.lecture === chapter?.id) {
      dialogFeedback('#notes-photo-feedback', message.value || 'Could not update photos.', true);
    } else {
      notice(message.value || 'Could not update photos.', true);
    }
  } else if (message.event === 'import_progress') {
    // A percentage already queued when Cancel was pressed must not bring the button back.
    if (importBusy && !$('#cancel-import').hidden) importNotice(`Transcribing ${message.value}%… You can keep reading.`);
  } else if (message.event === 'import_cancelled') {
    importBusy = false;
    setImportButtons(false);
    importNotice('');
    notice('Import cancelled. No lecture was added.');
  } else if (message.event === 'imported') {
    // Only a YouTube import leaves what was typed behind.
    if (youtubeFields.link.value && !youtubeDialog.open) resetYoutube();
    importBusy = false;
    importNotice('');
    setImportButtons(false);
    if (hasActiveHandoff()) {
      notice('Lecture imported. Finish your open dialog before opening it.');
      refreshCatalog().catch(showError);
    } else {
      loadLibrary(message.value, true).catch(showError);
    }
  } else if (message.event === 'import_error') {
    importBusy = false;
    setImportButtons(false);
    importNotice('');
    notice(message.value, true);
  } else if (message.event === 'gemma_files') {
    gemmaFiles = message.value || gemmaFiles;
    if (accountsDialog.open) renderGemmaCleanup();
  } else if (message.event === 'notes_consent_preview') {
    if (message.value.request_id !== notesPreviewRequest || message.value.lecture_id !== chapter?.id) return;
    notesPreview = message.value;
    const totalRedacted = Object.values(notesPreview.redacted_counts || {}).reduce((a, b) => a + b, 0);
    const photoCount = (notesPreview.photos || []).length;
    const photoStat = photoCount ? ` · ${photoCount} ${photoCount === 1 ? 'photo' : 'photos'}` : '';
    $('#notes-preview-stats').textContent = `${notesPreview.passage_count} passages · ${notesPreview.char_count} chars · ${totalRedacted} redacted${photoStat}`;
    $('#notes-preview-digest').textContent = `sha256: ${notesPreview.sha256.slice(0, 16)}…`;
    showFirstReplyKept(Boolean(notesPreview.first_reply_kept));
    $('#notes-consent-preview').textContent = notesPreview.outgoing_text;
    $('#notes-second-preview').textContent = `${notesPreview.follow_up_instructions}\n\n[The checked list of topics, times, claims and short quotes from the first reply goes here.]`;
    // An API key is billed per run, so its cost stays in view; a plan's limits are part of the folded details.
    const billed = notesBinding.provider === 'claude_api';
    $('#notes-cost').textContent = billed ? notesPreview.estimated_cost || '' : '';
    $('#notes-cost').hidden = !(billed && notesPreview.estimated_cost);
    $('#notes-retention').textContent = [
      notesBinding.model && `Model: ${modelName(notesBinding.acct)}.`,
      !billed && notesPreview.estimated_cost,
      notesPreview.retention_note,
    ].filter(Boolean).join(' ');
    updateNotesFooter();
  } else if (message.event === 'notes_consent_error') {
    if (notesConsentDialog.open) dialogFeedback('#notes-feedback', message.value, true);
    else notice(message.value, true);
  } else if (message.event === 'notes_progress') {
    if (notesConsentDialog.open && message.value) {
      $('#notes-progress-text').textContent = message.value.message || 'Working…';
    }
  } else if (message.event === 'notes_saved') {
    if (!activeNotesRequest || message.request_id !== activeNotesRequest.id) return;
    activeNotesRequest = null;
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
    updateNotesFooter();
  } else if (message.event === 'notes_error') {
    if (message.request_id != null && activeNotesRequest && message.request_id !== activeNotesRequest.id) return;
    activeNotesRequest = null;
    if (notesConsentDialog.open) dialogFeedback('#notes-feedback', message.value, true);
    else notice(message.value, true);
    // Asked again, keeping the error, to learn whether the first reply was held.
    if (notesConsentDialog.open && notesBinding && notesBinding.lecture === message.lecture) {
      send({ ...notesPreviewMessage, request_id: ++notesPreviewRequest });
    }
    updateNotesFooter();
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
    if (message.sample) { sampleRunning = false; renderAccounts(); }
    dialogFeedback('#account-feedback', message.value, false);
    notice(message.value, false);
  } else if (message.event === 'account_error') {
    if (message.sample) sampleRunning = false;
    // Redrawn so that a pick the app refused does not stay checked.
    if (accountsDialog.open || message.sample) renderAccounts();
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
    $('#consent-cost-retention').textContent = [consentPreview.estimated_cost, consentPreview.retention_note].filter(Boolean).join(' ');
    updateApproveButton();
  } else if (message.event === 'consent_error') {
    if (consentDialog.open) dialogFeedback('#consent-feedback', message.value, true);
    else notice(message.value, true);
  } else if (message.event === 'mapped') {
    if (!activeModelRequest || message.request_id !== activeModelRequest.id) return;
    activeModelRequest = null;
    if (consentDialog.open) updateApproveButton();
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
function renderPhotoStrip() {
  const strip = $('#photo-strip');
  if (!strip) return;
  const show = Boolean(chapter && !isSearching());
  strip.hidden = !show;
  if (!show) {
    strip.replaceChildren();
    return;
  }
  const items = [];
  currentPhotos.forEach((photo, index) => {
    const btn = element('button', null, 'photo-thumb');
    btn.type = 'button';
    btn.id = `photo-thumb-${photo.id}`;
    btn.setAttribute('aria-label', `Open photo ${index + 1}`);
    const img = document.createElement('img');
    img.src = `photo/${photo.id}`;
    img.alt = `Note photo ${index + 1}`;
    img.loading = 'lazy';
    btn.append(img);
    btn.disabled = isClassChangeBusy();
    btn.onclick = () => openPhotoDialog(photo.id, btn.id);
    items.push(btn);
  });
  if (currentPhotos.length < MAX_PHOTOS_PER_LECTURE) {
    const addBtn = element('button', '+ Add photos', `photo-add${currentPhotos.length ? '' : ' empty'}`);
    addBtn.type = 'button';
    addBtn.id = 'photo-add-btn';
    addBtn.disabled = isClassChangeBusy();
    addBtn.onclick = () => {
      if (!chapter || isClassChangeBusy()) return;
      send({ action: 'add_photos', lecture: chapter.id });
    };
    items.push(addBtn);
  } else {
    items.push(element('span', `${MAX_PHOTOS_PER_LECTURE} / ${MAX_PHOTOS_PER_LECTURE} photos`, 'photo-limit-note'));
  }
  strip.replaceChildren(...items);
}

function updatePhotoDialogContent() {
  const index = currentPhotos.findIndex(p => p.id === openPhotoId);
  if (index === -1) return false;
  const photo = currentPhotos[index];
  $('#photo-dialog-title').textContent = `Photo ${index + 1} of ${currentPhotos.length}`;
  const large = $('#photo-large');
  large.src = `photo/${photo.id}`;
  large.alt = `Note photo ${index + 1} of ${currentPhotos.length}`;
  const multi = currentPhotos.length > 1;
  $('#photo-prev').hidden = !multi;
  $('#photo-next').hidden = !multi;
  $('#photo-prev').disabled = index <= 0;
  $('#photo-next').disabled = index >= currentPhotos.length - 1;
  return true;
}

function openPhotoDialog(photoId, triggerId = '') {
  if (!currentPhotos.some(p => p.id === photoId)) return;
  openPhotoId = photoId;
  photoReturnFocusId = triggerId;
  if (!updatePhotoDialogContent()) return;
  if (!photoDialog.open) photoDialog.showModal();
  $('#close-photo').focus({ preventScroll: true });
}

function stepPhotoDialog(delta) {
  const index = currentPhotos.findIndex(p => p.id === openPhotoId);
  if (index === -1) return;
  const next = currentPhotos[index + delta];
  if (!next) return;
  openPhotoId = next.id;
  updatePhotoDialogContent();
}

function openDeletePhotoDialog(photoId) {
  const index = currentPhotos.findIndex(p => p.id === photoId);
  if (index === -1 || !chapter) return;
  pendingDeletePhoto = { lectureId: chapter.id, photoId, index };
  $('#delete-photo-title').textContent = `Remove photo ${index + 1}?`;
  $('#cancel-delete-photo').disabled = false;
  $('#confirm-delete-photo').disabled = false;
  $('#confirm-delete-photo').textContent = 'Remove photo';
  dialogFeedback('#delete-photo-feedback', '');
  deletePhotoDialog.showModal();
  $('#cancel-delete-photo').focus({ preventScroll: true });
}

$('#photo-prev').onclick = () => stepPhotoDialog(-1);
$('#photo-next').onclick = () => stepPhotoDialog(1);
$('#close-photo').onclick = () => photoDialog.close();
$('#remove-photo').onclick = () => {
  if (openPhotoId) openDeletePhotoDialog(openPhotoId);
};
photoDialog.addEventListener('keydown', event => {
  if (event.key === 'ArrowLeft') stepPhotoDialog(-1);
  else if (event.key === 'ArrowRight') stepPhotoDialog(1);
});
photoDialog.addEventListener('close', () => {
  openPhotoId = null;
  if (chapter && !isSearching() && !deletePhotoDialog.open) {
    restoreFocusTo(photoReturnFocusId, 'photo-add-btn');
  }
});
$('#cancel-delete-photo').onclick = () => {
  pendingDeletePhoto = null;
  dialogFeedback('#delete-photo-feedback', '');
  deletePhotoDialog.close();
};
$('#confirm-delete-photo').onclick = () => {
  if (!pendingDeletePhoto) return;
  $('#cancel-delete-photo').disabled = true;
  $('#confirm-delete-photo').disabled = true;
  $('#confirm-delete-photo').textContent = 'Removing…';
  dialogFeedback('#delete-photo-feedback', 'Removing photo…', false);
  send({
    action: 'delete_photo',
    lecture: pendingDeletePhoto.lectureId,
    photo_id: pendingDeletePhoto.photoId,
  });
};

read('last-read').catch(() => null)
  .then(last => loadLibrary(last?.lecture, false, last?.position))
  .catch(showError);
