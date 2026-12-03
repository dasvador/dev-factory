"""Backend test runner - Python/pytest"""

import asyncio
import json
import logging
import os
from decimal import Decimal
from typing import Optional

from app.ci.base_runner import BaseTestRunner, TestResult

logger = logging.getLogger(__name__)


class BackendTestRunner(BaseTestRunner):
    """Python test runner using pytest"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.platform = "backend"

    async def run_tests(self, project_path: str, **kwargs) -> TestResult:
        result = TestResult()
        result.status = "running"

        try:
            # Find test directory
            test_dir = None
            for candidate in ["tests", "test", "src/tests", "src/test"]:
                if os.path.isdir(os.path.join(project_path, candidate)):
                    test_dir = candidate
                    break

            if not test_dir:
                result.status = "error"
                result.error_message = "No test directory found"
                return result

            # Install dependencies
            req_file = os.path.join(project_path, "requirements.txt")
            if os.path.exists(req_file):
                proc = await asyncio.create_subprocess_exec(
                    "pip", "install", "-r", req_file, "-q",
                    cwd=project_path,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await proc.communicate()

            # Run pytest
            timeout = self.quality_gate.get_timeout("unit")
            cmd = [
                "python", "-m", "pytest",
                test_dir,
                "--cov=src", "--cov-report=json",
                "--json-report", "--json-report-file=test_report.json",
                "-v", "--tb=short",
            ]

            process = await asyncio.create_subprocess_exec(
                *cmd,
                cwd=project_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )

            result.raw_output = stdout.decode() + "\n" + stderr.decode()

            # Parse results
            report_file = os.path.join(project_path, "test_report.json")
            if os.path.exists(report_file):
                with open(report_file) as f:
                    report = json.load(f)
                summary = report.get("summary", {})
                result.total_tests = summary.get("total", 0)
                result.passed_tests = summary.get("passed", 0)
                result.failed_tests = summary.get("failed", 0)
                result.skipped_tests = summary.get("skipped", 0)

                # Test details
                for test in report.get("tests", []):
                    result.test_details.append({
                        "name": test.get("nodeid", ""),
                        "status": test.get("outcome", ""),
                        "duration_ms": int(test.get("duration", 0) * 1000),
                    })

            # Parse coverage
            cov_file = os.path.join(project_path, "coverage.json")
            if os.path.exists(cov_file):
                with open(cov_file) as f:
                    cov = json.load(f)
                totals = cov.get("totals", {})
                result.line_coverage = Decimal(str(totals.get("percent_covered", 0)))
                result.branch_coverage = Decimal(str(totals.get("percent_covered_branches", 0) if "percent_covered_branches" in totals else 0))

            result.calculate_pass_rate()
            result.status = "passed" if result.failed_tests == 0 else "failed"

        except asyncio.TimeoutError:
            result.status = "error"
            result.error_message = f"Test execution timed out"
        except Exception as e:
            result.status = "error"
            result.error_message = str(e)

        return result
