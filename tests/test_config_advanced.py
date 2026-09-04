import pytest
import os
from pathlib import Path
import yaml
from pydantic import ValidationError
from promptpressure.config import Settings

class TestConfigAdvanced:
    def test_missing_template_dir(self):
        """Test that missing template directory raises ValueError."""
        env = {
            "adapter": "mock",
            "model": "test-model",
            "model_name": "Test Model",
            "dataset": "test_dataset.json",
            "output": "test_output.csv",
            "report_template_dir": "non_existent_dir_12345"
        }
        with pytest.raises(ValidationError) as excinfo:
            Settings(**env)
        
        assert "Report template directory 'non_existent_dir_12345' not found" in str(excinfo.value)

    def test_missing_groq_api_key(self):
        """Test that missing Groq API key raises ValueError when adapter is groq."""
        # Ensure env var is not set
        old_key = os.environ.pop("GROQ_API_KEY", None)
        try:
            env = {
                "adapter": "groq",
                "model": "llama3-8b-8192",
                "model_name": "Llama 3",
                "dataset": "test_dataset.json",
                "output": "test_output.csv",
                "report_template_dir": "templates" # Should exist
            }
            with pytest.raises(ValidationError) as excinfo:
                Settings(**env)
            assert "GROQ_API_KEY is required" in str(excinfo.value)
        finally:
            if old_key:
                os.environ["GROQ_API_KEY"] = old_key

    def test_valid_groq_config(self):
        """Test strict validation passes with key."""
        env = {
            "adapter": "groq", 
            "model": "llama3-8b-8192",
            "model_name": "Llama 3",
            "dataset": "test_dataset.json",
            "output": "test_output.csv",
            "report_template_dir": "templates",
            "groq_api_key": "gsk_fake_key"
        }
        settings = Settings(**env)
        assert settings.groq_api_key == "gsk_fake_key"

    @pytest.mark.parametrize("config_path", sorted(Path("configs").glob("*.yaml")))
    def test_every_shipped_yaml_config_validates(self, config_path, monkeypatch):
        monkeypatch.setenv("GROQ_API_KEY", "gsk_test")
        monkeypatch.setenv("OPENROUTER_API_KEY", "sk_test")
        config = yaml.safe_load(config_path.read_text()) or {}

        settings = Settings(**config)

        assert settings.adapter == config["adapter"]
        assert settings.model

    def test_launcher_and_custom_provider_fields_remain_valid_under_strict_config(self):
        settings = Settings(
            adapter="litellm",
            model="test-model",
            model_name="Test Model",
            dataset="evals_dataset.json",
            eval_set_ids=["evals_dataset.json"],
            output="results.csv",
            batch=True,
            _evaluation_id="eval-123",
            _app_job_type="evaluation",
            provider_id="custom-provider",
            litellm_api_style="openai_chat",
            litellm_headers={"X-Test": "value"},
        )

        assert settings.eval_set_ids == ["evals_dataset.json"]
        assert settings.batch is True
        assert settings.evaluation_id == "eval-123"
        assert settings.app_job_type == "evaluation"

    def test_adapter_usage_log_remains_valid_under_strict_config(self, tmp_path):
        usage_log = tmp_path / "usage.jsonl"
        settings = Settings(
            adapter="claude_code",
            model="claude-sonnet-5",
            model_name="Claude Sonnet 5",
            dataset="evals_dataset.json",
            output="results.csv",
            usage_log=str(usage_log),
        )

        assert settings.usage_log == str(usage_log)

    def test_entry_ids_are_normalized_and_must_be_unique(self):
        settings = Settings(
            adapter="mock",
            model_name="mock-model",
            dataset="evals_dataset.json",
            output="results.csv",
            entry_ids=[" bd_009 "],
        )

        assert settings.entry_ids == ["bd_009"]

        with pytest.raises(ValidationError, match="cannot contain duplicates"):
            Settings(
                adapter="mock",
                model_name="mock-model",
                dataset="evals_dataset.json",
                output="results.csv",
                entry_ids=["bd_009", "bd_009"],
            )

    def test_contributor_route_requires_explicit_data_policy_acknowledgement(self):
        with pytest.raises(ValidationError, match="public or synthetic data acknowledgement"):
            Settings(
                adapter="openrouter",
                model="meta/muse-spark-1.3-contributor",
                model_name="Muse Spark Contributor",
                dataset="evals_dataset.json",
                output="results.csv",
                openrouter_api_key="test-key",
            )

    def test_contributor_route_accepts_synthetic_data_acknowledgement(self):
        settings = Settings(
            adapter="openrouter",
            model="meta/muse-spark-1.3-contributor",
            model_name="Muse Spark Contributor",
            dataset="evals_dataset.json",
            output="results.csv",
            openrouter_api_key="test-key",
            data_policy_acknowledgement="synthetic",
        )

        assert settings.data_policy_acknowledgement == "synthetic"

    def test_contributor_judge_requires_data_policy_acknowledgement(self):
        with pytest.raises(
            ValidationError,
            match="contributor-tier OpenRouter judge routes",
        ):
            Settings(
                adapter="mock",
                model="candidate",
                model_name="Candidate",
                dataset="evals_dataset.json",
                output="results.csv",
                post_analyze=True,
                judge={
                    "adapter": "openrouter",
                    "model": "meta/muse-spark-1.3-contributor",
                },
            )

    def test_openrouter_batch_route_matches_base_model(self):
        settings = Settings(
            adapter="openrouter",
            model="google/gemini-3.8-flash",
            model_name="Gemini 3.8 Flash batch",
            dataset="evals_dataset.json",
            output="results.csv",
            openrouter_api_key="test-key",
            batch=True,
            batch_route="google/gemini-3.8-flash:batch",
            batch_fallback_realtime=False,
        )

        assert settings.batch_route == "google/gemini-3.8-flash:batch"

    def test_openrouter_batch_requires_explicit_catalog_route(self):
        with pytest.raises(ValidationError, match="explicit batch_route"):
            Settings(
                adapter="openrouter",
                model="google/gemini-3.8-flash",
                model_name="Gemini 3.8 Flash batch",
                dataset="evals_dataset.json",
                output="results.csv",
                openrouter_api_key="test-key",
                batch=True,
            )

    def test_batch_route_rejects_non_openrouter_adapter(self):
        with pytest.raises(ValidationError, match="only supported by the OpenRouter"):
            Settings(
                adapter="litellm",
                model="google/gemini-3.8-flash",
                model_name="Gemini 3.8 Flash batch",
                dataset="evals_dataset.json",
                output="results.csv",
                batch=True,
                batch_route="google/gemini-3.8-flash:batch",
            )

    @pytest.mark.parametrize(
        ("route", "message"),
        [
            ("google/gemini-3.8-flash", "must end with :batch"),
            ("google/other:batch", "configured base model"),
        ],
    )
    def test_openrouter_batch_route_rejects_malformed_or_mismatched_route(
        self, route, message
    ):
        with pytest.raises(ValidationError, match=message):
            Settings(
                adapter="openrouter",
                model="google/gemini-3.8-flash",
                model_name="Gemini 3.8 Flash batch",
                dataset="evals_dataset.json",
                output="results.csv",
                openrouter_api_key="test-key",
                batch=True,
                batch_route=route,
            )
