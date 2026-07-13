
import os
import pytest
from pydantic import ValidationError
from promptpressure.config import Settings

def test_settings_validation_basic():
    # Minimal valid config
    os.environ["GROQ_API_KEY"] = "dummy" # Mock env var if needed by validator
    
    config_dict = {
        "adapter": "mock",
        "model": "test-model",
        "model_name": "Test",
        "dataset": "evals_dataset.json",
        "output": "out.csv",
        "output_dir": "outputs"
    }
    settings = Settings(**config_dict)
    assert settings.adapter == "mock"
    assert settings.temperature == 0.7 # Default

def test_settings_validation_missing_field():
    with pytest.raises(ValidationError):
        Settings(**{"adapter": "mock"}) # Missing many required fields

def test_temperature_range():
    base = {
        "adapter": "mock",
        "model": "test",
        "model_name": "Test",
        "dataset": "d.json",
        "output": "o.csv",
        "output_dir": "o"
    }
    with pytest.raises(ValidationError):
        Settings(**base, temperature=-1.0)
    
    with pytest.raises(ValidationError):
        Settings(**base, temperature=3.0)


def test_runtime_limits_and_lmstudio_endpoint_are_typed_and_retained():
    settings = Settings(
        adapter="lmstudio",
        model="test",
        model_name="Test",
        dataset="d.json",
        output="o.csv",
        timeout=120,
        max_tokens=1024,
        use_timestamp_output_dir=False,
        lmstudio_endpoint="http://127.0.0.1:1234/v1/chat/completions",
    )

    assert settings.timeout == 120
    assert settings.max_tokens == 1024
    assert settings.use_timestamp_output_dir is False
    assert settings.lmstudio_endpoint == "http://127.0.0.1:1234/v1/chat/completions"


@pytest.mark.parametrize("field,value", [
    ("timeout", 0),
    ("max_tokens", 0),
    ("lmstudio_endpoint", "ftp://127.0.0.1/model"),
])
def test_runtime_fields_reject_invalid_values(field, value):
    config = {
        "adapter": "mock",
        "model": "test",
        "model_name": "Test",
        "dataset": "d.json",
        "output": "o.csv",
        field: value,
    }
    with pytest.raises(ValidationError):
        Settings(**config)


def test_unknown_config_key_is_rejected():
    with pytest.raises(ValidationError, match="unexpected_setting"):
        Settings(
            adapter="mock",
            model="test",
            model_name="Test",
            dataset="d.json",
            output="o.csv",
            unexpected_setting=True,
        )
