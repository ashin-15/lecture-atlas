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
let gemmaStatus = {
  ready: false,
  files_present: false,
  verified: false,
  verification_state: 'untested',
  verification_message: '',
  model_label: 'Gemma 4 E4B (local offline)',
  missing: ['llama-server binary', 'Gemma 4 E4B GGUF model file', 'matching mmproj audio projector file'],
  download: null,
};
let gemmaDownloadLive = null;
const accountDrafts = { gemmaModel: null, gemmaMmproj: null, localUrl: null, localModel: null };
let readerMode = 'notes', activeConceptIndex = null, activeSectionId = null, returnTarget = null;
const hiddenReconstructions = new Set();
let previewRequest = 0, consentPreview = null, consentBinding = null;
let notesPreviewRequest = 0, notesPreview = null, notesBinding = null, activeNotesRequest = null;
let mapRequest = 0, activeModelRequest = null, activePackImportRequest = null;
let activePackLecture = null, activePackId = '', packDialogGen = 0;
let deleteBusy = false, deleteTarget = null, activeDeleteRequest = null, deleteRequestSeq = 0, deleteReturnFocusId = '';
let renameBusy = false, renameTarget = null, activeRenameRequest = null, renameRequestSeq = 0, renameReturnFocusId = '';
let importBusy = false, loginBusy = false, navEpoch = 0, clipStopTimer = null;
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
  const short = {
    local_gemma: 'Gemma 4 local',
    chatgpt_plan: acct.model ? `ChatGPT · ${acct.model}` : 'ChatGPT',
    local_model: acct.model ? `Local · ${acct.model}` : 'Local LLM',
    prompt_pack: 'Prompt Pack',
    offline: 'Offline map'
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

function gemmaStatusSummary() {
  const dl = gemmaStatus.download;
  if (gemmaStatus.checking) return { text: 'Checking offline on bundled math sample…', cls: 'exp-attr' };
  if (gemmaStatus.ready) {
    return {
      text: `Ready · ${gemmaStatus.model_label || 'Gemma 4 E4B'} (${formatBytes(gemmaStatus.total_bytes)} local, verified offline)`,
      cls: 'exp-attr verbatim',
    };
  }
  if (gemmaStatus.files_present) {
    const vstate = gemmaStatus.verification_state || 'untested';
    const label = vstate === 'failed'
      ? 'Verification failed'
      : vstate === 'stale'
        ? 'Needs recheck (files or launcher changed)'
        : 'Configured · not verified yet';
    return { text: `${label} · ${gemmaStatus.verification_message || 'Run Test offline.'}`, cls: 'warn-text' };
  }
  if (dl?.installed) {
    const mv = dl.verification_state || 'untested';
    const label = mv === 'failed'
      ? 'Downloaded · verification failed'
      : mv === 'stale'
        ? 'Downloaded · needs recheck'
        : mv === 'passed'
          ? 'Downloaded · verified (click Use this pair to activate)'
          : 'Downloaded · not verified yet';
    return {
      text: `${label}${dl.verification_message ? ` · ${dl.verification_message}` : ''}`,
      cls: mv === 'passed' ? 'exp-attr verbatim' : 'warn-text',
    };
  }
  return {
    text: `Not ready · Missing: ${(gemmaStatus.missing || []).join(', ')}`,
    cls: 'warn-text',
  };
}

function updateGemmaProgressInPlace(prog) {
  if (!prog) return;
  const fill = document.getElementById('gemma-progress-fill');
  const msg = document.getElementById('gemma-progress-msg');
  const cancelBtn = document.getElementById('gemma-cancel-btn');
  const total = Number(prog.total_bytes || gemmaStatus.download?.total_bytes || 0);
  const got = prog.downloaded_bytes != null
    ? Number(prog.downloaded_bytes)
    : Number(gemmaDownloadLive?.downloaded_bytes ?? gemmaStatus.download?.downloaded_bytes ?? 0);
  const pct = total > 0 ? Math.min(100, Math.round((got / total) * 100)) : 0;
  if (fill) fill.style.width = `${pct}%`;
  const overall = `${pct}% (${formatBytes(got)} / ${formatBytes(total)})`;
  if (msg) msg.textContent = prog.message ? `${prog.message} · ${overall}` : `${prog.state} · ${overall}`;
  if (prog.current_file) {
    const fSpan = document.querySelector(`[data-gemma-file="${prog.current_file}"]`);
    if (fSpan) {
      fSpan.textContent = `${formatBytes(prog.file_downloaded)} / ${formatBytes(prog.file_total)} · ${prog.state}`;
    }
  }
  if (cancelBtn) {
    cancelBtn.textContent = prog.state === 'cancelling' ? 'Stopping…' : 'Cancel download';
    cancelBtn.disabled = prog.state === 'cancelling';
  }
}

function renderGemmaCard(card, entry) {
  card.classList.add('gemma-card');
  const dl = gemmaStatus.download;
  const manifest = dl?.manifest;
  const stateInfo = gemmaStatusSummary();
  card.append(element('small', stateInfo.text, stateInfo.cls));

  if (manifest) {
    const metaGrid = element('div', null, 'gemma-meta-grid');
    const addMeta = (label, val) => {
      const row = element('div', null, 'gemma-meta-row');
      row.append(element('span', label, 'label'), element('span', val, 'val'));
      metaGrid.append(row);
    };
    addMeta('Pinned model', `${manifest.display_name} (${manifest.revision.slice(0, 8)})`);
    addMeta('License & source', `${manifest.license} · ${manifest.host}/${manifest.repo}`);
    addMeta('Total size', `${formatBytes(manifest.total_bytes)} (${(manifest.total_bytes / (1024 ** 3)).toFixed(2)} GiB)`);
    addMeta(
      'Disk space',
      `${formatBytes(dl.free_bytes)} free · ${dl.installed ? 'installed' : `${formatBytes(dl.required_bytes)} needed (+1 GiB buffer)`}`
    );
    addMeta('Destination', dl.destination_dir);
    addMeta('Launcher', dl.launcher_ok ? `Found (${dl.server_binary})` : 'Missing llama-server binary');
    card.append(metaGrid);

    const fileList = element('div', null, 'gemma-file-list');
    (dl.files_progress || []).forEach(fp => {
      const row = element('div', null, 'gemma-file-row');
      row.append(element('span', fp.filename, 'mono'));
      const statSpan = element('span', `${formatBytes(fp.downloaded_bytes)} / ${formatBytes(fp.total_bytes)} · ${fp.status}`);
      statSpan.dataset.gemmaFile = fp.filename;
      row.append(statSpan);
      fileList.append(row);
    });
    card.append(fileList);
    card.append(element('p', dl.privacy_note, 'muted-small'));

    const dlState = gemmaDownloadLive?.state || dl.state;
    const dlGot = gemmaDownloadLive?.downloaded_bytes != null ? gemmaDownloadLive.downloaded_bytes : dl.downloaded_bytes;
    const dlTotal = dl.total_bytes || manifest.total_bytes;
    const pct = dlTotal > 0 ? Math.min(100, Math.round((dlGot / dlTotal) * 100)) : 0;
    const showProg = dlState === 'downloading' || dlState === 'verifying' || dlState === 'paused' || dlState === 'cancelling' || dl.has_partials;
    const wrap = element('div', null, 'gemma-progress-wrap');
    wrap.id = 'gemma-progress-wrap';
    wrap.hidden = !showProg;
    const bar = element('div', null, 'gemma-progress-bar');
    const fill = element('div', null, 'gemma-progress-fill');
    fill.id = 'gemma-progress-fill';
    fill.style.width = `${pct}%`;
    bar.append(fill);
    const overallTxt = `${pct}% (${formatBytes(dlGot)} / ${formatBytes(dlTotal)})`;
    const progMsg = gemmaDownloadLive?.message
      ? `${gemmaDownloadLive.message} · ${overallTxt}`
      : `${dlState} · ${overallTxt}`;
    const msgEl = element('small', progMsg, 'muted-small');
    msgEl.id = 'gemma-progress-msg';
    wrap.append(bar, msgEl);
    card.append(wrap);

    if (dl.error && dlState === 'failed') {
      card.append(element('small', `Download error: ${dl.error}`, 'warn-text'));
    }

    const actions = element('div', null, 'gemma-actions');
    const isBusy = dlState === 'downloading' || dlState === 'verifying' || dlState === 'cancelling';
    if (isBusy) {
      const cancelBtn = element('button', dlState === 'cancelling' ? 'Stopping…' : 'Cancel download');
      cancelBtn.id = 'gemma-cancel-btn';
      cancelBtn.type = 'button';
      cancelBtn.disabled = dlState === 'cancelling';
      cancelBtn.onclick = () => send({ action: 'cancel_gemma_download' });
      actions.append(cancelBtn);
    } else if (!dl.installed) {
      const canDownload = Boolean(dl.launcher_ok && dl.space_ok && dl.writable_ok);
      const dlBtn = element('button', dl.has_partials ? 'Resume download' : `Download Gemma 4 E4B (${formatBytes(manifest.total_bytes)})`, 'primary');
      dlBtn.id = 'gemma-download-btn';
      dlBtn.type = 'button';
      dlBtn.disabled = !canDownload;
      dlBtn.onclick = () => {
        gemmaDownloadLive = { state: 'downloading', downloaded_bytes: dl.downloaded_bytes, total_bytes: dlTotal, message: 'Starting download…' };
        send({ action: 'download_gemma' });
        const pw = document.getElementById('gemma-progress-wrap');
        if (pw) pw.hidden = false;
        dlBtn.id = 'gemma-cancel-btn';
        dlBtn.className = '';
        dlBtn.textContent = 'Cancel download';
        dlBtn.onclick = () => send({ action: 'cancel_gemma_download' });
        updateGemmaProgressInPlace(gemmaDownloadLive);
      };
      actions.append(dlBtn);
      if (dl.has_partials) {
        const discardBtn = element('button', 'Discard partial');
        discardBtn.type = 'button';
        discardBtn.onclick = () => send({ action: 'discard_gemma_partials' });
        actions.append(discardBtn);
      }
      if (!dl.writable_ok) {
        actions.append(element('small', 'Destination folder is not writable. Check folder permissions.', 'warn-text'));
      }
      if (!dl.space_ok) {
        actions.append(element('small', 'Insufficient free disk space.', 'warn-text'));
      }
    } else {
      const managedActive = gemmaStatus.active_source === 'managed';
      const managedVerified = Boolean(dl.verified);
      const managedActiveReady = managedActive && gemmaStatus.ready;
      const testBtn = element('button', gemmaStatus.checking && gemmaStatus.checking_target === 'managed' ? 'Testing…' : 'Test offline', managedVerified ? '' : 'primary');
      testBtn.id = 'gemma-verify-managed-btn';
      testBtn.type = 'button';
      testBtn.disabled = Boolean(gemmaStatus.checking);
      testBtn.onclick = () => send({ action: 'verify_gemma', target: 'managed', device_mode: 'auto' });
      actions.append(testBtn);

      if (dl.verification_state === 'failed') {
        const cpuBtn = element('button', 'Retry on CPU');
        cpuBtn.id = 'gemma-verify-cpu-btn';
        cpuBtn.type = 'button';
        cpuBtn.disabled = Boolean(gemmaStatus.checking);
        cpuBtn.onclick = () => send({ action: 'verify_gemma', target: 'managed', device_mode: 'cpu' });
        actions.append(cpuBtn);
      }

      const useBtn = element('button', managedActiveReady ? 'Active pair' : 'Use this pair', managedVerified && !managedActiveReady ? 'primary' : '');
      useBtn.id = 'gemma-activate-btn';
      useBtn.type = 'button';
      useBtn.disabled = managedActiveReady || !managedVerified || Boolean(gemmaStatus.checking);
      useBtn.onclick = () => send({ action: 'activate_gemma_pair', target: 'managed' });
      actions.append(useBtn);
    }
    card.append(actions);
  }

  const mc = gemmaStatus.manual_candidate;
  const manual = element('details', null, 'gemma-manual');
  manual.open = Boolean(
    gemmaStatus.active_source === 'manual'
    || mc
    || accountDrafts.gemmaModel !== null
    || accountDrafts.gemmaMmproj !== null
    || (!dl?.installed && gemmaStatus.configured_model_path)
  );
  manual.append(element('summary', 'Manual Gemma 4 E4B paths (advanced)'));
  const body = element('div', null, 'gemma-manual-body');
  const modelLabel = element('label', 'Gemma 4 E4B GGUF path');
  const modelInput = element('input');
  modelInput.id = 'gemma-model-path';
  modelInput.type = 'text';
  modelInput.value = accountDrafts.gemmaModel !== null
    ? accountDrafts.gemmaModel
    : (mc?.model_path || gemmaStatus.configured_model_path || '');
  modelInput.placeholder = '/path/to/gemma-4-e4b.gguf';
  modelLabel.append(modelInput);
  const mmLabel = element('label', 'Matching mmproj audio path');
  const mmInput = element('input');
  mmInput.id = 'gemma-mmproj-path';
  mmInput.type = 'text';
  mmInput.value = accountDrafts.gemmaMmproj !== null
    ? accountDrafts.gemmaMmproj
    : (mc?.mmproj_path || gemmaStatus.configured_mmproj_path || '');
  mmInput.placeholder = '/path/to/mmproj-gemma-4-e4b.gguf';
  mmLabel.append(mmInput);
  if (mc) {
    const mcText = mc.verified
      ? `Staged manual pair verified (${mc.model_label}). Click Use this pair to activate.`
      : mc.verification_message || (mc.files_present ? 'Staged manual pair is untested. Run Test offline.' : `Missing: ${(mc.missing || []).join(', ')}`);
    body.append(element('small', mcText, mc.verified ? 'exp-attr verbatim' : 'warn-text'));
  }
  const mActions = element('div', null, 'gemma-actions');
  const saveBtn = element('button', 'Stage manual paths');
  saveBtn.id = 'gemma-stage-manual-btn';
  saveBtn.type = 'button';
  saveBtn.onclick = () => {
    accountDrafts.gemmaModel = null;
    accountDrafts.gemmaMmproj = null;
    send({ action: 'configure_gemma', model_path: modelInput.value, mmproj_path: mmInput.value });
  };
  mActions.append(saveBtn);
  const testManualBtn = mc?.files_present
    ? element('button', gemmaStatus.checking && gemmaStatus.checking_target === 'manual' ? 'Testing…' : 'Test offline')
    : null;
  const cpuManualBtn = mc?.files_present && mc.verification_state === 'failed'
    ? element('button', 'Retry on CPU')
    : null;
  const useManualBtn = mc?.files_present ? element('button', 'Use this pair') : null;
  const syncManualCandidateButtons = () => {
    if (!mc?.files_present) return;
    const matchesStaged = modelInput.value.trim() === mc.model_path && mmInput.value.trim() === mc.mmproj_path;
    if (testManualBtn) testManualBtn.disabled = !matchesStaged || Boolean(gemmaStatus.checking);
    if (cpuManualBtn) cpuManualBtn.disabled = !matchesStaged || Boolean(gemmaStatus.checking);
    if (useManualBtn) useManualBtn.disabled = !matchesStaged || !mc.verified || Boolean(gemmaStatus.checking);
  };
  modelInput.oninput = () => {
    accountDrafts.gemmaModel = modelInput.value;
    syncManualCandidateButtons();
  };
  mmInput.oninput = () => {
    accountDrafts.gemmaMmproj = mmInput.value;
    syncManualCandidateButtons();
  };
  if (testManualBtn) {
    testManualBtn.id = 'gemma-verify-manual-btn';
    testManualBtn.type = 'button';
    testManualBtn.onclick = () => send({
      action: 'verify_gemma',
      target: 'manual',
      device_mode: 'auto',
      expected_model_path: mc.model_path,
      expected_mmproj_path: mc.mmproj_path,
    });
    mActions.append(testManualBtn);
  }
  if (cpuManualBtn) {
    cpuManualBtn.type = 'button';
    cpuManualBtn.onclick = () => send({
      action: 'verify_gemma',
      target: 'manual',
      device_mode: 'cpu',
      expected_model_path: mc.model_path,
      expected_mmproj_path: mc.mmproj_path,
    });
    mActions.append(cpuManualBtn);
  }
  if (useManualBtn) {
    useManualBtn.id = 'gemma-activate-manual-btn';
    useManualBtn.type = 'button';
    useManualBtn.onclick = () => send({
      action: 'activate_gemma_pair',
      target: 'manual',
      expected_model_path: mc.model_path,
      expected_mmproj_path: mc.mmproj_path,
    });
    mActions.append(useManualBtn);
  }
  syncManualCandidateButtons();
  body.append(modelLabel, mmLabel, mActions);
  manual.append(body);
  card.append(manual);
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
    if (entry.id === 'local_gemma') {
      renderGemmaCard(card, entry);
    } else if (entry.id === 'chatgpt_plan') {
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
      if (accountDrafts.localUrl !== null) urlInput.value = accountDrafts.localUrl;
      urlInput.oninput = () => { accountDrafts.localUrl = urlInput.value; };
      urlLabel.append(urlInput);
      const modelLabel = element('label', 'Model name');
      const modelInput = element('input');
      modelInput.id = 'local-model';
      modelInput.type = 'text';
      modelInput.placeholder = 'llama3.2';
      if (accountDrafts.localModel !== null) modelInput.value = accountDrafts.localModel;
      modelInput.oninput = () => { accountDrafts.localModel = modelInput.value; };
      modelLabel.append(modelInput);
      const btn = element('button', 'Save local model');
      btn.type = 'button';
      btn.onclick = () => {
        accountDrafts.localUrl = null;
        accountDrafts.localModel = null;
        send({ action: 'connect_local', endpoint: urlInput.value, model: modelInput.value });
      };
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
  stopClipPreview();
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
    send({ action: 'gemma_status' });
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
  send({ action: 'gemma_status' });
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
  '|', '‖', '!', '′', "'"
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
    case 'int': {
      const row = mEl('mrow');
      const op = mEl('mo', '∫');
      op.setAttribute('largeop', 'true');
      op.setAttribute('symmetric', 'true');
      if (ast.lower && ast.upper) {
        const limits = mEl('msubsup');
        limits.append(op, buildMathNode(ast.lower, depth + 1), buildMathNode(ast.upper, depth + 1));
        row.append(limits);
      } else if (ast.lower) {
        const sub = mEl('msub');
        sub.append(op, buildMathNode(ast.lower, depth + 1));
        row.append(sub);
      } else if (ast.upper) {
        const sup = mEl('msup');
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

function renderStudyNotes() {
  const container = $('#study-notes');
  if (!currentNotes || !currentNotes.document) {
    const empty = element('div', null, 'notes-empty');
    empty.append(element('h3', 'No study notes yet for this lecture'));
    empty.append(element('p', 'Create structured study notes from the local recording and aligned transcript, or open Transcript to read the original passages. Analysis never starts automatically on import.'));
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

    items.push(secEl);
  });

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
    items.push(revGrid);
  }

  container.replaceChildren(...items);
}

function renderExplanation() {
  const container = $('#explanation');
  if (!currentMap || !currentMap.nodes?.length) {
    container.replaceChildren(
      element('p', 'No explanation saved for this lecture yet. Use Map and check Include explanations to generate lecture-only steps from the reviewed text.', 'empty-note')
    );
    return;
  }
  const hasSteps = currentMap.nodes.some(n => Array.isArray(n.steps) && n.steps.length > 0);
  const isOffline = currentMap.provider === 'offline';
  const summaryText = hasSteps
    ? `${currentMap.provider} · ${currentMap.model} · ${currentMap.verified_count} verified · ${currentMap.flagged_count} flagged · Lecture-only steps (jumps flagged)`
    : `${currentMap.provider} · ${currentMap.model} · Older map without worked steps. Re-run Map with Include explanations enabled to add lecture-only steps.`;
  const items = [element('div', summaryText, 'exp-summary')];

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

function parseManualAudioExclusions(raw) {
  const text = (raw || '').trim();
  if (!text) return [];
  const out = [];
  for (const part of text.split(/[,;\n]/)) {
    const token = part.trim();
    if (!token) continue;
    const match = token.match(/^(\d+(?:\.\d+)?)\s*[-–]\s*(\d+(?:\.\d+)?)$/);
    if (match) {
      out.push({ start: Number(match[1]), end: Number(match[2]), reason: `Manual exclusion (${token}s)` });
    } else {
      out.push({ start: null, end: null, reason: `Malformed manual exclusion: ${token}` });
    }
  }
  return out;
}

function selectedNotesMode() {
  const picked = document.querySelector('input[name="notes-mode"]:checked');
  return picked ? picked.value : 'notes';
}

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

function stopClipPreview() {
  if (clipStopTimer) {
    clearTimeout(clipStopTimer);
    clipStopTimer = null;
  }
}

function playClipPreview(start, end) {
  stopClipPreview();
  if (!chapter?.seconds) return;
  audio.currentTime = start;
  meter(start);
  audio.play().catch(() => {});
  const ms = Math.max(200, Math.round((end - start) * 1000));
  clipStopTimer = setTimeout(() => {
    audio.pause();
    clipStopTimer = null;
  }, ms);
}

function updateNotesApproveButton() {
  const mode = selectedNotesMode();
  const ready = Boolean(notesBinding && notesPreview && notesBinding.lecture === chapter?.id && activeNotesRequest == null);
  const ambigBlocked = mode === 'notes' && notesPreview && (notesPreview.ambiguous_cuts || []).length > 0;
  const gemmaClipsBlocked = mode === 'notes' && notesPreview && notesPreview.audio_clips && notesPreview.audio_clips.length === 0;
  const gemmaNotReady = mode === 'notes' && (!gemmaStatus.ready || Boolean(gemmaStatus.checking));
  const voiceOk = mode !== 'notes' || $('#confirm-voice').checked;
  const shareNeeded = mode === 'notes_text_only' && needsSharingConfirm(notesBinding?.acct);
  const shareOk = !shareNeeded || $('#confirm-notes-sharing').checked;
  $('#approve-notes').disabled = !ready || !voiceOk || !shareOk || Boolean(ambigBlocked) || Boolean(gemmaClipsBlocked) || gemmaNotReady;
}

function requestNotesPreview() {
  if (!chapter) return;
  const mode = selectedNotesMode();
  const acct = selectedAccount();
  notesPreview = null;
  $('#confirm-voice').checked = false;
  $('#confirm-notes-sharing').checked = false;
  $('#notes-preview-stats').textContent = '';
  $('#notes-preview-digest').textContent = '';
  $('#notes-consent-preview').textContent = 'Loading preview…';
  $('#notes-audio-review').hidden = mode !== 'notes';
  $('#voice-permission-gate').hidden = mode !== 'notes';
  const showShare = mode === 'notes_text_only' && needsSharingConfirm(acct);
  $('#notes-sharing-gate').hidden = !showShare;
  const allowRecUi = mode !== 'notes_offline';
  $('#reconstruction-gate').hidden = !allowRecUi;
  if (!allowRecUi) $('#include-reconstruction').checked = false;
  const includeReconstruction = allowRecUi && $('#include-reconstruction').checked;

  let provider = acct?.provider || '';
  let accountId = acct?.id || '';
  let model = acct?.model || '';
  let endpoint = acct?.endpoint || '';
  if (mode === 'notes_offline') {
    provider = 'offline';
    accountId = 'offline';
    model = 'deterministic-rules';
    endpoint = '';
  } else if (mode === 'notes') {
    provider = 'local_gemma';
    accountId = 'local_gemma';
    model = gemmaStatus.model_label || 'Gemma 4 E4B (local offline)';
    endpoint = '';
  }

  const reqId = ++notesPreviewRequest;
  notesBinding = {
    lecture: chapter.id,
    mode,
    account_id: accountId,
    provider,
    endpoint,
    model,
    acct,
    include_reconstruction: includeReconstruction,
  };
  const activeGemmaLabel = gemmaStatus.model_label || 'Gemma 4 E4B (local offline)';
  const voiceGate = $('#voice-permission-gate');
  if (voiceGate) {
    const voiceCheck = $('#confirm-voice');
    voiceGate.replaceChildren(
      voiceCheck,
      ` I allow ${activeGemmaLabel} to process these audio clips and their matching transcript on this device.`
    );
  }
  $('#notes-dest').textContent = mode === 'notes'
    ? `Destination: ${activeGemmaLabel} (llama-server bound to 127.0.0.1, --offline, --log-disable)`
    : mode === 'notes_offline'
      ? 'Destination: Built-in offline grouping (source excerpts only, not AI study notes)'
      : `Destination: ${acct ? `${acct.label} · Transcript only` : 'No account selected for Transcript only'}`;

  const replaceWarn = $('#notes-replace-warning');
  if (currentNotes) {
    replaceWarn.textContent = 'This lecture already has saved study notes. Replacement happens only after validation succeeds; previous notes are kept on failure or cancel.';
    replaceWarn.hidden = false;
  } else {
    replaceWarn.hidden = true;
  }
  dialogFeedback('#notes-feedback', '');
  updateNotesApproveButton();
  send({
    action: 'preview_notes_consent',
    lecture: chapter.id,
    mode,
    options: notesRedactionOptions(),
    manual_exclusions: parseManualAudioExclusions($('#nred-manual-audio').value),
    request_id: reqId,
    account_id: accountId,
    provider,
    endpoint,
    model,
    include_reconstruction: includeReconstruction,
  });
}

function openNotesConsentDialog() {
  if (!chapter || isClassChangeBusy()) return;
  $('#confirm-voice').checked = false;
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
$('#nred-manual-audio').oninput = requestNotesPreview;
document.querySelectorAll('input[name="notes-mode"]').forEach(r => { r.onchange = requestNotesPreview; });
$('#confirm-voice').onchange = updateNotesApproveButton;
$('#confirm-notes-sharing').onchange = updateNotesApproveButton;
$('#cancel-notes-consent').onclick = () => {
  stopClipPreview();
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
  stopClipPreview();
  $('#notes-progress-bar').hidden = false;
  $('#notes-progress-text').textContent = 'Starting study notes generation…';
  updateNotesApproveButton();
  send({
    action: 'run_study_notes',
    lecture: bound.lecture,
    mode: bound.mode,
    account_id: bound.account_id,
    expected_provider: bound.provider,
    expected_endpoint: bound.endpoint,
    expected_model: bound.model,
    options: notesRedactionOptions(),
    manual_exclusions: parseManualAudioExclusions($('#nred-manual-audio').value),
    approved_sha256: preview.sha256,
    voice_permission_confirmed: $('#confirm-voice').checked,
    sharing_confirmed: $('#confirm-notes-sharing').checked,
    include_reconstruction: Boolean(bound.include_reconstruction),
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
  send({ action: 'gemma_status' });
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
  if (!chapter || isClassChangeBusy()) return;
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
  } else if (message.event === 'gemma_download_progress') {
    const prevGot = gemmaDownloadLive?.downloaded_bytes ?? gemmaStatus.download?.downloaded_bytes ?? 0;
    const incoming = message.value || {};
    gemmaDownloadLive = {
      ...incoming,
      downloaded_bytes: incoming.downloaded_bytes != null ? incoming.downloaded_bytes : prevGot,
    };
    if (accountsDialog.open) {
      if (document.getElementById('gemma-progress-fill')) {
        updateGemmaProgressInPlace(gemmaDownloadLive);
      } else {
        renderProviderGrid();
      }
    }
  } else if (message.event === 'gemma_status') {
    const prevModelLabel = gemmaStatus.model_label;
    const prevReady = gemmaStatus.ready;
    const prevFingerprint = gemmaStatus.fingerprint;
    gemmaStatus = message.value || gemmaStatus;
    if (gemmaStatus.download && gemmaStatus.download.state !== 'downloading' && gemmaStatus.download.state !== 'verifying') {
      gemmaDownloadLive = null;
    }
    if (accountsDialog.open) renderProviderGrid();
    if (notesConsentDialog.open) {
      if (
        selectedNotesMode() === 'notes'
        && (prevModelLabel !== gemmaStatus.model_label || prevReady !== gemmaStatus.ready || prevFingerprint !== gemmaStatus.fingerprint)
      ) {
        requestNotesPreview();
      } else {
        updateNotesApproveButton();
      }
    }
  } else if (message.event === 'notes_consent_preview') {
    if (message.value.request_id !== notesPreviewRequest || message.value.lecture_id !== chapter?.id) return;
    if (message.value.gemma_status) {
      const fresh = message.value.gemma_status;
      gemmaStatus = fresh;
      if (
        selectedNotesMode() === 'notes'
        && notesBinding
        && (fresh.model_label || 'Gemma 4 E4B (local offline)') !== notesBinding.model
      ) {
        requestNotesPreview();
        return;
      }
    }
    notesPreview = message.value;
    const gs = $('#notes-gemma-status');
    if (selectedNotesMode() === 'notes') {
      const bar = element('div', null, 'notes-gemma-bar');
      if (gemmaStatus.ready) {
        bar.append(element('span', `${gemmaStatus.model_label || 'Gemma 4 E4B'} ready (${formatBytes(gemmaStatus.total_bytes)} on disk, verified offline).`));
      } else {
        const msgText = gemmaStatus.files_present
          ? `${gemmaStatus.model_label || 'Gemma 4 E4B'} is not verified yet. ${gemmaStatus.verification_message || 'Run Test offline in AI Accounts.'}`
          : `Local Gemma 4 E4B not ready · Missing: ${(gemmaStatus.missing || []).join(', ')}. Download or configure it in AI Accounts, or choose Transcript only / Offline excerpts.`;
        bar.append(element('span', msgText));
        const openBtn = element('button', 'Open AI Accounts');
        openBtn.id = 'open-accounts-from-notes';
        openBtn.type = 'button';
        openBtn.onclick = () => {
          stopClipPreview();
          notesPreviewRequest++;
          notesPreview = null;
          notesBinding = null;
          notesConsentDialog.close();
          dialogFeedback('#account-feedback', '');
          clearPendingSigninDom();
          accountsDialog.showModal();
          send({ action: 'accounts_state' });
          send({ action: 'gemma_status' });
        };
        bar.append(openBtn);
      }
      gs.replaceChildren(bar);
      gs.hidden = false;
    } else {
      gs.hidden = true;
    }
    const totalRedacted = Object.values(notesPreview.redacted_counts || {}).reduce((a, b) => a + b, 0);
    $('#notes-preview-stats').textContent = `${notesPreview.passage_count} passages · ${notesPreview.char_count} chars · ${totalRedacted} redacted`;
    $('#notes-preview-digest').textContent = `sha256: ${notesPreview.sha256.slice(0, 16)}…`;
    $('#notes-consent-preview').textContent = notesPreview.outgoing_text;
    const clips = notesPreview.audio_clips || [];
    const excls = notesPreview.excluded_ranges || [];
    const ambig = notesPreview.ambiguous_cuts || [];
    $('#notes-clip-stats').textContent = `${clips.length} clip${clips.length === 1 ? '' : 's'} · ${Math.round(notesPreview.audio_seconds || 0)}s audio · ${((notesPreview.audio_bytes || 0) / (1024 * 1024)).toFixed(2)} MiB`;
    $('#notes-cost-retention').textContent = `${notesPreview.estimated_cost || '$0 offline'} · ${notesPreview.retention_note || 'Local only'}`;
    const exclBox = $('#notes-excluded-list');
    const exclNodes = [];
    ambig.forEach(a => exclNodes.push(element('small', `Blocked cut: ${a.reason}`, 'warn-text')));
    excls.forEach(r => exclNodes.push(element('small', `Excluded audio ${time(r.start)}–${time(r.end)}: ${r.reason}`, 'muted-small')));
    exclBox.replaceChildren(...exclNodes);
    const clipList = $('#notes-clip-list');
    clipList.replaceChildren(...clips.map(c => {
      const row = element('div', null, 'notes-clip-row');
      row.append(element('span', `${c.clip_id}: ${time(c.start)}–${time(c.end)} (${c.duration.toFixed(1)}s · ${(c.size_bytes / 1024).toFixed(0)} KiB)`));
      if (chapter?.seconds) {
        const playBtn = element('button', 'Play clip');
        playBtn.type = 'button';
        playBtn.onclick = () => playClipPreview(c.start, c.end);
        row.append(playBtn);
      }
      return row;
    }));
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
      notice('Study notes saved locally.');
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
