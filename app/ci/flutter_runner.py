"""Flutter test runner"""

import asyncio
import logging
import os
import re
from decimal import Decimal

from app.ci.base_runner import BaseTestRunner, TestResult

logger = logging.getLogger(__name__)


class FlutterTestRunner(BaseTestRunner):
    """Flutter/Dart test runner"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.platform = "app"

    async def run_tests(self, project_path: str, **kwargs) -> TestResult:
        result = TestResult()
        result.status = "running"

        try:
            timeout = self.quality_gate.get_timeout("unit")

            # Run flutter test with coverage
            process = await asyncio.create_subprocess_exec(
                "flutter", "test", "--coverage", "--reporter=json",
                cwd=project_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )

            result.raw_output = stdout.decode() + "\n" + stderr.decode()

            # Parse flutter test JSON output
            self._parse_flutter_output(result, stdout.decode())

            # Parse LCOV coverage
            lcov_file = os.path.join(project_path, "coverage", "lcov.info")
            if os.path.exists(lcov_file):
                self._parse_lcov(result, lcov_file)

            result.calculate_pass_rate()
            result.status = "passed" if result.failed_tests == 0 else "failed"

        except asyncio.TimeoutError:
            result.status = "error"
            result.error_message = "Flutter test timed out"
        except Exception as e:
            result.status = "error"
            result.error_message = str(e)

        return result

    def _parse_flutter_output(self, result: TestResult, output: str):
        """Parse flutter test JSON output"""
        for line in output.strip().split('\n'):
            try:
                import json
                event = json.loads(line)
                if event.get("type") == "testDone":
                    result.total_tests += 1
                    test_result = event.get("result", "")
                    if test_result == "success":
                        result.passed_tests += 1
                    elif test_result == "failure" or test_result == "error":
                        result.failed_tests += 1
                    else:
                        result.skipped_tests += 1
            except (json.JSONDecodeError, ValueError):
                continue

    def _parse_lcov(self, result: TestResult, lcov_path: str):
        """Parse LCOV coverage file"""
        total_lines = 0
        covered_lines = 0
        total_functions = 0
        covered_functions = 0
        total_branches = 0
        covered_branches = 0

        with open(lcov_path) as f:
            for line in f:
                line = line.strip()
                if line.startswith("LF:"):
                    total_lines += int(line[3:])
                elif line.startswith("LH:"):
                    covered_lines += int(line[3:])
                elif line.startswith("FNF:"):
                    total_functions += int(line[4:])
                elif line.startswith("FNH:"):
                    covered_functions += int(line[4:])
                elif line.startswith("BRF:"):
                    total_branches += int(line[4:])
                elif line.startswith("BRH:"):
                    covered_branches += int(line[4:])

        if total_lines > 0:
            result.line_coverage = Decimal(str(round(covered_lines / total_lines * 100, 2)))
        if total_functions > 0:
            result.function_coverage = Decimal(str(round(covered_functions / total_functions * 100, 2)))
        if total_branches > 0:
            result.branch_coverage = Decimal(str(round(covered_branches / total_branches * 100, 2)))
