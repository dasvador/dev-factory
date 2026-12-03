"""Quality gate validation"""

import logging
from typing import Dict, Any

from app.ci.base_runner import TestResult, QualityGateConfig

logger = logging.getLogger(__name__)

DEFAULT_CONFIG_PATH = "config/quality_gate.yaml"


def check_quality_gate(result: TestResult, test_type: str = "unit") -> Dict[str, Any]:
    """Check test result against quality gate thresholds."""
    config = QualityGateConfig(DEFAULT_CONFIG_PATH)
    return config.check_quality_gate(result, test_type)


def get_quality_gate_config() -> QualityGateConfig:
    """Get quality gate configuration."""
    return QualityGateConfig(DEFAULT_CONFIG_PATH)
