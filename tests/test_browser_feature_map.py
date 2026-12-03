"""Feature coverage must come from the target commit and cannot be silently waived."""
import json
import subprocess
from unittest.mock import AsyncMock, Mock

import pytest

from app.services.browser_feature_map import (
    FALLBACK_CHECK, MAP_PATH, FeatureMapError, load_feature_plan, parse_feature_map, select_features,
)
from app.services.browser_test_report import BrowserTestReport, required_checks
from app.services.browser_test_service import BrowserTestService


def feature(identity='search', paths=None):
    return dict(id=identity, name='Search', paths=paths or ['src/search/', 'src/shared.ts'],
                route='/search', role='existing E2E user', steps=['Search for Tokyo'], expected='Results appear')


def raw(features=None):
    return json.dumps(dict(schema_version=1, features=features if features is not None else [feature()]))


def git(repo, *args):
    return subprocess.check_output(['git', *args], cwd=repo, stderr=subprocess.DEVNULL).decode().strip()


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, 'init', '-b', 'main')
    git(tmp_path, 'config', 'user.name', 'Test')
    git(tmp_path, 'config', 'user.email', 'test@example.test')
    (tmp_path / '.factory').mkdir()
    (tmp_path / MAP_PATH).write_text(raw())
    git(tmp_path, 'add', '.')
    git(tmp_path, 'commit', '-m', 'map')
    return tmp_path


def test_shared_paths_unmatched_and_map_change():
    features = parse_feature_map(raw([feature(), feature('other', ['src/shared.ts'])]))
    plan = select_features(features, ['src/shared.ts', 'src/unknown.ts'])
    assert plan.required_ids == ['feature:search', 'feature:other', FALLBACK_CHECK]
    assert plan.unmatched_files == ['src/unknown.ts']
    assert len(select_features(features, [MAP_PATH]).selected) == 2
    assert select_features(features, [], mode='full').fallback_required
    assert not select_features(features, ['src/searching/a.ts']).selected
    assert select_features(features, ['src/search/deleted.ts']).required_ids == ['feature:search']
    # Next.js route groups and dynamic segments are literal repository paths.
    parse_feature_map(raw([feature(paths=['src/app/(auth)/[id]/page.tsx'])]))


@pytest.mark.parametrize('value', [
    '{}', '{', raw([feature(), feature()]),
    raw([feature(paths=['../outside'])]), raw([feature(paths=['src/**'])]),
    raw([dict(feature(), route='//external.test')]),
    raw([dict(feature(), steps=[])]), raw([dict(feature(), id='access')]*41),
    '{"schema_version":1,"schema_version":1,"features":[]}',
    raw().replace('"schema_version": 1', '"schema_version": true'),
])
def test_invalid_maps(value):
    with pytest.raises(FeatureMapError):
        parse_feature_map(value)


@pytest.mark.asyncio
async def test_reads_exact_commit_not_worktree(repo):
    commit = git(repo, 'rev-parse', 'HEAD')
    (repo / MAP_PATH).write_text('{broken')
    plan = await load_feature_plan(repo, commit, ['src/search/page.ts'])
    assert plan.status == 'loaded'
    assert plan.source_commit == commit
    assert plan.required_ids == ['feature:search']
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'broken')
    assert (await load_feature_plan(repo, 'HEAD', [])).blockers == ['feature_map:invalid']
    assert (await load_feature_plan(repo, commit, [])).status == 'loaded'


@pytest.mark.asyncio
async def test_absent_oversized_symlink(repo):
    path = repo / MAP_PATH
    path.unlink()
    git(repo, 'add', '-u')
    git(repo, 'commit', '-m', 'removed')
    plan = await load_feature_plan(repo, 'HEAD', ['src/anything.ts'])
    assert plan.status == 'absent' and not plan.blockers
    assert plan.required_ids == [] and plan.prompt() == ''
    path.write_text(' ' * 65537)
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'large')
    assert (await load_feature_plan(repo, 'HEAD', [])).status == 'invalid'
    path.unlink()
    path.symlink_to('../secret.json')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'link')
    assert (await load_feature_plan(repo, 'HEAD', [])).status == 'invalid'


@pytest.mark.asyncio
async def test_real_diff_keeps_rename_source_and_loads_map_for_full(repo):
    (repo / 'src/search').mkdir(parents=True)
    (repo / 'src/search/old.ts').write_text('same content')
    git(repo, 'add', '.')
    git(repo, 'commit', '-m', 'source')
    base = git(repo, 'rev-parse', 'HEAD')
    git(repo, 'mv', 'src/search/old.ts', 'src/new.ts')
    git(repo, 'commit', '-m', 'rename')
    head = git(repo, 'rev-parse', 'HEAD')
    service = BrowserTestService()
    context = await service._build_diff_context(218, str(repo), 'main', base, head)
    assert set(context['production_files']) == {'src/search/old.ts', 'src/new.ts'}
    assert context['feature_plan'].required_ids == ['feature:search', FALLBACK_CHECK]
    full = await service._build_diff_context(218, str(repo), 'main', head, head, full_scan=True)
    assert full['feature_plan'].required_ids == ['feature:search', FALLBACK_CHECK]


def test_selected_scenario_cannot_be_waived():
    checks = [dict(id=name, outcome='passed') for name in required_checks('diff')]
    report = BrowserTestReport('completed', checks, [])
    assert report.unmet_requirements('diff', extra_required=['feature:search']) == ['missing_check:feature:search']
    checks.append(dict(id='feature:search', outcome='not_applicable'))
    assert report.unmet_requirements('diff', extra_required=['feature:search']) == ['check:feature:search:not_applicable']
    checks[-1] = dict(id=FALLBACK_CHECK, outcome='not_applicable')
    assert report.unmet_requirements('diff', extra_required=[FALLBACK_CHECK], allow_not_applicable=[FALLBACK_CHECK]) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['diff', 'full'])
@pytest.mark.parametrize('state,bugs,verified', [('passed', [], True), ('missing', [], False),
    ('not_applicable', [], False), ('failed', [{'title': 'Search fails'}], False)])
async def test_feature_plan_reaches_prompt_report_and_gate(tmp_path, mode, state, bugs, verified):
    service = BrowserTestService()
    service._REPORT_ROOT = tmp_path
    for name in ('_update_test_time', '_reset_test_time', '_mark_verified', '_record_parse_failure',
                 '_clear_parse_failures', '_cleanup_test_data'):
        setattr(service, name, AsyncMock())
    service._allow_parse_retry = AsyncMock(return_value=True)
    service._snapshot_table_ids = AsyncMock(return_value=None)
    service._get_existing_bug_titles = AsyncMock(return_value=[])
    service._get_remote_head_commit = AsyncMock(return_value='a'*40)
    service._cleanup_artifacts = Mock()
    plan = select_features(parse_feature_map(raw()), ['src/search/page.ts'], mode=mode,
                           status='loaded', source_commit='a'*40)
    service._build_diff_context = AsyncMock(return_value={'feature_plan': plan, 'production_files': ['src/search/page.ts']})
    service._create_bug_tickets = AsyncMock(return_value={'created': len(bugs), 'recurred': 0, 'parked': 0})
    checks = [dict(id=name, outcome='passed', page_url='https://dev.test/search', actions='Search',
                   expected='Results', observed='Results', reason='') for name in (*required_checks(mode), *plan.required_ids)]
    selected = next(c for c in checks if c['id'] == 'feature:search')
    if state == 'missing':
        checks.remove(selected)
    elif state != 'passed':
        selected.update(outcome=state, reason='Observed error or unavailable')
    service._run_browser_test_phase = AsyncMock(return_value=json.dumps(dict(schema_version=1, status='completed', checks=checks, bugs=bugs)))
    await service._test_project(218, 'Pilot', 'https://dev.test', '', mode=mode, repo_url='repo', repo_branch='dev2')
    assert service._mark_verified.await_count == int(verified)
    assert service._record_parse_failure.await_count == int(not verified and not bugs)
    assert service._create_bug_tickets.await_count == int(bool(bugs))
    assert 'feature:search' in service._run_browser_test_phase.call_args.kwargs['prompt']
    saved = json.loads((tmp_path / 'p218.json').read_text())
    assert saved['feature_plan']['source_commit'] == 'a'*40
    assert 'feature:search' in saved['required_checks']
    assert saved['verification_gate'] == ('passed' if verified else 'blocked')

@pytest.mark.asyncio
async def test_unreadable_map_requires_blocked_completion(repo, monkeypatch):
    async def unavailable(*args):
        raise OSError('offline')
    monkeypatch.setattr('app.services.browser_feature_map._git', unavailable)
    plan = await load_feature_plan(repo, 'HEAD', ['src/search/page.ts'])
    assert plan.blockers == ['feature_map:unavailable']
    assert plan.required_ids == [FALLBACK_CHECK]
    assert plan.unmatched_files == ['src/search/page.ts']


def _gate_service(tmp_path, plan, checks, files):
    service = BrowserTestService()
    service._REPORT_ROOT = tmp_path
    for name in ('_update_test_time', '_reset_test_time', '_mark_verified', '_record_parse_failure',
                 '_clear_parse_failures', '_cleanup_test_data'):
        setattr(service, name, AsyncMock())
    service._allow_parse_retry = AsyncMock(return_value=True)
    service._snapshot_table_ids = AsyncMock(return_value=None)
    service._get_existing_bug_titles = AsyncMock(return_value=[])
    service._get_remote_head_commit = AsyncMock(return_value='a'*40)
    service._cleanup_artifacts = Mock()
    service._create_bug_tickets = AsyncMock()
    service._build_diff_context = AsyncMock(return_value={'feature_plan': plan, 'production_files': files})
    service._run_browser_test_phase = AsyncMock(return_value=json.dumps(
        dict(schema_version=1, status='completed', checks=checks, bugs=[])))
    return service


def _passed(*names):
    return [dict(id=name, outcome='passed', page_url='https://dev.test/', actions='Did it',
                 expected='Works', observed='Works', reason='') for name in names]


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['diff', 'full'])
async def test_a_project_without_a_map_keeps_the_baseline_contract(tmp_path, mode):
    """Every project but the pilot has no map: a baseline-only report (the #53 shape) must
    still verify. Requiring `scope:unmapped` there changed the contract of all of them."""
    plan = select_features([], ['src/app/page.tsx'], mode=mode, status='absent', source_commit='a'*40)
    service = _gate_service(tmp_path, plan, _passed(*required_checks(mode)), ['src/app/page.tsx'])
    await service._test_project(206, 'memo', 'https://dev.test', '', mode=mode, repo_url='repo', repo_branch='main')
    assert service._mark_verified.await_count == 1
    assert service._record_parse_failure.await_count == 0
    assert 'scope:unmapped' not in service._run_browser_test_phase.call_args.kwargs['prompt']


@pytest.mark.asyncio
async def test_mapped_project_may_report_no_extra_flow_for_unmapped_files(tmp_path):
    """`scope:unmapped` (with a reason) may be not_applicable at the service gate, too."""
    plan = select_features(parse_feature_map(raw()), ['src/search/page.ts', 'src/copy.ts'], source_commit='a'*40)
    checks = _passed(*required_checks('diff'), 'feature:search')
    checks.append(dict(id=FALLBACK_CHECK, outcome='not_applicable', expected='Other flows',
                       reason='src/copy.ts only changes a label already covered by feature:search'))
    service = _gate_service(tmp_path, plan, checks, ['src/search/page.ts', 'src/copy.ts'])
    await service._test_project(218, 'Pilot', 'https://dev.test', '', mode='diff', repo_url='repo', repo_branch='dev2')
    assert service._mark_verified.await_count == 1
    assert service._record_parse_failure.await_count == 0



def _isolated_service(monkeypatch, tmp_path, sent):
    """Every DB / network touch mocked, so a run that reaches the browser really does."""
    from app.services import telegram_alert_service as tas

    monkeypatch.setattr(tas.telegram_alert_service, 'send', sent)
    service = BrowserTestService()
    service._REPORT_ROOT = tmp_path
    for name in ('_update_test_time', '_reset_test_time', '_mark_verified', '_record_parse_failure',
                 '_clear_parse_failures', '_cleanup_test_data', '_create_bug_tickets'):
        setattr(service, name, AsyncMock())
    service._allow_parse_retry = AsyncMock(return_value=True)
    service._snapshot_table_ids = AsyncMock(return_value=None)
    service._get_existing_bug_titles = AsyncMock(return_value=[])
    service._get_remote_head_commit = AsyncMock(return_value='a'*40)
    service._cleanup_artifacts = Mock()
    service._run_browser_test_phase = AsyncMock(return_value=None)
    return service


@pytest.mark.asyncio
async def test_an_invalid_map_spends_no_browser_run_and_alerts_once_per_map(tmp_path, monkeypatch):
    """Review: an invalid map can never pass, yet each cycle ran the browser, counted the bug-free
    report as incomplete and paused after 3 runs with a parse-failure alert."""
    sent = AsyncMock(return_value=True)
    service = _isolated_service(monkeypatch, tmp_path, sent)
    # unrelated commits on top of the same broken map, then a new (still broken) map
    for head, blob in (('a'*40, 'f1'), ('b'*40, 'f1'), ('c'*40, 'f2')):
        service._build_diff_context = AsyncMock(return_value={
            'feature_plan': select_features([], ['src/search/page.ts'], status='invalid', source_commit=head,
                                            detail='invalid feature id', map_blob=blob),
            'production_files': ['src/search/page.ts']})
        await service._test_project(218, 'Pilot', 'https://dev.test', '', mode='diff',
                                    repo_url='repo', repo_branch='dev2')
    service._run_browser_test_phase.assert_not_awaited()
    service._record_parse_failure.assert_not_awaited()
    service._mark_verified.assert_not_awaited()
    assert service._reset_test_time.await_count == 3
    assert 218 not in service._testing_project_ids
    assert sent.await_count == 2                          # once per map content, not per HEAD
    text = sent.await_args.args[0]
    assert MAP_PATH in text and 'invalid feature id' in text and '형식 오류' in text


@pytest.mark.asyncio
async def test_the_hold_releases_the_project_even_when_the_db_fails(tmp_path, monkeypatch):
    service = _isolated_service(monkeypatch, tmp_path, AsyncMock(return_value=True))
    service._reset_test_time = AsyncMock(side_effect=RuntimeError('db down'))
    service._build_diff_context = AsyncMock(return_value={
        'feature_plan': select_features([], [], status='invalid', detail='bad', map_blob='f1'),
        'production_files': ['src/a.ts']})
    with pytest.raises(RuntimeError):
        await service._test_project(218, 'Pilot', 'https://dev.test', '', mode='diff',
                                    repo_url='repo', repo_branch='dev2')
    assert 218 not in service._testing_project_ids


@pytest.mark.asyncio
@pytest.mark.parametrize('mode', ['diff', 'full'])
async def test_an_unreadable_map_still_runs_the_browser(tmp_path, monkeypatch, mode):
    """Review repro: holding on `unavailable` made a manual full scan (git failure / no branch)
    return `started` and then do nothing. A transient read failure keeps the old behaviour."""
    sent = AsyncMock(return_value=True)
    service = _isolated_service(monkeypatch, tmp_path, sent)
    service._build_diff_context = AsyncMock(return_value=None if mode == 'full' else {
        'feature_plan': select_features([], ['src/a.ts'], status='unavailable', detail='read failed'),
        'production_files': ['src/a.ts']})
    await service._test_project(218, 'Pilot', 'https://dev.test', '', mode=mode,
                                repo_url='repo', repo_branch='dev2')
    service._run_browser_test_phase.assert_awaited_once()
    sent.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_git_failure_is_unavailable_not_invalid(repo):
    """Review: `_git` failures were classified `invalid`, which now sends "fix your map"."""
    plan = await load_feature_plan(repo, 'deadbeef' * 5, ['src/search/page.ts'])
    assert plan.status == 'unavailable'
    ok = await load_feature_plan(repo, 'HEAD', [])
    assert ok.status == 'loaded' and len(ok.map_blob) == 40
