"""프롬프트 생성기 모듈.

Google Stitch 공식 가이드에 맞는 자연어 기반 프롬프트 생성.
"""

from .generator import PromptGenerator
from .optimizer import (
    OptimizationConfig,
    OptimizationResult,
    PromptOptimizer,
    optimize_prompt,
)
from .refiner import PromptRefiner, PromptRefinerError, RefinerConfig
from .html_unifier import (
    HtmlUnifierError,
    UnifiedScreens,
    unify_html_screens,
)
from .spec_analyzer import (
    AnalyzedSpec,
    SpecAnalyzerError,
    analyze_spec,
)
from .templates import (
    COMPONENT_TYPE_DESCRIPTIONS,
    COMPONENTS_SECTION_TEMPLATE,
    IMAGE_STYLE_TEMPLATE,
    INTERACTIONS_SECTION_TEMPLATE,
    LAYOUT_TYPE_DESCRIPTIONS,
    PROJECT_OVERVIEW_TEMPLATE,
    SCREEN_TEMPLATE,
    STYLE_SECTION_TEMPLATE,
    VIBE_ADJECTIVES,
    VIBE_SECTION_TEMPLATE,
    get_color_name,
    get_component_description,
    get_vibe_description,
)

__all__ = [
    # Generator (legacy)
    "PromptGenerator",
    # Optimizer
    "PromptOptimizer",
    "OptimizationConfig",
    "OptimizationResult",
    "optimize_prompt",
    # Templates
    "SCREEN_TEMPLATE",
    "VIBE_SECTION_TEMPLATE",
    "COMPONENTS_SECTION_TEMPLATE",
    "STYLE_SECTION_TEMPLATE",
    "INTERACTIONS_SECTION_TEMPLATE",
    "PROJECT_OVERVIEW_TEMPLATE",
    "IMAGE_STYLE_TEMPLATE",
    "COMPONENT_TYPE_DESCRIPTIONS",
    "LAYOUT_TYPE_DESCRIPTIONS",
    "VIBE_ADJECTIVES",
    # Refiner (legacy)
    "PromptRefiner",
    "PromptRefinerError",
    "RefinerConfig",
    # Spec analysis
    "analyze_spec",
    "SpecAnalyzerError",
    "AnalyzedSpec",
    # HTML unifier
    "unify_html_screens",
    "HtmlUnifierError",
    "UnifiedScreens",
    # Helper functions
    "get_color_name",
    "get_vibe_description",
    "get_component_description",
]
