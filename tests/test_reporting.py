
import os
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
