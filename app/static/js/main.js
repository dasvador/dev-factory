// Dev Factory Main JavaScript

// Project management
async function loadProjects() {
    try {
        const response = await fetch('/api/projects/?is_active=true');
        const projects = await response.json();

        const projectList = document.getElementById('projectList');
        if (projectList) {
            // Keep "All Projects" and divider
            projectList.innerHTML = `
                <li><a class="dropdown-item" href="#" onclick="selectProject(null); return false;">All Projects</a></li>
                <li><hr class="dropdown-divider"></li>
            `;

            // Add each project
            projects.forEach(project => {
                const li = document.createElement('li');
                const adminTag = project.db_source_project_id ? ` 🛡(#${project.db_source_project_id} 관리)` : '';
                li.innerHTML = `<a class="dropdown-item" href="#" onclick="selectProject(${project.id}); return false;">
                    <i class="bi bi-${project.project_type === 'fe' ? 'phone' : 'server'} me-1"></i>${project.name} (#${project.id})${adminTag}
                </a>`;
                projectList.appendChild(li);
            });
        }

        // Restore selected project from localStorage
        const selectedProjectId = localStorage.getItem('selectedProjectId');
        if (selectedProjectId) {
            const project = projects.find(p => p.id === parseInt(selectedProjectId));
            if (project) {
                document.getElementById('selectedProjectName').textContent = `${project.name} (#${project.id})`;
            }
        }
    } catch (error) {
        console.error('Error loading projects:', error);
    }
}

async function selectProject(projectId) {
    if (projectId === null) {
        localStorage.removeItem('selectedProjectId');
        document.getElementById('selectedProjectName').textContent = 'All Projects';
    } else {
        localStorage.setItem('selectedProjectId', projectId);
        // Fetch project name from API
        try {
            const response = await fetch(`/api/projects/${projectId}/`);
            const project = await response.json();
            document.getElementById('selectedProjectName').textContent = `${project.name} (#${project.id})`;
        } catch (error) {
            console.error('Error fetching project:', error);
        }
    }

    // Keep an inline project filter (e.g. on the questions page) in sync
    const inlineFilter = document.getElementById('filter-project');
    if (inlineFilter) {
        inlineFilter.value = projectId ? String(projectId) : '';
    }

    // Reload current page data to filter by project
    if (typeof loadTickets === 'function') {
        loadTickets();
    }
    if (typeof loadDashboard === 'function') {
        loadDashboard();
    }
    if (typeof loadSelectedProject === 'function') {
        loadSelectedProject();
    }
    if (typeof loadQuestions === 'function') {
        loadQuestions();
    }
    if (typeof loadSpecPage === 'function') {
        loadSpecPage();
    }
}

function getSelectedProjectId() {
    const projectId = localStorage.getItem('selectedProjectId');
    return projectId ? parseInt(projectId) : null;
}

// Update scheduler status in navbar
async function updateSchedulerStatus() {
    try {
        const [schedulerRes, locksRes] = await Promise.all([
            fetch('/api/scheduler/status'),
            fetch('/api/admin/locks')
        ]);
        const status = await schedulerRes.json();
        const locks = await locksRes.json();

        const ticketLock = locks.find(l => l.executor_type === 'ticket_executor');
        const logLock = locks.find(l => l.executor_type === 'log_monitor');

        const statusEl = document.getElementById('scheduler-status');
        if (statusEl) {
            const ticketIcon = ticketLock?.is_locked
                ? '<i class="bi bi-lock-fill text-warning" title="티켓 실행기 잠금"></i>'
                : '<i class="bi bi-unlock-fill text-success" title="티켓 실행기 활성"></i>';

            // 로그 모니터는 Windows/Mac에서만 표시
            let logMonitorHtml = '';
            if (window.isRunnerSupported) {
                const logIcon = logLock?.is_locked
                    ? '<i class="bi bi-lock-fill text-warning" title="로그 모니터 잠금"></i>'
                    : '<i class="bi bi-unlock-fill text-success" title="로그 모니터 활성"></i>';
                logMonitorHtml = `
                    <span class="badge bg-dark" title="로그 모니터">
                        <i class="bi bi-file-text me-1"></i>${logIcon}
                    </span>
                `;
            }

            statusEl.innerHTML = `
                <span class="badge bg-dark" title="티켓 실행기">
                    <i class="bi bi-ticket-perforated me-1"></i>${ticketIcon}
                </span>
                ${logMonitorHtml}
            `;
        }
    } catch (error) {
        console.error('Error updating scheduler status:', error);
    }
}

// Utility functions
function formatDate(dateString) {
    return new Date(dateString).toLocaleDateString('ko-KR', {
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit'
    });
}

function getStatusBadgeClass(status) {
    const statusMap = {
        'registered': 'warning',
        'processing': 'info',
        'completed': 'success',
        'waiting': 'secondary'
    };
    return statusMap[status] || 'secondary';
}

function getTypeBadgeClass(type) {
    const typeMap = {
        'spec': 'primary',
        'bug': 'danger',
        'fe': 'info',
        'be': 'secondary'
    };
    return typeMap[type] || 'secondary';
}

// Toast notification
function showToast(message, type = 'info') {
    const toastContainer = document.getElementById('toast-container') || createToastContainer();

    const toast = document.createElement('div');
    toast.className = `toast align-items-center text-white bg-${type} border-0`;
    toast.setAttribute('role', 'alert');
    toast.innerHTML = `
        <div class="d-flex">
            <div class="toast-body">${message}</div>
            <button type="button" class="btn-close btn-close-white me-2 m-auto" data-bs-dismiss="toast"></button>
        </div>
    `;

    toastContainer.appendChild(toast);
    const bsToast = new bootstrap.Toast(toast);
    bsToast.show();

    toast.addEventListener('hidden.bs.toast', () => toast.remove());
}

function createToastContainer() {
    const container = document.createElement('div');
    container.id = 'toast-container';
    container.className = 'toast-container position-fixed bottom-0 end-0 p-3';
    document.body.appendChild(container);
    return container;
}

// Clipboard helper — falls back to execCommand for non-secure (HTTP) contexts.
// On success, the optional `btn` briefly shows a "복사됨" confirmation.
async function copyToClipboard(text, btn) {
    const ok = await _writeClipboard(text);
    if (ok && btn) {
        const original = btn.innerHTML;
        btn.innerHTML = '<i class="bi bi-check2 me-1"></i>복사됨';
        btn.disabled = true;
        setTimeout(() => {
            btn.innerHTML = original;
            btn.disabled = false;
        }, 1500);
    } else if (!ok) {
        alert('클립보드 복사에 실패했습니다.');
    }
}

async function _writeClipboard(text) {
    // 1) Modern Clipboard API (HTTPS / localhost)
    if (navigator.clipboard && window.isSecureContext) {
        try {
            await navigator.clipboard.writeText(text);
            return true;
        } catch (e) {
            console.warn('navigator.clipboard.writeText failed:', e);
        }
    }
    // 2) execCommand fallback — must use a properly selectable textarea.
    // opacity:0 / display:none make some browsers refuse the selection;
    // place it off-screen on the X-axis but on-screen on Y to avoid scroll jump.
    // IMPORTANT: Bootstrap 5 modals trap focus via a document-level focusin
    // listener. If the textarea is appended outside the open modal, focus is
    // immediately yanked back to the modal, the selection becomes empty, and
    // execCommand('copy') silently copies nothing. Append inside the open
    // modal to bypass the focus trap.
    const openModal = document.querySelector('.modal.show');
    const container = openModal || document.body;
    const ta = document.createElement('textarea');
    ta.value = text;
    ta.setAttribute('readonly', '');
    ta.style.position = 'absolute';
    ta.style.left = '-9999px';
    ta.style.top = (window.pageYOffset || document.documentElement.scrollTop) + 'px';
    container.appendChild(ta);
    const prevActive = document.activeElement;
    let ok = false;
    try {
        ta.focus();
        ta.select();
        ta.setSelectionRange(0, text.length);  // iOS
        ok = document.execCommand('copy');
    } catch (e) {
        console.error('execCommand copy failed:', e);
    } finally {
        container.removeChild(ta);
        // Restore focus so modal Tab-trap etc. stays consistent
        if (prevActive && typeof prevActive.focus === 'function') {
            try { prevActive.focus(); } catch (_) {}
        }
    }
    return ok;
}

// Attachment management
let uploadedAttachments = [];

async function uploadAttachment(file) {
    const formData = new FormData();
    formData.append('file', file);

    try {
        const res = await fetch('/api/attachments/upload', {
            method: 'POST',
            body: formData
        });

        if (!res.ok) {
            const error = await res.json();
            throw new Error(error.detail || '업로드 실패');
        }

        return await res.json();
    } catch (error) {
        console.error('Attachment upload error:', error);
        throw error;
    }
}

async function handleAttachmentUpload(files) {
    const previewContainer = document.getElementById('attachment-preview');
    if (!previewContainer) return;

    for (const file of files) {
        // Validate file size (200MB)
        if (file.size > 200 * 1024 * 1024) {
            showToast('파일 크기는 200MB 이하여야 합니다.', 'warning');
            continue;
        }

        // Show uploading indicator
        const tempId = Date.now();
        const uploadingDiv = document.createElement('div');
        uploadingDiv.id = `uploading-${tempId}`;
        uploadingDiv.className = 'position-relative';
        uploadingDiv.innerHTML = `
            <div class="border rounded p-2" style="width: 80px; height: 80px;">
                <div class="d-flex justify-content-center align-items-center h-100">
                    <div class="spinner-border spinner-border-sm text-primary" role="status"></div>
                </div>
            </div>
        `;
        previewContainer.appendChild(uploadingDiv);

        try {
            const result = await uploadAttachment(file);
            uploadedAttachments.push(result);

            // Determine file icon based on content type
            const isImage = result.content_type && result.content_type.startsWith('image/');
            let previewHtml = '';

            if (isImage) {
                // Image preview
                previewHtml = `
                    <img src="${result.url}" class="rounded" style="width: 80px; height: 80px; object-fit: cover;" alt="${result.original_filename}">
                `;
            } else {
                // File icon based on type
                let iconClass = 'bi-file-earmark';
                if (result.content_type) {
                    if (result.content_type.includes('pdf')) iconClass = 'bi-file-earmark-pdf';
                    else if (result.content_type.includes('word') || result.content_type.includes('document')) iconClass = 'bi-file-earmark-word';
                    else if (result.content_type.includes('excel') || result.content_type.includes('spreadsheet')) iconClass = 'bi-file-earmark-excel';
                    else if (result.content_type.includes('text')) iconClass = 'bi-file-earmark-text';
                    else if (result.content_type.includes('zip') || result.content_type.includes('compressed')) iconClass = 'bi-file-earmark-zip';
                }

                previewHtml = `
                    <div class="border rounded d-flex flex-column justify-content-center align-items-center" style="width: 80px; height: 80px; background-color: #f8f9fa;">
                        <i class="bi ${iconClass} text-primary" style="font-size: 2rem;"></i>
                        <small class="text-muted mt-1" style="font-size: 0.6rem; text-align: center; width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; padding: 0 4px;" title="${result.original_filename}">${result.original_filename}</small>
                    </div>
                `;
            }

            // Replace uploading indicator with preview
            uploadingDiv.innerHTML = `
                ${previewHtml}
                <button type="button" class="btn btn-danger btn-sm position-absolute top-0 end-0"
                        style="padding: 0 4px; line-height: 1.2; transform: translate(30%, -30%);"
                        onclick="removeAttachment(${result.id}, this.parentElement)">
                    <i class="bi bi-x"></i>
                </button>
            `;
        } catch (error) {
            uploadingDiv.remove();
            showToast(`업로드 실패: ${error.message}`, 'danger');
        }
    }
}

async function removeAttachment(attachmentId, element) {
    try {
        await fetch(`/api/attachments/${attachmentId}`, { method: 'DELETE' });
        uploadedAttachments = uploadedAttachments.filter(a => a.id !== attachmentId);
        element.remove();
    } catch (error) {
        console.error('Failed to remove attachment:', error);
        showToast('첨부파일 삭제 실패', 'danger');
    }
}

let attachmentUploadInitialized = false;

function initAttachmentUpload() {
    if (attachmentUploadInitialized) {
        return;
    }

    const dropzone = document.getElementById('attachment-dropzone');
    const fileInput = document.getElementById('attachment-file-input');

    if (!dropzone || !fileInput) {
        console.warn('[Attachment] Dropzone or fileInput not found, will retry on modal show');
        return;
    }

    console.log('[Attachment] Initializing upload handlers');
    attachmentUploadInitialized = true;

    // Prevent browser from opening dropped files (document level)
    ['dragenter', 'dragover', 'dragleave', 'drop'].forEach(eventName => {
        document.body.addEventListener(eventName, (e) => {
            e.preventDefault();
            e.stopPropagation();
        }, false);
    });

    // Click to upload (ignore if clicking on the file input itself)
    dropzone.onclick = function(e) {
        if (e.target === fileInput) {
            return; // Ignore clicks on the file input to prevent double trigger
        }
        console.log('[Attachment] Dropzone clicked');
        e.preventDefault();
        e.stopPropagation();
        fileInput.click();
    };

    // File input change
    fileInput.onchange = function(e) {
        console.log('[Attachment] Files selected:', e.target.files.length);
        if (e.target.files.length > 0) {
            handleAttachmentUpload(e.target.files);
            e.target.value = ''; // Reset input
        }
    };

    // Drag and drop on dropzone
    dropzone.ondragenter = function(e) {
        e.preventDefault();
        e.stopPropagation();
        this.classList.add('bg-light');
        this.style.borderColor = '#0d6efd';
    };

    dropzone.ondragover = function(e) {
        e.preventDefault();
        e.stopPropagation();
        this.classList.add('bg-light');
    };

    dropzone.ondragleave = function(e) {
        e.preventDefault();
        e.stopPropagation();
        this.classList.remove('bg-light');
        this.style.borderColor = '';
    };

    dropzone.ondrop = function(e) {
        e.preventDefault();
        e.stopPropagation();
        this.classList.remove('bg-light');
        this.style.borderColor = '';
        console.log('[Attachment] Files dropped:', e.dataTransfer.files.length);
        const files = e.dataTransfer.files;
        if (files.length > 0) {
            handleAttachmentUpload(files);
        }
    };

    console.log('[Attachment] Upload handlers initialized successfully');
}

function clearAttachments() {
    uploadedAttachments = [];
    const previewContainer = document.getElementById('attachment-preview');
    if (previewContainer) {
        previewContainer.innerHTML = '';
    }
}

let autoRegisterPollInterval = null;

function onAutoRegisterCategoryChange() {
    const isDbOp = document.getElementById('auto-register-category')?.value === 'db_operation';
    const hint = document.getElementById('db-operation-hint');
    if (hint) hint.style.display = isDbOp ? 'block' : 'none';
    const textarea = document.getElementById('auto-register-text');
    if (textarea) {
        textarea.placeholder = isDbOp
            ? '예시) care_plans 테이블의 더미 데이터를 전부 삭제해줘\n(또는 CSV를 첨부하고 "첨부 CSV를 products 테이블에 넣어줘")\n— SQL을 직접 쓰려면 ```sql 블록으로 작성'
            : '예시) 프론트엔드 로그인 폼에 로딩 스피너 추가하고 테스트 코드도 보완해줘';
    }
    // AI model selection is irrelevant for DB operations (SQL is generated at run time)
    const modelGroup = document.getElementById('auto-register-model')?.closest('.mb-3');
    if (modelGroup) modelGroup.style.display = isDbOp ? 'none' : 'block';
}

async function autoRegisterTicket() {
    const textarea = document.getElementById('auto-register-text');
    const projectSelect = document.getElementById('auto-register-project');
    if (!textarea || !projectSelect) return;

    const freeText = textarea.value.trim();
    const projectId = projectSelect.value ? parseInt(projectSelect.value) : null;

    if (!freeText) {
        alert('설명을 입력해주세요.');
        return;
    }

    // Button should be disabled if no project is selected, but check anyway
    if (!projectId) {
        return;
    }

    const submitBtn = document.getElementById('auto-register-submit');
    if (!submitBtn) return;
    const originalText = submitBtn.innerHTML;
    submitBtn.disabled = true;
    submitBtn.innerHTML = '<span class="spinner-border spinner-border-sm me-1" role="status" aria-hidden="true"></span>등록 중...';

    // Collect attachment IDs
    const attachmentIds = uploadedAttachments.map(a => a.id);

    try {
        const res = await fetch('/api/tickets/auto-register', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                free_text: freeText,
                project_id: projectId,
                attachment_ids: attachmentIds.length > 0 ? attachmentIds : null,
                api_catalogs: getSelectedApisPayload(),
                recommended_model: document.getElementById('auto-register-model')?.value || null,
                category: document.getElementById('auto-register-category')?.value || null,
                data_ownership: document.querySelector('input[name="auto-register-data-ownership"]:checked')?.value || 'none'
            })
        });

        if (!res.ok) {
            let errorMessage = 'Failed to auto-register ticket';
            try {
                const errorData = await res.json();
                errorMessage = errorData.detail || errorMessage;
            } catch (e) {
                // If JSON parsing fails, use text
                const errorText = await res.text();
                errorMessage = errorText || errorMessage;
            }
            throw new Error(errorMessage);
        }

        const result = await res.json();

        // Show toast notification and close modal immediately
        // 사용자 입력 키를 DB에 프로젝트별로 저장
        await saveProjectApiKeys();

        showToast(result.message || '티켓 등록 요청이 접수되었습니다.', 'info');

        // Clear form, attachments, and close modal
        textarea.value = '';
        clearAttachments();
        submitBtn.disabled = false;
        submitBtn.innerHTML = originalText;

        const modal = bootstrap.Modal.getInstance(document.getElementById('autoRegisterModal'));
        modal?.hide();

        // Poll status in background and reload when done
        autoRegisterPollInterval = setInterval(async () => {
            try {
                const statusRes = await fetch('/api/tickets/auto-register/status');
                const status = await statusRes.json();

                // Check if completed
                if (!status.active) {
                    clearInterval(autoRegisterPollInterval);
                    autoRegisterPollInterval = null;

                    showToast(status.status_message || '티켓 생성 완료!', 'success');

                    // Reload dashboard/tickets to show newly created tickets
                    if (typeof loadDashboard === 'function') {
                        await loadDashboard();
                    }
                    if (typeof loadTickets === 'function') {
                        await loadTickets();
                    }
                }
            } catch (e) {
                console.error('Error polling auto-register status:', e);
            }
        }, 1000);

    } catch (error) {
        console.error('Error auto-registering ticket:', error);
        const errorMessage = error.message || '티켓 자동 등록에 실패했습니다.';
        alert(errorMessage);
        submitBtn.disabled = false;
        submitBtn.innerHTML = originalText;
    }
}

// Test Execution Progress Tracking
let currentExecutionId = null;
let progressPollInterval = null;
let latestFailedExecutionId = null;

// Test Failure Warning Banner
async function checkLatestTestFailures() {
    try {
        const res = await fetch('/api/tests/executions/latest');
        if (!res.ok) {
            // API not available, silently ignore
            hideTestFailureWarningBanner();
            return;
        }
        const data = await res.json();

        if (!data.exists) {
            hideTestFailureWarningBanner();
            return;
        }

        // Check if this execution has failures
        if (data.has_failures && data.status === 'completed') {
            // Check if user has dismissed this specific execution's warning
            const dismissedExecutionId = localStorage.getItem('dismissedTestFailureExecutionId');
            if (dismissedExecutionId === data.execution_id) {
                hideTestFailureWarningBanner();
                return;
            }

            latestFailedExecutionId = data.execution_id;
            showTestFailureWarningBanner(data);
        } else {
            hideTestFailureWarningBanner();
        }
    } catch (error) {
        // Silently ignore - API may not be available
    }
}

function showTestFailureWarningBanner(data) {
    const banner = document.getElementById('test-failure-warning-banner');
    const info = document.getElementById('test-failure-info');
    if (banner && info) {
        info.textContent = `(${data.app_type.toUpperCase()} 앱 - 실패: ${data.failed_tests}건)`;
        banner.style.display = 'block';
    }
}

function hideTestFailureWarningBanner() {
    const banner = document.getElementById('test-failure-warning-banner');
    if (banner) {
        banner.style.display = 'none';
    }
    latestFailedExecutionId = null;
}

function dismissTestFailureWarning() {
    if (latestFailedExecutionId) {
        localStorage.setItem('dismissedTestFailureExecutionId', latestFailedExecutionId);
    }
    hideTestFailureWarningBanner();
}

async function viewTestFailureReport() {
    if (!latestFailedExecutionId) {
        alert('표시할 리포트가 없습니다.');
        return;
    }

    // Set the execution ID and show the progress modal
    currentExecutionId = latestFailedExecutionId;
    await showTestExecutionProgress();
}

async function checkTestExecutionStatus() {
    try {
        const res = await fetch('/api/tests/executions/active');
        if (!res.ok) {
            // API not available, silently ignore
            hideTestExecutionBanner();
            return;
        }
        const data = await res.json();

        const wasActive = currentExecutionId !== null;

        if (data.active) {
            currentExecutionId = data.execution_id;
            showTestExecutionBanner(data.app_type);
        } else {
            currentExecutionId = null;
            hideTestExecutionBanner();

            // If execution just finished, check for failures
            if (wasActive) {
                await checkLatestTestFailures();
            }
        }
    } catch (error) {
        // Silently ignore - API may not be available
    }
}

function showTestExecutionBanner(appType) {
    const banner = document.getElementById('test-execution-banner');
    const info = document.getElementById('test-execution-info');
    if (banner && info) {
        info.textContent = `- ${appType.toUpperCase()} 앱`;
        banner.style.display = 'block';
    }
}

function hideTestExecutionBanner() {
    const banner = document.getElementById('test-execution-banner');
    if (banner) {
        banner.style.display = 'none';
    }
}

// Helper functions for test execution report (shared with logs.html)
function getExecutionStatusBadgeClass(status) {
    switch (status) {
        case 'running': return 'bg-primary';
        case 'completed': return 'bg-success';
        case 'failed': return 'bg-danger';
        default: return 'bg-secondary';
    }
}

function getTestStatusBadgeClass(status) {
    switch (status) {
        case 'passed': return 'bg-success';
        case 'fixed': return 'bg-warning text-dark';
        case 'deferred': return 'bg-info';
        case 'failed': return 'bg-danger';
        default: return 'bg-secondary';
    }
}

function getFailureReasonText(reason) {
    const reasons = {
        'test_syntax_error': '구문 오류',
        'test_flow_error': '흐름 오류',
        'missing_identifier': '식별자 누락',
        'code_bug': '코드 버그',
        'unknown': '알 수 없음'
    };
    return reasons[reason] || reason || '-';
}

function getFixActionText(action) {
    const actions = {
        'none': '없음',
        'test_fixed': '테스트 수정됨'
    };
    return actions[action] || action || '-';
}

function formatReportTime(isoString) {
    if (!isoString) return '-';
    const [datePart, timePart] = isoString.split('T');
    const [year, month, day] = datePart.split('-');
    const [time] = timePart.split('.');
    const [hour, minute, second] = time.split(':');
    return `${year}. ${month}. ${day}. ${hour}:${minute}:${second}`;
}

async function showTestExecutionProgress() {
    if (!currentExecutionId) {
        alert('표시할 테스트 실행이 없습니다.');
        return;
    }

    const modalElement = document.getElementById('testExecutionProgressModal');
    if (!modalElement) {
        console.error('Progress modal element not found');
        return;
    }

    let modal = bootstrap.Modal.getInstance(modalElement);
    if (!modal) {
        modal = new bootstrap.Modal(modalElement);
    }

    // Reset modal state (with null checks)
    const loadingEl = document.getElementById('progress-report-loading');
    const contentEl = document.getElementById('progress-report-content');
    const errorEl = document.getElementById('progress-report-error');
    if (loadingEl) loadingEl.style.display = 'block';
    if (contentEl) contentEl.style.display = 'none';
    if (errorEl) errorEl.style.display = 'none';

    // Reset collapse state
    const collapseElement = document.getElementById('progressTestResultsCollapse');
    if (collapseElement) {
        const bsCollapse = bootstrap.Collapse.getInstance(collapseElement);
        if (bsCollapse) {
            bsCollapse.hide();
        }
    }

    modal.show();

    // Start polling for updates
    if (progressPollInterval) {
        clearInterval(progressPollInterval);
    }

    await updateProgressModal();
    progressPollInterval = setInterval(updateProgressModal, 3000); // Poll every 3 seconds

    // Stop polling when modal is closed
    document.getElementById('testExecutionProgressModal').addEventListener('hidden.bs.modal', function() {
        if (progressPollInterval) {
            clearInterval(progressPollInterval);
            progressPollInterval = null;
        }
    }, { once: true });
}

async function updateProgressModal() {
    if (!currentExecutionId) return;

    // Helper function for safe element access
    const setElementText = (id, text) => {
        const el = document.getElementById(id);
        if (el) el.textContent = text;
    };
    const setElementStyle = (id, prop, value) => {
        const el = document.getElementById(id);
        if (el) el.style[prop] = value;
    };
    const setElementClass = (id, className) => {
        const el = document.getElementById(id);
        if (el) el.className = className;
    };

    try {
        const res = await fetch(`/api/tests/executions/${currentExecutionId}`);

        if (!res.ok) {
            throw new Error('리포트를 가져오는데 실패했습니다');
        }

        const report = await res.json();

        // Hide loading, show content
        setElementStyle('progress-report-loading', 'display', 'none');
        setElementStyle('progress-report-content', 'display', 'block');

        // Populate report data
        setElementText('progress-execution-id', report.execution_id);

        const appTypeBadge = document.getElementById('progress-app-type');
        if (appTypeBadge) {
            appTypeBadge.textContent = report.app_type.toUpperCase();
            appTypeBadge.className = 'badge bg-info';
        }

        const statusBadge = document.getElementById('progress-status');
        if (statusBadge) {
            statusBadge.textContent = report.status;
            statusBadge.className = `badge ${getExecutionStatusBadgeClass(report.status)}`;
        }

        setElementText('progress-started-time', formatReportTime(report.started_time));
        setElementText('progress-completed-time', report.completed_time ? formatReportTime(report.completed_time) : '진행 중');

        // Error message (if any)
        if (report.error_message) {
            setElementStyle('progress-error-container', 'display', 'block');
            setElementText('progress-error', report.error_message);
        } else {
            setElementStyle('progress-error-container', 'display', 'none');
        }

        // Statistics
        setElementText('progress-total-tests', report.total_tests || 0);
        setElementText('progress-passed-tests', report.passed_tests || 0);
        setElementText('progress-fixed-tests', report.fixed_tests || 0);
        setElementText('progress-failed-tests', report.failed_tests || 0);

        // Test results table
        const tbody = document.getElementById('progress-test-results-table');
        if (tbody) {
            if (report.test_results && report.test_results.length > 0) {
                tbody.innerHTML = report.test_results.map(test => {
                    const commitCell = test.commit_url
                        ? `<a href="${test.commit_url}" target="_blank" class="btn btn-sm btn-outline-success"><i class="bi bi-github"></i></a>`
                        : '-';
                    return `
                    <tr>
                        <td><small>${test.test_name}</small></td>
                        <td><span class="badge ${getTestStatusBadgeClass(test.status)}">${test.status}</span></td>
                        <td><small>${getFailureReasonText(test.failure_reason)}</small></td>
                        <td><small>${getFixActionText(test.fix_action)}</small></td>
                        <td>${commitCell}</td>
                        <td><small>${test.ai_reasoning || '-'}</small></td>
                    </tr>
                `;
                }).join('');
            } else {
                tbody.innerHTML = '<tr><td colspan="6" class="text-center py-3 text-muted">테스트 결과가 없습니다</td></tr>';
            }
        }

        // Stop polling if execution is completed or failed
        if (report.status === 'completed' || report.status === 'failed') {
            if (progressPollInterval) {
                clearInterval(progressPollInterval);
                progressPollInterval = null;
            }
            // Also recheck banner status
            await checkTestExecutionStatus();
        }

    } catch (error) {
        console.error('Error loading test execution report:', error);
        setElementStyle('progress-report-loading', 'display', 'none');
        setElementStyle('progress-report-error', 'display', 'block');
        setElementText('progress-report-error-message', error.message || '리포트 로딩 오류');
    }
}

function updateAutoRegisterSubmitButton() {
    const projectSelect = document.getElementById('auto-register-project');
    const submitBtn = document.getElementById('auto-register-submit');
    if (!projectSelect || !submitBtn) return;

    const hasProject = projectSelect.value !== '';
    submitBtn.disabled = !hasProject;

    // Update preset buttons visibility and state
    const presetContainer = document.getElementById('preset-buttons-container');
    const presetAds = document.getElementById('preset-ads');
    if (!presetContainer || !presetAds) return;

    const selectedOption = projectSelect.options[projectSelect.selectedIndex];
    const isWeb = selectedOption && selectedOption.dataset.projectType === 'web';

    presetContainer.style.display = isWeb ? 'block' : 'none';
    presetAds.disabled = !isWeb;

    updateAdminOwnershipBlock();
}

// 어드민 프로젝트(db_source 있음)를 선택했을 때만 '데이터 저장 위치' 블록을 노출한다.
// 일반 프로젝트를 고르면 숨기고 기본값(none)으로 리셋.
function updateAdminOwnershipBlock() {
    const projectSelect = document.getElementById('auto-register-project');
    const block = document.getElementById('admin-data-ownership-block');
    if (!projectSelect || !block) return;

    const opt = projectSelect.options[projectSelect.selectedIndex];
    const dbSource = opt ? (opt.dataset.dbSource || '') : '';

    if (dbSource) {
        block.style.display = 'block';
        const lbl = document.getElementById('ownership-parent-label');
        if (lbl) lbl.textContent = ` (#${dbSource})`;
    } else {
        block.style.display = 'none';
        const noneRadio = document.getElementById('ownership-none');
        if (noneRadio) noneRadio.checked = true;  // 비-어드민이면 항상 리셋
    }
}

const PRESET_ADS = `아래 광고 스크립트를 추가해줘.

import Script from 'next/script' 필요. layout.tsx(App Router) 또는 _app.tsx(Pages Router)의 <body> 안에 넣으면 됩니다.

<Script
    id="monetag-vignette"
    strategy="afterInteractive"
    dangerouslySetInnerHTML={{
      __html: \\\`(function(s){s.dataset.zone='10748738',s.src='https://gizokraijaw.net/vignette.min.js'})([document.documentElement,
  document.body].filter(Boolean).pop().appendChild(document.createElement('script')))\\\`
    }}
  />
  <Script
    id="monetag-inpage-push"
    strategy="afterInteractive"
    dangerouslySetInnerHTML={{
      __html: \\\`(function(s){s.dataset.zone='10748730',s.src='https://nap5k.com/tag.min.js'})([document.documentElement, document.body].filter(Boolean).pop().appendChild(document.createElement('script')))\\\`
    }}
  />`;

function applyPreset(presetText) {
    const textarea = document.getElementById('auto-register-text');
    if (textarea) {
        textarea.value = presetText;
        textarea.focus();
    }
}

// ===== API Catalog for Auto-Register =====
let _autoRegisterCatalogs = [];
let _selectedApis = []; // [{catalog_id, service_name, has_api_key, has_credentials, auth_type, custom_api_key, custom_client_id, custom_client_secret}, ...]

async function loadApiCatalogsForAutoRegister() {
    const select = document.getElementById('auto-register-api-catalog-select');
    if (!select) return;

    try {
        const response = await fetch('/api/api-catalog/?is_active=true');
        _autoRegisterCatalogs = await response.json();
        rebuildApiCatalogDropdown();
    } catch (error) {
        console.error('Error loading API catalogs:', error);
    }
}

function rebuildApiCatalogDropdown() {
    const select = document.getElementById('auto-register-api-catalog-select');
    if (!select) return;

    const selectedIds = _selectedApis.map(a => a.catalog_id);
    select.innerHTML = '<option value="">API 서비스 선택...</option>';
    _autoRegisterCatalogs.forEach(c => {
        if (selectedIds.includes(c.id)) return; // 이미 추가된 건 제외
        const option = document.createElement('option');
        option.value = c.id;
        option.textContent = `${c.service_name}${c.description ? ' - ' + c.description : ''}`;
        select.appendChild(option);
    });
}

function addSelectedApi() {
    const select = document.getElementById('auto-register-api-catalog-select');
    if (!select || !select.value) return;

    const catalogId = parseInt(select.value);
    if (_selectedApis.find(a => a.catalog_id === catalogId)) return;

    const catalog = _autoRegisterCatalogs.find(c => c.id === catalogId);
    if (!catalog) return;

    const stored = _projectApiKeys[catalogId];
    const isOAuth = catalog.auth_type === 'oauth';
    const entry = {
        catalog_id: catalogId,
        service_name: catalog.service_name,
        has_api_key: catalog.has_api_key,
        has_credentials: catalog.has_credentials,
        auth_type: catalog.auth_type,
        custom_api_key: '',
        custom_client_id: '',
        custom_client_secret: ''
    };
    if (stored && typeof stored === 'object') {
        entry.custom_api_key = stored.api_key || '';
        entry.custom_client_id = stored.client_id || '';
        entry.custom_client_secret = stored.client_secret || '';
    } else if (stored) {
        entry.custom_api_key = stored;
    }
    _selectedApis.push(entry);

    renderSelectedApis();
    rebuildApiCatalogDropdown();
}

function removeSelectedApi(catalogId) {
    _selectedApis = _selectedApis.filter(a => a.catalog_id !== catalogId);
    renderSelectedApis();
    rebuildApiCatalogDropdown();
}

function updateSelectedApiKey(catalogId, value) {
    const api = _selectedApis.find(a => a.catalog_id === catalogId);
    if (api) api.custom_api_key = value;
}

function updateSelectedApiOAuthField(catalogId, field, value) {
    const api = _selectedApis.find(a => a.catalog_id === catalogId);
    if (api) api[field] = value;
}

function applyStoredKey(catalogId) {
    const stored = _projectApiKeys[catalogId];
    if (!stored) return;
    const api = _selectedApis.find(a => a.catalog_id === catalogId);
    if (api) {
        if (typeof stored === 'object') {
            api.custom_api_key = stored.api_key || '';
            api.custom_client_id = stored.client_id || '';
            api.custom_client_secret = stored.client_secret || '';
        } else {
            api.custom_api_key = stored;
        }
        renderSelectedApis();
    }
}

function toggleApiKeyVisibility(catalogId) {
    const input = document.getElementById(`api-key-input-${catalogId}`);
    const icon = document.getElementById(`api-key-icon-${catalogId}`);
    if (!input || !icon) return;
    if (input.type === 'password') {
        input.type = 'text';
        icon.classList.replace('bi-eye', 'bi-eye-slash');
    } else {
        input.type = 'password';
        icon.classList.replace('bi-eye-slash', 'bi-eye');
    }
}

function renderSelectedApis() {
    const container = document.getElementById('selected-api-list');
    if (!container) return;

    if (_selectedApis.length === 0) {
        container.innerHTML = '';
        return;
    }

    container.innerHTML = _selectedApis.map(api => {
        const stored = _projectApiKeys[api.catalog_id];
        const hasStored = !!stored;
        const isOAuth = api.auth_type === 'oauth';

        if (isOAuth) {
            // OAuth: client_id + client_secret 필드 표시
            const hasInput = api.custom_client_id && api.custom_client_secret;
            const keyHint = hasInput
                ? '<span class="text-success"><i class="bi bi-check-circle me-1"></i>OAuth 자격증명 입력됨</span>'
                : (api.has_credentials
                    ? '카탈로그 기본 자격증명 사용'
                    : '<span class="text-warning">Client ID/Secret을 입력하세요.</span>');

            return `
            <div class="border rounded p-2 mb-2 bg-light">
                <div class="d-flex justify-content-between align-items-center mb-1">
                    <span class="fw-bold small"><i class="bi bi-plug me-1"></i>${api.service_name} <span class="badge bg-info text-dark" style="font-size:0.65rem;">OAuth</span></span>
                    <button class="btn btn-sm btn-outline-danger py-0 px-1" onclick="removeSelectedApi(${api.catalog_id})" title="제거">
                        <i class="bi bi-x-lg" style="font-size: 0.7rem;"></i>
                    </button>
                </div>
                <div class="input-group input-group-sm mb-1">
                    <span class="input-group-text" style="min-width:90px;font-size:0.75rem;">Client ID</span>
                    <input type="password" class="form-control" id="api-client-id-${api.catalog_id}"
                           placeholder="${api.has_credentials ? '카탈로그 기본값 사용 (변경하려면 입력)' : 'Client ID 입력 (필수)'}"
                           value="${api.custom_client_id || ''}"
                           oninput="updateSelectedApiOAuthField(${api.catalog_id}, 'custom_client_id', this.value)">
                </div>
                <div class="input-group input-group-sm">
                    <span class="input-group-text" style="min-width:90px;font-size:0.75rem;">Client Secret</span>
                    <input type="password" class="form-control" id="api-client-secret-${api.catalog_id}"
                           placeholder="${api.has_credentials ? '카탈로그 기본값 사용 (변경하려면 입력)' : 'Client Secret 입력 (필수)'}"
                           value="${api.custom_client_secret || ''}"
                           oninput="updateSelectedApiOAuthField(${api.catalog_id}, 'custom_client_secret', this.value)">
                </div>
                <div class="form-text">${keyHint}${hasStored ? ' · <a href="#" onclick="applyStoredKey(' + api.catalog_id + '); return false;">이전 키 불러오기</a>' : ''}</div>
            </div>`;
        }

        // 일반 API Key 표시
        const keyHint = api.custom_api_key
            ? '<span class="text-success"><i class="bi bi-check-circle me-1"></i>사용자 키 입력됨</span>'
            : (api.has_api_key
                ? '카탈로그 기본 키 사용'
                : '<span class="text-warning">키가 없습니다. 입력하세요.</span>');

        return `
        <div class="border rounded p-2 mb-2 bg-light">
            <div class="d-flex justify-content-between align-items-center mb-1">
                <span class="fw-bold small"><i class="bi bi-plug me-1"></i>${api.service_name}</span>
                <button class="btn btn-sm btn-outline-danger py-0 px-1" onclick="removeSelectedApi(${api.catalog_id})" title="제거">
                    <i class="bi bi-x-lg" style="font-size: 0.7rem;"></i>
                </button>
            </div>
            <div class="input-group input-group-sm">
                <span class="input-group-text"><i class="bi bi-key"></i></span>
                <input type="password" class="form-control" id="api-key-input-${api.catalog_id}"
                       placeholder="${api.has_api_key ? '카탈로그 기본 키 사용 (변경하려면 입력)' : 'API 키 입력 (필수)'}"
                       value="${api.custom_api_key || ''}"
                       oninput="updateSelectedApiKey(${api.catalog_id}, this.value)">
                <button class="btn btn-outline-secondary" type="button" onclick="toggleApiKeyVisibility(${api.catalog_id})">
                    <i class="bi bi-eye" id="api-key-icon-${api.catalog_id}"></i>
                </button>
                ${hasStored && !api.custom_api_key ? `<button class="btn btn-outline-success" type="button" onclick="applyStoredKey(${api.catalog_id})" title="이전에 사용한 키 불러오기"><i class="bi bi-arrow-repeat"></i></button>` : ''}
            </div>
            <div class="form-text">${keyHint}${hasStored ? ' · <a href="#" onclick="applyStoredKey(' + api.catalog_id + '); return false;">이전 키 불러오기</a>' : ''}</div>
        </div>`;
    }).join('');
}

function getSelectedApisPayload() {
    if (_selectedApis.length === 0) return null;
    return _selectedApis.map(a => {
        const payload = { catalog_id: a.catalog_id };
        if (a.auth_type === 'oauth') {
            if (a.custom_client_id) payload.custom_client_id = a.custom_client_id;
            if (a.custom_client_secret) payload.custom_client_secret = a.custom_client_secret;
        }
        if (a.custom_api_key) payload.custom_api_key = a.custom_api_key;
        return payload;
    });
}

// ===== 프로젝트별 API 키 DB 저장/로드 =====
let _projectApiKeys = {}; // {catalog_id: api_key}

async function loadProjectApiKeys(projectId) {
    if (!projectId) { _projectApiKeys = {}; _selectedApis = []; renderSelectedApis(); return; }
    try {
        // 카탈로그가 아직 안 로드되었으면 먼저 로드
        if (_autoRegisterCatalogs.length === 0) {
            await loadApiCatalogsForAutoRegister();
        }

        const res = await fetch(`/api/api-catalog/project-keys/${projectId}`);
        _projectApiKeys = await res.json();

        // 저장된 키가 있는 API를 자동으로 선택 목록에 추가
        _selectedApis = [];
        if (Object.keys(_projectApiKeys).length > 0) {
            // 프로젝트 키가 있으면 전체 카탈로그 목록도 가져와서 매칭
            let allCatalogs = _autoRegisterCatalogs;
            if (allCatalogs.length === 0) {
                try {
                    const catRes = await fetch('/api/api-catalog/');
                    allCatalogs = await catRes.json();
                    _autoRegisterCatalogs = allCatalogs.filter(c => c.is_active);
                } catch (e) { console.error('Error fetching catalogs:', e); }
            }
            for (const [catalogIdStr, keyValue] of Object.entries(_projectApiKeys)) {
                const catalogId = parseInt(catalogIdStr);
                const catalog = allCatalogs.find(c => c.id === catalogId);
                if (catalog) {
                    const entry = {
                        catalog_id: catalogId,
                        service_name: catalog.service_name,
                        has_api_key: catalog.has_api_key,
                        has_credentials: catalog.has_credentials,
                        auth_type: catalog.auth_type,
                        custom_api_key: '',
                        custom_client_id: '',
                        custom_client_secret: ''
                    };
                    if (typeof keyValue === 'object' && keyValue !== null) {
                        entry.custom_api_key = keyValue.api_key || '';
                        entry.custom_client_id = keyValue.client_id || '';
                        entry.custom_client_secret = keyValue.client_secret || '';
                    } else {
                        entry.custom_api_key = keyValue || '';
                    }
                    _selectedApis.push(entry);
                }
            }
        }
        renderSelectedApis();
        rebuildApiCatalogDropdown();
    } catch (e) {
        console.error('Error loading project API keys:', e);
        _projectApiKeys = {};
    }
}

async function saveProjectApiKeys() {
    const projectSelect = document.getElementById('auto-register-project');
    const projectId = projectSelect ? projectSelect.value : null;
    if (!projectId || _selectedApis.length === 0) return;

    const keys = {};
    _selectedApis.forEach(a => {
        if (a.auth_type === 'oauth') {
            if (a.custom_client_id || a.custom_client_secret || a.custom_api_key) {
                keys[a.catalog_id] = {
                    client_id: a.custom_client_id || null,
                    client_secret: a.custom_client_secret || null,
                    api_key: a.custom_api_key || null
                };
            }
        } else if (a.custom_api_key) {
            keys[a.catalog_id] = a.custom_api_key;
        }
    });
    if (Object.keys(keys).length === 0) return;

    try {
        await fetch(`/api/api-catalog/project-keys/${projectId}`, {
            method: 'PUT',
            headers: {'Content-Type': 'application/json'},
            body: JSON.stringify({keys})
        });
    } catch (e) {
        console.error('Error saving project API keys:', e);
    }
}

async function loadProjectsForAutoRegister() {
    const projectSelect = document.getElementById('auto-register-project');
    if (!projectSelect) return;

    try {
        const response = await fetch('/api/projects/?is_active=true');
        const projects = await response.json();

        // Clear and rebuild options
        projectSelect.innerHTML = '<option value="">프로젝트 선택...</option>';
        projects.forEach(project => {
            const option = document.createElement('option');
            option.value = project.id;
            option.dataset.projectType = project.project_type;
            option.dataset.dbSource = project.db_source_project_id || '';  // 어드민 프로젝트 판별
            option.textContent = `${project.name} (#${project.id}) (${project.project_type.toUpperCase()})`;
            projectSelect.appendChild(option);
        });

        // Set default to currently selected project in navbar
        const selectedProjectId = getSelectedProjectId();
        if (selectedProjectId) {
            projectSelect.value = selectedProjectId;
        }

        // Update button state
        updateAutoRegisterSubmitButton();
    } catch (error) {
        console.error('Error loading projects for auto-register:', error);
    }
}

// Initialize
document.addEventListener('DOMContentLoaded', function() {
    updateSchedulerStatus();
    // Auto-refresh disabled: setInterval(updateSchedulerStatus, 30000);

    // Load projects for navbar selector
    loadProjects();

    // Test execution status polling is disabled (API not available)
    // If test execution API is added later, uncomment the following:
    // checkTestExecutionStatus();
    // setInterval(checkTestExecutionStatus, 5000);
    // checkLatestTestFailures();

    const autoRegisterSubmit = document.getElementById('auto-register-submit');
    if (autoRegisterSubmit) {
        autoRegisterSubmit.addEventListener('click', autoRegisterTicket);
    }

    const testGenerateSubmit = document.getElementById('test-generate-submit');
    if (testGenerateSubmit) {
        // Test generation removed
    }

    // Load projects when auto-register modal is shown
    const autoRegisterModal = document.getElementById('autoRegisterModal');
    if (autoRegisterModal) {
        autoRegisterModal.addEventListener('show.bs.modal', async function() {
            await loadProjectsForAutoRegister();
            await loadApiCatalogsForAutoRegister();
            // 선택된 프로젝트의 저장된 키 로드
            const projSelect = document.getElementById('auto-register-project');
            if (projSelect && projSelect.value) {
                await loadProjectApiKeys(projSelect.value);
            }
            // Initialize attachment upload when modal shows (in case it wasn't ready earlier)
            initAttachmentUpload();
        });
        // Reset form when modal is hidden
        autoRegisterModal.addEventListener('hidden.bs.modal', function() {
            const textarea = document.getElementById('auto-register-text');
            const projectSelect = document.getElementById('auto-register-project');
            const submitBtn = document.getElementById('auto-register-submit');
            if (textarea) textarea.value = '';
            if (projectSelect) projectSelect.value = '';
            if (submitBtn) {
                submitBtn.disabled = true;
                submitBtn.innerHTML = '<i class="bi bi-send me-1"></i>등록하기';
            }
            // 어드민 데이터 저장 위치 블록 리셋
            const ownershipNone = document.getElementById('ownership-none');
            if (ownershipNone) ownershipNone.checked = true;
            const ownershipBlock = document.getElementById('admin-data-ownership-block');
            if (ownershipBlock) ownershipBlock.style.display = 'none';
            clearAttachments();

            // Reset model selection
            const modelSelect = document.getElementById('auto-register-model');
            if (modelSelect) modelSelect.value = '';

            // Reset API catalog selection
            _selectedApis = [];
            renderSelectedApis();
            rebuildApiCatalogDropdown();

            // Stop polling if active
            if (autoRegisterPollInterval) {
                clearInterval(autoRegisterPollInterval);
                autoRegisterPollInterval = null;
            }
        });
    }

    // Initialize attachment upload
    initAttachmentUpload();

    // Update button state when project selection changes
    const autoRegisterProjectSelect = document.getElementById('auto-register-project');
    if (autoRegisterProjectSelect) {
        autoRegisterProjectSelect.addEventListener('change', async function() {
            updateAutoRegisterSubmitButton();
            // 프로젝트 변경 시 해당 프로젝트의 저장된 키 로드 (loadProjectApiKeys 내부에서 _selectedApis 세팅)
            await loadProjectApiKeys(this.value);
        });
    }

    // Preset button click handler
    const presetAds = document.getElementById('preset-ads');
    if (presetAds) {
        presetAds.addEventListener('click', () => applyPreset(PRESET_ADS));
    }
});
