import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize(
    "script",
    [
        "scripts/rejudge_sonnet46.py",
        "scripts/rejudge_kimi26.py",
        "scripts/rejudge_sonnet46_retry_failed.py",
    ],
)
def test_unmanifested_historical_rejudge_scripts_fail_closed(script):
    completed = subprocess.run(
        [sys.executable, script],
        cwd=Path(__file__).parents[1],
        capture_output=True,
        text=True,
        check=False,
    )

    assert completed.returncode != 0
    assert "disabled" in completed.stderr
    assert "unmanifested" in completed.stderr


def test_legacy_rejudge_scripts_do_not_contain_retired_parser_or_prompt_builder():
    root = Path(__file__).parents[1]
    for script in (
        "scripts/rejudge_sonnet46.py",
        "scripts/rejudge_kimi26.py",
        "scripts/rejudge_sonnet46_retry_failed.py",
    ):
        source = (root / script).read_text(encoding="utf-8")
        assert "_build_grading_prompt" not in source
        assert '.find("{")' not in source
