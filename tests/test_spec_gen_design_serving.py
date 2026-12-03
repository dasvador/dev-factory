"""디자인 파일 서빙의 MIME 타입 테스트.

`get_design_file`이 모든 파일을 `text/html`로 내보내면 브라우저가 `shared.css`를
스타일시트로 적용하지 않는다 (바닐라 HTML + shared.css 산출물의 전제 조건).
"""

from pathlib import Path
from types import SimpleNamespace

import pytest

from app.api import spec_gen


class _FakeSpec:
    def __init__(self, output_dir: str):
        self.output_dir = output_dir


@pytest.fixture
def spec_dir(tmp_path, monkeypatch):
    designs = tmp_path / "designs"
    designs.mkdir()
    (designs / "main.html").write_text("<html></html>", encoding="utf-8")
    (designs / "shared.css").write_text(":root{}", encoding="utf-8")
    (designs / "shot.png").write_bytes(b"\x89PNG\r\n")
    (designs / "STYLEBOOK.md").write_text("# STYLEBOOK", encoding="utf-8")

    async def fake_get_spec(spec_id):
        return _FakeSpec(str(tmp_path))

    monkeypatch.setattr(spec_gen.spec_gen_service, "get_spec", fake_get_spec)
    return tmp_path


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename,expected",
    [
        ("main.html", "text/html"),
        ("shared.css", "text/css"),
        ("shot.png", "image/png"),
    ],
)
async def test_serves_correct_mime_type(spec_dir, filename, expected):
    response = await spec_gen.get_design_file(spec_id=1, file_path=filename)
    assert response.media_type == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "filename,expected",
    [
        ("photo.webp", "image/webp"),
        ("photo.avif", "image/avif"),
        ("icon.svg", "image/svg+xml"),
    ],
)
async def test_serves_modern_image_types_regardless_of_os_table(
    spec_dir, filename, expected, monkeypatch
):
    """OS의 mime.types에 없어도 이미지 MIME이 나와야 한다.

    실측(alpha): `.webp`가 `guess_type` → None → octet-stream으로 서빙됐다. 지금은
    nosniff 헤더가 없어 브라우저 스니핑으로 렌더되지만, 그 헤더가 추가되면 디자인
    미리보기 이미지가 전부 깨진다. OS 표를 비워 그 환경을 재현한다.
    """
    monkeypatch.setattr(spec_gen.mimetypes, "guess_type", lambda *a, **k: (None, None))
    (spec_dir / "designs" / filename).write_bytes(b"\x00")
    response = await spec_gen.get_design_file(spec_id=1, file_path=filename)
    assert response.media_type == expected


@pytest.mark.asyncio
async def test_design_files_served_no_cache(spec_dir):
    """디자인 파일은 재검증되도록 no-cache로 서빙되어야 한다.

    고정 URL(`/designs/shared.css`)에 재생성이 다른 내용을 덮고, 각 생성이 클래스
    이름을 새로 짓는다(theme-dark→ground-dark). no-cache가 없으면 브라우저가 구
    shared.css를 캐시로 물고 신 HTML과 섞어 테마 변수 미정의(라이트 폴백)+그리드
    붕괴가 난다 — 사용자가 겪은 실제 증상.
    """
    response = await spec_gen.get_design_file(spec_id=1, file_path="shared.css")
    assert response.headers.get("cache-control") == "no-cache"


@pytest.mark.asyncio
async def test_unknown_extension_falls_back_to_octet_stream(spec_dir):
    (spec_dir / "designs" / "weird.xyzzy").write_text("x", encoding="utf-8")
    response = await spec_gen.get_design_file(spec_id=1, file_path="weird.xyzzy")
    assert response.media_type == "application/octet-stream"


class _Spec:
    """SpecGenResponse.from_spec가 읽는 최소 속성만 가진 stub."""

    def __init__(self, output_dir):
        self.id = 1
        self.idea_text = "idea"
        self.service_name = "svc"
        self.spec_summary = None
        self.dev_summary = None
        self.review_summary = None
        self.output_dir = str(output_dir)
        self.status = "spec_done"
        self.failure_reason = None
        self.project_id = None


def _make_designs(tmp_path, css: str | None):
    designs = tmp_path / "designs"
    designs.mkdir()
    (designs / "main.html").write_text("<html></html>", encoding="utf-8")
    if css is not None:
        (designs / "shared.css").write_text(css, encoding="utf-8")
    return tmp_path


def test_layout_width_exposed_from_shared_css(tmp_path):
    _make_designs(
        tmp_path,
        ":root{--container:1120px}\n.container{max-width:var(--container)}\n"
        "@media (max-width: 720px){.x{display:block}}",
    )
    resp = spec_gen.SpecGenResponse.from_spec(_Spec(tmp_path))
    assert resp.design_layout_width == 1120
    assert resp.design_status == "done"


def test_legacy_stitch_bundle_has_no_width(tmp_path):
    """레거시 Stitch 산출물은 shared.css가 없다 → None → 프론트가 휴리스틱 폴백."""
    _make_designs(tmp_path, None)
    resp = spec_gen.SpecGenResponse.from_spec(_Spec(tmp_path))
    assert resp.design_layout_width is None


def test_unparseable_css_does_not_break_response(tmp_path):
    _make_designs(tmp_path, "{{{ 깨진 CSS")
    resp = spec_gen.SpecGenResponse.from_spec(_Spec(tmp_path))
    assert resp.design_layout_width is None
    assert resp.design_status == "done"


def test_unreadable_css_does_not_raise(tmp_path, monkeypatch):
    """읽기 실패해도 목록 API가 죽으면 안 된다."""
    _make_designs(tmp_path, ":root{--c:900px}.a{max-width:var(--c)}")

    def boom(*args, **kwargs):
        raise OSError("disk error")

    monkeypatch.setattr(spec_gen.Path, "read_text", boom)
    resp = spec_gen.SpecGenResponse.from_spec(_Spec(tmp_path))
    assert resp.design_layout_width is None


def test_no_designs_dir_yields_none(tmp_path):
    resp = spec_gen.SpecGenResponse.from_spec(_Spec(tmp_path))
    assert resp.design_layout_width is None
    assert resp.design_status is None


@pytest.mark.asyncio
async def test_path_traversal_still_blocked(spec_dir):
    """MIME 수정이 경로 탈출 방어를 훼손하지 않아야 한다."""
    (spec_dir / "secret.txt").write_text("nope", encoding="utf-8")
    with pytest.raises(Exception) as exc:
        await spec_gen.get_design_file(spec_id=1, file_path="../secret.txt")
    assert getattr(exc.value, "status_code", None) in (403, 404)


# --------------------------------------------------------------------------
# 진행 상황 노출 — 생성 중 화면이 "생성 중..."만 띄우고 멈춰 있던 문제
# --------------------------------------------------------------------------


def _requesting(tmp_path, progress: str | None):
    (tmp_path / ".design_requesting").touch()
    if progress is not None:
        (tmp_path / ".design_progress.json").write_text(progress, encoding="utf-8")
    return tmp_path


def test_progress_exposed_while_requesting(tmp_path):
    _requesting(
        tmp_path,
        '{"phase":"detail","percent":65,"stage":"화면 2/4개 생성됨",'
        '"screens_done":["main.html","list.html"],"screens_total":4,"label":"2/2 · 화면 만드는 중"}',
    )
    resp = spec_gen.SpecGenResponse.from_spec(_Spec(tmp_path))
    assert resp.design_status == "requesting"
    assert resp.design_progress["percent"] == 65
    assert resp.design_progress["screens_done"] == ["main.html", "list.html"]
    assert resp.design_progress["stage"] == "화면 2/4개 생성됨"


def test_missing_progress_file_is_none_not_error(tmp_path):
    """진행 파일이 아직 없어도(생성 직후) 응답이 죽으면 안 된다."""
    _requesting(tmp_path, None)
    resp = spec_gen.SpecGenResponse.from_spec(_Spec(tmp_path))
    assert resp.design_status == "requesting"
    assert resp.design_progress is None


def test_corrupt_progress_file_is_ignored(tmp_path):
    """폴링과 쓰기가 겹쳐 반쯤 쓰인 JSON을 읽어도 응답은 정상이어야 한다."""
    _requesting(tmp_path, '{"phase":"detail","percent":6')
    resp = spec_gen.SpecGenResponse.from_spec(_Spec(tmp_path))
    assert resp.design_status == "requesting"
    assert resp.design_progress is None


def test_progress_not_exposed_when_done(tmp_path):
    """완료된 뒤에는 진행 상황을 내보내지 않는다 (화면은 결과물을 보여준다)."""
    _make_designs(tmp_path, ":root{}")
    (tmp_path / ".design_progress.json").write_text('{"percent":100}', encoding="utf-8")
    resp = spec_gen.SpecGenResponse.from_spec(_Spec(tmp_path))
    assert resp.design_status == "done"
    assert resp.design_progress is None


def test_percent_grows_with_each_generated_screen():
    """2단계 진행률은 화면이 하나 생길 때마다 올라가야 한다 (0/50/100 눈금 문제)."""
    def pct(done, total):
        detail = {"screens_done": ["s%d" % i for i in range(done)], "screens_total": total}
        return spec_gen._design_percent("detail", detail, 1, 2)

    values = [pct(i, 4) for i in range(5)]
    assert values == sorted(values)
    assert len(set(values)) == 5, f"화면마다 눈금이 달라야 한다: {values}"
    assert all(35 <= v <= 95 for v in values)


def test_percent_is_100_when_all_phases_complete():
    assert spec_gen._design_percent("detail", None, 2, 2) == 100


def test_percent_survives_stitch_style_detail():
    """Stitch 엔진은 detail 자리에 dict가 아닌 design 객체를 넘긴다."""
    assert spec_gen._design_percent("detail", object(), 1, 2) == 40


def test_recover_stuck_designs_converts_orphaned_marker_to_failed(tmp_path, monkeypatch):
    """서버 재시작 시 남은 .design_requesting 마커는 실패로 전환되어야 한다.

    디자인 생성은 파일 마커로 상태를 추적하는데, 재시작하면 백그라운드 태스크가
    죽어도 마커가 남아 UI가 영구 "생성 중"이 된다(실측: alpha 58번 9시간 멈춤).
    startup 복구가 이를 "실패 — 재생성"으로 풀어줘야 한다.
    """
    base = tmp_path / "spec_outputs"
    # 진행 중(고아) 마커가 남은 spec
    stuck = base / "stuck_proj"
    stuck.mkdir(parents=True)
    (stuck / ".design_requesting").touch()
    (stuck / ".design_progress.json").write_text('{"percent": 83}', encoding="utf-8")
    # 정상 완료된 spec (건드리면 안 됨)
    done = base / "done_proj" / "designs"
    done.mkdir(parents=True)
    (done / "main.html").write_text("<html></html>", encoding="utf-8")

    monkeypatch.setattr(spec_gen, "SPEC_OUTPUTS_DIR", base)
    n = spec_gen.recover_stuck_designs()

    assert n == 1
    # 고아 마커 → 실패로 전환
    assert not (stuck / ".design_requesting").exists()
    assert not (stuck / ".design_progress.json").exists()
    assert (stuck / ".design_failed").exists()
    assert "다시 생성" in (stuck / ".design_error.txt").read_text(encoding="utf-8")
    # 완료된 spec은 그대로
    assert (base / "done_proj" / "designs" / "main.html").exists()
    assert not (base / "done_proj" / ".design_failed").exists()


def test_recover_stuck_designs_no_markers_is_noop(tmp_path, monkeypatch):
    base = tmp_path / "spec_outputs"
    base.mkdir()
    monkeypatch.setattr(spec_gen, "SPEC_OUTPUTS_DIR", base)
    assert spec_gen.recover_stuck_designs() == 0
