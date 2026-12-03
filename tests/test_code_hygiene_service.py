"""Tests for code_hygiene_service pure parsing/summary logic."""

import json

from app.services.code_hygiene_service import (
    DuplicateClone,
    HygieneReport,
    KnipCounts,
    build_hygiene_summary,
    build_knip_counts,
    extract_knip_items,
    find_structural_duplicates,
    normalize_ts_line,
)

# Real knip v6 --reporter json shape: top-level `issues`, each per-file entry
# with non-empty `files` = unused file, `exports`/`types` = unused exports.
KNIP_V6 = json.dumps({
    "issues": [
        {"file": "e2e/helpers/test-utils.ts", "files": [{"name": "e2e/helpers/test-utils.ts"}],
         "exports": [], "types": []},
        {"file": "src/components/AdBanner.tsx", "files": [{"name": "src/components/AdBanner.tsx"}]},
        {"file": "src/lib/db.ts", "files": [], "exports": [{"name": "resetDb"}], "types": [{"name": "T"}]},
    ]
})


def _block(prefix: str, n: int = 35) -> str:
    # a realistic-ish block: each line references identifiers + a string testid
    return "\n".join(
        f'  const {prefix}_{i} = render({{ testid: "{prefix}Item-{i}", idx: {i} }});'
        for i in range(n)
    )


class TestNormalize:
    def test_identifiers_strings_numbers_collapsed_keywords_kept(self):
        a = normalize_ts_line('  const carePlan1 = render({ testid: "carePlan1Item-3", idx: 3 });')
        b = normalize_ts_line('  const carePlan2 = render({ testid: "carePlan2Item-9", idx: 9 });')
        assert a == b                      # renamed copy normalizes identically
        assert "const" in a and "ID" in a  # keyword kept, identifiers collapsed


class TestStructuralDuplicates:
    def test_detects_verbatim_copy(self):
        b = _block("foo")
        content = f"export function one() {{\n{b}\n  return null;\n}}\nexport function two() {{\n{b}\n  return null;\n}}\n"
        clones = find_structural_duplicates({"x.tsx": content}, min_lines=30)
        assert len(clones) >= 1

    def test_detects_identifier_renamed_copy(self):
        # the #2099 case: same structure, identifiers/testids renamed → must still flag
        content = (
            f"export function historyOne() {{\n{_block('carePlan1')}\n  return null;\n}}\n"
            f"export function historyTwo() {{\n{_block('carePlan2')}\n  return null;\n}}\n"
        )
        clones = find_structural_duplicates({"CarePlanTab.tsx": content}, min_lines=30)
        assert len(clones) >= 1
        assert "CarePlanTab.tsx" in clones[0].first

    def test_no_false_positive_on_distinct_short_code(self):
        content = "export const a = 1;\nexport function f() { return a + 2; }\n"
        assert find_structural_duplicates({"x.tsx": content}, min_lines=30) == []


class TestExtractKnip:
    def test_extract_items_v6_shape(self):
        items = extract_knip_items(KNIP_V6)
        assert "file:e2e/helpers/test-utils.ts" in items
        assert "file:src/components/AdBanner.tsx" in items
        assert "exports:src/lib/db.ts:resetDb" in items
        assert "types:src/lib/db.ts:T" in items
        assert sum(1 for i in items if i.startswith("file:")) == 2

    def test_extract_empty_and_malformed_safe(self):
        assert extract_knip_items("") == []
        assert extract_knip_items("garbage") == []
        assert extract_knip_items(json.dumps({})) == []


class TestKnipBaseline:
    def test_first_run_flags_nothing(self):
        items = extract_knip_items(KNIP_V6)
        k = build_knip_counts(items, [], first_run=True)
        assert k.first_run is True
        assert k.new_files == 0 and k.new_exports == 0
        assert k.backlog == len(items)

    def test_only_new_items_reported(self):
        baseline = ["file:old/Legacy.tsx", "exports:src/lib/db.ts:resetDb"]
        current = baseline + ["file:src/components/NewDead.tsx", "exports:src/x.ts:newFn"]
        k = build_knip_counts(current, baseline)
        assert k.new_files == 1            # NewDead.tsx
        assert k.new_exports == 1          # newFn
        assert k.backlog == 2              # the two pre-existing still present

    def test_removed_backlog_not_counted(self):
        # an item that left the codebase is neither new nor backlog
        k = build_knip_counts(["file:a.tsx"], ["file:a.tsx", "file:gone.tsx"])
        assert k.new_files == 0 and k.backlog == 1


class TestSummary:
    def test_clean(self):
        s = build_hygiene_summary(HygieneReport(files_scanned=3))
        assert "clean" in s and "3 changed file(s)" in s

    def test_reports_dup_and_new_unused_with_backlog(self):
        r = HygieneReport(
            files_scanned=2,
            clones=[DuplicateClone(lines=42, first="CarePlanTab.tsx:100", second="CarePlanTab.tsx:800")],
            knip=KnipCounts(new_files=1, new_exports=2, backlog=47, sample_new=["file:x.tsx"]),
        )
        s = build_hygiene_summary(r)
        assert "1 duplicate block(s)" in s
        assert "1 new unused file(s)" in s
        assert "2 new unused export(s)" in s
        assert "47 pre-existing" in s          # backlog shown but not as a failure
        assert "does not block deploy" in s

    def test_first_run_shows_baseline_note(self):
        s = build_hygiene_summary(HygieneReport(files_scanned=1, knip=KnipCounts(first_run=True, backlog=12)))
        assert "baseline established" in s and "12" in s

    def test_clean_property(self):
        assert HygieneReport(files_scanned=1).clean is True
        assert HygieneReport(clones=[DuplicateClone(1, "a", "b")]).clean is False
        assert HygieneReport(knip=KnipCounts(new_files=1)).clean is False
        assert HygieneReport(knip=KnipCounts(backlog=99)).clean is True   # backlog alone = clean
