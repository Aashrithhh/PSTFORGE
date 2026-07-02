"""Config precedence, ${VAR} expansion, validation errors, secret-free hash."""
import pytest

from pstforge.config import ConfigError, PSTForgeConfig, load_config

MINIMAL = """
input:
  path: ./exports
"""


def write(tmp_path, text):
    path = tmp_path / "config.yaml"
    path.write_text(text, encoding="utf-8")
    return path


class TestLoading:
    def test_defaults_from_minimal_file(self, tmp_path):
        config = load_config(write(tmp_path, MINIMAL))
        assert config.ocr.provider == "none"
        assert config.pipeline.recursion_depth == 10
        assert config.limits.max_estimated_cost_usd == 25

    def test_missing_file_is_config_error(self, tmp_path):
        with pytest.raises(ConfigError, match="not found"):
            load_config(tmp_path / "nope.yaml")

    def test_invalid_yaml_is_config_error(self, tmp_path):
        with pytest.raises(ConfigError, match="not valid YAML"):
            load_config(write(tmp_path, "ocr: [unclosed"))

    def test_non_mapping_yaml_is_config_error(self, tmp_path):
        with pytest.raises(ConfigError, match="mapping"):
            load_config(write(tmp_path, "- just\n- a list\n"))

    def test_unknown_key_rejected(self, tmp_path):
        with pytest.raises(ConfigError, match="ocr.providerr"):
            load_config(write(tmp_path, "ocr:\n  providerr: none\n"))

    def test_bad_value_reports_precise_location(self, tmp_path):
        with pytest.raises(ConfigError, match="pipeline.recursion_depth"):
            load_config(write(tmp_path, "pipeline:\n  recursion_depth: 0\n"))


class TestEnvExpansion:
    def test_var_expands(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MISTRAL_API_KEY", "sk-test-123")
        config = load_config(
            write(tmp_path, "ocr:\n  provider: mistral\n  api_key: ${MISTRAL_API_KEY}\n")
        )
        assert config.ocr.api_key == "sk-test-123"

    def test_missing_var_with_cloud_provider_errors_with_hint(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        with pytest.raises(ConfigError, match="MISTRAL_API_KEY"):
            load_config(
                write(tmp_path, "ocr:\n  provider: mistral\n  api_key: ${MISTRAL_API_KEY}\n")
            )

    def test_missing_var_harmless_when_offline(self, tmp_path, monkeypatch):
        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        config = load_config(write(tmp_path, "ocr:\n  api_key: ${MISTRAL_API_KEY}\n"))
        assert config.ocr.provider == "none"


class TestPrecedence:
    def test_cli_overrides_yaml(self, tmp_path):
        config = load_config(
            write(tmp_path, "pipeline:\n  parser_workers: 2\n"),
            overrides={"pipeline": {"parser_workers": 8}},
        )
        assert config.pipeline.parser_workers == 8

    def test_yaml_overrides_defaults(self, tmp_path):
        config = load_config(write(tmp_path, "pipeline:\n  parser_workers: 2\n"))
        assert config.pipeline.parser_workers == 2

    def test_override_merge_preserves_siblings(self, tmp_path):
        config = load_config(
            write(tmp_path, "pipeline:\n  parser_workers: 2\n  recursion_depth: 5\n"),
            overrides={"pipeline": {"parser_workers": 8}},
        )
        assert config.pipeline.recursion_depth == 5


class TestConfigHash:
    def test_secret_free(self, tmp_path, monkeypatch):
        base = "ocr:\n  provider: mistral\n  api_key: ${MISTRAL_API_KEY}\n"
        monkeypatch.setenv("MISTRAL_API_KEY", "key-one")
        first = load_config(write(tmp_path, base)).config_hash()
        monkeypatch.setenv("MISTRAL_API_KEY", "key-two-rotated")
        second = load_config(write(tmp_path, base)).config_hash()
        assert first == second

    def test_hash_never_contains_key(self, tmp_path, monkeypatch):
        monkeypatch.setenv("MISTRAL_API_KEY", "sk-super-secret")
        config = load_config(
            write(tmp_path, "ocr:\n  provider: mistral\n  api_key: ${MISTRAL_API_KEY}\n")
        )
        assert "sk-super-secret" not in config.config_hash()

    def test_real_change_changes_hash(self, tmp_path):
        a = load_config(write(tmp_path, MINIMAL)).config_hash()
        b = load_config(write(tmp_path, "pipeline:\n  recursion_depth: 3\n")).config_hash()
        assert a != b

    def test_default_instance_hash_stable(self):
        assert PSTForgeConfig().config_hash() == PSTForgeConfig().config_hash()


class TestOCRValidation:
    def test_cloud_without_key_rejected(self, tmp_path):
        with pytest.raises(ConfigError, match="api_key"):
            load_config(write(tmp_path, "ocr:\n  provider: mistral\n"))

    def test_bad_model_rejected(self, tmp_path):
        with pytest.raises(ConfigError, match="ocr.model"):
            load_config(write(tmp_path, "ocr:\n  model: gpt-vision\n"))

    def test_example_config_is_valid_offline(self, tmp_path, monkeypatch):
        """config.example.yaml must always validate with no env vars set."""
        from pathlib import Path

        monkeypatch.delenv("MISTRAL_API_KEY", raising=False)
        example = Path(__file__).resolve().parents[2] / "config.example.yaml"
        config = load_config(example)
        assert config.ocr.provider == "none"
