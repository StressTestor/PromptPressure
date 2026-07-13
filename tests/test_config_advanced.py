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
