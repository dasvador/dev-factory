"""Unit-test detection + per-project failure baseline for the post-commit pipeline.

Two problems, one module.

**1. The Unit Test step never ran on web projects.** The pipeline decided "does this
project have tests?" by looking for ``test/`` or ``tests/`` at the repo root — but
``unit_test_writing_guide.md`` (the factory's OWN guide, which every web ticket is given)
mandates ``src/test/`` for Next.js. So the factory told the AI to write tests in a place
the pipeline was structurally unable to find. Measured on the alpha logs: **556 runs,
every one "Unit Test: SKIP", zero PASS and zero FAIL**, while minnanocare-jp alone had
accumulated 327 test files.

**2. Turning it on naively would have filed a bug ticket on every single ticket.** Those
327 files had never been executed by CI, so they had rotted: a full run measured
**72 failed suites / 298 failed tests out of 6,419** (88s — well inside the 5-min budget).
An unconditional pass/fail gate would hand the AI a 298-failure dump forever.

So this mirrors the pattern the pipeline already uses for knip (see
``code_hygiene_service`` + ``data/knip_baselines/``): keep a per-project baseline of the
failures that were ALREADY there, and only report the ones this ticket added. Today's
regressions get caught; the pre-existing backlog stays visible as a count and is somebody's
separate, deliberate cleanup.

Parsing is best-effort by design: if the runner's output can't be understood, the caller
falls back to plain pass/fail rather than guessing. A baseline built from a misparse would
suppress real failures, which is worse than no baseline at all.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Sequence

# `npm init` writes this as the default test script. It is not a test suite; running it
# just exits 1, which would look like a failing test run on every project that never set
# one up.
NPM_PLACEHOLDER_TEST = 'echo "Error: no test specified" && exit 1'

_NODE_FRAMEWORKS = {"react", "react_native", "node_api"}

# Directories a project might keep tests in. `src/test` / `src/tests` are what the guide
# actually asks for on Next.js; the root ones are the Flutter/pytest convention.
_TEST_DIRS = ("test", "tests", "src/test", "src/tests", "__tests__", "src/__tests__")


@dataclass
class TestSetup:
    """Why we believe this project has runnable tests (for the log line)."""
    reason: str
    test_dirs: List[str] = field(default_factory=list)


@dataclass
class TestDelta:
    """Current failures split against the baseline."""
    new: List[str] = field(default_factory=list)       # regressions this ticket introduced
    fixed: List[str] = field(default_factory=list)     # baselined failures that now pass
    backlog: int = 0                                   # pre-existing failures still failing
    first_run: bool = False                            # baseline just established

    @property
    def regressed(self) -> bool:
        return bool(self.new)


# ── attribution: is this delta actually THIS ticket's doing? ──────────────────
# The delta answers "what is failing now that wasn't baselined". It does NOT answer
# "who broke it" — and the pipeline was reading the first as the second.
#
# Measured (2026-08-06, project 70 = minnanocare-jp main, the prod track): #80 dev was
# merged into #70 (1,286 commits), then the next ticket #3209 ran the pipeline. The
# baseline had been taken on the pre-merge LP-only tree (20 suites), so every suite the
# merge brought in counted as NEW: 51 reported, of which **50 were inherited** and 1 was
# real. The resulting `[Auto-Bug]` #3210 was told to fix 51 regressions on the prod-track
# branch, and — because an open auto-bug defers deploy — it also held the original
# ticket's commit out of dev for 22 minutes.
#
# Two independent guards, in this order. The first is deterministic and says WHY; the
# second is a volume backstop for causes the first can't see.

MASS_REGRESSION_CAP = 10
"""Above this, "one ticket broke N suites" stops being a credible reading.

Chosen from the corpus, not from taste. Of the 65 `[Auto-Bug] Unit Test` tickets ever
filed, 29 carry the machine-readable `N NEW failing suite(s)` line: **23 at N=1, 5 at
N=2, and one at N=51** (#3210, the accident above). There is nothing between 2 and 51,
so a cap of 10 has zero measured collateral. Sits an order of magnitude above the real
population deliberately — this is a backstop against a broken premise, not a quality bar.

⚠️ **The evidence covers 29 of 65.** The other 36 predate the baseline feature and carry
no count in a form this could read, so a value between 2 and 51 among them is not ruled
out — the claim is "zero collateral on the 29 measurable ones", not "never happened".
Stated because the last threshold picked here (PR #198) was justified by a number whose
scope was not written down, and it turned out to be measuring something else.
"""

# ── which commits did the factory itself produce? ─────────────────────────────
# The single place that answers this. Getting it wrong is not symmetric: an unrecognized
# factory commit reads as foreign, which SUPPRESSES the bug ticket — a real regression
# waved through in silence. So every shape the factory emits must be listed here.
#
# Measured on minnanocare-jp (last 300 commits per branch, 2026-08-06), because the first
# version of this recognizer knew only the bracket form and that was wrong for about half
# of all tickets:
#
#   branch   ticket commits   with a companion `Update … (Ticket #N)`
#   main     167              73  (44%)
#   dev      163              90  (55%)
#
# The shapes, and where they are written:
#   `[Ticket #123] title`                    ticket_executor (main commit, guide-validation
#                                            commit) and review_before_push_service (`… (retry)`)
#   `Update project structure and development documents (Ticket #123)`
#                                            ticket_executor — the structure/document cache
#                                            commit, pushed AFTER the main commit, so it is
#                                            the one sitting at HEAD when the pipeline clones
#   `Update project_structure.md for Ticket #2612`
#                                            not a factory format at all — the AI committing
#                                            by itself (the documented #2612 case), which the
#                                            pipeline still measures
#
# Hence ONE pattern rather than a list of shapes: the question is "was a pipeline run tied
# to a ticket for this commit", and every shape above answers it by naming the ticket. The
# bracket form is leftmost in its own subject, so a subject naming two tickets resolves to
# its own. Widening this way risks reading a HUMAN commit that merely mentions a ticket
# ("revert Ticket #123") as a pipeline commit, which would end the walk early and hide a
# genuinely foreign commit — measured 0 of 600 subjects across both branches, against 1 of
# 600 that this catches. The cap still backs up the large cases either way.
_TICKET_REF = re.compile(r"Ticket #(\d+)")


def pipeline_commit_ticket_id(subject: str) -> Optional[int]:
    """The ticket this commit belongs to, or None if no pipeline run is tied to it.

    None is the whole judgement below: such a commit changed the branch without anything
    measuring the result, so what it broke lands on whoever runs next.
    """
    m = _TICKET_REF.search(subject or "")
    return int(m.group(1)) if m else None


def _same_commit(a: str, b: str) -> bool:
    """Hash equality tolerant of abbreviation on either side."""
    a, b = (a or "").strip(), (b or "").strip()
    if not a or not b:
        return False
    return a.startswith(b) or b.startswith(a)


def history_contains(entries: Sequence[tuple], commit: Optional[str]) -> bool:
    """Is `commit` inside this `git log` window? Separates the two reasons the walk can
    fail — "the anchor is not in a `--depth=30` clone" (the window is too small) from
    "there is genuinely no prior run" — which `find_foreign_commits` collapses into one
    `None`. The caller needs them apart to know whether the depth is what to change.
    """
    return bool(commit) and any(_same_commit(h, commit) for h, _ in entries)


@dataclass
class Attribution:
    """Whether a regression set can be charged to the ticket that just ran."""
    attributable: bool
    reason: str = ""                                   # empty when attributable
    foreign_commits: List[str] = field(default_factory=list)


def find_foreign_commits(
    entries: Sequence[tuple], ticket_id: int, head_commit: Optional[str] = None,
    last_measured_commit: Optional[str] = None,
) -> Optional[List[str]]:
    """Commits that landed since the previous pipeline run without being measured by it.

    `entries` is newest-first `(hash, subject)` (`git log --format=%H%x1f%s`). Two phases:

    1. Consume this ticket's own tail. A ticket can leave several commits — the main one,
       a guide-validation commit, and the structure/document cache commit that is pushed
       last and therefore sits at HEAD. `head_commit` (the hash the executor recorded for
       this ticket) anchors the case message matching cannot reach: when the AI commits by
       itself it writes whatever message it likes (Ticket #2798 used `Fix: … (#2798)`), so
       the commit carries no marker and would otherwise be read as somebody else's.
    2. Walk down to where the last baseline was actually taken and collect what is in
       between. **`last_measured_commit` is the right anchor and the marker is a fallback**
       — see below.

    ⚠️ **A ticket marker is not proof that a pipeline measured the commit.** That
    equivalence was the whole of phase 2 until 2026-08-30, and it is false: the CI worker
    only opened a pipeline for a project whose queue was **empty**, so under continuous
    registration a ticket's commit could be pushed with no pipeline of its own and the
    breakage surfaced on whoever ran next. Measured over 2026-08-23..30 the per-ticket
    pipeline ran for **77% of p70 commits and 54% of p71's**, and one run covered as many
    as **11 tickets** (p71 `#3655..#3665`, 4 new failing suites all charged to `#3665`).
    Two auto-bugs name the real culprit in their own solution text — `#3724` says
    `#3721`/`#3722`, `#3794` says `#3787` — while being filed against `#3723`/`#3792`.
    The walk stopped at those commits precisely *because* they carried a marker, so the
    guard reported "clean" in the exact case it exists to catch.

    ⚠️ **The anchor only reaches that 11-ticket batch because the clone depth went to 30
    in the same change.** Stated the other way, and this is the trap: the batch is **18
    commits** (`66a350d6..5fbf40f7`, `ahead_by=18` — 11 ticket commits plus 7
    `Update development documents` ones), so under the old `--depth=10` the anchor was
    below the floor, the walk returned `None`, and the volume cap waved the 4 suites
    through to `#3665` exactly as before. Anyone reading this example as "the anchor
    catches it" and then lowering the depth for clone cost restores the bug with the
    guard still nominally in place. Depth and anchor are one fix, not two.

    `last_measured_commit` is the hash the previous pipeline run recorded (kept beside the
    baseline as `p{id}.measured.json`), so it answers "where was the baseline
    taken" by observation instead of by inference. Everything above it — factory commits
    included — landed unmeasured. The queue gate is fixed too, but the two failure modes
    are independent: a pipeline slower than the ticket stream still batches, and this is
    what keeps the resulting bug ticket honest.

    Returns None for "cannot tell": the clone is `--depth=30`, so running out of history
    without reaching the anchor is genuinely unknown, not proof of innocence. Callers must
    not read None as a clean bill of health — it just means this guard abstains and the
    volume cap decides.
    """
    idx = 0
    while idx < len(entries):
        commit_hash, subject = entries[idx][0], entries[idx][1]
        if pipeline_commit_ticket_id(subject) == ticket_id:
            idx += 1
            continue
        if head_commit and _same_commit(commit_hash, head_commit):
            idx += 1          # our own (unmarked) commit; prior history starts below it
            break
        break

    foreign: List[str] = []
    while idx < len(entries):
        commit_hash, subject = entries[idx][0], entries[idx][1]
        if last_measured_commit:
            # Observed anchor: this is the commit the previous run actually measured.
            if _same_commit(commit_hash, last_measured_commit):
                return foreign
        elif pipeline_commit_ticket_id(subject) is not None:
            # Fallback for the first run after this feature ships (no anchor recorded yet)
            # and for any project whose anchor file was lost. Weaker for the reason in the
            # docstring, but strictly better than abstaining on every project at once.
            return foreign
        foreign.append(subject.strip())
        idx += 1
    return None  # history exhausted: no previous pipeline run in view


def classify_attribution(
    new_count: int, foreign: Optional[Sequence[str]], cap: int = MASS_REGRESSION_CAP
) -> Attribution:
    """Decide whether to charge `new_count` regressions to this ticket.

    Order matters: the commit check runs first because it explains itself. "2 merge
    commits landed since the last pipeline run" is a fact a human can act on, whereas
    "51 is too many" only says the premise smells. A one-suite regression that arrives
    alongside a merge is still not this ticket's, so the commit check is NOT gated on
    volume.
    """
    if new_count <= 0:
        return Attribution(attributable=True)
    if foreign:
        # ⚠️ The wording says "unmeasured", not "not produced by the pipeline". Once the
        # anchor is the previously measured commit, most of what lands here IS a factory
        # commit — another ticket's, pushed while this project's pipeline was busy. The
        # old wording read as "a human/merge touched the branch", which sent the reader
        # looking for something that isn't there.
        return Attribution(
            attributable=False,
            reason=(
                f"{len(foreign)} commit(s) landed since the previous pipeline run without "
                f"being measured by one, so these failures are not necessarily this ticket's"
            ),
            foreign_commits=list(foreign),
        )
    if new_count > cap:
        return Attribution(
            attributable=False,
            reason=(
                f"{new_count} new failing suites exceeds the plausibility cap ({cap}) for a "
                f"single ticket — the baseline is most likely stale"
            ),
        )
    return Attribution(attributable=True)


def build_unattributed_summary(delta: "TestDelta", attribution: Attribution) -> str:
    """Pipeline summary line for a regression set we refuse to charge to this ticket.

    Says the count out loud. The failures are still absorbed by the baseline ratchet (the
    same thing a human does by hand — delete `data/test_baselines/p{id}.json` before the
    first ticket after a big merge), so this line is the only place the absorption is
    visible.
    """
    head = (
        f"Unit Test: {len(delta.new)} new failing suite(s) NOT attributed to this ticket "
        f"— no bug ticket filed ({attribution.reason})"
    )
    if attribution.foreign_commits:
        head += "\n[commits since previous pipeline run]\n" + "\n".join(
            f"- {s}" for s in attribution.foreign_commits[:10]
        )
    head += "\n[absorbed into baseline]\n" + "\n".join(delta.new[:20])
    if len(delta.new) > 20:
        head += f"\n… and {len(delta.new) - 20} more"
    return head


def _read_package_json(working_dir: str) -> Optional[dict]:
    try:
        raw = (Path(working_dir) / "package.json").read_text(encoding="utf-8")
        data = json.loads(raw)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def existing_test_dirs(working_dir: str) -> List[str]:
    root = Path(working_dir)
    return [d for d in _TEST_DIRS if (root / d).is_dir()]


def detect_test_setup(working_dir: str, framework: str) -> Optional[TestSetup]:
    """Does this project have tests worth running? None ⇒ genuinely nothing to run.

    Deliberately NOT "does <repo>/test exist". A Next.js project built to our own guide
    keeps them in ``src/test/`` and declares ``"test": "jest"`` in package.json; the old
    root-directory check could never see either.
    """
    dirs = existing_test_dirs(working_dir)

    if framework == "flutter":
        # Flutter's convention really is `test/` at the root, and `flutter test` needs it.
        return TestSetup("test/ directory", dirs) if (Path(working_dir) / "test").is_dir() else None

    if framework in ("python_api", "py_app"):
        if dirs:
            return TestSetup(f"{dirs[0]}/ directory", dirs)
        try:
            if any(Path(working_dir).glob("test_*.py")):
                return TestSetup("test_*.py at repo root", dirs)
        except OSError:
            pass
        return None

    # ts_app (TypeScript SPA + API / API only): the same package.json rule, but it is NOT in
    # _NODE_FRAMEWORKS — that set also means "parse jest output" below, and these run vitest
    if framework in _NODE_FRAMEWORKS or framework == "ts_app":
        pkg = _read_package_json(working_dir)
        script = ((pkg or {}).get("scripts") or {}).get("test")
        if isinstance(script, str) and script.strip() and script.strip() != NPM_PLACEHOLDER_TEST:
            # A watch-mode script never exits, so detecting it would buy a 5-minute
            # timeout on every ticket. Widening detection to "a script exists" is what
            # makes this reachable at all.
            #
            # Only the flag that TURNS WATCH ON counts. `--watchAll=false` is the standard
            # CRA / Next.js CI incantation, and `\b` after `--watchAll` matches before the
            # `=` too — so the obvious rule silently skips the projects most likely to have
            # a working CI script, and the log would only say "no runnable test setup".
            # (Surveyed the org first: 4 repos use bare `jest`, 2 use `vitest`, 0 use any
            # watch flag — so this whole guard is precautionary, which is exactly why it
            # must not cost a false skip.)
            if re.search(r"(^|\s)--watch(All)?(?!\s*=\s*(false|0))\b", script):
                return None
            return TestSetup(f'package.json scripts.test = "{script.strip()[:40]}"', dirs)
        # No usable script — a bare test directory alone can't be run by `npm test`.
        return None

    return TestSetup(f"{dirs[0]}/ directory", dirs) if dirs else None


# ── failure identity ──────────────────────────────────────────────────────────
# Baseline at SUITE (file) granularity, not per-test. Jest and pytest both name the file
# reliably, while individual test titles get reworded constantly — a renamed test would
# read as "one fixed + one new" and cry regression on a no-op edit.

_JEST_FAIL = re.compile(r"^\s*(?:\x1b\[[0-9;]*m)*\s*FAIL\s+(?:\x1b\[[0-9;]*m)*\s*(\S+)", re.MULTILINE)
_PYTEST_FAIL = re.compile(r"^(?:FAILED|ERROR)\s+(\S+?)(?:::|\s|$)", re.MULTILINE)

# Vitest (the TS stacks' `ts_app`: root `npm test --workspaces` → `vitest run` per workspace).
# Read from vitest's STDOUT (measured 2026-11-06, stdout and stderr captured apart): npm's
# `> <package>@<version> test` header + `> vitest run`, ` RUN  v3.2.7 …`, the file list —
# ` ✓ <file> (N tests)` passed, ` ❯ <file> (N tests | M failed)` failed (a file that fails to
# load is ` ❯ <file> (0 test)`) — and ` Test Files  2 failed | 4 passed (6)`. The ` FAIL <file>
# > <test>` detail lines go to STDERR, so they are not used. The pipeline therefore hands this
# parser the UNFILTERED output (`StepResult.raw_output`): its failure path keeps only keyword
# lines of stdout, which drops the headers and the RUN line (review repro: None every time).
# Relative paths repeat across workspaces, so a suite is named `<package>/<file>`.
# Before this parser every ts_app run fell to plain pass/fail ("output not parseable"), so
# with failures already in the tree each new ticket read them as fresh (ts-trial-notes #99787).
_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_NPM_RUN_HEADER = re.compile(r"^> (\S+?)(?:@\S+)? test\s*\n> (.*)$", re.MULTILINE)
_VITEST_RUN = re.compile(r"^\s*RUN\s+v\d", re.MULTILINE)
_VITEST_FAILED_FILE = re.compile(r"^ {0,2}❯ (\S+?\.[cm]?[jt]sx?) \(\d+ tests?\b", re.MULTILINE)
_VITEST_FILES_LINE = re.compile(r"^\s*Test Files\s+(.*)$", re.MULTILINE)
_VITEST_ERRORS_LINE = re.compile(r"^\s*Errors\s+\d+\s+errors?\b", re.MULTILINE)


def _vitest_failing_files(output: str) -> Optional[List[str]]:
    text = _ANSI.sub("", output)
    heads = list(_NPM_RUN_HEADER.finditer(text))
    segments = ([(m.group(1), m.group(2), text[m.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)])
                 for i, m in enumerate(heads)] if heads else [("", "vitest", text)])
    failing, ran = set(), False
    for package, command, seg in segments:
        if "vitest" not in command:
            if re.search(r"(?:^|\s)(?:--workspaces?|-ws)\b", command):
                continue                              # the root `npm test --workspaces` fan-out
            return None                               # a workspace runs something else (`jest`,
                                                      # `npm run test:unit` …) — not ours to read
                                                      # (review: its failures were skipped → [] → PASS)
        if not _VITEST_RUN.search(seg):
            return None                               # a workspace's vitest died before running —
                                                      # never baseline the others as if it had none
        ran = True
        totals = _VITEST_FILES_LINE.findall(seg)
        if not totals or _VITEST_ERRORS_LINE.search(seg):
            return None                               # cut off, or unhandled errors fail the run
                                                      # outside any file — not a per-suite answer
        m = _FAILED_COUNT.search(totals[-1])
        want = int(m.group(1)) if m else 0
        files = set(_VITEST_FAILED_FILE.findall(seg))
        if len(files) != want:
            return None
        failing |= {f"{package}/{f}" if package else f for f in files}
    return sorted(failing) if ran else None

# Match the whole `Test Suites:` line, then look for the failed count INSIDE it.
# Jest builds that line as `(suitesFailed ? `${suitesFailed} failed, ` : '') + ...`, so an
# all-green run prints `Test Suites: 254 passed, 254 total` with the word "failed" absent
# entirely — a regex that requires `(\d+) failed` finds nothing and reads a perfectly
# healthy run as unparseable. That failed in the worst possible direction: a green project
# would never get a baseline written, so its FIRST regression would land on `first_run`,
# be silently absorbed, and never be reported again. The feature would have worked only on
# projects whose suites were already rotten.
_JEST_TOTALS_LINE = re.compile(r"^\s*Test Suites:(.*)$", re.MULTILINE)
_FAILED_COUNT = re.compile(r"(\d+)\s+failed")


def extract_failing_suites(framework: str, output: str) -> Optional[List[str]]:
    """Failing test FILES, or None when the output can't be understood.

    None is a real answer, not an error: the caller must fall back to plain pass/fail
    rather than write a baseline it can't justify.
    """
    if not output or not output.strip():
        return None

    if framework in _NODE_FRAMEWORKS:
        # Jest prints `FAIL <path>` TWICE per suite (live reporter + final summary) and
        # sends everything to stderr — measured on minnanocare-jp: 144 lines for 72 suites,
        # 6.9 MB. Dedup is mandatory.
        hits = {h.strip() for h in _JEST_FAIL.findall(output)}
        # LAST match, not the first: the old regex required `(\d+) failed`, so a stray
        # line was skipped and the scan reached the real summary. Now that any
        # `Test Suites:` line matches, a test that merely *prints* that string (console.log
        # lands in the same stream) would be read as the summary — with no count, giving
        # want=0 and a bogus mismatch. The final summary is always last.
        totals_lines = _JEST_TOTALS_LINE.findall(output)
        totals = totals_lines[-1] if totals_lines else None

        if totals is None:
            # No totals line ⇒ the run was cut off (or isn't jest). Never baseline from a
            # partial set: it would record a fraction of the real failures, and the next
            # run's *different* fraction would then read as brand-new regressions.
            return None
        m = _FAILED_COUNT.search(totals)
        want = int(m.group(1)) if m else 0   # no "N failed" on the line ⇒ all green
        if len(hits) != want:
            # Truncated mid-stream: we saw the summary but not every FAIL line.
            return None
        return sorted(hits)

    if framework == "ts_app":
        return _vitest_failing_files(output)

    if framework in ("python_api", "py_app"):
        hits = _PYTEST_FAIL.findall(output)
        if hits:
            return sorted({h.strip() for h in hits})
        if re.search(r"^\s*=+.*\b\d+ passed\b", output, re.MULTILINE) or " passed" in output:
            return []
        return None

    return None  # flutter et al. — keep the old pass/fail semantics


def build_test_delta(
    current: Sequence[str], baseline: Sequence[str], first_run: bool = False
) -> TestDelta:
    """Diff current failures against the baseline. On first_run nothing is flagged."""
    cur, base = set(current), set(baseline)
    if first_run:
        return TestDelta(new=[], fixed=[], backlog=len(cur), first_run=True)
    return TestDelta(
        new=sorted(cur - base),
        fixed=sorted(base - cur),
        backlog=len(cur & base),
    )


# 러너 출력에서 스위트 하나의 블록을 잘라내기 위한 경계.
#
# jest 는 스위트마다 `PASS <path>` / `FAIL <path>` 를 줄머리에 찍고 그 아래에 그 스위트의
# `●` 실패 상세를 붙인다. 그래서 다음 헤더(또는 `Test Suites:` 요약)가 곧 블록의 끝이다.
#
# ⚠️ **ANSI 허용은 `_JEST_FAIL` 과 관용구를 맞춘 것이지 검증된 방어가 아니다.** 실측(동결한
# 4개 표본): 헤더 줄 8개 중 색이 붙은 것은 **0개**다(색은 어써션 본문에만 붙는다 —
# 파이프라인이 `CI=1`·비-TTY 로 돌리기 때문). 게다가 jest 가 실제로 칠하는 형태
# (`\x1b[7m\x1b[1m\x1b[31m FAIL \x1b[39m…`)는 `FAIL` 뒤에 공백이 아니라 이스케이프가 와서
# **이 패턴으로도 안 맞는다** — `_JEST_FAIL` 도 같다. 색을 켜게 되면 두 정규식을 함께 고칠 것.
_JEST_SUITE_HEADER = re.compile(
    r"^[ \t]*(?:\x1b\[[0-9;]*m)*[ \t]*(PASS|FAIL)[ \t]+(?:\x1b\[[0-9;]*m)*[ \t]*(\S+)",
    re.MULTILINE,
)
_JEST_SUMMARY = re.compile(r"^[ \t]*(?:\x1b\[[0-9;]*m)*[ \t]*Test Suites:", re.MULTILINE)

FOCUSED_OUTPUT_BUDGET = 4000


def extract_suite_failures(
    framework: str, output: str, suites: Sequence[str],
    budget: int = FOCUSED_OUTPUT_BUDGET,
) -> Optional[str]:
    """NEW 실패 스위트들의 **실패 블록만** 잘라낸다. 못 찾으면 `None`.

    ⚠️ **왜 필요한가 — 호출부는 「꼬리 4000자」를 붙이고 있었고, 그 꼬리는 거의 언제나
    범인이 아니다.** jest 는 완료 순서대로 찍으므로 출력 끝에는 **마지막에 끝난 스위트**가
    남는데, 그건 baseline 에 이미 들어간 기존 실패다. 이 저장소의 지침(`Only the NEW
    failures go into the auto-bug body … pasting it in would bury the actual regression`)이
    옳았고 구현만 그걸 못 따라갔다.

    실측(라이브 DB, `[Auto-Bug] Unit Test` 중 `[NEW failing suites]` 와 `[runner output]`
    을 모두 가진 78건): 본문의 발췌가 **NEW 스위트의 출력을 하나라도 담은 것은 24건(31%)**
    뿐이다. 그리고 그 비율은 시간에 따라 **무너졌다** — `08-08 이전 30건 중 21건(70%)` vs
    `08-09 이후 48건 중 3건(6%)`. 코드가 변한 게 아니라 지반이 변했다: 같은 기간 p70 의
    baseline 백로그가 **20 → 60건대**로 커지면서(#80 머지가 들여온 부채) 꼬리를 기존 실패가
    통째로 차지하게 됐다.

    ⚠️ **이 결함이 아픈 이유는 수정 티켓이 jest 를 못 돌리기 때문이다** — 그 워크스페이스에는
    `node_modules` 가 없다. 즉 **본문이 그 티켓의 유일한 증거**인데, 최근 3주는 94% 확률로
    남의 스위트 스택을 쥐어주고 있었다.

    - 스위트당 **가장 긴** FAIL 블록을 고른다. jest 는 `FAIL <path>` 를 스위트마다 **두 번**
      찍고(라이브 리포터 + 최종 요약) 상세는 그중 한쪽에만 붙는다.
    - `budget` 을 넘으면 **자르고 그 사실을 적는다**. 조용히 자르면 이 함수가 고치려는 병
      (뒤를 「없음」으로 읽는 것)을 그대로 재현한다.
    - `None` 은 실패가 아니라 **"못 찾았다"** 는 답이다 — 호출부는 종전대로 꼬리를 붙이되
      그것이 범인이 아닐 수 있음을 본문에 적어야 한다.

    ⚠️ **jest 계열만 다룬다.** pytest 는 실패 블록 구획이 달라 같은 규칙이 안 통하고,
    측정된 코퍼스도 전부 jest 다. 다른 프레임워크는 `None` → 동작 불변.
    """
    if framework not in _NODE_FRAMEWORKS:
        return None
    if not output or not suites:
        return None

    headers = list(_JEST_SUITE_HEADER.finditer(output))
    if not headers:
        return None
    summary = _JEST_SUMMARY.search(output)
    summary_at = summary.start() if summary else len(output)

    blocks = {}
    for idx, h in enumerate(headers):
        if h.group(1) != "FAIL":
            continue
        name = h.group(2).strip()
        start = h.start()
        end = headers[idx + 1].start() if idx + 1 < len(headers) else len(output)
        if start < summary_at < end:
            end = summary_at
        chunk = output[start:end].rstrip()
        # 같은 스위트가 두 번 찍히므로 **상세가 붙은 쪽**(= 더 긴 쪽)을 남긴다.
        if len(chunk) > len(blocks.get(name, "")):
            blocks[name] = chunk

    picked = [blocks[s] for s in suites if s in blocks]
    if not picked:
        return None

    text = "\n\n".join(picked)
    if len(text) > budget:
        text = text[:budget] + "\n\n… (이 아래 {}자는 생략됨 — 남은 NEW 스위트는 위 목록 참조)".format(
            len(text) - budget
        )
    return text


def build_test_summary(delta: Optional[TestDelta], raw_ok: Optional[bool] = None) -> str:
    """One-line report for the pipeline summary."""
    if delta is None:
        if raw_ok is None:
            return "Unit Test: SKIP"
        return "Unit Test: PASS" if raw_ok else "Unit Test: FAIL"
    if delta.first_run:
        return f"Unit Test: baseline established ({delta.backlog} pre-existing failing suite(s))"
    bits = []
    if delta.new:
        bits.append(f"{len(delta.new)} NEW failing suite(s): " + ", ".join(delta.new[:5]))
    if delta.fixed:
        bits.append(f"{len(delta.fixed)} fixed")
    if delta.backlog:
        bits.append(f"{delta.backlog} pre-existing, baselined")
    head = "FAIL" if delta.regressed else "PASS"
    return f"Unit Test: {head}" + (f" ({'; '.join(bits)})" if bits else "")
