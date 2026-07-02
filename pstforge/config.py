"""Configuration loading and validation.

Bad config must produce a precise, actionable message and exit code 2 — never a
stack trace. ``${VAR}`` placeholders expand from the process environment
(a ``.env`` file next to the config is loaded first).

``config_hash`` covers a canonical, secret-free view: the resolved API key (and
any future secret) is excluded, so key rotation neither invalidates checkpoints
nor leaks into state or reports.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Literal

import yaml
from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

_ENV_PATTERN = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")

#: Fields excluded from config_hash and from any serialized/reported view.
_SECRET_FIELDS = {("ocr", "api_key")}


class ConfigError(Exception):
    """Invalid configuration; the CLI maps this to exit code 2."""


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class OCRConfig(_StrictModel):
    provider: Literal["none", "mistral"] = "none"
    model: Literal["mistral-ocr-4-0", "mistral-ocr-latest"] = "mistral-ocr-4-0"
    api_key: str | None = None
    max_retries: int = Field(default=3, ge=0)
    retry_base_delay: float = Field(default=2, gt=0)
    concurrent_requests: int = Field(default=5, ge=1)
    timeout_seconds: float = Field(default=60, gt=0)
    min_ocr_image_px: int = Field(default=200, ge=0)
    min_ocr_image_kb: int = Field(default=10, ge=0)

    @model_validator(mode="after")
    def _require_key_for_cloud(self) -> "OCRConfig":
        if self.provider == "mistral" and not self.api_key:
            raise ValueError(
                "ocr.provider is 'mistral' but ocr.api_key is empty. "
                "Set MISTRAL_API_KEY in the environment or .env file."
            )
        return self


class InputConfig(_StrictModel):
    path: Path = Path("./exports")
    validate_before_processing: bool = True


class SupportedFormats(_StrictModel):
    images: list[str] = ["png", "jpg", "jpeg", "tiff", "tif", "bmp", "gif", "heic"]
    documents: list[str] = ["pdf", "docx", "xlsx", "pptx", "txt", "csv"]
    nested: list[str] = ["msg", "eml"]
    archives: list[str] = ["zip"]


class PipelineConfig(_StrictModel):
    max_attachment_size_mb: int = Field(default=100, ge=1)
    recursion_depth: int = Field(default=10, ge=1)
    checkpoint_interval: int = Field(default=1000, ge=1)
    parser_workers: int = Field(default=4, ge=1)
    queue_maxsize: int = Field(default=1000, ge=1)
    supported_formats: SupportedFormats = SupportedFormats()
    skip_on_password_protected: bool = True


class ArchiveSafetyConfig(_StrictModel):
    max_archive_expanded_mb: int = Field(default=500, ge=1)
    max_archive_file_count: int = Field(default=1000, ge=1)
    max_compression_ratio: int = Field(default=100, ge=1)


class LimitsConfig(_StrictModel):
    max_ocr_requests_per_run: int = Field(default=0, ge=0)  # 0 = unlimited
    max_ocr_pages_per_run: int = Field(default=0, ge=0)  # 0 = unlimited
    max_estimated_cost_usd: float = Field(default=25, ge=0)
    price_per_1000_pages_usd: float = Field(default=4, ge=0)


class DedupConfig(_StrictModel):
    enabled: bool = True
    backend: Literal["sqlite"] = "sqlite"
    db_path: Path = Path("./pstforge_state.db")


class OutputConfig(_StrictModel):
    directory: Path = Path("./output")
    shard_by_prefix: bool = True
    emit_manifest: bool = True
    pretty_json: bool = True
    report_filename: str = "pipeline_report.json"


class LoggingConfig(_StrictModel):
    level: str = "INFO"
    structured: bool = True
    log_file: Path | None = Path("./pstforge.log")
    progress_interval_seconds: int = Field(default=30, ge=1)

    @field_validator("level")
    @classmethod
    def _valid_level(cls, value: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = value.upper()
        if upper not in allowed:
            raise ValueError(f"logging.level must be one of {sorted(allowed)}")
        return upper


class PSTForgeConfig(_StrictModel):
    ocr: OCRConfig = OCRConfig()
    input: InputConfig = InputConfig()
    pipeline: PipelineConfig = PipelineConfig()
    archive_safety: ArchiveSafetyConfig = ArchiveSafetyConfig()
    limits: LimitsConfig = LimitsConfig()
    deduplication: DedupConfig = DedupConfig()
    output: OutputConfig = OutputConfig()
    logging: LoggingConfig = LoggingConfig()

    def config_hash(self) -> str:
        """SHA-256 over a canonical, secret-free view of the resolved config."""
        view = self.model_dump(mode="json")
        for section, field in _SECRET_FIELDS:
            if section in view and field in view[section]:
                view[section][field] = None
        canonical = json.dumps(view, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _expand_env(node: Any, *, missing: set[str]) -> Any:
    """Recursively expand ``${VAR}`` in string values from the environment."""
    if isinstance(node, dict):
        return {key: _expand_env(value, missing=missing) for key, value in node.items()}
    if isinstance(node, list):
        return [_expand_env(item, missing=missing) for item in node]
    if isinstance(node, str):

        def _sub(match: re.Match[str]) -> str:
            name = match.group(1)
            value = os.environ.get(name)
            if value is None:
                missing.add(name)
                return ""
            return value

        return _ENV_PATTERN.sub(_sub, node)
    return node


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _format_validation_error(error: ValidationError) -> str:
    lines = ["invalid configuration:"]
    for issue in error.errors():
        location = ".".join(str(part) for part in issue["loc"]) or "<root>"
        lines.append(f"  {location}: {issue['msg']}")
    return "\n".join(lines)


def load_config(
    config_path: Path | None,
    overrides: dict[str, Any] | None = None,
) -> PSTForgeConfig:
    """Load, expand, merge, and validate configuration.

    Precedence: ``overrides`` (CLI flags) > YAML file > model defaults.
    Raises :class:`ConfigError` with a precise message on any problem.
    """
    raw: dict[str, Any] = {}
    if config_path is not None:
        if not config_path.is_file():
            raise ConfigError(f"config file not found: {config_path}")
        load_dotenv(config_path.parent / ".env")
        try:
            loaded = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        except yaml.YAMLError as exc:
            raise ConfigError(f"config file is not valid YAML: {exc}") from exc
        if loaded is None:
            loaded = {}
        if not isinstance(loaded, dict):
            raise ConfigError("config file must contain a YAML mapping at the top level")
        raw = loaded
    else:
        load_dotenv()

    missing: set[str] = set()
    raw = _expand_env(raw, missing=missing)
    if overrides:
        raw = _deep_merge(raw, overrides)

    try:
        return PSTForgeConfig.model_validate(raw)
    except ValidationError as exc:
        message = _format_validation_error(exc)
        if missing:
            message += (
                f"\nhint: environment variable(s) not set: {', '.join(sorted(missing))}"
            )
        raise ConfigError(message) from exc
