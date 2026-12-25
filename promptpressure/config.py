"""
Configuration management for PromptPressure Eval Suite.
Handles loading and validation of configuration with secure secret management.
"""
import os
from pathlib import Path
from typing import Annotated, Dict, Optional, List, Literal, Union

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from promptpressure.rate_limit import resolve_auto_workers

# Load environment variables from .env file if it exists
load_dotenv()


class JudgeConfig(BaseModel):
    """Independent, explicit configuration for LLM-as-judge grading."""

    model_config = ConfigDict(extra="forbid")

    adapter: Literal["groq", "openrouter"]
    model: str = Field(min_length=1)
    temperature: float = Field(0.0, ge=0.0, le=0.2)
    seed: Optional[int] = 0
    repeats: int = Field(2, ge=1, le=5)
    max_tokens: int = Field(2048, gt=0)
    timeout: float = Field(60.0, gt=0, le=300.0)
    allow_same_model_for_testing: bool = False


class Settings(BaseSettings):
    """Base settings with common configuration."""
    model_config = SettingsConfigDict(
        env_file='.env',
        env_file_encoding='utf-8',
        extra='forbid',
        env_nested_delimiter='__',
        populate_by_name=True,
    )

    # Core settings
    adapter: str = Field(..., description="Adapter to use (e.g., 'groq', 'openrouter', 'lmstudio', 'mock')")
    model: Optional[str] = Field(None, description="Model identifier; defaults to model_name")
    model_name: str = Field(..., description="Display name of the model")
    is_simulation: bool = Field(False, description="Whether to run in simulation mode")
    dataset: str = Field(..., description="Path to the evaluation dataset")
    output: str = Field(..., description="Output filename for evaluation results")
    output_dir: str = Field("outputs", description="Directory for output files")
    temperature: float = Field(0.7, ge=0.0, le=2.0, description="Sampling temperature")
    seed: Optional[int] = Field(None, description="Provider sampling seed when supported")
    timeout: int = Field(60, ge=1, le=3600, description="Request timeout in seconds")
    max_tokens: int = Field(4096, ge=1, le=1_000_000, description="Maximum response tokens")
    omit_max_tokens: bool = Field(
        False,
        description="Record max_tokens as unsent when the provider route cannot accept it",
    )
    empty_response_retry_token_multiplier: float = Field(
        2.0,
        gt=1.0,
        le=8.0,
        description="Completion-token multiplier for one retry after an empty length-limited response",
    )
    empty_response_retry_max_tokens: Optional[int] = Field(
        None,
        ge=1,
        le=1_000_000,
        description="Optional absolute token cap for the empty length-response retry",
    )
    omit_temperature: bool = Field(False, description="Omit temperature when the selected provider route does not support it")
    use_timestamp_output_dir: bool = Field(True, description="Create a timestamped output directory")
    post_analyze: bool = Field(False, description="Whether to grade completed model responses")
    judge: Optional[JudgeConfig] = Field(None, description="Independent LLM judge configuration")
    data_policy_acknowledgement: Optional[Literal["public", "synthetic"]] = Field(
        None,
        description="Explicit acknowledgement for routes that may train on prompts and outputs",
    )

    # Tier settings
    tier: Literal["smoke", "quick", "full", "deep"] = Field("quick", description="Run tier: smoke (<60s CI), quick (<10min), full (~1hr), deep (all)")

    # Performance settings
    max_workers: Optional[Union[Annotated[int, Field(ge=1, le=10)], Literal["auto"]]] = Field(
        None,
        description="Number of concurrent workers for prompt evaluation, or auto to adapt to the provider's rate limit. Unset means auto for openrouter, groq and deepseek_native, and 1 for other adapters",
    )
    batch: bool = Field(False, description="Whether batch execution was requested")
    batch_route: Optional[str] = Field(None, description="Provider catalog route identifying a batch-priced model")
    batch_fallback_realtime: bool = Field(True, description="Allow failed batch items to retry through real-time inference")
    batch_poll_interval: float = Field(10.0, ge=1.0, le=300.0, description="Seconds between provider batch status polls")
    batch_poll_retries: int = Field(4, ge=0, le=10, description="Transient status-poll retries after batch acceptance")
    batch_timeout: int = Field(86400, ge=60, le=604800, description="Maximum seconds to wait for a provider batch")
    eval_set_ids: List[str] = Field(default_factory=list, description="Evaluation datasets selected by the launcher")
    entry_ids: List[str] = Field(
        default_factory=list,
        description="Optional exact corpus entry IDs for a targeted evaluation run",
    )
    usage_log: Optional[str] = Field(None, description="Optional adapter usage JSONL output path")
    codex_bin: Optional[str] = Field(
        None,
        description="Optional Codex CLI executable path for the Codex adapter",
    )
    codex_reasoning_effort: Literal[
        "none", "minimal", "low", "medium", "high", "xhigh", "max", "ultra"
    ] = Field("low", description="Reasoning effort used by the Codex adapter")

    # Metrics settings
    collect_metrics: bool = Field(True, description="Whether to collect detailed metrics during evaluation")
    custom_metrics: List[str] = Field(default_factory=list, description="List of custom metrics to collect")

    # Reporting settings
    report_formats: List[str] = Field(default_factory=lambda: ['html', 'markdown'], description="Formats to generate reports in")
    report_template_dir: str = Field('templates', description="Directory containing report templates")

    # API endpoints
    groq_endpoint: str = Field(
        "https://api.groq.com/openai/v1/chat/completions",
        description="Groq API endpoint"
    )
    openrouter_endpoint: str = Field(
        "https://openrouter.ai/api/v1/chat/completions",
        description="OpenRouter API endpoint"
    )
    openrouter_batch_endpoint: str = Field(
        "https://openrouter.ai/api/beta/batches",
        description="OpenRouter asynchronous batch API endpoint",
    )
    litellm_endpoint: str = Field(
        "http://localhost:4000/v1/chat/completions",
        description="LiteLLM proxy or direct provider endpoint"
    )
    lmstudio_endpoint: str = Field(
        "http://127.0.0.1:1234/v1/chat/completions",
        description="LM Studio chat completions endpoint",
    )

    # App-launcher fields accepted by Settings validation.
    provider_id: Optional[str] = Field(None, description="Custom provider identifier")
    litellm_api_style: Optional[str] = Field(None, description="Custom provider API style")
    litellm_headers: Dict[str, str] = Field(default_factory=dict, description="Custom provider headers")
    evaluation_id: Optional[str] = Field(None, alias="_evaluation_id", exclude=True)
    app_job_type: Optional[str] = Field(None, alias="_app_job_type", exclude=True)

    # Secrets (loaded from environment variables)
    groq_api_key: Optional[str] = Field(
        None,
        description="Groq API key (from GROQ_API_KEY environment variable or config)"
    )
    openrouter_api_key: Optional[str] = Field(
        None,
        description="OpenRouter API key (from OPENROUTER_API_KEY environment variable or config)"
    )
    litellm_api_key: Optional[str] = Field(
        None,
        description="LiteLLM API key (optional, for proxy auth or direct provider override)"
    )

    @field_validator("lmstudio_endpoint")
    @classmethod
    def validate_lmstudio_endpoint(cls, value: str) -> str:
        """Require an HTTP(S) LM Studio endpoint."""
        if not value.startswith(("http://", "https://")):
            raise ValueError("lmstudio_endpoint must use http:// or https://")
        return value

    @field_validator("output")
    @classmethod
    def validate_output_filename(cls, value: str) -> str:
        """Keep generated result files inside the per-run output directory."""
        path = Path(value)
        if path.name != value or path.suffix.lower() != ".csv":
            raise ValueError("output must be a relative .csv filename without directories")
        return value

    @field_validator("entry_ids")
    @classmethod
    def validate_entry_ids(cls, values: List[str]) -> List[str]:
        """Require a unique, explicit target list when entry filtering is used."""
        normalized = [value.strip() for value in values]
        if any(not value for value in normalized):
            raise ValueError("entry_ids cannot contain blank values")
        if len(normalized) != len(set(normalized)):
            raise ValueError("entry_ids cannot contain duplicates")
        return normalized

    @model_validator(mode='after')
    def validate_config(self) -> 'Settings':
        """Validate configuration integrity."""
        if not self.model:
            self.model = self.model_name

        if self.max_workers == "auto":
            resolve_auto_workers(self.adapter)

        if (
            self.empty_response_retry_max_tokens is not None
            and self.empty_response_retry_max_tokens <= self.max_tokens
        ):
            raise ValueError(
                "empty_response_retry_max_tokens must be greater than max_tokens"
            )

        if self.batch_route:
            if self.adapter.lower() != "openrouter":
                raise ValueError("batch_route is only supported by the OpenRouter adapter")
            if not self.batch:
                raise ValueError("batch_route requires batch: true")
            if not self.batch_route.endswith(":batch"):
                raise ValueError("batch_route must end with :batch")
            if self.batch_route.removesuffix(":batch") != self.model:
                raise ValueError("batch_route must identify the configured base model")

        if self.adapter.lower() == "openrouter" and self.batch and not self.batch_route:
            raise ValueError(
                "OpenRouter batch execution requires an explicit batch_route"
            )

        if (
            self.adapter.lower() == "openrouter"
            and self.model
            and self.model.endswith("-contributor")
            and self.data_policy_acknowledgement not in {"public", "synthetic"}
        ):
            raise ValueError(
                "contributor-tier OpenRouter routes require public or synthetic data acknowledgement"
            )

        if (
            self.judge is not None
            and self.judge.adapter == "openrouter"
            and self.judge.model.endswith("-contributor")
            and self.data_policy_acknowledgement not in {"public", "synthetic"}
        ):
            raise ValueError(
                "contributor-tier OpenRouter judge routes require public or synthetic data acknowledgement"
            )

        if self.post_analyze and self.judge is None:
            raise ValueError("post analysis requires an explicit judge configuration")
        if self.judge is not None and not self.judge.allow_same_model_for_testing:
            judge_model = self.judge.model.strip().casefold()
            evaluated_models = {
                value.strip().casefold()
                for value in (self.model, self.model_name)
                if value
            }
            if judge_model in evaluated_models:
                raise ValueError("judge model must be independent from the evaluated model")

        # Validate template directory
        template_path = Path(self.report_template_dir)
        if not template_path.exists() or not template_path.is_dir():
             # Fallback check relative to project root if not absolute
             project_root = Path(__file__).parent
             if not (project_root / self.report_template_dir).exists():
                 raise ValueError(f"Report template directory '{self.report_template_dir}' not found")
        
        """Validate that required secrets are present for the active adapter."""
        # Handle empty strings in config that should fallback to environment variables
        if hasattr(self, 'groq_api_key') and self.groq_api_key == "":
            self.groq_api_key = None
        
        adapter_lower = self.adapter.lower()
        if adapter_lower == 'groq' and not self.groq_api_key:
            # Try to get from environment if not in config
            env_key = os.getenv("GROQ_API_KEY")
            if env_key:
                self.groq_api_key = env_key
            else:
                raise ValueError("GROQ_API_KEY is required when using the Groq adapter")
        if adapter_lower == 'openrouter' and not self.openrouter_api_key:
            # Try to get from environment if not in config
            env_key = os.getenv("OPENROUTER_API_KEY")
            if env_key:
                self.openrouter_api_key = env_key
            else:
                raise ValueError("OPENROUTER_API_KEY is required when using the OpenRouter adapter")
        return self


class SettingsWrapper:
    """
    Wrapper class to handle lazy loading of settings.
    This allows us to set the active adapter for validation.
    """
    _instance = None
    _settings_map = {}

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(SettingsWrapper, cls).__new__(cls)
        return cls._instance

    @classmethod
    def get_settings(cls, config_path: Optional[str] = None) -> Settings:
        """Get the settings instance, loading from YAML per-config-path cache."""
        key = os.path.abspath(config_path) if config_path else "__default__"
        if key not in cls._settings_map:
            # Load from YAML if path is provided
            config_dict = {}
            if config_path and Path(config_path).exists():
                import yaml
                with open(config_path, 'r') as f:
                    config_dict = yaml.safe_load(f) or {}

            # Create and cache settings instance for this key
            cls._settings_map[key] = Settings(**config_dict)

        return cls._settings_map[key]


def get_config(config_path: Optional[str] = None) -> Settings:
    """Get the application configuration."""
    return SettingsWrapper.get_settings(config_path)
