(() => {
  const form = document.getElementById('emailChangeForm');
  if (!form) return;

  const modeButtons = [...document.querySelectorAll('[data-personal-mode]')];
  const panels = [...document.querySelectorAll('[data-personal-panel]')];
  const emailSubmit = document.getElementById('submit');
  const twofaSubmit = document.getElementById('twofaSubmit');
  const passwordSubmit = document.getElementById('passwordSubmit');
  const exportButton = document.getElementById('exportChangedAccounts');
  const resultPanel = document.getElementById('personalInfoResults');
  const resultBody = document.getElementById('personalResultBody');
  const resultEmpty = document.getElementById('personalResultEmpty');
  const codexPanel = document.getElementById('personalInfoCodexResults');
  const codexResultBody = document.getElementById('personalCodexResultBody');
  const codexStatus = document.getElementById('personalCodexStatus');
  const codexAvailability = document.getElementById('loginCodexAfterChangeAvailability');
  const status = document.getElementById('status');
  const submitted = document.getElementById('personalSubmitted');
  const running = document.getElementById('personalRunning');
  const pending = document.getElementById('personalPending');
  const succeeded = document.getElementById('personalSucceeded');
  const failed = document.getElementById('personalFailed');
  const retryAllButton = document.getElementById('personalRetryFailed');
  const loginCodexAfterChange = document.getElementById('loginCodexAfterChange');
  const codexAvailable = Boolean(loginCodexAfterChange && !loginCodexAfterChange.disabled);
  let activeMode = 'email';
  let twofaProgressBatchId = '';
  let passwordProgressBatchId = '';
  let twofaRetryActive = false;
  let passwordRetryActive = false;
  let exportBatchId = '';
  let exportableCount = 0;
  let progressTimer = null;
  let submittedCodexOption = false;

  const escapeHtml = (value) => String(value ?? '')
    .replaceAll('&', '&amp;')
    .replaceAll('<', '&lt;')
    .replaceAll('>', '&gt;')
    .replaceAll('"', '&quot;')
    .replaceAll("'", '&#039;');

  const setMode = (mode) => {
    activeMode = mode === 'twofa' ? 'twofa' : mode === 'password' ? 'password' : 'email';
    modeButtons.forEach((button) => {
      const active = button.dataset.personalMode === activeMode;
      button.classList.toggle('is-active', active);
      button.setAttribute('aria-selected', String(active));
    });
    panels.forEach((panel) => {
      const active = panel.dataset.personalPanel === activeMode;
      panel.classList.toggle('is-hidden', !active);
      panel.setAttribute('aria-hidden', String(!active));
    });
    exportButton.hidden = activeMode === 'password';
    exportButton.textContent = activeMode === 'twofa'
      ? 'Xuất ACCOUNT | PASS | 2FA'
      : 'Xuất tài khoản đã đổi';
  };

  const setStatus = (message, isError = false) => {
    status.className = `personal-info-status${isError ? ' is-error' : ''}`;
    status.textContent = message;
  };

  const resultStatus = (result) => {
    const value = result && (result.status || result.change_status);
    if (value === 'success') {
      return { label: 'Thành công', className: 'is-success' };
    }
    if (value === 'partial_failure') {
      return { label: 'Một phần', className: 'is-partial' };
    }
    if (value === 'queued') {
      return { label: 'Đang chờ', className: 'is-pending' };
    }
    if (value === 'running') {
      return { label: 'Đang xử lý', className: 'is-running' };
    }
    return { label: 'Lỗi', className: 'is-failed' };
  };

  const planCell = (result) => {
    const planCheck = result && result.plan_check;
    if (!planCheck || !planCheck.accepted) return '<span class="personal-info-no-action">-</span>';
    if (!planCheck.ok) return '<span class="personal-info-result-status is-failed">Kiểm tra lỗi</span>';
    const plan = String(planCheck.current_plan_type || 'unknown');
    const label = plan.charAt(0).toUpperCase() + plan.slice(1);
    const trial = planCheck.plus_trial_eligible ? ' <span class="personal-info-plan-trial">+Plus trial</span>' : '';
    return `<span class="personal-info-plan">${escapeHtml(label)}${trial}</span>`;
  };

  const canRetry = (result, mode) => {
    if (result.retryable === false) return false;
    if (mode === 'twofa' && result.security_cleanup_required === true) {
      return result.retryable === true && result.security_cleanup?.status === 'failed'
        && result.security_cleanup.retryable === true;
    }
    return true;
  };

  const cleanupDetail = (result) => {
    const cleanup = result.security_cleanup;
    if (!cleanup || typeof cleanup !== 'object') return '';
    const count = Number.isSafeInteger(cleanup.removed_count) && cleanup.removed_count >= 0
      ? `đã xóa ${cleanup.removed_count} passkey` : 'đã xác nhận xóa passkey';
    const passkeys = cleanup.passkeys_removed === true ? count : 'chưa xác nhận xóa passkey';
    const logout = cleanup.logout_all_confirmed === true ? 'đã xác nhận đăng xuất tất cả' : 'chưa xác nhận đăng xuất tất cả';
    const outcome = cleanup.status === 'complete' ? 'Dọn bảo mật hoàn tất'
      : cleanup.status === 'uncertain' ? 'Trạng thái dọn bảo mật chưa chắc chắn' : 'Dọn bảo mật chưa hoàn tất';
    return `${outcome}: ${passkeys}; ${logout}.`;
  };

  const diagnosticDetail = (result, fallback) => {
    const diagnostic = result?.diagnostic || result?.security_cleanup?.diagnostic;
    if (!diagnostic || typeof diagnostic !== 'object') return fallback;
    const code = String(diagnostic.code || '').trim();
    const message = String(diagnostic.message || '').trim();
    if (!code || !message) return fallback;
    return `<div class="personal-info-diagnostic"><strong>${escapeHtml(message)}</strong><code>${escapeHtml(code)}</code></div>`;
  };

  const isExportableResult = (result, mode) => {
    const state = result && (result.status || result.change_status);
    if (state !== 'success') return false;
    if (mode !== 'twofa') return typeAccountId(result.account_id);
    if (typeAccountId(result.account_id) !== true || result.persisted !== true
      || result.access_token_saved !== true || result.security_cleanup_required !== true) return false;
    const cleanup = result.security_cleanup;
    return cleanup && cleanup.status === 'complete'
      && cleanup.passkeys_removed === true
      && cleanup.logout_all_confirmed === true
      && Number.isSafeInteger(cleanup.removed_count) && cleanup.removed_count >= 0;
  };

  const typeAccountId = (value) => Number.isSafeInteger(value) && value > 0;

  const renderResults = (payload, mode) => {
    const resultList = Array.isArray(payload.results) ? payload.results : [];
    if (codexResultBody) codexResultBody.innerHTML = '';
    const successfulResults = resultList.filter((result) => (result.status || result.change_status) === 'success');
    const exportableResults = resultList.filter((result) => isExportableResult(result, mode));
    const batchDone = mode === 'twofa' || mode === 'password'
      ? ['completed', 'failed'].includes(payload.status)
      : true;
    const retryActive = mode === 'twofa' ? twofaRetryActive : mode === 'password' ? passwordRetryActive : false;
    exportBatchId = mode === 'password' ? '' : (batchDone ? String(payload.change_batch_id || '') : '');
    const reportedExportableCount = Number.isInteger(Number(payload.exportable_count))
      ? Math.max(0, Number(payload.exportable_count))
      : exportableResults.length;
    exportableCount = mode === 'password' || !batchDone
      ? 0
      : Math.min(reportedExportableCount, exportableResults.length);

    submitted.textContent = String(payload.submitted ?? resultList.length);
    if (running) running.textContent = String(payload.running ?? resultList.filter((result) => result.status === 'running').length);
    if (pending) pending.textContent = String(payload.pending ?? resultList.filter((result) => result.status === 'queued').length);
    succeeded.textContent = String(payload.succeeded ?? successfulResults.length);
    failed.textContent = String(payload.failed ?? resultList.filter((result) => ['failed', 'partial_failure'].includes(result.status || result.change_status)).length);
    if (codexPanel && codexResultBody && submittedCodexOption) {
      const codexRows = resultList.map((result) => {
        const changeState = result.status || result.change_status;
        const codex = result.codex || {
          status: ['failed', 'partial_failure'].includes(changeState) ? 'skipped' : 'waiting_change',
          ok: false,
        };
        const skippedBeforeChange = changeState === 'failed' || (changeState === 'partial_failure' && result.twofa_updated !== true);
        const mapping = codex.status === 'running' ? ['Đang đăng nhập Codex', 'is-running']
          : codex.status === 'success' ? ['Codex thành công', 'is-success']
            : codex.status === 'receipt' ? ['Codex hoàn tất (callback)', 'is-success']
              : codex.status === 'skipped' && skippedBeforeChange ? ['Bỏ qua: đổi thông tin chưa thành công', 'is-pending']
                : codex.status === 'skipped' ? ['Bỏ qua: phiên không hỗ trợ route Codex', 'is-pending']
                  : codex.status === 'failed' ? ['Codex thất bại', 'is-failed']
                    : ['Đang chờ đổi thông tin', 'is-pending'];
        const reason = codex.reason || mapping[0];
        const account = mode === 'email' ? (result.new_email || result.email || result.old_email) : result.email;
        return `<tr><td>${escapeHtml(account || '-')}</td><td><span class="personal-info-result-status ${mapping[1]}">${mapping[0]}</span></td><td>${escapeHtml(reason)}</td></tr>`;
      });
      codexResultBody.innerHTML = codexRows.join('');
      codexPanel.hidden = false;
      if (codexStatus) {
        const successes = resultList.filter((result) => ['success', 'receipt'].includes(result.codex?.status)).length;
        const errors = resultList.filter((result) => result.codex?.status === 'failed').length;
        const active = resultList.filter((result) => result.codex?.status === 'running').length;
        codexStatus.textContent = `Codex: ${successes} hoàn tất, ${active} đang chạy, ${errors} lỗi.`;
        codexStatus.classList.toggle('is-error', errors > 0);
      }
    } else if (codexPanel) {
      codexPanel.hidden = true;
    }
    resultBody.innerHTML = resultList.map((result, index) => {
      const state = resultStatus(result);
      const account = mode === 'email'
        ? `${result.old_email || result.email || '-'} -> ${result.new_email || '-'}`
        : (result.email || '-');
      const planQueued = mode === 'twofa' && result.plan_check && result.plan_check.accepted && !result.plan_check.ok;
      const detailText = result.detail || result.error || result.warning || (state.className === 'is-success'
        ? (mode === 'password' ? 'Đã đổi mật khẩu.' : planQueued ? 'Đã cập nhật dữ liệu tài khoản. Đang kiểm tra loại gói.' : 'Đã cập nhật dữ liệu tài khoản.')
        : state.className === 'is-pending' ? 'Đang chờ luồng xử lý.'
          : state.className === 'is-running' ? 'Đang xử lý.'
            : 'Không hoàn tất.');
      const cleanupOnlyNote = mode === 'twofa' && result.rotation_skipped === true
        ? 'Lần chạy này chỉ tiếp tục dọn bảo mật; mã 2FA đã lưu không được thay đổi.'
        : '';
      const detail = escapeHtml([cleanupOnlyNote, detailText].filter(Boolean).join(' '));
      const diagnostic = mode === 'twofa' ? diagnosticDetail(result, '') : '';
      const cleanup = mode === 'twofa' ? cleanupDetail(result) : '';
      const action = mode === 'email' ? 'Đổi email' : mode === 'password' ? 'Đổi mật khẩu' : 'Đổi 2FA';
      const rawResultIndex = Number(result.index);
      const rowIndex = Number.isInteger(rawResultIndex) && rawResultIndex >= 0 ? rawResultIndex : index;
      const retryLabel = result.security_cleanup_required === true ? 'Thử lại dọn bảo mật' : 'Thử lại';
      const retryButton = mode === 'twofa'
        ? `<button type="button" class="personal-info-retry" data-twofa-retry-index="${rowIndex}">${retryLabel}</button>`
        : `<button type="button" class="personal-info-retry" data-password-retry-index="${rowIndex}">Thử lại</button>`;
      // Khi một retry đang chạy (batch tạm về running), các row lỗi khác
      // vẫn phải giữ nút thử lại để có thể chạy song song.
      const retryAllowed = batchDone || retryActive;
      const retryAction = retryAllowed && result.retryable !== false && canRetry(result, mode)
        && (mode === 'twofa' || mode === 'password')
        && ['is-failed', 'is-partial'].includes(state.className)
        ? retryButton
        : '<span class="personal-info-no-action">-</span>';
      const parts = [detail, escapeHtml(cleanup), diagnostic].filter(Boolean).join(' ');
      return `<tr><td>${escapeHtml(account)}</td><td>${action}</td><td><span class="personal-info-result-status ${state.className}">${state.label}</span></td><td>${planCell(result)}</td><td class="wrap personal-info-result-detail">${parts}</td><td>${retryAction}</td></tr>`;
    }).join('');
    resultEmpty.hidden = resultList.length > 0;
    resultPanel.hidden = false;
    exportButton.disabled = !exportBatchId || exportableCount === 0;
    if (retryAllButton) {
      const showRetryAll = (mode === 'twofa' || mode === 'password')
        && batchDone
        && resultList.some((result) => ['failed', 'partial_failure'].includes(result.status || result.change_status));
      const hasRetryableRow = resultList.some((result) => (
        ['failed', 'partial_failure'].includes(result.status || result.change_status) && canRetry(result, mode)
      ));
      retryAllButton.hidden = !showRetryAll;
      retryAllButton.disabled = !showRetryAll || !hasRetryableRow;
    }
  };

  const showRequestError = (message) => {
    resultPanel.hidden = false;
    resultBody.innerHTML = '';
    resultEmpty.hidden = false;
    if (codexResultBody) codexResultBody.innerHTML = '';
    if (codexPanel) codexPanel.hidden = true;
    submitted.textContent = '0';
    if (running) running.textContent = '0';
    if (pending) pending.textContent = '0';
    succeeded.textContent = '0';
    failed.textContent = '0';
    exportBatchId = '';
    twofaProgressBatchId = '';
    passwordProgressBatchId = '';
    twofaRetryActive = false;
    passwordRetryActive = false;
    exportableCount = 0;
    exportButton.disabled = true;
    if (retryAllButton) {
      retryAllButton.hidden = true;
      retryAllButton.disabled = true;
    }
    setStatus(message, true);
  };

  const stopProgressPolling = () => {
    if (progressTimer) {
      clearTimeout(progressTimer);
      progressTimer = null;
    }
  };

  const pollTwofaProgress = async (batchId) => {
    twofaProgressBatchId = String(batchId || '');
    const poll = async () => {
      try {
        const response = await fetch(`/api/accounts/change-twofa-status?batch_id=${encodeURIComponent(batchId)}`, {
          credentials: 'same-origin',
          cache: 'no-store',
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
          const error = new Error(payload.error || 'Không thể đọc tiến độ đổi 2FA');
          error.status = response.status;
          throw error;
        }
        if (twofaProgressBatchId !== String(batchId)) return;
        renderResults(payload, 'twofa');
        const done = payload.status === 'completed' || payload.status === 'failed';
        if (!done) {
          progressTimer = setTimeout(poll, 1000);
          return;
        }
        stopProgressPolling();
        twofaRetryActive = false;
        if (payload.batch_error) {
          setStatus(`Batch đổi 2FA gặp lỗi: ${payload.batch_error}`, true);
          return;
        }
        const exportMessage = exportableCount ? ` Có thể xuất ${exportableCount} tài khoản đã cập nhật.` : '';
        setStatus(`Hoàn tất ${payload.succeeded || 0}/${payload.submitted || 0} tài khoản.${payload.failed ? ' Có tài khoản lỗi, xem chi tiết bên dưới.' : ''}${exportMessage}`, Boolean(payload.failed));
      } catch (error) {
        if (twofaProgressBatchId !== String(batchId)) return;
        const message = error instanceof Error ? error.message : 'Không thể đọc tiến độ đổi 2FA';
        const statusCode = Number(error && error.status);
        if (statusCode >= 400 && statusCode < 500) {
          stopProgressPolling();
          setStatus(message, true);
          return;
        }
        setStatus(`${message}. Sẽ tự động thử đọc lại...`, true);
        progressTimer = setTimeout(poll, 1500);
      }
    };
    await poll();
  };

  const retryTwofaRow = async (batchId, index, button) => {
    button.disabled = true;
    setStatus('Đang chạy lại quy trình 2FA...');
    try {
      const credentials = document.getElementById('twofaCredentials').value.trim();
      if (!credentials) throw new Error('Hãy nhập lại danh sách tài khoản cần đổi 2FA để thử lại');
      const response = await fetch('/api/accounts/change-twofa-retry', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ batch_id: batchId, index, credentials }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.error || 'Không thể thử lại đổi 2FA');
      twofaRetryActive = true;
      renderResults(payload, 'twofa');
      // Một vòng poll là đủ; retry song song chỉ cập nhật row trong cùng batch.
      if (!progressTimer) await pollTwofaProgress(batchId);
    } catch (error) {
      button.disabled = false;
      setStatus(error instanceof Error ? error.message : 'Không thể thử lại đổi 2FA', true);
    }
  };

  const retryAllTwofaFailed = async (batchId) => {
    retryAllButton.disabled = true;
    setStatus('Đang thử lại toàn bộ tài khoản lỗi (đổi 2FA)...');
    try {
      const credentials = document.getElementById('twofaCredentials').value.trim();
      if (!credentials) throw new Error('Hãy nhập lại danh sách tài khoản cần đổi 2FA để thử lại');
      const response = await fetch('/api/accounts/change-twofa-retry-failed', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({
          batch_id: batchId,
          credentials,
          workers: Number(document.getElementById('twofaWorkers').value || 1),
        }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.error || 'Không thể thử lại các tài khoản lỗi');
      twofaRetryActive = true;
      renderResults(payload, 'twofa');
      if (!progressTimer) await pollTwofaProgress(batchId);
    } catch (error) {
      retryAllButton.disabled = false;
      setStatus(error instanceof Error ? error.message : 'Không thể thử lại các tài khoản lỗi', true);
    }
  };

  const pollPasswordProgress = async (batchId) => {
    passwordProgressBatchId = String(batchId || '');
    const poll = async () => {
      try {
        const response = await fetch(`/api/accounts/change-password-status?batch_id=${encodeURIComponent(batchId)}`, {
          credentials: 'same-origin',
          cache: 'no-store',
        });
        const payload = await response.json().catch(() => ({}));
        if (!response.ok) {
          const error = new Error(payload.error || 'Không thể đọc tiến độ đổi mật khẩu');
          error.status = response.status;
          throw error;
        }
        if (passwordProgressBatchId !== String(batchId)) return;
        renderResults(payload, 'password');
        const done = payload.status === 'completed' || payload.status === 'failed';
        if (!done) {
          progressTimer = setTimeout(poll, 1000);
          return;
        }
        stopProgressPolling();
        passwordRetryActive = false;
        if (payload.batch_error) {
          setStatus(`Batch đổi mật khẩu gặp lỗi: ${payload.batch_error}`, true);
          return;
        }
        setStatus(`Hoàn tất ${payload.succeeded || 0}/${payload.submitted || 0} tài khoản.${payload.failed ? ' Có tài khoản lỗi, xem chi tiết bên dưới.' : ''}`, Boolean(payload.failed));
      } catch (error) {
        if (passwordProgressBatchId !== String(batchId)) return;
        const message = error instanceof Error ? error.message : 'Không thể đọc tiến độ đổi mật khẩu';
        const statusCode = Number(error && error.status);
        if (statusCode >= 400 && statusCode < 500) {
          stopProgressPolling();
          setStatus(message, true);
          return;
        }
        setStatus(`${message}. Sẽ tự động thử đọc lại...`, true);
        progressTimer = setTimeout(poll, 1500);
      }
    };
    await poll();
  };

  const retryPasswordRow = async (batchId, index, button) => {
    button.disabled = true;
    setStatus('Đang thử lại đổi mật khẩu...');
    try {
      const response = await fetch('/api/accounts/change-password-retry', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ batch_id: batchId, index }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.error || 'Không thể thử lại đổi mật khẩu');
      passwordRetryActive = true;
      renderResults(payload, 'password');
      // Một vòng poll là đủ; retry song song chỉ cập nhật row trong cùng batch.
      if (!progressTimer) await pollPasswordProgress(batchId);
    } catch (error) {
      button.disabled = false;
      setStatus(error instanceof Error ? error.message : 'Không thể thử lại đổi mật khẩu', true);
    }
  };

  const retryAllPasswordFailed = async (batchId) => {
    retryAllButton.disabled = true;
    setStatus('Đang thử lại toàn bộ tài khoản lỗi (đổi mật khẩu)...');
    try {
      const response = await fetch('/api/accounts/change-password-retry-failed', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({
          batch_id: batchId,
          workers: Number(document.getElementById('passwordWorkers').value || 1),
        }),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.error || 'Không thể thử lại các tài khoản lỗi');
      passwordRetryActive = true;
      renderResults(payload, 'password');
      if (!progressTimer) await pollPasswordProgress(batchId);
    } catch (error) {
      retryAllButton.disabled = false;
      setStatus(error instanceof Error ? error.message : 'Không thể thử lại các tài khoản lỗi', true);
    }
  };

  const requestChange = async (mode) => {
    const isTwofa = mode === 'twofa';
    const isPassword = mode === 'password';
    const activeSubmit = isTwofa ? twofaSubmit : isPassword ? passwordSubmit : emailSubmit;
    const credentials = document.getElementById(isTwofa ? 'twofaCredentials' : isPassword ? 'passwordCredentials' : 'credentials').value.trim();
    if (!credentials) {
      showRequestError(isTwofa ? 'Hãy nhập danh sách tài khoản cần đổi 2FA.' : isPassword ? 'Hãy nhập danh sách email cần đổi mật khẩu.' : 'Hãy nhập danh sách tài khoản hiện tại.');
      return;
    }

    activeSubmit.disabled = true;
    stopProgressPolling();
    exportBatchId = '';
    twofaProgressBatchId = '';
    passwordProgressBatchId = '';
    twofaRetryActive = false;
    passwordRetryActive = false;
    exportableCount = 0;
    exportButton.disabled = true;
    if (retryAllButton) {
      retryAllButton.hidden = true;
      retryAllButton.disabled = true;
    }
    resultPanel.hidden = true;
    setStatus(isTwofa ? 'Đang đổi 2FA theo từng tài khoản...' : isPassword ? 'Đang đổi mật khẩu theo từng tài khoản...' : 'Đang xử lý đổi email...');
    try {
      const codexOption = Boolean(codexAvailable && loginCodexAfterChange.checked);
      submittedCodexOption = codexOption;
      if (loginCodexAfterChange) loginCodexAfterChange.disabled = true;
      const body = isTwofa
        ? { credentials, workers: Number(document.getElementById('twofaWorkers').value || 1), login_codex_after_change: codexOption }
        : isPassword
          ? { credentials, workers: Number(document.getElementById('passwordWorkers').value || 1), login_codex_after_change: codexOption }
          : {
            credentials,
            gmail_api: document.getElementById('gmailApi').value,
            quota: Number(document.getElementById('quota').value || 1),
            workers: Number(document.getElementById('workers').value || 1),
            login_codex_after_change: codexOption,
          };
      const response = await fetch(isTwofa
        ? '/api/accounts/change-twofa'
        : isPassword ? '/api/accounts/change-password' : '/api/accounts/change-email', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify(body),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        if (isTwofa && payload.batch_id) {
          twofaProgressBatchId = String(payload.batch_id);
          await pollTwofaProgress(payload.batch_id);
          setStatus(payload.error || 'Batch đổi 2FA không khởi động được', true);
          return;
        }
        throw new Error(payload.error || 'Yêu cầu không hoàn tất');
      }
      renderResults(payload, mode);
      if (isTwofa) {
        twofaProgressBatchId = String(payload.batch_id || '');
        setStatus(`Đã nhận ${payload.submitted || 0} tài khoản. Đang theo dõi từng luồng xử lý...`);
        await pollTwofaProgress(payload.batch_id);
      } else if (isPassword) {
        passwordProgressBatchId = String(payload.batch_id || '');
        setStatus(`Đã nhận ${payload.submitted || 0} tài khoản. Đang theo dõi từng luồng xử lý...`);
        await pollPasswordProgress(payload.batch_id);
      } else {
        const exportMessage = exportableCount
          ? ` Có thể xuất ${exportableCount} tài khoản đã cập nhật.`
          : '';
        setStatus(`Hoàn tất ${payload.succeeded}/${payload.submitted} tài khoản.${payload.failed ? ' Có tài khoản lỗi, xem chi tiết bên dưới.' : ''}${exportMessage}`, payload.failed > 0);
      }
    } catch (error) {
      showRequestError(error instanceof Error ? error.message : 'Không thể gửi yêu cầu');
    } finally {
      activeSubmit.disabled = false;
      if (loginCodexAfterChange) loginCodexAfterChange.disabled = !codexAvailable;
    }
  };

  modeButtons.forEach((button) => {
    button.addEventListener('click', () => setMode(button.dataset.personalMode));
  });

  exportButton.addEventListener('click', async () => {
    if (!exportBatchId || !exportableCount) return;
    exportButton.disabled = true;
    try {
      const response = await fetch('/api/accounts/personal-info/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        credentials: 'same-origin',
        body: JSON.stringify({ batch_id: exportBatchId }),
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        throw new Error(payload.error || 'Không thể xuất tài khoản');
      }
      const blob = await response.blob();
      const url = URL.createObjectURL(blob);
      const link = document.createElement('a');
      link.href = url;
      link.download = 'personal-info-updated-accounts.txt';
      document.body.appendChild(link);
      link.click();
      setTimeout(() => {
        link.remove();
        URL.revokeObjectURL(url);
      }, 800);
      setStatus(`Đã xuất ${exportableCount} tài khoản.`);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : 'Không thể xuất tài khoản', true);
    } finally {
      exportButton.disabled = !exportBatchId || exportableCount === 0;
    }
  });

  if (retryAllButton) {
    retryAllButton.addEventListener('click', () => {
      if (activeMode === 'twofa' && twofaProgressBatchId) {
        retryAllTwofaFailed(twofaProgressBatchId);
        return;
      }
      if (activeMode === 'password' && passwordProgressBatchId) {
        retryAllPasswordFailed(passwordProgressBatchId);
      }
    });
  }

  resultBody.addEventListener('click', (event) => {
    const twofaButton = event.target.closest('[data-twofa-retry-index]');
    const passwordButton = event.target.closest('[data-password-retry-index]');
    if (twofaButton && activeMode === 'twofa' && twofaProgressBatchId) {
      const index = Number(twofaButton.dataset.twofaRetryIndex);
      if (!Number.isInteger(index) || index < 0) return;
      retryTwofaRow(twofaProgressBatchId, index, twofaButton);
      return;
    }
    if (!passwordButton || activeMode !== 'password' || !passwordProgressBatchId) return;
    const passwordIndex = Number(passwordButton.dataset.passwordRetryIndex);
    if (!Number.isInteger(passwordIndex) || passwordIndex < 0) return;
    retryPasswordRow(passwordProgressBatchId, passwordIndex, passwordButton);
  });

  form.addEventListener('submit', (event) => {
    event.preventDefault();
    requestChange('email');
  });
  twofaSubmit.addEventListener('click', () => requestChange('twofa'));
  passwordSubmit.addEventListener('click', () => requestChange('password'));
  setMode(activeMode);
})();
