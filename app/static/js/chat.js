// Conversational AI chat (pilot). Consumes the SSE stream from
// POST /api/conversations/{id}/messages and renders a live transcript.
(function () {
  let currentConvId = null;
  let currentConvProjectId = null;  // the open conversation's project (fixed at creation)
  let newConvProjectId = null;      // project chosen for the NEXT new conversation (in-chat picker)
  let attachFiles = [];
  let sending = false;
  let codeMode = true;   // "🔍 코드 분석": clone repo + inspect real source/DB.
                         // Grounded-by-default (matches 질문하기): ON whenever a project is
                         // available, so answers rest on the real source/live DB instead of
                         // a shallow static snapshot. Scoped per conversation — re-defaults ON
                         // on new/switched conversation; a manual OFF is respected until then.
  let codeModeUserSet = false;  // true once the user manually toggles code analysis in this
                                // conversation (suppresses the grounded-by-default re-enable).
  let kbSave = false;    // "KB 저장" opt-in: 첨부를 이 프로젝트 RAG 지식베이스에 영구 적재.
                         // 기본 OFF(opt-in) — 일회성 첨부가 공유 KB를 오염시키지 않도록.
  let kbEnabled = false;            // 현재 프로젝트가 RAG 허용목록에 있는지(/api/rag/enabled)
  const kbEnabledCache = {};        // projectId -> bool (중복 호출 방지)

  const $ = (id) => document.getElementById(id);
  const messagesEl = () => $('chat-messages');

  // Chat is independent of the navbar project selector: a new conversation's
  // project comes from the in-chat picker; an open conversation's is fixed.
  function codeAvailableProjectId() {
    return currentConvId ? currentConvProjectId : newConvProjectId;
  }

  function updateCodeToggle() {
    const btn = $('code-mode-toggle');
    if (!btn) return;
    const avail = !!codeAvailableProjectId();
    btn.disabled = !avail;
    // Grounded-by-default: enable code analysis whenever a project is available
    // (unless the user explicitly turned it off in this conversation). Without a
    // project a clone is impossible, so force OFF.
    if (!avail) {
      codeMode = false;
    } else if (!codeModeUserSet) {
      codeMode = true;
    }
    btn.classList.toggle('active', codeMode);
    btn.title = avail
      ? '코드 분석(기본 켜짐): 저장소를 클론해 실제 소스/DB를 근거로 답합니다. 끄면 빠르지만 답이 얕아질 수 있습니다.'
      : '코드 분석을 쓰려면 먼저 프로젝트를 선택하세요';
  }

  function updateKbToggle() {
    const hasProject = !!codeAvailableProjectId();
    // 토글: 프로젝트가 있고 + 그 프로젝트가 RAG 허용목록일 때만 활성.
    const btn = $('kb-save-toggle');
    if (btn) {
      const avail = hasProject && kbEnabled;
      btn.disabled = !avail;
      if (!avail) kbSave = false;
      btn.classList.toggle('active', kbSave);
      btn.title = !hasProject
        ? 'KB 저장을 쓰려면 먼저 프로젝트를 선택하세요'
        : (kbEnabled
            ? 'KB 저장: 첨부 파일을 이 프로젝트의 RAG 지식베이스에 영구 적재합니다 (끄면 이번 대화에만 사용)'
            : '이 프로젝트는 RAG 지식베이스가 활성화돼 있지 않습니다');
    }
    // "지식베이스" 관리 버튼도 동일 게이트(비허용 프로젝트면 비활성).
    const mb = $('kb-manage-btn');
    if (mb) {
      mb.disabled = !(hasProject && kbEnabled);
      mb.title = (hasProject && kbEnabled)
        ? '지식베이스 관리'
        : '이 프로젝트는 RAG 지식베이스가 활성화돼 있지 않습니다';
    }
  }

  // 현재 프로젝트의 RAG 활성 여부를 조회해 토글/버튼을 갱신. 프로젝트 컨텍스트가 바뀔 때 호출.
  async function refreshKbEnabled() {
    const pid = codeAvailableProjectId();
    kbEnabled = false;            // 조회 전엔 보수적으로 비활성(깜빡임 방지용 기본 안전값)
    updateKbToggle();
    if (pid == null) return;
    if (pid in kbEnabledCache) { kbEnabled = kbEnabledCache[pid]; updateKbToggle(); return; }
    try {
      const r = await fetch(`/api/rag/enabled?project_id=${pid}`);
      const j = await r.json();
      kbEnabledCache[pid] = !!j.enabled;
    } catch (e) {
      kbEnabledCache[pid] = false;
    }
    // 조회 사이에 프로젝트가 또 바뀌었을 수 있으니 현재 pid 기준으로만 반영.
    if (codeAvailableProjectId() === pid) { kbEnabled = kbEnabledCache[pid]; updateKbToggle(); }
  }

  // Transient gray status line under the assistant row (clone/exploration progress).
  function setStatus(row, msg) {
    if (!row) return;
    let s = row._statusEl;
    if (!s) {
      s = document.createElement('div');
      s.className = 'chat-status';
      row.insertAdjacentElement('afterend', s);
      row._statusEl = s;
    }
    s.innerHTML = '<i class="bi bi-hourglass-split me-1"></i>' + escapeHtml(msg);
    scrollBottom();
  }
  function clearStatus(row) {
    if (row && row._statusEl) { row._statusEl.remove(); row._statusEl = null; }
  }

  // A new conversation requires a project (the factory is project-centric: repo/DB
  // context + ticket creation all key off it). Flash the picker + a one-line hint.
  function flashProjectRequired() {
    const sel = $('chat-project-select');
    if (sel) {
      sel.classList.add('needs-project');
      sel.focus();
      setTimeout(() => sel.classList.remove('needs-project'), 1800);
    }
    let hint = $('chat-need-project');
    if (!hint) {
      hint = document.createElement('div');
      hint.id = 'chat-need-project';
      hint.className = 'text-danger small mb-1';
      const composer = document.querySelector('#chat-layout .border-top.p-2');
      if (composer) composer.insertBefore(hint, composer.firstChild);
    }
    hint.textContent = '먼저 상단에서 프로젝트를 선택하세요.';
    clearTimeout(hint._t);
    hint._t = setTimeout(() => { if (hint) hint.textContent = ''; }, 3000);
  }

  function escapeHtml(s) {
    return (s || '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }

  // Light markdown: hide the ticket-action directive, render fenced/inline code.
  function renderMD(text) {
    const shown = (text || '').split('```ticket-action')[0];
    let html = escapeHtml(shown);
    html = html.replace(/```(\w*)\n?([\s\S]*?)```/g, (m, lang, code) => '<pre>' + code.replace(/\n$/, '') + '</pre>');
    html = html.replace(/`([^`\n]+)`/g, '<code>$1</code>');
    return html;
  }

  let projectsCache = [];  // [{id, name}, ...] for label lookup + the picker

  function projectLabel(pid) {
    if (!pid) return '프로젝트 미선택';
    const p = projectsCache.find((x) => x.id === pid);
    return p ? p.name + ' (#' + p.id + ')' : '프로젝트 #' + pid;
  }

  // Populate the in-chat project picker (chat no longer reads the navbar selector).
  async function loadProjectOptions() {
    try {
      const r = await fetch('/api/projects/');
      if (r.ok) projectsCache = (await r.json()).filter((p) => p.is_active !== false);
    } catch (e) { console.error(e); }
    const sel = $('chat-project-select');
    if (!sel) return;
    sel.innerHTML = '<option value="">프로젝트 선택…</option>' +
      projectsCache.map((p) => '<option value="' + p.id + '">' + escapeHtml(p.name) + ' (#' + p.id + ')</option>').join('');
    if (newConvProjectId) sel.value = String(newConvProjectId);
  }

  // Header reflects context: a new conversation shows the picker; an open one
  // shows its fixed project as a read-only badge.
  function updateHeader() {
    const sel = $('chat-project-select');
    const badge = $('chat-project-badge');
    if (currentConvId) {
      if (sel) sel.style.display = 'none';
      badge.style.display = '';
      badge.textContent = projectLabel(currentConvProjectId);
    } else {
      if (sel) { sel.style.display = ''; sel.value = newConvProjectId ? String(newConvProjectId) : ''; }
      badge.style.display = 'none';
    }
    updateCodeToggle();
    refreshKbEnabled();
  }

  function clearTranscript() {
    messagesEl().innerHTML = '';
  }

  function scrollBottom() {
    const el = messagesEl();
    // Scroll after the browser has applied the latest DOM/layout change (a delta
    // replaces the bubble's innerHTML), otherwise scrollHeight can be stale and
    // the view lags behind during answer generation.
    requestAnimationFrame(() => { el.scrollTop = el.scrollHeight; });
  }

  function addBubble(role, html) {
    const row = document.createElement('div');
    row.className = 'msg-row ' + role;
    const avatar = role === 'assistant' ? '<div class="avatar"><i class="bi bi-robot"></i></div>' : '';
    row.innerHTML = avatar + '<div class="bubble"></div>';
    row.querySelector('.bubble').innerHTML = html;
    messagesEl().appendChild(row);
    scrollBottom();
    return row.querySelector('.bubble');
  }

  // KB 저장(채팅 첨부)의 적재 상태를 사용자 메시지 아래 칩으로 보여준다.
  // 인제스트는 fire-and-forget이라 완료 신호가 없으므로, /api/rag/sources를 폴링해
  // 첨부 파일명(=source.origin)이 ready/failed가 되면 칩을 갱신한다(최대 3분).
  function startKbSaveStatus(bubble, pid, filenames) {
    if (!bubble || !pid || !filenames.length) return;
    // 말풍선 아래 우측에 작은 캡션으로(밝은 배경이라 색 텍스트가 잘 읽힘).
    const row = bubble.closest('.msg-row');
    const cap = document.createElement('div');
    cap.className = 'kb-msg-status text-muted';
    cap.innerHTML = '<i class="bi bi-journal-plus"></i> 지식베이스에 저장 중…';
    if (row) row.insertAdjacentElement('afterend', cap); else bubble.appendChild(cap);
    scrollBottom();
    const want = new Set(filenames);
    const t0 = Date.now();
    async function poll() {
      try {
        const r = await fetch('/api/rag/sources?project_id=' + pid);
        if (r.ok) {
          const rows = await r.json();
          const byName = {};
          rows.forEach((s) => { if (want.has(s.origin)) byName[s.origin] = s.status; });
          const sts = filenames.map((n) => byName[n]);
          if (sts.length && sts.every((s) => s === 'ready' || s === 'failed')) {
            const fail = sts.some((s) => s === 'failed');
            cap.className = 'kb-msg-status ' + (fail ? 'text-danger' : 'text-success');
            cap.innerHTML = fail
              ? '<i class="bi bi-exclamation-triangle-fill"></i> 지식베이스 저장 실패'
              : '<i class="bi bi-check-circle-fill"></i> 지식베이스에 저장됨';
            return;
          }
        }
      } catch (e) { /* 폴링 실패는 무시하고 재시도 */ }
      if (Date.now() - t0 < 180000) { setTimeout(poll, 3000); }
      else { cap.innerHTML = '<i class="bi bi-journal-plus"></i> 적재 진행 중 — “지식베이스”에서 확인'; }
    }
    setTimeout(poll, 2000);
  }

  function attachCopy(bubble, text) {
    if (!text || !text.trim()) return;
    const btn = document.createElement('button');
    btn.className = 'btn btn-sm btn-link text-muted p-0 mt-1 d-block chat-copy';
    btn.innerHTML = '<i class="bi bi-clipboard"></i> 복사';
    btn.addEventListener('click', async () => {
      try {
        await navigator.clipboard.writeText(text);
        btn.innerHTML = '<i class="bi bi-check2"></i> 복사됨';
        setTimeout(() => { btn.innerHTML = '<i class="bi bi-clipboard"></i> 복사'; }, 1500);
      } catch (e) { console.error(e); }
    });
    bubble.appendChild(btn);
  }

  function ticketCardHtml(ticketId, title) {
    return '<div class="ticket-card"><i class="bi bi-check-circle-fill text-success me-1"></i>' +
      '티켓 등록 완료 <strong>#' + ticketId + '</strong> ' + escapeHtml(title || '') +
      ' &nbsp;<a href="/tickets?detail=' + ticketId + '" target="_blank">티켓 보기 →</a></div>';
  }

  // RAG 출처 카드(질문/대화 공통 형식: [{n, origin, score, snippet}]).
  function sourceCardsHtml(sources) {
    if (!sources || !sources.length) return '';
    const items = sources.map((s) =>
      '<div style="border:1px solid #e3e3e3;border-radius:6px;padding:6px 8px;margin-top:4px;background:#fafafa">' +
      '<div><span class="badge bg-secondary">[' + s.n + ']</span> ' +
      '<span class="fw-semibold">' + escapeHtml(s.origin || '') + '</span> ' +
      '<span class="text-muted small">유사도 ' + (s.score != null ? Number(s.score).toFixed(3) : '-') + '</span></div>' +
      (s.snippet ? '<div class="text-muted small rag-snippet" style="margin-top:2px">' +
        escapeHtml((s.snippet || '').replace(/\s+/g, ' ').trim()) + (s.snippet.length >= 200 ? '…' : '') + '</div>' : '') +
      '</div>'
    ).join('');
    return '<div class="rag-sources" style="margin-top:6px"><div class="text-muted small" style="font-weight:600">' +
      '<i class="bi bi-journals me-1"></i>참고 출처 ' + sources.length + '</div>' + items + '</div>';
  }

  // 생성된 산출물 다운로드 버튼(code_mode 턴에서 Claude가 만든 파일). 질문하기와 동일 개념.
  function outputFilesHtml(cid, files) {
    if (!cid || !files || !files.length) return '';
    const items = files.map((f) =>
      '<a class="btn btn-sm btn-outline-primary me-1 mt-1" download href="/api/conversations/' + cid +
      '/outputs/' + encodeURIComponent(f.filename) + '">' +
      '<i class="bi bi-download me-1"></i>' + escapeHtml(f.display || f.filename || '파일') + '</a>'
    ).join('');
    return '<div class="output-files" style="margin-top:6px"><div class="text-muted small" style="font-weight:600">' +
      '<i class="bi bi-file-earmark-arrow-down me-1"></i>생성된 파일 ' + files.length + '</div>' + items + '</div>';
  }

  // 메시지에 딸린 첨부(이미지 썸네일 / 파일 칩)를 말풍선 안에 그린다.
  // 전송 직후(로컬 File)와 히스토리 로드(저장된 파일) 양쪽에서 공용으로 쓴다.
  // items: [{ src, name, isImg }] — src는 이미 안전한 URL(서버 경로 or objectURL).
  function msgAttachThumbs(items) {
    if (!items || !items.length) return '';
    const cells = items.map((it) => {
      const name = escapeHtml(it.name || '');
      if (it.isImg) {
        return '<a href="' + it.src + '" target="_blank" rel="noopener">' +
          '<img class="chat-attach-thumb" src="' + it.src + '" alt="' + name + '"></a>';
      }
      return '<a class="chat-attach-thumb d-flex flex-column align-items-center justify-content-center bg-light border text-decoration-none text-muted" ' +
        'style="overflow:hidden" href="' + it.src + '" target="_blank" rel="noopener" title="' + name + '">' +
        '<i class="bi bi-file-earmark"></i>' +
        '<span class="small text-truncate w-100 text-center" style="font-size:9px">' + name + '</span></a>';
    }).join('');
    return '<div class="msg-attachments d-flex flex-wrap gap-1 mb-1">' + cells + '</div>';
  }

  // 저장된 메시지 첨부(JSON [{filename, content_type, ...}]) → msgAttachThumbs items.
  function persistedAttachItems(cid, atts) {
    return (atts || []).map((a) => ({
      src: '/api/conversations/' + cid + '/attachments/' + encodeURIComponent(a.filename || ''),
      name: a.filename || '',
      isImg: (a.content_type || '').startsWith('image/') ||
        /\.(png|jpe?g|gif|webp|avif|bmp|svg)$/i.test(a.filename || ''),
    }));
  }

  // ---- Conversation list ----
  async function loadConversations() {
    try {
      const res = await fetch('/api/conversations/');
      if (!res.ok) return;
      const convs = (await res.json()).filter((c) => c.title);  // hide empty/untitled
      const list = $('conv-list');
      list.innerHTML = convs.map((c) => {
        // Only started conversations (with a title) get a delete icon — an empty
        // "새 대화" doesn't need one.
        const delBtn = c.title
          ? '<button class="btn btn-sm btn-link text-danger p-0 ms-1 conv-del" data-id="' + c.id + '" title="삭제"><i class="bi bi-trash"></i></button>'
          : '';
        return '<div class="conv-item d-flex align-items-center justify-content-between ' + (c.id === currentConvId ? 'active' : '') + '" data-id="' + c.id + '">' +
          '<div class="text-truncate small flex-grow-1">' + escapeHtml(c.title || '새 대화') + '</div>' +
          delBtn + '</div>';
      }).join('') || '<div class="text-muted small p-2">대화가 없습니다.</div>';
      list.querySelectorAll('.conv-item').forEach((el) => {
        el.addEventListener('click', () => openConversation(parseInt(el.dataset.id)));
      });
      list.querySelectorAll('.conv-del').forEach((btn) => {
        btn.addEventListener('click', (e) => { e.stopPropagation(); deleteConversation(parseInt(btn.dataset.id)); });
      });
    } catch (e) { console.error(e); }
  }

  async function openConversation(cid) {
    currentConvId = cid;
    codeMode = true;          // re-default grounded ON per conversation (updateCodeToggle
    codeModeUserSet = false;  // will keep it OFF if this conv has no project)
    kbSave = false;    // 대화 전환 시 KB 저장 토글도 초기화(opt-in)
    clearTranscript();
    try {
      const res = await fetch('/api/conversations/' + cid);
      if (!res.ok) return;
      const data = await res.json();
      currentConvProjectId = data.project_id;
      updateHeader();
      (data.messages || []).forEach((m) => {
        const attachHtml = (m.attachments && m.attachments.length)
          ? msgAttachThumbs(persistedAttachItems(cid, m.attachments)) : '';
        const bubble = addBubble(m.role, attachHtml + renderMD(m.content || ''));
        if (m.tool_event && m.tool_event.ticket_id) {
          bubble.insertAdjacentHTML('beforeend', ticketCardHtml(m.tool_event.ticket_id, m.tool_event.title));
        }
        if (m.tool_event && m.tool_event.kb_saved) {  // 새로고침 후에도 KB저장 표시 유지(말풍선 아래 캡션)
          const row = bubble.closest('.msg-row');
          if (row) row.insertAdjacentHTML('afterend',
            '<div class="kb-msg-status text-success"><i class="bi bi-check-circle-fill"></i> 지식베이스에 저장됨</div>');
        }
        if (m.role === 'assistant' && m.rag_sources && m.rag_sources.length) {
          bubble.insertAdjacentHTML('afterend', sourceCardsHtml(m.rag_sources));
        }
        if (m.role === 'assistant' && m.output_files && m.output_files.length) {
          bubble.insertAdjacentHTML('afterend', outputFilesHtml(cid, m.output_files));
        }
        if (m.role === 'assistant') attachCopy(bubble, m.content || '');
      });
    } catch (e) { console.error(e); }
    loadConversations();
  }

  // Create the DB row lazily — only when the first message is actually sent,
  // so clicking "새 대화" repeatedly doesn't pile up empty conversations.
  async function createConversation() {
    const res = await fetch('/api/conversations/', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ project_id: newConvProjectId }),
    });
    const data = await res.json();
    currentConvId = data.id;
    currentConvProjectId = data.project_id;
    updateHeader();
    return data.id;
  }

  function startNewConversation() {
    currentConvId = null;
    currentConvProjectId = null;
    codeMode = true;          // fresh conversation defaults grounded ON (once a project is
    codeModeUserSet = false;  // picked); stays OFF until then via updateCodeToggle
    kbSave = false;
    updateHeader();
    messagesEl().innerHTML = '<div id="chat-empty" class="text-center text-muted mt-5">' +
      '<i class="bi bi-chat-square-text" style="font-size:2rem"></i>' +
      '<p class="mt-2">상단에서 프로젝트를 고른 뒤 새 대화를 시작하세요. 맥락을 기억하며, "등록해줘"라고 하면 티켓도 만들어 드립니다.</p>' +
      '<p class="small text-muted mt-2"><i class="bi bi-search me-1"></i>저장소를 직접 열어 <strong>실제 소스 코드와 DB를 근거</strong>로 답합니다. (프로젝트 선택 필요, 첫 응답이 조금 느릴 수 있어요)</p></div>';
    loadConversations();
  }

  async function deleteConversation(cid) {
    if (!confirm('이 대화를 삭제할까요? 되돌릴 수 없습니다.')) return;
    try {
      const res = await fetch('/api/conversations/' + cid, { method: 'DELETE' });
      if (!res.ok) { alert('삭제에 실패했습니다.'); return; }
      if (cid === currentConvId) { currentConvId = null; clearTranscript(); }
      await loadConversations();
    } catch (e) { console.error(e); alert('삭제 중 오류가 발생했습니다.'); }
  }

  // ---- Attachments ----
  function renderAttachPreview() {
    $('chat-attach-preview').innerHTML = attachFiles.map((f, i) => {
      const isImg = (f.type || '').startsWith('image/');
      const thumb = isImg
        ? '<img class="chat-attach-thumb" src="' + URL.createObjectURL(f) + '">'
        : '<div class="chat-attach-thumb d-flex flex-column align-items-center justify-content-center bg-light border rounded p-1" style="width:64px;height:64px;overflow:hidden">' +
          '<i class="bi bi-file-earmark fs-4"></i>' +
          '<span class="small text-truncate w-100 text-center" title="' + f.name + '">' + f.name + '</span></div>';
      return '<div class="position-relative">' + thumb +
        '<button type="button" class="btn btn-sm btn-danger position-absolute top-0 end-0 py-0 px-1" data-i="' + i + '">×</button></div>';
    }).join('');
    $('chat-attach-preview').querySelectorAll('button').forEach((b) =>
      b.addEventListener('click', () => { attachFiles.splice(parseInt(b.dataset.i), 1); renderAttachPreview(); }));
  }

  // ---- Send + stream ----
  async function send() {
    if (sending) return;
    const input = $('chat-input');
    const text = input.value.trim();
    if (!text && attachFiles.length === 0) return;

    // Require a project to start a new conversation.
    if (!currentConvId && !newConvProjectId) { flashProjectRequired(); return; }

    if (!currentConvId) await createConversation();
    sending = true;
    $('chat-send-btn').disabled = true;

    // user bubble — 첨부 썸네일은 아직 남아있는 로컬 File로 즉시 표시(전송 후 clear됨).
    const localAttachHtml = msgAttachThumbs(attachFiles.map((f) => ({
      src: URL.createObjectURL(f), name: f.name, isImg: (f.type || '').startsWith('image/'),
    })));
    const userBubble = addBubble('user', localAttachHtml + renderMD(text));
    input.value = '';
    input.style.height = 'auto';

    // KB 저장 ON + 파일 첨부면, 사용자 메시지에 적재 상태 칩(저장중→저장됨/실패) 표시.
    const kbSaving = kbSave && kbEnabled && attachFiles.length > 0;
    const kbSaveNames = attachFiles.map((f) => f.name);
    const kbSavePid = codeAvailableProjectId();

    const form = new FormData();
    form.append('text', text);
    form.append('code_mode', codeMode ? 'true' : 'false');
    form.append('save_to_kb', kbSave ? 'true' : 'false');
    attachFiles.forEach((f) => form.append('files', f, f.name));
    attachFiles = [];
    renderAttachPreview();
    if (kbSaving) startKbSaveStatus(userBubble, kbSavePid, kbSaveNames);

    const assistantBubble = addBubble('assistant', '<span class="text-muted">…</span>');
    const assistantRow = assistantBubble.closest('.msg-row');
    let acc = '';
    let turnErrored = false;   // 이 턴에 error 이벤트가 왔는가 — done 이 오류 문구를 덮지 않게

    // 스트림이 열렸는지 = 복구를 시도할 턴이 서버에 있는지. 요청 자체가 거부되면
    // (401 세션만료·404·5xx) 저장된 턴이 있을 리 없으므로 폴링은 영원히 실패한다.
    let streamStarted = false;
    let httpStatus = 0;
    try {
      const res = await fetch('/api/conversations/' + currentConvId + '/messages', { method: 'POST', body: form });
      httpStatus = res.status;
      if (!res.ok || !res.body) throw new Error('stream failed: ' + res.status);
      streamStarted = true;
      const reader = res.body.getReader();
      const decoder = new TextDecoder();
      let buf = '';
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let idx;
        while ((idx = buf.indexOf('\n\n')) >= 0) {
          const frame = buf.slice(0, idx); buf = buf.slice(idx + 2);
          const dataLine = frame.split('\n').find((l) => l.startsWith('data:'));
          if (!dataLine) continue;
          let ev;
          try { ev = JSON.parse(dataLine.slice(5).trim()); } catch (e) { continue; }
          if (ev.type === 'delta') {
            clearStatus(assistantRow);
            acc += ev.text;
            assistantBubble.innerHTML = renderMD(acc);
            scrollBottom();
          } else if (ev.type === 'sources') {
            // 출처는 delta보다 먼저 옴. 말풍선 밖(형제)에 두어 delta의 innerHTML 갱신에 지워지지 않게.
            if (ev.sources && ev.sources.length) {
              assistantBubble.insertAdjacentHTML('afterend', sourceCardsHtml(ev.sources));
            }
          } else if (ev.type === 'status') {
            setStatus(assistantRow, ev.message || '');
          } else if (ev.type === 'outputs') {
            if (ev.outputs && ev.outputs.length) {
              assistantBubble.insertAdjacentHTML('afterend', outputFilesHtml(currentConvId, ev.outputs));
              scrollBottom();
            }
          } else if (ev.type === 'ticket') {
            assistantBubble.insertAdjacentHTML('beforeend', ticketCardHtml(ev.ticket_id, ev.title));
            scrollBottom();
          } else if (ev.type === 'notice') {
            // 등록 보류·읽기전용 안내. 오류(빨강)가 아니라 상태 안내이므로 톤을 구분한다.
            assistantBubble.insertAdjacentHTML('beforeend',
              '<div class="small mt-2 p-2 rounded border border-warning-subtle bg-warning-subtle text-body-secondary">' +
              '<i class="bi bi-exclamation-triangle me-1"></i>' + escapeHtml(ev.message || '') + '</div>');
            scrollBottom();
          } else if (ev.type === 'ticket_error' || ev.type === 'error') {
            // 스트림이 이미 200 으로 열린 뒤의 실패는 이 이벤트로만 온다(모델 529 등). 재시도할 수
            // 있는 실패면 보낸 문장을 입력창에 되돌려 놓는 버튼을 단다 — 자동 재전송은 하지 않는다.
            turnErrored = turnErrored || ev.type === 'error';
            if (ev.type === 'error' && !acc.trim()) assistantBubble.innerHTML = '';   // 「…」 자리표시 대신 오류만
            assistantBubble.insertAdjacentHTML('beforeend', '<div class="text-danger small mt-1">' +
              escapeHtml(ev.message || '오류') +
              (ev.retryable ? ' <button type="button" class="btn btn-link btn-sm p-0 ms-1 align-baseline" data-act="resend-turn">다시 보내기</button>' : '') +
              '</div>');
            const rb = ev.retryable ? assistantBubble.querySelector('[data-act="resend-turn"]:not([data-bound])') : null;
            if (rb) {
              rb.dataset.bound = '1';
              rb.addEventListener('click', () => { input.value = text; input.focus(); });
            }
          } else if (ev.type === 'done') {
            clearStatus(assistantRow);
            // 실패한 턴은 빈 답이어도 오류 문구를 남긴다(「(빈 응답)」으로 덮지 않는다)
            if (!acc.trim()) { if (!turnErrored) assistantBubble.innerHTML = '<span class="text-muted">(빈 응답)</span>'; }
            else attachCopy(assistantBubble, acc.split('```ticket-action')[0].trim());
          }
        }
      }
    } catch (e) {
      // 스트림이 끊겼다 ≠ 작업이 실패했다. 서버는 연결이 끊겨도 답변과 티켓 등록을
      // 끝까지 진행하고 그 결과를 대화에 저장한다(finish_interrupted_turn). 그래서
      // 곧바로 빨간 문구를 띄우면 "멀쩡히 등록된 티켓"을 실패로 보여주고, 사용자가
      // 재시도해서 중복 등록까지 하게 된다. 먼저 결과가 저장됐는지 확인한다.
      console.error(e);
      clearStatus(assistantRow);
      if (!streamStarted) {
        // 서버가 요청을 거부했다. 복구할 턴이 없으므로 즉시, 사유와 함께 알린다.
        // ⚠️ 여기를 복구 경로로 보내면 세션 만료(401)가 24초 폴링 뒤 "연결이 끊겼다"로
        // 둔갑하고, 영원히 성공하지 못하는 「결과 다시 확인」 버튼이 남는다.
        assistantBubble.innerHTML = '<span class="text-danger">' +
          (httpStatus === 401 || httpStatus === 403
            ? '로그인이 만료됐습니다. 새로고침 후 다시 로그인해 주세요.'
            : '요청을 보내지 못했습니다.' + (httpStatus ? ' (HTTP ' + httpStatus + ')' : '')) +
          '</span>';
      } else {
        await recoverInterruptedTurn(currentConvId, assistantBubble, acc, text);
      }
    } finally {
      sending = false;
      $('chat-send-btn').disabled = false;
      loadConversations();
    }
  }

  // ---- Interrupted-turn recovery ----
  // 끊긴 턴의 결과가 서버에 저장됐는지 잠깐 지켜본다. 저장은 요청과 분리된
  // 백그라운드 작업이라 즉시 보이지 않을 수 있다(티켓 생성 완료를 기다린다).
  const RECOVER_TRIES = 8;
  const RECOVER_INTERVAL_MS = 3000;

  async function fetchLastAssistant(cid) {
    try {
      const res = await fetch('/api/conversations/' + cid);
      if (!res.ok) return null;
      const data = await res.json();
      const msgs = data.messages || [];
      const last = msgs[msgs.length - 1];
      return (last && last.role === 'assistant') ? last : null;
    } catch (e) { return null; }
  }

  function renderRecovered(bubble, msg) {
    bubble.innerHTML = renderMD(msg.content || '');
    if (msg.tool_event && msg.tool_event.ticket_id) {
      bubble.insertAdjacentHTML('beforeend', ticketCardHtml(msg.tool_event.ticket_id, msg.tool_event.title));
    }
    if (msg.rag_sources && msg.rag_sources.length) {
      bubble.insertAdjacentHTML('afterend', sourceCardsHtml(msg.rag_sources));
    }
    if (msg.output_files && msg.output_files.length) {
      bubble.insertAdjacentHTML('afterend', outputFilesHtml(currentConvId, msg.output_files));
    }
    attachCopy(bubble, (msg.content || '').split('```ticket-action')[0].trim());
    scrollBottom();
  }

  function renderUnresolved(bubble, cid, acc, retryText) {
    // 여기까지 왔으면 정말로 결과가 없다. 숨기지 않고, 대신 무엇을 해야 하는지 알린다.
    // ⚠️ "다시 보내기"를 기본 동작으로 두지 않는다 — 등록이 아직 진행 중일 수 있어
    // 곧바로 재전송하면 같은 티켓이 두 번 등록된다.
    const partial = (acc || '').trim() ? renderMD(acc) : '';
    bubble.innerHTML = partial +
      '<div class="small mt-2 p-2 rounded border border-danger-subtle bg-danger-subtle text-body-secondary">' +
      '<i class="bi bi-plug me-1"></i>연결이 끊겨 결과를 받지 못했습니다. ' +
      '등록이 아직 진행 중일 수 있으니 먼저 <strong>결과 다시 확인</strong>을 눌러 주세요.' +
      '<div class="mt-2 d-flex gap-2">' +
      '<button type="button" class="btn btn-sm btn-outline-secondary" data-act="recheck">결과 다시 확인</button>' +
      '<button type="button" class="btn btn-sm btn-outline-danger" data-act="resend">다시 보내기</button>' +
      '</div></div>';
    const rc = bubble.querySelector('[data-act="recheck"]');
    if (rc) rc.addEventListener('click', async () => {
      rc.disabled = true; rc.textContent = '확인 중…';
      const msg = await fetchLastAssistant(cid);
      if (msg) { renderRecovered(bubble, msg); loadConversations(); }
      else { rc.disabled = false; rc.textContent = '결과 다시 확인'; }
    });
    const rs = bubble.querySelector('[data-act="resend"]');
    if (rs) rs.addEventListener('click', () => {
      const input = $('chat-input');
      input.value = retryText || '';
      input.focus();
    });
  }

  async function recoverInterruptedTurn(cid, bubble, acc, retryText) {
    if (!cid) { renderUnresolved(bubble, cid, acc, retryText); return; }
    bubble.innerHTML = '<span class="text-muted"><i class="bi bi-arrow-repeat me-1"></i>' +
      '연결이 끊겨 결과를 확인하는 중…</span>';
    for (let i = 0; i < RECOVER_TRIES; i++) {
      const msg = await fetchLastAssistant(cid);
      if (msg) { renderRecovered(bubble, msg); return; }
      await new Promise((r) => setTimeout(r, RECOVER_INTERVAL_MS));
    }
    renderUnresolved(bubble, cid, acc, retryText);
  }

  // ---- Knowledge base (RAG) management ----
  // KB는 프로젝트(저장소) 단위. 현재 대화의 프로젝트(없으면 새대화 픽커)로 스코프.
  let kbModal = null;
  let kbPollTimer = null;
  let kbForcePollUntil = 0;  // 업로드 직후엔 소스가 늦게 생겨도 잡히게 일정시간 강제 폴링

  function kbProjectId() { return codeAvailableProjectId(); }

  function kbStatusBadge(s) {
    const map = {
      ready: ['success', '준비완료'], pending: ['secondary', '대기'],
      processing: ['info', '처리중'], failed: ['danger', '실패'],
    };
    const [cls, label] = map[s] || ['secondary', s || '?'];
    return '<span class="badge bg-' + cls + '">' + label + '</span>';
  }

  async function loadKbSources() {
    const pid = kbProjectId();
    const tbody = $('kb-source-list');
    if (!pid || !tbody) return;
    try {
      const r = await fetch('/api/rag/sources?project_id=' + pid);
      if (!r.ok) { tbody.innerHTML = '<tr><td colspan="7" class="text-danger">목록을 불러오지 못했습니다.</td></tr>'; return; }
      const rows = await r.json();
      if (!rows.length) {
        tbody.innerHTML = '<tr><td colspan="7" class="text-muted">아직 적재된 자료가 없습니다.</td></tr>';
      } else {
        tbody.innerHTML = rows.map((s) => {
          const title = escapeHtml(s.title || s.origin || '');
          const origin = escapeHtml(s.origin || '');
          const errAttr = s.status === 'failed' && s.error ? ' title="' + escapeHtml(s.error) + '"' : '';
          const originLink = s.type === 'url'
            ? '<a href="' + origin + '" target="_blank" class="small text-muted text-truncate d-block" style="max-width:240px">' + origin + '</a>' : '';
          const typeIcon = s.type === 'url' ? '<i class="bi bi-link-45deg"></i>' : '<i class="bi bi-file-earmark"></i>';
          return '<tr data-id="' + s.id + '">' +
            '<td><div class="text-truncate" style="max-width:240px"' + errAttr + '>' + title + '</div>' + originLink + '</td>' +
            '<td>' + typeIcon + '</td>' +
            '<td>' + kbStatusBadge(s.status) + '</td>' +
            '<td class="text-end">' + (s.chunk_count || 0) + '</td>' +
            '<td class="text-truncate small" style="max-width:140px">' + escapeHtml(s.uploaded_email || '') + '</td>' +
            '<td class="text-center"><input type="checkbox" class="form-check-input kb-enabled"' + (s.is_enabled ? ' checked' : '') + '></td>' +
            '<td><button class="btn btn-sm btn-link text-danger p-0 kb-del" title="삭제"><i class="bi bi-trash"></i></button></td>' +
          '</tr>';
        }).join('');
        tbody.querySelectorAll('.kb-enabled').forEach((cb) =>
          cb.addEventListener('change', () => setKbEnabled(parseInt(cb.closest('tr').dataset.id), cb.checked)));
        tbody.querySelectorAll('.kb-del').forEach((b) =>
          b.addEventListener('click', () => deleteKbSource(parseInt(b.closest('tr').dataset.id))));
      }
      // 자동 새로고침(모달 열려있을 때): 처리중 소스가 있거나, 업로드 직후 유예시간 내면.
      // (대용량 업로드는 소스가 늦게 생겨 첫 조회 땐 pending이 없을 수 있으므로 유예 폴링 필요)
      const anyPending = rows.some((s) => s.status === 'pending' || s.status === 'processing');
      clearTimeout(kbPollTimer);
      if ($('kb-modal').classList.contains('show') && (anyPending || Date.now() < kbForcePollUntil)) {
        kbPollTimer = setTimeout(loadKbSources, 2000);
      }
    } catch (e) { console.error(e); }
  }

  async function addKbUrl() {
    const pid = kbProjectId();
    const url = $('kb-url-input').value.trim();
    if (!pid || !url) return;
    const btn = $('kb-url-add'); btn.disabled = true;
    try {
      const r = await fetch('/api/rag/sources/url', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ project_id: pid, url: url }),
      });
      if (!r.ok) { const e = await r.json().catch(() => ({})); alert(e.detail || 'URL 추가에 실패했습니다.'); return; }
      $('kb-url-input').value = '';
      kbForcePollUntil = Date.now() + 30000;  // 적재 완료까지 자동 새로고침
      loadKbSources();
    } catch (e) { console.error(e); alert('URL 추가 중 오류가 발생했습니다.'); }
    finally { btn.disabled = false; }
  }

  async function setKbEnabled(id, enabled) {
    try {
      await fetch('/api/rag/sources/' + id + '/enabled', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ is_enabled: enabled }),
      });
    } catch (e) { console.error(e); }
  }

  async function deleteKbSource(id) {
    if (!confirm('이 자료를 지식베이스에서 삭제할까요?')) return;
    try {
      const r = await fetch('/api/rag/sources/' + id, { method: 'DELETE' });
      if (!r.ok) { alert('삭제에 실패했습니다.'); return; }
      loadKbSources();
    } catch (e) { console.error(e); }
  }

  // 대용량(>500MB) 파일: presign → 브라우저가 S3에 직접 PUT(진행률) → S3에서 인제스트 트리거.
  async function uploadKbFile() {
    const pid = kbProjectId();
    const fileEl = $('kb-file-input');
    const file = fileEl && fileEl.files && fileEl.files[0];
    if (!pid || !file) return;
    const btn = $('kb-file-add');
    const progWrap = $('kb-upload-progress');
    const bar = progWrap.querySelector('.progress-bar');
    btn.disabled = true;
    progWrap.style.display = '';
    bar.style.width = '0%';
    try {
      // 1) presigned PUT URL 발급
      const pr = await fetch('/api/rag/presign', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ project_id: pid, filename: file.name, content_type: file.type || null }),
      });
      if (!pr.ok) { alert('업로드 URL 발급에 실패했습니다.'); return; }
      const { url, key } = await pr.json();
      // 2) 브라우저 → S3 직접 PUT (진행률은 XHR upload 이벤트로)
      await new Promise((resolve, reject) => {
        const xhr = new XMLHttpRequest();
        xhr.open('PUT', url);
        xhr.upload.onprogress = (e) => {
          if (e.lengthComputable) bar.style.width = Math.round((e.loaded / e.total) * 100) + '%';
        };
        xhr.onload = () => (xhr.status >= 200 && xhr.status < 300) ? resolve() : reject(new Error('S3 PUT ' + xhr.status));
        xhr.onerror = () => reject(new Error('네트워크 오류'));
        xhr.send(file);
      });
      // 3) S3에서 인제스트 트리거
      const ing = await fetch('/api/rag/sources/s3', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          project_id: pid, s3_key: key, filename: file.name,
          content_type: file.type || null,
        }),
      });
      if (!ing.ok) { alert('인제스트 시작에 실패했습니다.'); return; }
      fileEl.value = '';
      kbForcePollUntil = Date.now() + 60000;  // 대용량은 소스 생성이 늦으니 더 길게 폴링
      loadKbSources();
    } catch (e) {
      console.error(e);
      alert('업로드에 실패했습니다: ' + e.message);
    } finally {
      btn.disabled = false;
      setTimeout(() => { progWrap.style.display = 'none'; }, 1500);
    }
  }

  // 배포 전 검색 테스트: 질의 → /api/rag/search → top-k(출처/점수/스니펫) 표시.
  async function kbSearch() {
    const pid = kbProjectId();
    const q = ($('kb-search-input').value || '').trim();
    const out = $('kb-search-results');
    if (!pid || !q) return;
    const btn = $('kb-search-btn');
    btn.disabled = true;
    out.innerHTML = '<span class="text-muted">검색 중…</span>';
    try {
      const r = await fetch('/api/rag/search', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ project_id: pid, query: q, k: 6 }),
      });
      if (!r.ok) { out.innerHTML = '<span class="text-danger">검색 실패</span>'; return; }
      const { hits } = await r.json();
      if (!hits || !hits.length) { out.innerHTML = '<span class="text-muted">결과 없음 (적재된 자료가 없거나 관련 청크 없음)</span>'; return; }
      out.innerHTML = hits.map((h, i) => {
        const snip = (h.content || '').replace(/\s+/g, ' ').slice(0, 160);
        return '<div class="border-start border-2 ps-2 mb-1">' +
          '<span class="badge bg-secondary">' + (i + 1) + '</span> ' +
          '<span class="text-primary">' + h.score.toFixed(3) + '</span> ' +
          '<span class="text-muted">[' + (h.origin || '') + ' #' + h.chunk_index + ']</span><br>' +
          '<span>' + snip.replace(/</g, '&lt;') + '…</span></div>';
      }).join('');
    } catch (e) {
      console.error(e);
      out.innerHTML = '<span class="text-danger">검색 오류</span>';
    } finally {
      btn.disabled = false;
    }
  }

  function openKbModal() {
    if (!kbModal) kbModal = new bootstrap.Modal($('kb-modal'));
    const pid = kbProjectId();
    $('kb-modal-project').textContent = pid ? projectLabel(pid) : '';
    $('kb-need-project').style.display = pid ? 'none' : '';
    $('kb-content').style.display = pid ? '' : 'none';
    // 열 때마다 검색 입력·결과 초기화 (프로젝트 전환 후 이전 결과가 남는 stale 방지)
    const kbSearchInput = $('kb-search-input');
    if (kbSearchInput) kbSearchInput.value = '';
    const kbSearchResults = $('kb-search-results');
    if (kbSearchResults) kbSearchResults.innerHTML = '';
    if (pid) loadKbSources();
    kbModal.show();
  }

  // ---- Init ----
  document.addEventListener('DOMContentLoaded', async () => {
    await loadProjectOptions();
    updateHeader();
    loadConversations();

    $('new-conv-btn').addEventListener('click', startNewConversation);
    $('chat-send-btn').addEventListener('click', send);

    const sel = $('chat-project-select');
    if (sel) {
      sel.addEventListener('change', () => {
        newConvProjectId = sel.value ? parseInt(sel.value) : null;
        updateCodeToggle();
        refreshKbEnabled();
      });
    }

    const codeBtn = $('code-mode-toggle');
    if (codeBtn) {
      codeBtn.addEventListener('click', () => {
        if (codeBtn.disabled) return;
        codeMode = !codeMode;
        codeModeUserSet = true;  // respect a manual choice over the grounded-by-default
        updateCodeToggle();
      });
    }

    const kbBtn = $('kb-save-toggle');
    if (kbBtn) {
      kbBtn.addEventListener('click', () => {
        if (kbBtn.disabled) return;
        kbSave = !kbSave;
        updateKbToggle();
      });
    }
    const kbManage = $('kb-manage-btn');
    if (kbManage) kbManage.addEventListener('click', openKbModal);
    const kbUrlAdd = $('kb-url-add');
    if (kbUrlAdd) kbUrlAdd.addEventListener('click', addKbUrl);
    const kbFileAdd = $('kb-file-add');
    if (kbFileAdd) kbFileAdd.addEventListener('click', uploadKbFile);
    const kbSearchBtn = $('kb-search-btn');
    if (kbSearchBtn) kbSearchBtn.addEventListener('click', kbSearch);
    const kbSearchInput = $('kb-search-input');
    if (kbSearchInput) kbSearchInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); kbSearch(); }
    });
    const kbRefresh = $('kb-refresh');
    if (kbRefresh) kbRefresh.addEventListener('click', loadKbSources);
    const kbUrlInput = $('kb-url-input');
    if (kbUrlInput) kbUrlInput.addEventListener('keydown', (e) => {
      if (e.key === 'Enter') { e.preventDefault(); addKbUrl(); }
    });

    const input = $('chat-input');
    input.addEventListener('input', () => { input.style.height = 'auto'; input.style.height = Math.min(input.scrollHeight, 160) + 'px'; });
    input.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); send(); }
    });

    $('chat-attach-input').addEventListener('change', (e) => {
      for (const f of Array.from(e.target.files || [])) {
        if (attachFiles.length >= 5) { alert('파일은 최대 5개'); break; }
        if (f.size > 500 * 1024 * 1024) {
          // 채팅 첨부는 500MB 캡. RAG 프로젝트면 지식베이스 대용량 업로드로 안내.
          alert(kbEnabled
            ? '500MB가 넘는 큰 파일입니다: ' + f.name +
              '\n\n우측 상단 "지식베이스" → "대용량 파일"로 업로드하세요.\n(브라우저에서 S3로 직접 올라가 지식베이스에 영구 적재됩니다.)'
            : '파일이 너무 큽니다(최대 500MB): ' + f.name);
          continue;
        }
        attachFiles.push(f);
      }
      e.target.value = '';
      renderAttachPreview();
    });
  });
})();
