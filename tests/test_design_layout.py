"""생성된 디자인 CSS에서 레이아웃 폭을 읽어내는 로직 테스트."""

import pytest

from app.design_guide.layout import intended_width_px


def test_resolves_var_from_root():
    """실제 산출물 패턴 — 컨테이너 폭이 :root 변수를 거쳐 선언된다."""
    css = """
    :root { --container: 1120px; --s-4: 16px; }
    .container { width: 100%; max-width: var(--container); }
    """
    assert intended_width_px(css) == 1120


def test_variable_name_is_not_hardcoded():
    """변수 이름은 실행마다 다르다 (--container / --wrap 실측 확인)."""
    css = """
    :root { --wrap: 420px; }
    .shell { max-width: var(--wrap); }
    """
    assert intended_width_px(css) == 420


def test_media_query_condition_is_not_mistaken_for_layout_width():
    """회귀 방지 — @media 조건을 폭으로 세면 안 된다.

    케어브릿지 산출물의 리터럴 max-width는 {560px, 720px}뿐이고 720은 미디어쿼리
    조건이다. 안 걸러내면 실제 컨테이너 폭(1120px) 대신 720px가 나와 여전히 좁게 보인다.
    """
    css = """
    :root { --container: 1120px; }
    .container { max-width: var(--container); }
    .form-narrow { max-width: 560px; }
    @media (max-width: 720px) {
      .ledger { display: block; }
    }
    """
    result = intended_width_px(css)
    assert result == 1120
    assert result != 720


def test_declarations_inside_media_block_still_count():
    """조건만 제외하고, 미디어 블록 안의 선언 자체는 유효하다."""
    css = """
    @media (min-width: 900px) {
      .container { max-width: 1400px; }
    }
    """
    assert intended_width_px(css) == 1400


def test_literal_px_value():
    assert intended_width_px(".page { max-width: 960px; }") == 960


def test_container_wins_over_narrow_child():
    """부분 요소보다 페이지 컨테이너가 넓다 — 최댓값을 쓴다."""
    css = """
    .container { max-width: 1280px; }
    .form-narrow { max-width: 560px; }
    .prose { max-width: 62ch; }
    """
    assert intended_width_px(css) == 1280


@pytest.mark.parametrize(
    "css",
    [
        "",
        "   ",
        ".a { color: red; }",  # max-width 없음
        ".a { max-width: 62ch; }",  # px 아님
        ".a { max-width: 100%; }",
        ".a { max-width: var(--undefined); }",  # :root에 없는 변수
        "{{{ 깨진 CSS",
    ],
)
def test_no_basis_returns_none(css):
    """근거가 없으면 None — 호출부가 기존 휴리스틱으로 폴백한다."""
    assert intended_width_px(css) is None


def test_none_input_is_safe():
    assert intended_width_px(None) is None


def test_decimal_px_is_floored_to_int():
    assert intended_width_px(".a { max-width: 1120.5px; }") == 1120
