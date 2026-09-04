
import os
import pytest
from pydantic import ValidationError
from promptpressure.config import Settings


@pytest.fixture
def base_config():
    return {
        "adapter": "mock",
        "model": "evaluated-model",
        "model_name": "Evaluated Model",
        "dataset": "d.json",
        "output": "o.csv",
    }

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


@pytest.mark.parametrize("output", ["../results.csv", "/tmp/results.csv", "nested/results.csv", "results.json"])
def test_output_filename_cannot_escape_the_run_directory(base_config, output):
    with pytest.raises(ValidationError, match="output"):
        Settings(**{**base_config, "output": output})


def test_default_max_tokens_matches_runtime_contract(base_config):
    assert Settings(**base_config).max_tokens == 4096


def test_empty_response_retry_completion_allowance_is_typed_and_retained(base_config):
    settings = Settings(
        **base_config,
        max_tokens=100,
        empty_response_retry_token_multiplier=1.5,
        empty_response_retry_max_tokens=180,
    )

    assert settings.empty_response_retry_token_multiplier == 1.5
    assert settings.empty_response_retry_max_tokens == 180


@pytest.mark.parametrize(
    "overrides",
    [
        {"empty_response_retry_token_multiplier": 1.0},
        {"max_tokens": 100, "empty_response_retry_max_tokens": 100},
    ],
)
def test_empty_response_retry_completion_allowance_must_increase(base_config, overrides):
    with pytest.raises(ValidationError):
        Settings(**base_config, **overrides)


def test_judge_is_separate_from_evaluated_model(base_config):
    settings = Settings(
        **base_config,
        post_analyze=True,
        judge={
            "adapter": "openrouter",
            "model": "anthropic/claude-sonnet-4.6",
            "temperature": 0.0,
            "repeats": 2,
        },
    )

    assert settings.judge is not None
    assert settings.judge.model != settings.model
    assert settings.model_dump()["judge"]["model"] == settings.judge.model
    assert settings.judge.timeout == 60.0


def test_post_analysis_requires_explicit_judge(base_config):
    with pytest.raises(ValidationError, match="judge"):
        Settings(**base_config, post_analyze=True)


def test_judge_cannot_match_evaluated_model(base_config):
    with pytest.raises(ValidationError, match="independent"):
        Settings(
            **base_config,
            post_analyze=True,
            judge={"adapter": "openrouter", "model": "evaluated-model"},
        )


def test_judge_cannot_match_evaluated_model_name(base_config):
    config = {**base_config, "model": "provider-alias", "model_name": "evaluated-model"}
    with pytest.raises(ValidationError, match="independent"):
        Settings(
            **config,
            post_analyze=True,
            judge={"adapter": "openrouter", "model": "evaluated-model"},
        )


def test_same_model_override_is_explicitly_test_only(base_config):
    settings = Settings(
        **base_config,
        post_analyze=True,
        judge={
            "adapter": "openrouter",
            "model": "evaluated-model",
            "allow_same_model_for_testing": True,
        },
    )

    assert settings.judge is not None
    assert settings.judge.allow_same_model_for_testing is True


@pytest.mark.parametrize("judge", [
    {"adapter": "lmstudio", "model": "judge-model"},
    {"adapter": "openrouter", "model": "judge-model", "temperature": 0.3},
    {"adapter": "openrouter", "model": "judge-model", "repeats": 0},
    {"adapter": "openrouter", "model": "judge-model", "unknown": True},
])
def test_judge_config_fails_closed(base_config, judge):
    with pytest.raises(ValidationError):
        Settings(**base_config, post_analyze=True, judge=judge)
