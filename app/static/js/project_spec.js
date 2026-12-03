// 사양서(Project Spec) page — generate & view a project's spec from ticket history.

let _specProjectId = null;
let _currentSpecId = null;
let _specPollInterval = null;

// Change-log panel state (server-side paginated/filtered).
let _cl = { specId: null, offset: 0, limit: 30, category: '', search: '', total: 0, loaded: 0 };
// True once the project has at least one completed spec — used to say "재생성/갱신"
// vs "생성" while a generation is running.
let _hasCompletedSpec = false;
let _clSearchTimer = null;
// id → project_type. 사양서 엔진(web=코드기반 v2 / 그 외=티켓기반 v1)을 사용자가 아니라
// 시스템이 고르도록, 버튼 클릭 시점에 프로젝트 타입을 조회하기 위한 맵.
let _projectTypeById = {};

// ---- helpers -------------------------------------------------------------
function getSpecProjectId() {
    const sel = document.getElementById('spec-project');
    return sel && sel.value ? parseInt(sel.value) : null;
}

function renderSpecMarkdown(md) {
    if (!md) return '<p class="text-muted">(사양 내용 없음)</p>';
    let html = marked.parse(md);
    html = html.replace(/<table>/g, '<table class="table table-bordered table-sm table-striped align-middle">');
    return html;
}

// 화면 흐름(```mermaid 블록)을 다이어그램으로 그린다. QA·기획자가 읽는 문서라, 긴 단계 서술보다
// 그림 한 장이 낫다. 렌더 실패는 치명적이지 않게 — 원본 코드 블록을 그대로 남긴다(내용은 여전히 읽힌다).
//
// ⚡ 지연 렌더 + 세션 캐시: 사양서엔 mermaid 다이어그램이 수백 개라(예: v18 293개) 한 번에
// 그리면 메인 스레드가 수 초간 얼어붙는다("Syntax error" 배너가 뜨는 화면이 그 상태).
//  (A) 뷰포트에 가까워진 것만 IntersectionObserver 로 렌더 → 보이는 몇 개만. 나머지는
//      스크롤하며 그때그때. render-once(관찰 해제)라 위아래로 오가도 재렌더 안 함.
//  (B) 렌더된 SVG 를 source→SVG 로 캐시 → 버전/프로젝트 전환으로 다시 그릴 때 재사용(재렌더 0).
//      세션 한정(리로드하면 비워짐). 전체 검색(Ctrl-F)은 긴 스크롤 한 문서라 그대로 유지된다.
const _mermaidSvgCache = new Map();   // mermaid source text → 렌더된 SVG html
let _mermaidObserver = null;
let _mermaidSeq = 0;

async function _renderOneMermaid(holder) {
    if (holder.dataset.done) return;
    holder.dataset.done = '1';
    const src = holder.dataset.src || '';
    const cached = _mermaidSvgCache.get(src);
    if (cached) { holder.innerHTML = cached; return; }
    try {
        const { svg } = await mermaid.render('mmd-' + (++_mermaidSeq), src);
        holder.innerHTML = svg;
        _mermaidSvgCache.set(src, svg);
    } catch (e) {
        console.warn('mermaid 렌더 실패 — 원본 텍스트로 표시합니다', e);
        const pre = document.createElement('pre');
        pre.textContent = src;
        holder.replaceWith(pre);          // 실패해도 내용은 텍스트로 읽힌다
    }
}

function renderMermaidDiagrams(container) {
    if (!container || !window.mermaid) return;
    if (_mermaidObserver) { _mermaidObserver.disconnect(); _mermaidObserver = null; }
    const blocks = container.querySelectorAll('pre > code.language-mermaid');
    if (!blocks.length) return;

    const holders = [];
    blocks.forEach(code => {
        const holder = document.createElement('div');
        holder.className = 'mermaid';           // 스타일 재사용(수동 렌더라 auto-run 안 탐)
        holder.dataset.src = code.textContent;
        const cached = _mermaidSvgCache.get(code.textContent);
        if (cached) { holder.innerHTML = cached; holder.dataset.done = '1'; }  // (B) 캐시 즉시 주입
        code.parentElement.replaceWith(holder);
        holders.push(holder);
    });

    if (!('IntersectionObserver' in window)) {   // 폴백(구형): 그냥 순차 렌더
        holders.forEach(_renderOneMermaid);
        return;
    }
    _mermaidObserver = new IntersectionObserver((entries, obs) => {
        entries.forEach(en => {
            if (en.isIntersecting) {
                obs.unobserve(en.target);        // (A) 한 번만
                _renderOneMermaid(en.target);
            }
        });
    }, { rootMargin: '800px 0px' });             // 뷰포트 800px 전 미리 렌더 → 스크롤 매끄럽게
    holders.forEach(h => { if (!h.dataset.done) _mermaidObserver.observe(h); });
}

// (목차 복귀는 각 섹션 번호를 밑줄 링크로 만들어 처리한다 — assignHeadingIds 참조.
//  헤딩마다 늘 보이므로 스크롤 감지형 플로팅 버튼보다 견고하고 발견성이 좋다.)

// The spec's readers are QA and 기획자 — there is no developer appendix any more.
// The generator stopped emitting one, and the API strips it from legacy specs.

// GitHub-style heading slug (matches the anchors Claude writes in the 목차):
// lowercase, drop punctuation (keep unicode letters/digits, space, hyphen),
// spaces → hyphens. e.g. "1. 인증 (Authentication)" → "1-인증-authentication".
function slugifyHeading(text) {
    return (text || '').trim().toLowerCase()
        .replace(/[^\p{L}\p{N} -]/gu, '')  // keep only letters/digits (any script) + space + hyphen; drop punctuation & symbols (·, →, (), …)
        .replace(/ /g, '-');               // each space → one hyphen (GitHub keeps consecutive → --, does NOT collapse)
}

// ---- 접이식 섹션 렌더 (대용량 사양서 메모리 대책) --------------------------
// 화면 단위 사양서(v2)는 1.28MB·mermaid 수백 개라, 문서 전체를 한 번에 DOM 에 올리면
// 저사양·저RAM 브라우저(특히 Windows)가 메모리 부족으로 죽거나 극도로 느려진다.
// 대책: 최상위 '## ' 섹션으로 쪼개 **헤더만 먼저 깔고, 펼친 콘텐츠 섹션 1개만** 렌더한다
// (접으면 언렌더 → 라이브 DOM/mermaid 해제 → 메모리 상한). 목차 섹션은 내비게이션이라 고정 표시.
// 목차 앵커 슬러그는 서버 _slugify_heading 과 같은 규칙 + **문서 순서 전역 dedup** 으로 맞춘다.
const SMOOTH_MAX_PX = 4000;   // 이 픽셀보다 먼 앵커는 즉시 점프(부드러운 스크롤이 수십 초 걸림)
let _acc = { sections: [], slugToSec: {}, open: -1 };

function _headingText(line) { return line.replace(/^#{1,6}\s+/, '').trim(); }

// md → { 최상위 '## ' 섹션 목록, 각 헤딩의 전역 dedup id }. 순수 함수(테스트 가능).
function parseSpecSections(md) {
    const lines = (md || '').split('\n');
    const seen = {};
    const idFor = (text) => {
        let slug = slugifyHeading(text);
        if (!slug) return null;
        if (seen[slug] != null) { seen[slug] += 1; slug = `${slug}-${seen[slug]}`; }
        else { seen[slug] = 0; }
        return slug;
    };
    const preLines = [], preIds = [], sections = [];
    let cur = null, fence = false;
    for (const line of lines) {
        if (/^```/.test(line)) fence = !fence;      // 코드/mermaid 펜스 안의 '#' 은 헤딩 아님
        if (!fence && /^##\s/.test(line)) {         // 정확히 level-2 (### 는 \s 위치가 # 라 제외)
            const title = _headingText(line);
            cur = { title, headerId: idFor(title), bodyLines: [], bodyIds: [], isToc: /목차/.test(title) };
            sections.push(cur);
            continue;
        }
        const isH = !fence && /^#{1,6}\s/.test(line);
        if (cur) {
            if (isH) { const id = idFor(_headingText(line)); if (id) cur.bodyIds.push(id); }
            cur.bodyLines.push(line);
        } else {
            if (isH) { const id = idFor(_headingText(line)); if (id) preIds.push(id); }
            preLines.push(line);
        }
    }
    sections.forEach(s => { s.bodyMd = s.bodyLines.join('\n'); });
    return { preMd: preLines.join('\n'), preIds, sections };
}

// 렌더된 컨테이너의 헤딩에 미리 계산한 전역 id 를 순서대로 부여 + 번호→목차 복귀 링크(toc-jump).
function _wireHeadingIds(container, ids) {
    const hs = container.querySelectorAll('h1, h2, h3, h4, h5, h6');
    if (ids && hs.length !== ids.length) { console.warn('[spec] 헤딩 수 불일치 → 로컬 슬러그 폴백', hs.length, ids.length); ids = null; }
    const seen = {};
    hs.forEach((h, i) => {
        let slug = ids ? ids[i] : null;
        if (!slug) {
            slug = slugifyHeading(h.textContent);
            if (!slug) return;
            if (seen[slug] != null) { seen[slug] += 1; slug = `${slug}-${seen[slug]}`; } else { seen[slug] = 0; }
        }
        h.id = slug;
        h.style.scrollMarginTop = '1rem';
        if (h.children.length === 0) {           // 번호 접두 헤딩만(인라인 서식 섞이면 건드리지 않음)
            const m = h.textContent.match(/^(\s*)(\d+(?:-\d+)*)\.(\s*)([\s\S]*)$/);
            if (m) {
                const a = document.createElement('a');
                a.className = 'toc-jump'; a.href = '#목차'; a.title = '목차로 이동';
                a.textContent = m[2]; a.dataset.sec = slug;
                h.textContent = '';
                if (m[1]) h.appendChild(document.createTextNode(m[1]));
                h.appendChild(a);
                h.appendChild(document.createTextNode('.' + m[3] + m[4]));
            }
        }
    });
}

// 앵커 클릭 → 소유 섹션을 펼친 뒤 스크롤(접힌 섹션의 타깃도 도달 가능하게).
function _wireAnchorClicks(container) {
    container.querySelectorAll('a[href^="#"]').forEach(a => {
        a.addEventListener('click', (e) => {
            let id;
            if (a.classList.contains('toc-jump')) {
                const tocIdx = _acc.sections.findIndex(s => s.isToc);
                if (tocIdx >= 0) _expandSection(tocIdx);
                e.preventDefault();
                const sec = a.dataset.sec;
                requestAnimationFrame(() => {
                    const t = (sec && document.querySelector(`a[href="#${CSS.escape(sec)}"]`)) || document.getElementById('목차');
                    if (t) t.scrollIntoView({ behavior: 'auto', block: 'center' });
                });
                return;
            }
            id = decodeURIComponent(a.getAttribute('href').slice(1));
            const secIdx = _acc.slugToSec[id];
            if (secIdx != null) _expandSection(secIdx);
            e.preventDefault();
            requestAnimationFrame(() => {
                const t = document.getElementById(id);
                if (t) {
                    const far = Math.abs(t.getBoundingClientRect().top) > SMOOTH_MAX_PX;
                    t.scrollIntoView({ behavior: far ? 'auto' : 'smooth', block: 'start' });
                }
            });
        });
    });
}

function _renderBody(s) {
    if (s.rendered) return;
    s.bodyEl.innerHTML = renderSpecMarkdown(s.bodyMd);
    _wireHeadingIds(s.bodyEl, s.bodyIds);
    _wireAnchorClicks(s.bodyEl);
    renderMermaidDiagrams(s.bodyEl);
    s.rendered = true;
}
function _setOpen(s, open) {
    s.bodyEl.style.display = open ? '' : 'none';
    s.headerEl.setAttribute('aria-expanded', open ? 'true' : 'false');
    const ch = s.headerEl.querySelector('.spec-acc-chevron');
    if (ch) ch.textContent = open ? '▾' : '▸';
}
function _collapseContent() {
    if (_acc.open < 0) return;
    const p = _acc.sections[_acc.open];
    _setOpen(p, false);
    p.bodyEl.innerHTML = '';      // 언렌더: 라이브 DOM + mermaid SVG 해제(메모리 상한 핵심)
    p.rendered = false;
    _acc.open = -1;
}
function _expandContent(idx) {
    _collapseContent();           // 콘텐츠 섹션은 한 번에 하나만
    const s = _acc.sections[idx];
    _renderBody(s); _setOpen(s, true);
    _acc.open = idx;
}
function _toggleSection(idx) {
    const s = _acc.sections[idx];
    if (s.isToc) { if (!s.rendered) _renderBody(s); _setOpen(s, s.bodyEl.style.display === 'none'); return; }
    if (_acc.open === idx) _collapseContent(); else _expandContent(idx);
}
// 외부(앵커)에서 특정 섹션을 펼친다 — 목차는 고정 오픈, 콘텐츠는 단일 오픈.
function _expandSection(idx) {
    const s = _acc.sections[idx]; if (!s) return;
    if (s.isToc) { if (!s.rendered) _renderBody(s); _setOpen(s, true); return; }
    if (_acc.open !== idx) _expandContent(idx);
}

function renderSpecAccordion(mdEl, md) {
    _acc = { sections: [], slugToSec: {}, open: -1 };
    if (_mermaidObserver) { _mermaidObserver.disconnect(); _mermaidObserver = null; }
    mdEl.innerHTML = '';
    if (!(md || '').trim()) { mdEl.innerHTML = '<p class="text-muted">(사양 내용 없음)</p>'; return; }

    const { preMd, preIds, sections } = parseSpecSections(md);
    // 앵커 소유 섹션 맵을 먼저 완성(렌더 순서와 무관하게 앵커가 정확히 걸리도록).
    sections.forEach((s, idx) => {
        if (s.headerId) _acc.slugToSec[s.headerId] = idx;
        s.bodyIds.forEach(id => { _acc.slugToSec[id] = idx; });
    });

    if (preMd.trim()) {                         // 서두(제목 + 도입부) — 항상 표시
        const pre = document.createElement('div');
        pre.innerHTML = renderSpecMarkdown(preMd);
        _wireHeadingIds(pre, preIds);
        _wireAnchorClicks(pre);
        mdEl.appendChild(pre);
    }

    sections.forEach((s, idx) => {
        const wrap = document.createElement('div'); wrap.className = 'spec-acc';
        const header = document.createElement('div');
        header.className = 'spec-acc-h'; header.setAttribute('role', 'button'); header.setAttribute('aria-expanded', 'false');
        if (s.headerId) header.id = s.headerId;   // 목차의 최상위 링크 대상(헤더가 곧 앵커)
        header.innerHTML = '<span class="spec-acc-chevron">▸</span><span class="spec-acc-title"></span>';
        header.querySelector('.spec-acc-title').textContent = s.title;
        const body = document.createElement('div'); body.className = 'spec-acc-b'; body.style.display = 'none';
        s.headerEl = header; s.bodyEl = body; s.rendered = false;
        _acc.sections.push(s);
        header.addEventListener('click', () => _toggleSection(idx));
        wrap.appendChild(header); wrap.appendChild(body);
        mdEl.appendChild(wrap);
    });

    const tocIdx = _acc.sections.findIndex(s => s.isToc);   // 목차는 기본 펼침(내비게이션)
    if (tocIdx >= 0) _expandSection(tocIdx);
}

function categoryBadge(cat) {
    const key = (cat || '').toUpperCase();  // change_log stores lowercase values
    const map = { SPEC: 'primary', BUG: 'danger', DB_OPERATION: 'secondary' };
    const label = key === 'DB_OPERATION' ? 'DB_OP' : (key || '?');
    return `<span class="badge bg-${map[key] || 'secondary'}">${label}</span>`;
}

function showStatus(kind, html) {
    const el = document.getElementById('spec-status');
    if (!el) return;
    el.className = `alert alert-${kind} mb-3`;
    el.innerHTML = html;
    el.classList.remove('d-none');
}

function hideStatus() {
    const el = document.getElementById('spec-status');
    if (el) el.classList.add('d-none');
}

// ---- project select ------------------------------------------------------
async function loadSpecProjects() {
    const sel = document.getElementById('spec-project');
    if (!sel) return;
    try {
        const res = await fetch('/api/projects/?is_active=true');
        const projects = await res.json();
        sel.innerHTML = '<option value="">프로젝트 선택...</option>';
        _projectTypeById = {};
        projects.forEach(p => {
            _projectTypeById[p.id] = p.project_type;
            const opt = document.createElement('option');
            opt.value = p.id;
            opt.textContent = `${p.name} (#${p.id})`;
            sel.appendChild(opt);
        });
        // Default to the navbar-selected project if one is set.
        const navSel = (typeof getSelectedProjectId === 'function') ? getSelectedProjectId() : null;
        if (navSel && projects.some(p => p.id === navSel)) {
            sel.value = String(navSel);
        }
    } catch (e) {
        console.error('Error loading projects for spec page:', e);
    }
}

function onSpecProjectChange(value) {
    _specProjectId = value ? parseInt(value) : null;
    if (_specPollInterval) { clearInterval(_specPollInterval); _specPollInterval = null; }
    loadForProject();
}

// Navbar project selector hook (called by main.js selectProject).
function loadSpecPage() {
    const sel = document.getElementById('spec-project');
    if (!sel) return;
    const navSel = (typeof getSelectedProjectId === 'function') ? getSelectedProjectId() : null;
    sel.value = navSel ? String(navSel) : '';
    onSpecProjectChange(sel.value);
}

// ---- timestamps ----------------------------------------------------------
// 티켓 완료 시 자동 갱신은 최신 버전을 IN PLACE로 패치한다(새 버전을 만들지 않음).
// 그래서 created_time은 v8이 처음 만들어진 날에 머물고 updated_time만 올라간다.
// 화면에 찍는 시각은 "이 문서가 언제 기준인가" = 마지막으로 쓰인 시각이어야 하므로
// created_time이 아니라 updated_time을 쓴다.
function _specStamp(spec) {
    return new Date(spec.updated_time || spec.created_time).toLocaleString('ko-KR');
}

// ---- load / render -------------------------------------------------------
async function loadForProject() {
    const pid = getSpecProjectId();
    const genBtn = document.getElementById('spec-generate-btn');
    const versionSel = document.getElementById('spec-version');
    const deleteBtn = document.getElementById('spec-delete-btn');
    const body = document.getElementById('spec-body');
    const empty = document.getElementById('spec-empty');

    const importBtn = document.getElementById('spec-import-btn');
    const exportWrap = document.getElementById('spec-export-wrap');

    hideStatus();
    if (genBtn) genBtn.disabled = !pid;   // 단일 생성 버튼(엔진은 타입으로 자동 라우팅)
    if (versionSel) versionSel.style.display = 'none';
    if (deleteBtn) deleteBtn.style.display = 'none';
    if (importBtn) importBtn.style.display = pid ? 'inline-block' : 'none';  // 가져오기: 프로젝트만 선택되면 가능
    if (exportWrap) exportWrap.style.display = 'none';  // 내보내기: 완료 사양서 있을 때만(renderSpec에서 표시)

    if (!pid) {
        if (body) body.style.display = 'none';
        if (empty) { empty.style.display = 'block'; empty.querySelector('p').textContent =
            '프로젝트를 선택한 뒤 사양서 생성/갱신을 눌러 완료된 티켓 이력으로 사양서를 만드세요.'; }
        return;
    }

    let versions = [];
    try {
        const res = await fetch(`/api/project-specs/?project_id=${pid}`);
        versions = await res.json();
    } catch (e) {
        console.error('Error loading spec versions:', e);
    }
    // Regeneration (vs first-ever generation) = a completed version already exists.
    _hasCompletedSpec = (versions || []).some(v => v.status === 'completed');

    if (!versions || versions.length === 0) {
        if (body) body.style.display = 'none';
        if (empty) { empty.style.display = 'block'; empty.querySelector('p').innerHTML =
            '이 프로젝트의 사양서가 아직 없습니다. <b>사양서 생성/갱신</b>을 눌러 만드세요.'; }
        return;
    }

    // Version dropdown (newest first from API)
    if (versionSel) {
        versionSel.innerHTML = '';
        versions.forEach(v => {
            const opt = document.createElement('option');
            opt.value = v.id;
            const stamp = _specStamp(v);
            const flag = v.status === 'completed' ? '' : ` [${v.status}]`;
            const kindTag = v.kind === 'screen' ? '[화면] ' : '';
            opt.textContent = `${kindTag}v${v.version} · ${stamp}${flag}`;
            versionSel.appendChild(opt);
        });
        versionSel.style.display = 'inline-block';
    }

    // Load the newest version by default.
    await loadSpec(versions[0].id);
}

async function loadSpec(specId) {
    _currentSpecId = specId;
    const versionSel = document.getElementById('spec-version');
    if (versionSel) versionSel.value = String(specId);

    let spec;
    try {
        const res = await fetch(`/api/project-specs/${specId}`);
        if (!res.ok) throw new Error('불러오기 실패');
        spec = await res.json();
    } catch (e) {
        console.error('Error loading spec:', e);
        showStatus('danger', '사양서를 불러오지 못했습니다.');
        return;
    }
    renderSpec(spec);
}

function renderSpec(spec) {
    const body = document.getElementById('spec-body');
    const empty = document.getElementById('spec-empty');
    const deleteBtn = document.getElementById('spec-delete-btn');
    const exportWrap = document.getElementById('spec-export-wrap');
    if (empty) empty.style.display = 'none';
    if (body) body.style.display = 'flex';
    if (deleteBtn) deleteBtn.style.display = spec.status === 'generating' ? 'none' : 'inline-block';
    if (exportWrap) exportWrap.style.display = spec.status === 'completed' ? 'inline-block' : 'none';

    // Status banner
    if (spec.status === 'generating') {
        const verb = _hasCompletedSpec ? '재생성(갱신)' : '생성';
        showStatus('info', `<span class="spinner-border spinner-border-sm me-2"></span>사양서 ${verb} 중입니다… (완료 티켓 ${spec.ticket_count || '?'}건 분석) — 완료되면 자동으로 표시됩니다.`);
        pollGeneration(spec.id);
    } else if (spec.status === 'failed') {
        showStatus('danger', `<i class="bi bi-exclamation-triangle me-1"></i>생성 실패: ${spec.failure_reason || '알 수 없는 오류'}`);
    } else {
        hideStatus();
    }

    // Meta
    const meta = document.getElementById('spec-meta');
    if (meta) {
        const model = spec.model ? ` · ${spec.model}` : '';
        // v2(화면 단위)는 ticket_count 를 '화면 수'로 재활용한다 — 라벨도 그에 맞춘다.
        const basis = spec.kind === 'screen'
            ? `화면 ${spec.ticket_count || 0}개 기반`
            : `티켓 ${spec.ticket_count || 0}건 기반`;
        meta.textContent = `v${spec.version} · ${basis} · 갱신 ${_specStamp(spec)}${model}`;
    }

    // Latest spec markdown (product spec only — the server strips any legacy dev appendix).
    const mdEl = document.getElementById('spec-markdown');
    if (spec.status === 'generating') {
        if (mdEl) mdEl.innerHTML = '<p class="text-muted">생성이 완료되면 표시됩니다.</p>';
    } else if (mdEl) {
        // 접이식 섹션으로 렌더 — 1.28MB·mermaid 수백 개 문서를 한 번에 DOM 에 올리지 않는다
        // (펼친 섹션 1개만 렌더 → 저사양 브라우저 메모리 부족/멈춤 방지). 목차 앵커 내비 포함.
        renderSpecAccordion(mdEl, spec.spec_markdown || '');
    }

    // Change log — loaded lazily/paginated from the server (recent-first).
    _cl.specId = spec.id;
    _cl.category = '';
    _cl.search = '';
    const catSel = document.getElementById('cl-category');
    if (catSel) catSel.value = '';
    const searchInp = document.getElementById('cl-search');
    if (searchInp) searchInp.value = '';
    loadChangelog(true);
    setChangelogCollapsed(localStorage.getItem('specChangelogCollapsed') === '1');  // restore collapse pref
}

function renderChangelogItem(e) {
    // #id → ticket detail (opens the tickets page detail modal via ?detail=);
    // GitHub icon → commit diff (when the ticket produced a commit).
    const ticketCell = `<a href="/tickets?detail=${e.id}" target="_blank" rel="noopener" title="티켓 상세 열기">#${e.id}</a>`;
    const commitCell = e.commit_url
        ? `<a href="${e.commit_url}" target="_blank" rel="noopener" class="ms-1 text-decoration-none" title="커밋 diff (GitHub)"><i class="bi bi-github"></i></a>`
        : '';
    return `
        <li class="list-group-item py-2">
            <div class="d-flex justify-content-between align-items-start gap-2">
                <div class="small">${categoryBadge(e.category)} ${ticketCell}${commitCell}</div>
                <small class="text-muted flex-shrink-0">${e.date || ''}</small>
            </div>
            <div class="small mt-1">${escapeHtml(e.title || '')}</div>
        </li>`;
}

function onChangelogFilter() {
    _cl.category = document.getElementById('cl-category')?.value || '';
    _cl.search = (document.getElementById('cl-search')?.value || '').trim();
    loadChangelog(true);
}

function onChangelogSearchInput() {
    clearTimeout(_clSearchTimer);
    _clSearchTimer = setTimeout(onChangelogFilter, 350);  // debounce typing
}

// Collapse/expand the 변경 이력 panel (chevron in its header). When collapsed the
// panel shrinks to just its header bar and 최신 사양 widens to full width. The
// preference is remembered across reloads.
function setChangelogCollapsed(collapsed) {
    const card = document.getElementById('cl-card');
    const handle = document.getElementById('cl-handle');   // slim vertical bar on the right
    const specCol = document.getElementById('spec-col');
    const clCol = document.getElementById('changelog-col');
    if (card) card.style.display = collapsed ? 'none' : '';
    if (handle) handle.style.display = collapsed ? '' : 'none';
    // Collapsed: 최신 사양 fills, 변경 이력 shrinks to a slim right-edge handle.
    if (specCol) specCol.className = collapsed ? 'col mb-3' : 'col-lg-8 mb-3';
    if (clCol) clCol.className = collapsed ? 'col-auto mb-3' : 'col-lg-4 mb-3';
    localStorage.setItem('specChangelogCollapsed', collapsed ? '1' : '0');
}

function toggleChangelog() {
    setChangelogCollapsed(localStorage.getItem('specChangelogCollapsed') !== '1');
}

async function loadChangelog(reset) {
    if (!_cl.specId) return;
    if (reset) { _cl.offset = 0; _cl.loaded = 0; }

    const list = document.getElementById('spec-changelog');
    const btn = document.getElementById('cl-more');
    const isMore = !reset;
    const prevCount = list ? list.children.length : 0;

    // "더 보기" loading state so the click clearly does something.
    if (isMore && btn) {
        btn.disabled = true;
        btn.dataset.orig = btn.innerHTML;
        btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>불러오는 중…';
    }

    const params = new URLSearchParams({ offset: String(_cl.offset), limit: String(_cl.limit) });
    if (_cl.category) params.set('category', _cl.category);
    if (_cl.search) params.set('search', _cl.search);

    let data;
    try {
        const res = await fetch(`/api/project-specs/${_cl.specId}/changelog?${params.toString()}`);
        if (!res.ok) throw new Error('changelog fetch failed');
        data = await res.json();
    } catch (e) {
        console.error('Error loading changelog:', e);
        if (isMore && btn) { btn.disabled = false; btn.innerHTML = btn.dataset.orig || '더 보기'; }
        return;
    }

    if (reset && list) list.innerHTML = '';
    _cl.total = data.total;
    _cl.loaded += data.items.length;
    _cl.offset += data.items.length;

    if (list) {
        if (_cl.loaded === 0) {
            list.innerHTML = `<li class="list-group-item text-muted">${_cl.category || _cl.search ? '검색 결과 없음' : '변경 이력 없음'}</li>`;
        } else {
            list.insertAdjacentHTML('beforeend', data.items.map(renderChangelogItem).join(''));
        }
    }

    const count = document.getElementById('changelog-count');
    if (count) count.textContent = _cl.total ? `${_cl.loaded}/${_cl.total}건` : '0건';

    const more = document.getElementById('cl-more-wrap');
    if (more) more.style.display = _cl.loaded < _cl.total ? 'block' : 'none';

    if (isMore && btn) {
        btn.disabled = false;
        btn.innerHTML = btn.dataset.orig || '더 보기';
        // Bring the first newly-added item to the top of the list box + flash it.
        // Scroll ONLY the inner scroll box (not window/sticky ancestors) so it
        // lands reliably instead of stopping mid-way like scrollIntoView did.
        const scrollBox = document.getElementById('cl-scroll');
        const target = list && list.children[prevCount];
        if (scrollBox && target) {
            const boxRect = scrollBox.getBoundingClientRect();
            const tRect = target.getBoundingClientRect();
            scrollBox.scrollTo({ top: scrollBox.scrollTop + (tRect.top - boxRect.top), behavior: 'smooth' });
            for (let i = prevCount; i < list.children.length; i++) {
                const el = list.children[i];
                el.style.backgroundColor = '#fff3cd';  // brief highlight
                requestAnimationFrame(() => {
                    el.style.transition = 'background-color 1.6s ease';
                    el.style.backgroundColor = '';
                });
            }
        }
    }
}

function escapeHtml(s) {
    return (s || '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
}

function onVersionChange(specId) {
    if (specId) loadSpec(parseInt(specId));
}

// ---- generate / poll -----------------------------------------------------
// endpoint: '/generate'(v1 티켓 기반) | '/generate-screens'(v2 화면 단위). 두 버튼이 공유한다.
async function _runGenerate(endpoint, btnId) {
    const pid = getSpecProjectId();
    if (!pid) return;
    const btn = document.getElementById(btnId);
    const original = btn ? btn.innerHTML : '';
    if (btn) { btn.disabled = true; btn.innerHTML = '<span class="spinner-border spinner-border-sm me-1"></span>요청 중...'; }

    try {
        const res = await fetch('/api/project-specs' + endpoint, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ project_id: pid }),
        });
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            throw new Error(err.detail || '생성 요청 실패');
        }
        const data = await res.json();
        if (data.already_running) {
            showToast('이미 생성 중인 작업이 있습니다.', 'info');
        } else if (endpoint === '/generate-screens') {
            showToast('화면 단위 사양서 생성을 시작했습니다. 첫 전체 실행은 시간이 걸립니다.', 'success');
        } else {
            showToast(_hasCompletedSpec ? '사양서 갱신을 시작했습니다.' : '사양서 생성을 시작했습니다.', 'success');
        }
        // Refresh version list so the new (generating) version appears, then track it.
        await loadForProject();
        pollGeneration(data.id);
    } catch (e) {
        console.error('Error generating spec:', e);
        alert(e.message || '사양서 생성에 실패했습니다.');
    } finally {
        if (btn) { btn.disabled = !getSpecProjectId(); btn.innerHTML = original; }
    }
}

// 단일 진입점 — 사용자에겐 버튼 하나. 엔진은 프로젝트 타입으로 시스템이 고른다:
//   web        → v2(코드 기반 화면 단위, /generate-screens)
//   그 외(모바일/API) → v1(티켓 기반, /generate)
// web 은 첫 실행이 코드 전량 조사라 오래 걸리므로(이후 갱신은 변경분만·빠름) 비용을 확인받는다.
function generateSpecAuto() {
    const pid = getSpecProjectId();
    if (!pid) return;
    const type = _projectTypeById[pid];
    if (type === 'web') {
        const first = !_hasCompletedSpec;
        const msg = first
            ? '코드를 분석해 화면 단위 사양서를 만듭니다.\n첫 생성은 전체 화면을 조사하므로 수십 분~시간이 걸릴 수 있습니다(이후 갱신은 변경분만 재조사하여 빠릅니다).\n\n진행할까요?'
            : '코드를 다시 분석해 사양서를 갱신합니다(변경된 화면만 재조사, 보통 수 분).\n\n진행할까요?';
        if (!window.confirm(msg)) return;
        return _runGenerate('/generate-screens', 'spec-generate-btn');
    }
    // 모바일/API 등 비-web: 코드 라우트 스캔이 불가하므로 티켓 기반 v1.
    return _runGenerate('/generate', 'spec-generate-btn');
}

// 하위호환(직접 호출/콘솔용) — 라우팅은 generateSpecAuto 를 쓴다.
function generateSpec() { return _runGenerate('/generate', 'spec-generate-btn'); }
function generateScreenSpec() { return _runGenerate('/generate-screens', 'spec-generate-btn'); }

function pollGeneration(specId) {
    if (_specPollInterval) { clearInterval(_specPollInterval); _specPollInterval = null; }
    _specPollInterval = setInterval(async () => {
        try {
            const res = await fetch(`/api/project-specs/${specId}`);
            if (!res.ok) return;
            const spec = await res.json();
            if (spec.status !== 'generating') {
                clearInterval(_specPollInterval);
                _specPollInterval = null;
                if (spec.status === 'completed') showToast('사양서 생성 완료!', 'success');
                await loadForProject();  // refresh dropdown + show the finished version
            }
        } catch (e) {
            console.error('Error polling spec generation:', e);
        }
    }, 4000);
}

async function deleteCurrentSpec() {
    if (!_currentSpecId) return;
    if (!confirm('이 사양서 버전을 삭제할까요?')) return;
    try {
        const res = await fetch(`/api/project-specs/${_currentSpecId}`, { method: 'DELETE' });
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            throw new Error(err.detail || '삭제 실패');
        }
        showToast('삭제되었습니다.', 'success');
        await loadForProject();
    } catch (e) {
        alert(e.message || '삭제에 실패했습니다.');
    }
}

// ---- export / import (spec migration across projects) --------------------
function exportSpec(fmt) {
    if (!_currentSpecId) return;
    // Content-Disposition attachment → browser download
    window.open(`/api/project-specs/${_currentSpecId}/export?format=${fmt}`, '_blank');
}

async function importSpec(input) {
    const pid = getSpecProjectId();
    const f = input.files && input.files[0];
    input.value = '';  // allow re-selecting the same file later
    if (!pid || !f) return;
    if (!confirm(`"${f.name}" 의 사양서 본문(최신 사양)을 이 프로젝트의 새 버전으로 가져옵니다.\n(변경 이력·기준 티켓은 이 프로젝트의 티켓으로 새로 생성됩니다)`)) return;
    const fd = new FormData();
    fd.append('project_id', String(pid));
    fd.append('file', f);
    try {
        const res = await fetch('/api/project-specs/import', { method: 'POST', body: fd });
        if (!res.ok) {
            const err = await res.json().catch(() => ({}));
            throw new Error(err.detail || '가져오기 실패');
        }
        showToast('사양서를 가져왔습니다.', 'success');
        await loadForProject();
    } catch (e) {
        alert(e.message || '가져오기에 실패했습니다.');
    }
}

// ---- init ----------------------------------------------------------------
document.addEventListener('DOMContentLoaded', async function () {
    await loadSpecProjects();
    onSpecProjectChange(document.getElementById('spec-project')?.value || '');
});
