"""Task 4 验收：配置与凭据读取。

断言：凭据缺失时抛显式错误（点名缺失变量）而非默认值；
.env.example 不含任何真实值样式（长度与前缀断言）；
config.toml 出现凭据样式键即报错。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from energy_detect import config as cfg

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_EXAMPLE = PROJECT_ROOT / ".env.example"
CONFIG_TOML = PROJECT_ROOT / "config.toml"


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    """把凭据与模型环境变量全部清掉，逐个用例再显式设置。"""
    for name in (*cfg.CREDENTIAL_VARS, *cfg.MODEL_VARS):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("ENERGY_DETECT_DATA_DIR", raising=False)
    monkeypatch.delenv("ENERGY_DETECT_DB_PATH", raising=False)


class TestCredentials:
    def test_missing_credentials_raise_explicit_error(self):
        with pytest.raises(cfg.ConfigError) as exc_info:
            cfg.load_credentials()
        message = str(exc_info.value)
        # 必须点名每一个缺失变量，而不是笼统报错
        for name in cfg.CREDENTIAL_VARS:
            assert name in message, f"报错未点名缺失变量 {name}"
        assert exc_info.value.error_code == "CONFIG_ERROR"

    def test_partial_missing_names_only_missing_ones(self, monkeypatch):
        monkeypatch.setenv("ENERGY_METER_TOKEN", "tok-1")
        monkeypatch.setenv("ITSM_TOKEN", "tok-2")
        monkeypatch.setenv("ENERGY_DB_DSN", "db:1521/orcl")
        monkeypatch.setenv("ENERGY_DB_USER", "reader")
        # ENERGY_DB_PASSWORD 缺失
        with pytest.raises(cfg.ConfigError) as exc_info:
            cfg.load_credentials()
        assert "ENERGY_DB_PASSWORD" in str(exc_info.value)
        assert "ENERGY_METER_TOKEN" not in str(exc_info.value)

    def test_all_set_returns_credentials(self, monkeypatch):
        monkeypatch.setenv("ENERGY_METER_TOKEN", "meter-token-value")
        monkeypatch.setenv("ITSM_TOKEN", "itsm-token-value")
        monkeypatch.setenv("ENERGY_DB_DSN", "10.0.0.8:1521/ENERGY")
        monkeypatch.setenv("ENERGY_DB_USER", "ro_user")
        monkeypatch.setenv("ENERGY_DB_PASSWORD", "ro-pass")
        creds = cfg.load_credentials()
        assert creds.energy_meter_token == "meter-token-value"
        assert creds.itsm_token == "itsm-token-value"
        assert creds.db_dsn == "10.0.0.8:1521/ENERGY"
        assert creds.db_user == "ro_user"
        assert creds.db_password == "ro-pass"

    def test_blank_counts_as_missing(self, monkeypatch):
        monkeypatch.setenv("ENERGY_METER_TOKEN", "   ")
        with pytest.raises(cfg.ConfigError):
            cfg.load_credentials()


class TestModelSettings:
    def _set_model_env(self, monkeypatch, **overrides):
        defaults = {
            "MODEL_BASE_URL": "http://127.0.0.1:8000/v1",
            "MODEL_API_KEY": "sk-local",
            "MODEL_MODEL": "qwen2.5-7b-instruct",
            "MODEL_TIMEOUT_S": "30",
            "MODEL_MAX_RETRIES": "3",
        }
        defaults.update(overrides)
        for key, value in defaults.items():
            monkeypatch.setenv(key, value)

    def test_missing_model_env_raises(self):
        with pytest.raises(cfg.ConfigError) as exc_info:
            cfg.load_model_settings()
        assert "MODEL_BASE_URL" in str(exc_info.value)

    def test_invalid_timeout_raises_explicit_error(self, monkeypatch):
        self._set_model_env(monkeypatch, MODEL_TIMEOUT_S="not-a-number")
        with pytest.raises(cfg.ConfigError) as exc_info:
            cfg.load_model_settings()
        assert "MODEL_TIMEOUT_S" in str(exc_info.value)

    def test_negative_retries_raises(self, monkeypatch):
        self._set_model_env(monkeypatch, MODEL_MAX_RETRIES="-1")
        with pytest.raises(cfg.ConfigError):
            cfg.load_model_settings()

    def test_valid_settings_parsed(self, monkeypatch):
        self._set_model_env(monkeypatch)
        settings = cfg.load_model_settings()
        assert settings.base_url == "http://127.0.0.1:8000/v1"
        assert settings.timeout_s == 30.0
        assert settings.max_retries == 3
        assert settings.model == "qwen2.5-7b-instruct"


class TestEnvExampleHygiene:
    """​.env.example 只允许占位值：长度与前缀断言，杜绝真实凭据样式。"""

    def test_file_exists(self):
        assert ENV_EXAMPLE.exists(), "缺少 .env.example 凭据占位模板"

    def test_all_values_are_placeholders(self):
        text = ENV_EXAMPLE.read_text(encoding="utf-8")
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            assert "=" in line, f".env.example 行不是 KEY=VALUE 形式：{line!r}"
            key, _, value = line.partition("=")
            value = value.strip()
            key = key.strip()
            if key in ("MODEL_TIMEOUT_S", "MODEL_MAX_RETRIES"):
                # 数值型配置允许直接给占位数字，但必须是小整数
                assert value.isdigit() and len(value) <= 3, f"{key} 占位值非法：{value!r}"
            else:
                # 其余一律尖括号占位，且不得出现长随机串（真实凭据样式）
                assert value.startswith("<") and value.endswith(">"), (
                    f"{key} 的值不是 <占位> 形式：{value!r}"
                )
                inner = value[1:-1]
                assert len(inner) <= 64, f"{key} 占位值过长，疑似真实凭据：{value!r}"

    def test_covers_all_credential_vars(self):
        text = ENV_EXAMPLE.read_text(encoding="utf-8")
        for name in (*cfg.CREDENTIAL_VARS, *cfg.MODEL_VARS):
            assert f"{name}=" in text or f"{name} =" in text, f".env.example 缺少 {name}"


class TestConfigToml:
    def test_project_config_toml_has_no_secret_keys(self):
        # 项目自带 config.toml 必须通过密钥扫描
        app_cfg = cfg.load_app_config(CONFIG_TOML)
        assert app_cfg.thresholds.min_history_periods == 6
        assert app_cfg.thresholds.missing_rate_max == 0.30
        assert app_cfg.schedule.monthly_closing_day == 25
        assert app_cfg.integration.meter_view == "v_energy_meter_reading"

    def test_secret_key_in_toml_raises(self, tmp_path):
        bad = tmp_path / "bad.toml"
        bad.write_text(
            '[integration]\nitsm_token = "should-not-be-here"\n', encoding="utf-8"
        )
        with pytest.raises(cfg.ConfigError) as exc_info:
            cfg.load_app_config(bad)
        assert "凭据" in str(exc_info.value) or "token" in str(exc_info.value).lower()

    def test_missing_toml_uses_defaults(self, tmp_path):
        app_cfg = cfg.load_app_config(tmp_path / "absent.toml")
        assert app_cfg.paths.db_name == "energy_detect.sqlite3"


class TestPaths:
    def test_user_data_dir_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ENERGY_DETECT_DATA_DIR", str(tmp_path / "data"))
        assert cfg.user_data_dir() == tmp_path / "data"

    def test_resolve_db_path_uses_data_dir(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ENERGY_DETECT_DATA_DIR", str(tmp_path / "data"))
        db = cfg.resolve_db_path()
        assert db == tmp_path / "data" / "energy_detect.sqlite3"

    def test_resolve_db_path_explicit_override(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ENERGY_DETECT_DB_PATH", str(tmp_path / "custom.sqlite3"))
        assert cfg.resolve_db_path() == tmp_path / "custom.sqlite3"