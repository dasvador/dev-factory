// Shared by the acceptance-eval pages (/eval/acceptance — blind labels, /eval/acceptance/audit —
// the judge's verdicts): unified-diff parsing into files and hunks, rendering, and the words of a
// criterion worth finding in code. No network, no model.
window.EvalDiff = (() => {
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));

  // tests, styles, lock files: folded at first — rarely where a criterion is decided
  const NOISE = /(^|\/)(__tests__|tests?|spec)\/|\.(test|spec)\.[jt]sx?$|\.(css|scss|sass|less|snap|lock)$|(^|\/)(package-lock\.json|yarn\.lock|pnpm-lock\.yaml)$/i;

  // [{name, hunks: [[{t: hunk|add|del|ctx, o, n, s}]]}]
  function parseDiff(text) {
    const out = []; let f = null, h = -1, oldNo = 0, newNo = 0;
    const lines = (text || '').split('\n');
    if (lines.length && lines[lines.length - 1] === '') lines.pop();          // the trailing newline
    const push = l => { if (h < 0) { f.hunks.push([]); h = 0; } f.hunks[h].push(l); };
    for (const line of lines) {
      // quoted when the path is non-ASCII (core.quotepath): diff --git "a/…" "b/…"
      const m = line.match(/^diff --git "?a\/(.+?)"? "?b\/(.+?)"?$/);
      if (m) { f = {name: m[2], hunks: []}; h = -1; out.push(f); continue; }
      if (!f) continue;
      if (line.startsWith('…[diff truncated]')) continue;                      // shown as a badge
      if (/^Binary files .* differ$/.test(line)) { push({t: 'hunk', s: '(바이너리 파일 — 내용 비교 없음)'}); continue; }
      const hm = line.match(/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/);
      if (hm) { oldNo = +hm[1]; newNo = +hm[2]; f.hunks.push([{t: 'hunk', s: line}]); h = f.hunks.length - 1; continue; }
      if (h < 0) continue;                                 // index / --- / +++ header
      if (line.startsWith('+')) push({t: 'add', n: newNo++, s: line.slice(1)});
      else if (line.startsWith('-')) push({t: 'del', o: oldNo++, s: line.slice(1)});
      else if (line.startsWith('\\')) push({t: 'ctx', s: line});
      else push({t: 'ctx', o: oldNo++, n: newNo++, s: line.slice(1)});
    }
    return out;
  }

  // one file as a collapsible block; `mark` (a RegExp or null) highlights words in code lines
  function renderFile(f, i, prefix, mark) {
    const all = f.hunks.flat();
    const code = s => {
      if (!mark) return esc(s);
      let html = '', last = 0;
      mark.lastIndex = 0;
      s.replace(mark, (m, off) => { html += esc(s.slice(last, off)) + '<mark>' + esc(m) + '</mark>'; last = off + m.length; return m; });
      return html + esc(s.slice(last));
    };
    return `<div class="ae-file" id="${prefix}f${i}">
      <div class="ae-file-head" data-t="${prefix}t${i}"><i class="bi bi-chevron-down me-1"></i>${esc(f.name)}
        <span class="text-success ms-2">+${all.filter(l => l.t === 'add').length}</span>
        <span class="text-danger">-${all.filter(l => l.t === 'del').length}</span></div>
      <table class="ae-diff" id="${prefix}t${i}"><tbody>${all.map(l => l.t === 'hunk'
        ? `<tr class="hunk"><td class="ln"></td><td class="ln"></td><td class="code">${esc(l.s)}</td></tr>`
        : `<tr class="${l.t}"><td class="ln">${l.o ?? ''}</td><td class="ln">${l.n ?? ''}</td><td class="code">${code(l.s)}</td></tr>`).join('')}
      </tbody></table></div>`;
  }

  function bindFolds(root) {
    root.querySelectorAll('.ae-file-head').forEach(h => h.onclick = () => {
      const t = document.getElementById(h.dataset.t); t.classList.toggle('d-none');
      h.querySelector('i').className = 'bi me-1 ' + (t.classList.contains('d-none') ? 'bi-chevron-right' : 'bi-chevron-down');
    });
  }

  // words of a criterion worth finding in code: quoted text, identifiers / file names, Korean nouns
  const EN_STOP = new Set(['the', 'and', 'for', 'with', 'not', 'can', 'are', 'that', 'this', 'from', 'when', 'api']);
  function termsOf(text) {
    const out = new Set();
    (text.match(/[`'"「“‘]([^`'"」”’]{2,40})[`'"」”’]/g) || []).forEach(q => out.add(q.slice(1, -1)));
    (text.match(/[A-Za-z_][A-Za-z0-9_./-]{2,}/g) || []).forEach(w => { if (!EN_STOP.has(w.toLowerCase())) out.add(w); });
    (text.match(/[가-힣]{2,}/g) || []).forEach(w => {
      if (/(다|요)$/.test(w)) return;                                   // verbs and endings
      w = w.replace(/(으로|에서|에게|까지|부터|이나|이|가|을|를|은|는|에|의|로|와|과|도|만)$/, '');
      if (w.length >= 2 && !['기존', '그대로', '경우', '화면에', '사용자'].includes(w)) out.add(w);
    });
    return [...out].sort((a, b) => b.length - a.length).slice(0, 12);
  }

  const termRegex = terms => terms.length
    ? new RegExp(terms.map(t => t.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|'), 'gi') : null;

  return {esc, NOISE, parseDiff, renderFile, bindFolds, termsOf, termRegex};
})();
