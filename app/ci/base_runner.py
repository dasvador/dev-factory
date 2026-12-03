"""Base Test Runner - 모든 테스트 러너의 공통 인터페이스"""

from abc import ABC, abstractmethod
from typing import Dict, Any, Optional, List
from datetime import datetime
from decimal import Decimal
import yaml
import os


class TestResult:
    """테스트 결과 데이터 클래스"""

    def __init__(self):
        self.total_tests: int = 0
        self.passed_tests: int = 0
        self.failed_tests: int = 0
        self.skipped_tests: int = 0
        self.pass_rate: Decimal = Decimal("0.00")

        self.total_suites: int = 0
        self.passed_suites: int = 0
        self.failed_suites: int = 0

        self.line_coverage: Optional[Decimal] = None
        self.branch_coverage: Optional[Decimal] = None
        self.function_coverage: Optional[Decimal] = None

        self.duration_seconds: Optional[Decimal] = None
        self.start_time: Optional[datetime] = None
        self.end_time: Optional[datetime] = None

        self.error_message: Optional[str] = None
        self.stack_trace: Optional[str] = None
        self.failed_file: Optional[str] = None
        self.failed_line: Optional[int] = None

        self.status: str = "pending"  # pending, running, passed, failed, error

        self.test_details: List[Dict[str, Any]] = []
        self.raw_output: Optional[str] = None
        self.console_logs: List[Dict[str, Any]] = []
        self.console_log_file: Optional[str] = None
        self.ci_auto_fix: Optional[List[Dict[str, Any]]] = None

    def calculate_pass_rate(self):
        if self.total_tests > 0:
            self.pass_rate = Decimal(str(
                round(self.passed_tests / self.total_tests * 100, 2)
            ))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_tests": self.total_tests,
            "passed_tests": self.passed_tests,
            "failed_tests": self.failed_tests,
            "skipped_tests": self.skipped_tests,
            "pass_rate": float(self.pass_rate),
            "line_coverage": float(self.line_coverage) if self.line_coverage else None,
            "branch_coverage": float(self.branch_coverage) if self.branch_coverage else None,
            "function_coverage": float(self.function_coverage) if self.function_coverage else None,
            "status": self.status,
            "error_message": self.error_message,
            "test_details": self.test_details,
            "duration_seconds": float(self.duration_seconds) if self.duration_seconds else None,
        }


class QualityGateConfig:
    """Quality gate configuration from YAML"""

    def __init__(self, config_path: Optional[str] = None):
        self.config: Dict[str, Any] = {}
        if config_path and os.path.exists(config_path):
            with open(config_path, 'r') as f:
                self.config = yaml.safe_load(f) or {}
        self._gate = self.config.get("quality_gate", {})

    def get_min_coverage(self, coverage_type: str) -> int:
        return self._gate.get("coverage", {}).get(coverage_type, 0)

    def get_min_pass_rate(self) -> int:
        return self._gate.get("tests", {}).get("pass_rate", 100)

    def get_timeout(self, test_type: str) -> int:
        return self._gate.get("timeout", {}).get(test_type, 300)

    def get_failure_action(self, test_type: str) -> str:
        return self._gate.get("on_failure", {}).get(test_type, "block")

    def check_quality_gate(self, result: TestResult, test_type: str) -> Dict[str, Any]:
        violations = []
        min_pass = self.get_min_pass_rate()
        if float(result.pass_rate) < min_pass:
            violations.append(f"Pass rate {result.pass_rate}% < {min_pass}%")

        if test_type == "unit":
            for cov_type in ["line", "branch", "function"]:
                min_cov = self.get_min_coverage(cov_type)
                actual = getattr(result, f"{cov_type}_coverage", None)
                if actual is not None and float(actual) < min_cov:
                    violations.append(f"{cov_type} coverage {actual}% < {min_cov}%")

        return {
            "passed": len(violations) == 0,
            "violations": violations,
            "action": self.get_failure_action(test_type) if violations else "pass",
        }


class BaseTestRunner(ABC):
    """Abstract base test runner"""

    def __init__(
        self,
        test_name: str = "",
        test_type: str = "unit",
        platform: str = "backend",
        config_path: Optional[str] = None,
    ):
        self.test_name = test_name
        self.test_type = test_type
        self.platform = platform
        self.quality_gate = QualityGateConfig(config_path or "config/quality_gate.yaml")

    @abstractmethod
    async def run_tests(self, project_path: str, **kwargs) -> TestResult:
        """Run tests and return results."""

    def validate_quality_gate(self, result: TestResult) -> Dict[str, Any]:
        return self.quality_gate.check_quality_gate(result, self.test_type)

    def generate_summary(self, result: TestResult) -> str:
        parts = [
            f"Test: {self.test_name} ({self.test_type})",
            f"Status: {result.status}",
            f"Tests: {result.passed_tests}/{result.total_tests} passed",
        ]
        if result.line_coverage is not None:
            parts.append(f"Coverage: line={result.line_coverage}%")
        if result.error_message:
            parts.append(f"Error: {result.error_message}")
        return "\n".join(parts)
