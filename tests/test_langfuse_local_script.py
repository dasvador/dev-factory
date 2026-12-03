"""scripts/langfuse_local.sh — moved out of the retired cron's test file (test_cron_llm_gateway.py)."""

import re
import subprocess as sp
from pathlib import Path


def test_langfuse_local_picks_its_dir_outside_a_checkout(tmp_path):
    """Run the script's own DIR-deciding block from a non-git directory (no download, no docker)."""
    src = (Path(__file__).resolve().parent.parent / "scripts" / "langfuse_local.sh").read_text(encoding="utf-8")
    block = re.search(r'^if \[ -n "\$\{1:-\}" \]; then\n.*?^fi$', src, re.S | re.M).group(0)
    probe = tmp_path / "probe.sh"
    probe.write_text("set -euo pipefail\n" + block + '\necho "DIR=$DIR"\n', encoding="utf-8")
    given = sp.run(["bash", str(probe), "/x/lf"], cwd=tmp_path, capture_output=True, text=True)
    assert given.returncode == 0 and given.stdout.strip() == "DIR=/x/lf"
    none = sp.run(["bash", str(probe)], cwd=tmp_path, capture_output=True, text=True)
    assert none.returncode == 1 and "pass DIR explicitly" in none.stderr
