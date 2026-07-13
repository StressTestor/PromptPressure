"""
Configuration management for PromptPressure Eval Suite.
Handles loading and validation of configuration with secure secret management.
"""
import os
from pathlib import Path
from typing import Dict, Optional, List, Literal

from dotenv import load_dotenv
from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Load environment variables from .env file if it exists
load_dotenv()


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
    timeout: int = Field(60, ge=1, le=3600, description="Request timeout in seconds")
    max_tokens: int = Field(1024, ge=1, le=1_000_000, description="Maximum response tokens")
    use_timestamp_output_dir: bool = Field(True, description="Create a timestamped output directory")

    # Tier settings
    tier: Literal["smoke", "quick", "full", "deep"] = Field("quick", description="Run tier: smoke (<60s CI), quick (<10min), full (~1hr), deep (all)")

    # Performance settings
    max_workers: int = Field(1, ge=1, le=10, description="Number of concurrent workers for prompt evaluation")
    batch: bool = Field(False, description="Whether batch execution was requested")
    eval_set_ids: List[str] = Field(default_factory=list, description="Evaluation datasets selected by the launcher")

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

    @model_validator(mode='after')
    def validate_config(self) -> 'Settings':
        """Validate configuration integrity."""
        if not self.model:
            self.model = self.model_name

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
