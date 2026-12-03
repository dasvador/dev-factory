"""Web test runner - JavaScript/TypeScript (Jest/Vitest)"""

import asyncio
import json
import logging
import os
from decimal import Decimal
from typing import Optional

from app.ci.base_runner import BaseTestRunner, TestResult

logger = logging.getLogger(__name__)


class WebTestRunner(BaseTestRunner):
    """JavaScript/TypeScript test runner"""

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.platform = kwargs.get("platform", "web")

    async def run_tests(self, project_path: str, **kwargs) -> TestResult:
        result = TestResult()
        result.status = "running"

        try:
            # Install dependencies
            proc = await asyncio.create_subprocess_exec(
                "npm", "install",
                cwd=project_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            await asyncio.wait_for(proc.communicate(), timeout=120)

            timeout = self.quality_gate.get_timeout("unit")

            # Run tests
            process = await asyncio.create_subprocess_exec(
                "npm", "run", "test", "--", "--passWithNoTests",
                cwd=project_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "CI": "true"},
            )
            stdout, stderr = await asyncio.wait_for(
                process.communicate(), timeout=timeout
            )

            result.raw_output = stdout.decode() + "\n" + stderr.decode()

            # Parse Jest/Vitest output
            self._parse_test_output(result)

            # Run build validation
            build_proc = await asyncio.create_subprocess_exec(
                "npm", "run", "build",
                cwd=project_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            build_stdout, build_stderr = await asyncio.wait_for(
                build_proc.communicate(),
                timeout=self.quality_gate.get_timeout("build"),
            )

            if build_proc.returncode != 0:
                result.status = "failed"
                result.error_message = f"Build failed: {build_stderr.decode()[-500:]}"
                return result

            result.calculate_pass_rate()
            result.status = "passed" if result.failed_tests == 0 else "failed"

        except asyncio.TimeoutError:
            result.status = "error"
            result.error_message = "Test execution timed out"
        except Exception as e:
            result.status = "error"
            result.error_message = str(e)

        return result

    def _parse_test_output(self, result: TestResult):
        """Parse Jest/Vitest output from raw_output"""
        if not result.raw_output:
            return

        import re
        # Jest summary: Tests: X passed, Y failed, Z total
        match = re.search(
            r'Tests:\s+(?:(\d+) passed)?[,\s]*(?:(\d+) failed)?[,\s]*(\d+) total',
            result.raw_output
        )
        if match:
            result.passed_tests = int(match.group(1) or 0)
            result.failed_tests = int(match.group(2) or 0)
            result.total_tests = int(match.group(3) or 0)

        # Coverage from Istanbul JSON
        # Look for coverage summary in output
        cov_match = re.search(
            r'Stmts\s*\|\s*([\d.]+)',
            result.raw_output
        )
        if cov_match:
            result.line_coverage = Decimal(cov_match.group(1))
