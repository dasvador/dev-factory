// /llm — the LLM gateway's ledger (llm_calls) as a screen. Everything rendered from the API goes
// through textContent / esc(): phase names are ours, but failure reasons carry model output.
(function () {
    const $ = (id) => document.getElementById(id);
    const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    const usd = (v) => (v == null ? '-' : '$' + Number(v).toFixed(Number(v) >= 1 ? 2 : 4));
    const sec = (ms) => (ms == null ? '-' : (ms / 1000).toFixed(1));
    const int = (v) => (v == null ? '-' : Number(v).toLocaleString());
    const hours = () => Number($('llm-hours').value || 24);

    async function getJSON(url) {
        const res = await fetch(url);
        if (!res.ok) throw new Error(`${url} → HTTP ${res.status}`);
        return res.json();
    }

    function statusBadge(status) {
        if (status === 'abandoned') return '<span class="badge bg-secondary" title="프로세스가 결과를 남기기 전에 죽은 호출(임대 만료)">중단</span>';
        const cls = status === 'success' ? 'bg-success' : status === 'running' ? 'bg-info'
            : (status === 'rate_limited' || status === 'refused') ? 'bg-warning text-dark' : 'bg-danger';
        return `<span class="badge ${cls}">${esc(status)}</span>`;
    }

    async function loadStatus() {
        const s = await getJSON('/api/admin/llm-gateway');
        $('st-cooldown').innerHTML = !s.enabled ? '<span class="text-muted">꺼짐</span>'
            : s.cooldown ? `<span class="text-warning" title="${esc(s.cooldown.reason)}">쿨다운 ~${esc(s.cooldown.until.slice(11, 16))}</span>`
                : '<span class="text-success">정상</span>';
        $('st-inflight').textContent = s.max_inflight ? `${s.inflight} / ${s.max_inflight}` : String(s.inflight);
    }

    async function loadSummary() {
        const d = await getJSON(`/api/admin/llm-calls/summary?hours=${hours()}`);
        const t = d.totals;
        $('st-calls').textContent = int(t.calls);
        $('st-cost').textContent = usd(t.cost_usd);
        $('st-failed').textContent = `${int(t.failed)} / ${int(t.abandoned)}`;
        $('st-failed').title = `실패 ${int(t.failed)}건 중 한도 초과 ${int(t.rate_limited)}건, 거절 ${int(t.refused)}건`;
        $('st-avg').textContent = t.avg_seconds == null ? '-' : `${t.avg_seconds}초`;

        $('bucket-label').textContent = d.bucket === 'hour' ? '(시간 단위)' : '(일 단위)';
        const max = Math.max(1e-9, ...d.by_bucket.map((b) => b.cost_usd || 0));
        $('llm-buckets').innerHTML = d.by_bucket.length ? d.by_bucket.map((b) => `
            <div class="d-flex align-items-center small mb-1" title="${esc(b.bucket)}: 호출 ${b.calls}, 실패 ${b.failed}, ${usd(b.cost_usd)}">
                <span class="text-muted" style="width:9.5em;flex:none">${esc(d.bucket === 'hour' ? b.bucket.slice(5) : b.bucket)}</span>
                <div class="bg-primary" style="height:.8em;width:${Math.max(0.5, 100 * (b.cost_usd || 0) / max)}%;max-width:60%"></div>
                <span class="ms-2">${usd(b.cost_usd)} · ${b.calls}회${b.failed ? ` · <span class="text-danger">실패 ${b.failed}</span>` : ''}</span>
            </div>`).join('') : '<span class="text-muted">이 기간의 호출이 없습니다.</span>';

        $('llm-phases').innerHTML = d.by_phase.length ? d.by_phase.map((p) => `
            <tr><td><code>${esc(p.phase_name)}</code></td><td>${esc(p.channel)}</td>
                <td class="text-end">${int(p.calls)}${p.running ? ` <span class="badge bg-info">${p.running} 진행</span>` : ''}${p.abandoned ? ` <span class="badge bg-secondary" title="프로세스가 결과를 남기기 전에 죽은 호출(임대 만료)">${p.abandoned} 중단</span>` : ''}</td>
                <td class="text-end ${p.failed ? 'text-danger' : ''}">${int(p.failed)}</td>
                <td class="text-end">${int(p.rate_limited)}</td>
                <td class="text-end">${usd(p.cost_usd)}</td><td class="text-end">${p.avg_seconds ?? '-'}</td>
                <td class="text-end">${p.max_seconds ?? '-'}</td>
                <td class="text-end">${int(p.input_tokens)} / ${int(p.output_tokens)}</td></tr>`).join('')
            : '<tr><td colspan="9" class="text-muted">이 기간의 호출이 없습니다.</td></tr>';
    }

    async function loadTickets() {
        const rows = await getJSON(`/api/admin/llm-calls/tickets?hours=${hours()}&limit=20`);
        $('llm-tickets').innerHTML = rows.length ? rows.map((r) => `
            <tr role="button" data-ticket="${Number(r.ticket_id)}">
                <td>#${Number(r.ticket_id)} <span class="text-muted">${esc(r.project_name || '')}</span><br>
                    <small>${esc((r.title || '(삭제된 티켓)').slice(0, 60))}</small></td>
                <td class="text-end">${int(r.calls)}</td><td class="text-end ${r.failed ? 'text-danger' : ''}">${int(r.failed)}</td>
                <td class="text-end">${usd(r.cost_usd)}</td><td class="text-end">${r.model_seconds}</td></tr>`).join('')
            : '<tr><td colspan="5" class="text-muted">이 기간에 티켓 호출이 없습니다.</td></tr>';
        $('llm-tickets').querySelectorAll('tr[data-ticket]').forEach((tr) =>
            tr.addEventListener('click', () => openTicket(Number(tr.dataset.ticket))));
    }

    async function loadFailures() {
        const rows = await getJSON(`/api/admin/llm-calls/failures?hours=${hours()}&limit=50`);
        $('llm-failures').innerHTML = rows.length ? rows.map((r) => `
            <tr><td class="text-nowrap small">${esc(r.started_at.slice(5, 16))}</td><td><code>${esc(r.phase_name)}</code></td>
                <td>${r.ticket_id ? `<a href="#" data-ticket="${Number(r.ticket_id)}">#${Number(r.ticket_id)}</a>` : '-'}</td>
                <td>${statusBadge(r.status)}${r.failure_kind ? `<br><small>${esc(r.failure_kind)}</small>` : ''}</td>
                <td class="small text-break">${esc(r.failure_reason || '')}</td></tr>`).join('')
            : '<tr><td colspan="5" class="text-muted">이 기간에 실패한 호출이 없습니다.</td></tr>';
        $('llm-failures').querySelectorAll('a[data-ticket]').forEach((a) =>
            a.addEventListener('click', (e) => { e.preventDefault(); openTicket(Number(a.dataset.ticket)); }));
    }

    let openSeq = 0;
    async function openTicket(id) {
        const seq = ++openSeq;                  // a slower earlier answer must not paint over this one
        const modal = bootstrap.Modal.getOrCreateInstance($('ticketCallsModal'));
        $('ticketCallsTitle').textContent = `티켓 #${id} 호출`;
        $('ticketCallsBody').innerHTML = '<tr><td colspan="8" class="text-muted">불러오는 중…</td></tr>';
        $('ticketCallsTrace').classList.add('d-none');
        $('ticketCallsNote').textContent = '';
        modal.show();
        try {
            const d = await getJSON(`/api/admin/llm-calls/ticket/${id}`);
            if (seq !== openSeq) return;
            if (d.ticket) $('ticketCallsTitle').textContent = `티켓 #${id} — ${d.ticket.title || ''} (${d.ticket.status})`;
            if (d.langfuse_url) {
                $('ticketCallsTrace').href = d.langfuse_url;
                $('ticketCallsTrace').classList.remove('d-none');
                $('ticketCallsNote').textContent = '프롬프트·응답은 Langfuse 트레이스에서 볼 수 있습니다 (Langfuse 가 켜져 있던 동안의 호출만).';
            } else {
                $('ticketCallsNote').textContent = 'Langfuse 트레이스가 없습니다 — 트레이스가 꺼져 있거나, 이 티켓의 호출이 Langfuse 가 꺼져 있던 동안 실행됐습니다. 호출 기록은 아래 원장에 모두 있습니다.';
            }
            const total = d.calls.reduce((s, c) => s + (c.cost_usd || 0), 0);
            $('ticketCallsBody').innerHTML = d.calls.map((c) => `
                <tr><td class="text-nowrap small">${esc(c.started_at.slice(5, 19))}</td><td><code>${esc(c.phase_name)}</code>
                    <small class="text-muted">${esc(c.channel)}</small></td><td class="small">${esc(c.model || '')}</td>
                    <td class="small">${esc(c.worker_id || '')}</td>
                    <td>${statusBadge(c.status)}${c.failure_kind ? `<br><small>${esc(c.failure_kind)}</small>` : ''}
                        ${c.failure_reason ? `<div class="small text-break text-muted">${esc(c.failure_reason)}</div>` : ''}</td>
                    <td class="text-end small">${int(c.input_tokens)} / ${int(c.output_tokens)}</td>
                    <td class="text-end">${usd(c.cost_usd)}</td><td class="text-end">${sec(c.duration_ms)}</td></tr>`).join('')
                + `<tr class="table-light"><td colspan="6" class="text-end">합계 ${d.calls.length}회</td><td class="text-end">${usd(total)}</td><td></td></tr>`;
        } catch (e) {
            if (seq !== openSeq) return;
            $('ticketCallsBody').innerHTML = `<tr><td colspan="8" class="text-danger">${esc(e.message)}</td></tr>`;
        }
    }

    async function loadAll() {
        const results = await Promise.allSettled([loadStatus(), loadSummary(), loadTickets(), loadFailures()]);
        results.filter((r) => r.status === 'rejected').forEach((r) => console.error('[llm_calls]', r.reason));
    }

    document.addEventListener('DOMContentLoaded', () => {
        $('llm-hours').addEventListener('change', loadAll);
        $('llm-refresh').addEventListener('click', loadAll);
        loadAll();
        setInterval(loadStatus, 15000);
    });
})();
