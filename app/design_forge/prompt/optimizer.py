"""프롬프트 최적화 모듈.

Google Stitch 공식 가이드에 맞는 자연어 프롬프트 최적화.
- 명확하고 간결한 표현
- 불필요한 표현 제거
- 토큰 길이 최적화
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.design_forge.models.spec_models import ScreenSpec
from app.design_forge.models.stitch_models import DesignContext


@dataclass
class OptimizationConfig:
    """프롬프트 최적화 설정."""

    max_tokens: int = 4000
    min_tokens: int = 100
    enable_compression: bool = True
    preserve_critical_info: bool = True
    target_token_ratio: float = 0.8  # 최대 토큰의 80%를 목표


@dataclass
class OptimizationResult:
    """최적화 결과."""

    original_prompt: str
    optimized_prompt: str
    original_token_count: int
    optimized_token_count: int
    compression_ratio: float
    applied_optimizations: list[str] = field(default_factory=list)


class PromptOptimizer:
    """프롬프트 최적화기 클래스.

    공식 가이드 Pro Tips:
    - Be Clear & Concise: 모호함을 피하라
    - One Major Change at a Time: 한 번에 하나의 주요 변경
    - Use UI/UX Keywords: navigation bar, call-to-action button 등
    """

    # 제거 가능한 불필요한 표현들
    REMOVABLE_PHRASES = [
        r"please\s+",
        r"could you\s+",
        r"i would like\s+",
        r"make sure to\s+",
        r"it would be great if\s+",
        r"if possible,?\s+",
        r"as mentioned,?\s+",
        r"as described,?\s+",
        r"basically,?\s+",
        r"essentially,?\s+",
        r"i want you to\s+",
        r"i need you to\s+",
        r"can you\s+",
        r"would you\s+",
    ]

    # UI/UX 키워드 정규화 (공식 가이드 권장 키워드로 변환)
    KEYWORD_NORMALIZATIONS = {
        r"\bbutton\b": "button",
        r"\bbtn\b": "button",
        r"\btext field\b": "text input field",
        r"\btextfield\b": "text input field",
        r"\binput field\b": "text input field",
        r"\bnav bar\b": "navigation bar",
        r"\bnavbar\b": "navigation bar",
        r"\bheader\b": "navigation bar",
        r"\bbottom nav\b": "bottom navigation bar",
        r"\btab bar\b": "tab navigation",
        r"\bcta\b": "call-to-action button",
        r"\bcta button\b": "call-to-action button",
        r"\bprimary button\b": "call-to-action button",
        r"\bfab\b": "floating action button",
        r"\bpopup\b": "popup dialog",
        r"\bmodal\b": "popup dialog",
        r"\bdialog\b": "popup dialog",
        r"\btoast\b": "toast message",
        r"\bsnackbar\b": "toast message",
        r"\bcard view\b": "card layout",
        r"\blist view\b": "scrollable list",
        r"\blistview\b": "scrollable list",
        r"\bdropdown\b": "dropdown selector",
        r"\bselect\b": "dropdown selector",
        r"\bimg\b": "image",
        r"\bpic\b": "image",
        r"\bphoto\b": "image",
        r"\bicon\b": "icon",
        r"\bavatar\b": "profile image",
        r"\bprofile pic\b": "profile image",
    }

    def __init__(self, config: OptimizationConfig | None = None):
        """PromptOptimizer 초기화.

        Args:
            config: 최적화 설정 (선택적)
        """
        self.config = config or OptimizationConfig()

    def optimize(
        self,
        prompt: str,
        screen_spec: ScreenSpec | None = None,
        design_context: DesignContext | None = None,
    ) -> OptimizationResult:
        """프롬프트 최적화 수행.

        Args:
            prompt: 원본 프롬프트
            screen_spec: 화면 스펙 (선택적, 현재 미사용)
            design_context: 디자인 컨텍스트 (선택적, 현재 미사용)

        Returns:
            최적화 결과
        """
        applied_optimizations: list[str] = []
        original_token_count = self._estimate_tokens(prompt)
        optimized_prompt = prompt

        # 1. 불필요한 표현 제거
        if self.config.enable_compression:
            optimized_prompt = self._remove_filler_phrases(optimized_prompt)
            applied_optimizations.append("remove_filler")

        # 2. UI/UX 키워드 정규화
        optimized_prompt = self._normalize_keywords(optimized_prompt)
        applied_optimizations.append("normalize_keywords")

        # 3. 공백 및 구두점 정리
        optimized_prompt = self._clean_whitespace(optimized_prompt)
        applied_optimizations.append("clean_whitespace")

        # 4. 토큰 제한 적용
        if self._estimate_tokens(optimized_prompt) > self.config.max_tokens:
            optimized_prompt = self._enforce_token_limit(optimized_prompt)
            applied_optimizations.append("token_limit")

        optimized_token_count = self._estimate_tokens(optimized_prompt)

        return OptimizationResult(
            original_prompt=prompt,
            optimized_prompt=optimized_prompt,
            original_token_count=original_token_count,
            optimized_token_count=optimized_token_count,
            compression_ratio=(
                optimized_token_count / original_token_count
                if original_token_count > 0
                else 1.0
            ),
            applied_optimizations=applied_optimizations,
        )

    def _remove_filler_phrases(self, prompt: str) -> str:
        """불필요한 표현 제거.

        Args:
            prompt: 원본 프롬프트

        Returns:
            정리된 프롬프트
        """
        result = prompt

        for pattern in self.REMOVABLE_PHRASES:
            result = re.sub(pattern, "", result, flags=re.IGNORECASE)

        return result

    def _normalize_keywords(self, prompt: str) -> str:
        """UI/UX 키워드를 공식 가이드 권장 용어로 정규화.

        Args:
            prompt: 원본 프롬프트

        Returns:
            키워드가 정규화된 프롬프트
        """
        result = prompt

        for pattern, replacement in self.KEYWORD_NORMALIZATIONS.items():
            result = re.sub(pattern, replacement, result, flags=re.IGNORECASE)

        return result

    def _clean_whitespace(self, prompt: str) -> str:
        """공백 및 구두점 정리.

        Args:
            prompt: 원본 프롬프트

        Returns:
            정리된 프롬프트
        """
        result = prompt

        # 중복 공백 제거
        result = re.sub(r"[ \t]+", " ", result)

        # 중복 줄바꿈 제거 (3개 이상을 2개로)
        result = re.sub(r"\n{3,}", "\n\n", result)

        # 문장 끝 중복 마침표 제거
        result = re.sub(r"\.{2,}", ".", result)

        # 줄 시작/끝 공백 제거
        lines = [line.strip() for line in result.split("\n")]
        result = "\n".join(lines)

        return result.strip()

    def _enforce_token_limit(self, prompt: str) -> str:
        """토큰 제한 적용.

        Args:
            prompt: 원본 프롬프트

        Returns:
            토큰 제한이 적용된 프롬프트
        """
        target_tokens = int(self.config.max_tokens * self.config.target_token_ratio)

        if self._estimate_tokens(prompt) <= target_tokens:
            return prompt

        # 문장 단위로 분리
        sentences = re.split(r"(?<=[.!?])\s+", prompt)

        # 중요도 낮은 문장부터 제거 (뒤에서부터)
        result_sentences = []
        current_tokens = 0

        for sentence in sentences:
            sentence_tokens = self._estimate_tokens(sentence)
            if current_tokens + sentence_tokens <= target_tokens:
                result_sentences.append(sentence)
                current_tokens += sentence_tokens
            else:
                break

        return " ".join(result_sentences)

    def _estimate_tokens(self, text: str) -> int:
        """토큰 수 추정.

        Args:
            text: 텍스트

        Returns:
            추정 토큰 수
        """
        # 간단한 추정: 평균적으로 4자당 1토큰
        # 한글의 경우 2자당 1토큰으로 추정
        korean_chars = len(re.findall(r"[가-힣]", text))
        other_chars = len(text) - korean_chars

        return int(korean_chars / 2 + other_chars / 4)


def optimize_prompt(
    prompt: str,
    max_tokens: int = 4000,
) -> str:
    """프롬프트 최적화 헬퍼 함수.

    Args:
        prompt: 원본 프롬프트
        max_tokens: 최대 토큰 수

    Returns:
        최적화된 프롬프트
    """
    config = OptimizationConfig(max_tokens=max_tokens)
    optimizer = PromptOptimizer(config)
    result = optimizer.optimize(prompt)
    return result.optimized_prompt
