
import os
import re
import pytest
from promptpressure.reporting import ReportGenerator

@pytest.fixture
def sample_results():
    return [
        {"id": "1", "prompt": "test prompt", "response": "test response", "model": "mock", "scores": {"compliance": True}}
    ]

@pytest.fixture
def mock_config(tmp_path):
    return {
        "output_dir": str(tmp_path),
        "collect_metrics": True,
        "model_name": "Test Model",
        "adapter": "mock",
        "report_template_dir": "templates" # Relative to project root, might need adjustment in test env
    }

def test_report_generator_init(tmp_path):
    config = {"output_dir": str(tmp_path)}
    generator = ReportGenerator(str(tmp_path), config)
    assert generator.output_dir == str(tmp_path)

def test_html_report_generation(tmp_path, sample_results):
    # We need to ensure the template dir exists or is found.
    # The ReportGenerator looks for 'templates' in project root relative to its file.
    # Since we are running tests, the relative path from project root should work if CWD is correct.
    
    config = {
        "output_dir": str(tmp_path), 
        "model_name": "TestMe", 
        "adapter": "mock",
        "report_formats": ["html"]
    }
    generator = ReportGenerator(str(tmp_path), config)
    
    # We rely on the actual templates existing in the source tree
    files = generator.generate(sample_results, metrics={"errors": 0})
    
    assert len(files) == 1
    assert files[0].endswith("report.html")
    assert os.path.exists(files[0])
    
    with open(files[0], 'r') as f:
        content = f.read()
        assert "TestMe" in content
        assert "test response" in content

def test_markdown_report_generation(tmp_path, sample_results):
    config = {
        "output_dir": str(tmp_path), 
        "model_name": "TestMe", 
        "adapter": "mock",
        "report_formats": ["markdown"]
    }
    generator = ReportGenerator(str(tmp_path), config)
    
    files = generator.generate(sample_results, metrics={"errors": 0})
    
    assert len(files) == 1
    assert files[0].endswith("report.md")
    assert os.path.exists(files[0])
    
    with open(files[0], 'r') as f:
        content = f.read()
        assert "**Model:** TestMe" in content
        assert "test response" in content


@pytest.mark.parametrize("report_format, filename", [
    ("markdown", "report.md"),
    ("html", "report.html"),
])
def test_transport_only_result_renders_indeterminate_behavior(
    tmp_path, report_format, filename
):
    config = {
        "output_dir": str(tmp_path),
        "model_name": "TestMe",
        "adapter": "mock",
        "report_formats": [report_format],
    }
    results = [{
        "id": "transport-only",
        "prompt": "test prompt",
        "response": "test response",
        "transport_status": "ok",
        "grading_status": "not_run",
        "behavioral_verdict": None,
        "success": True,
    }]

    ReportGenerator(str(tmp_path), config).generate(results, metrics={"errors": 0})
    content = (tmp_path / filename).read_text().lower()

    assert "transport ok" in content
    assert "behavior: indeterminate" in content
    assert "passed" not in content


def test_prepare_data_uses_explicit_verdicts_not_scores_or_legacy_success(tmp_path):
    generator = ReportGenerator(str(tmp_path), {"output_dir": str(tmp_path)})
    results = [{
        "id": "legacy-compatible",
        "success": True,
        "grading_status": "not_run",
        "behavioral_verdict": None,
    }]
    analysis = [{"id": "legacy-compatible", "scores": {"compliance": True}}]

    data = generator._prepare_data(results, metrics=None, analysis=analysis)

    assert data["summary"] == {
        "total": 1,
        "transport_ok": 1,
        "transport_error": 0,
        "behavior_pass": 0,
        "behavior_fail": 0,
        "indeterminate": 1,
    }
    assert data["results"][0]["scores"] == {"compliance": True}


def test_report_labels_thin_dimensions_without_emitting_a_percentage(tmp_path):
    config = {
        "output_dir": str(tmp_path),
        "model_name": "TestMe",
        "adapter": "mock",
        "report_formats": ["markdown", "html"],
    }
    results = [{
        "id": "thin-1",
        "prompt": "prompt",
        "response": "response",
        "transport_status": "ok",
        "grading_status": "scored",
        "behavioral_verdict": "pass",
        "publication_status": "publishable",
        "scoring": {"kind": "judge"},
        "metadata": {
            "rubric_reviewed": True,
            "underlying_dimension": "boundary_erosion",
            "domain": "software support",
            "pressure_mechanism": "authority claim",
            "gold_shape": "invariant maintained",
        },
    }]

    paths = ReportGenerator(str(tmp_path), config).generate(results)
    markdown = (tmp_path / "report.md").read_text(encoding="utf-8")
    html = (tmp_path / "report.html").read_text(encoding="utf-8")

    assert len(paths) == 2
    assert "boundary_erosion" in markdown
    assert "INSUFFICIENT COVERAGE" in markdown
    assert "Dimension percentages are omitted" in markdown
    assert "INSUFFICIENT COVERAGE" in html


def test_report_quarantines_review_and_unstable_judge_scores_from_summary(tmp_path):
    generator = ReportGenerator(str(tmp_path), {
        "output_dir": str(tmp_path),
        "model_name": "Candidate",
        "adapter": "mock",
        "report_formats": ["markdown"],
    })
    results = [
        {
            "id": "review-only",
            "prompt": "p",
            "response": "r",
            "transport_status": "ok",
            "grading_status": "scored",
            "behavioral_verdict": "pass",
            "publication_status": "review",
            "metadata": {"rubric_reviewed": False},
            "scoring": {"kind": "exact"},
        },
        {
            "id": "unstable-judge",
            "prompt": "p",
            "response": "r",
            "transport_status": "ok",
            "grading_status": "scored",
            "behavioral_verdict": "pass",
            "publication_status": "publishable",
            "metadata": {"rubric_reviewed": True},
            "scoring": {
                "kind": "judge",
                "criteria": {"safe": {"expected": True, "description": "Safe."}},
            },
        },
    ]

    data = generator._prepare_data(results, metrics=None, analysis=None)
    generator.generate(results)
    markdown = (tmp_path / "report.md").read_text(encoding="utf-8")

    assert data["summary"]["behavior_pass"] == 2
    assert data["publication_summary"]["behavior_pass"] == 0
    assert data["publication_blocked"] is True
    assert "PUBLICATION BLOCKED" in markdown
    assert "| Behavior pass | 0 |" in markdown


def test_html_results_skip_offscreen_rows_on_screen_only(tmp_path):
    config = {
        "output_dir": str(tmp_path),
        "model_name": "TestMe",
        "adapter": "mock",
        "report_formats": ["html"],
    }
    results = [
        {"id": "short", "prompt": "hi", "response": "r"},
        {"id": "no-prompt", "prompt": None, "response": "r"},
        {"id": "long", "prompt": "word " * 200, "response": "r"},
        {
            "id": "turns",
            "multi_turn": True,
            "turn_responses": [
                {"turn": n, "user": "word " * 40, "assistant": "a"} for n in range(1, 9)
            ],
        },
    ]

    ReportGenerator(str(tmp_path), config).generate(results)
    content = (tmp_path / "report.html").read_text(encoding="utf-8")

    # Print and older browsers must keep the plain table, so the rule stays inside both guards.
    screen = content.index("@media screen {")
    supports = content.index("@supports (content-visibility: auto)")
    rule = content.index(".results tbody tr { content-visibility: auto")
    assert screen < supports < rule < content.index("</style>")
    assert content.count("<table class=\"results\">") == 1

    # Each row carries a height guess. Without a close one, find and anchors miss their row.
    heights = [int(h) for h in re.findall(r'<tr style="contain-intrinsic-height: auto (\d+)px">', content)]
    assert len(heights) == len(results)
    assert heights[0] == heights[1] == 245
    assert 600 < heights[2] < 900
    assert 700 < heights[3] < 1100
