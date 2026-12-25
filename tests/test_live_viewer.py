"""The live viewer's drawing rules, run in Node against a stand-in DOM."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

FRONTEND = Path(__file__).parents[1] / "promptpressure" / "frontend"
HARNESS = Path(__file__).parent / "js" / "viewer_harness.js"


@pytest.fixture(scope="module")
def drawn():
    node = shutil.which("node")
    if not node:
        pytest.skip("needs Node.js")
    result = subprocess.run(
        [node, str(HARNESS), str(FRONTEND)], capture_output=True, text=True, timeout=60)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_long_run_opens_in_batches_and_builds_every_prompt(drawn):
    assert 0 < drawn["first"] < 60
    assert drawn["all"] == 60
    assert drawn["disabled"] == 0


def test_closed_thinking_is_plain_text_until_opened(drawn):
    assert drawn["closed"] == "<div trace>Some **bold** thought</>"
    assert drawn["opened"] == "<div trace><p >Some <strong >bold</> thought</></>"


def test_slow_draw_is_followed_by_a_rest(drawn):
    assert drawn["whileResting"] == drawn["stillResting"] == "One.Tw"
    assert drawn["rested"] == "One.Two."


def test_streaming_keeps_finished_blocks_in_place(drawn):
    assert drawn["keptFirst"] is True
    assert drawn["keptLast"] is False


def test_conversations_stay_visible_to_screen_readers():
    # content-visibility drops off-screen prompts from the accessibility tree.
    rules = re.sub(r"/\*.*?\*/", "", (FRONTEND / "styles.css").read_text(encoding="utf-8"), flags=re.S)
    assert "content-visibility" not in rules
