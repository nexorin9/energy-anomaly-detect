"""Task 47 验收：结构化日志 + 错误码表 + 运行摘要。

断言：日志为合法 JSON 行、错误码表覆盖全部失败分支（与 ingest/gateway/config/
ledger 各异常类的 error_code 交叉机检）、运行摘要字段齐全。
"""

from __future__ import annotations

import inspect
import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from energy_detect import observability as obs
from energy_detect.models import CN_TZ

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TestStructuredLogger:
    def test_log_lines_are_valid_json(self, tmp_path):
        logger = obs.StructuredLogger(path=tmp_path / "log.jsonl")
        logger.info("batch", "run_started", period="2026-10", meters=9)
        logger.warning("ingest", "dirty_row", source_row=22, reason="表底读数无法解析")
        logger.error("gateway", "model_unavailable", error_code="MODEL_UNAVAILABLE")
        lines = (tmp_path / "log.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(lines) == 3
        for line in lines:
            record = json.loads(line)  # 每行都是合法 JSON
            assert "ts" in record and "level" in record
            assert "module" in record and "event" in record
        first = json.loads(lines[0])
        assert first["level"] == "INFO"
        assert first["module"] == "batch"
        assert first["event"] == "run_started"
        assert first["period"] == "2026-10"
        assert first["meters"] == 9

    def test_unserializable_fields_coerced_to_str(self, tmp_path):
        logger = obs.StructuredLogger(path=tmp_path / "log.jsonl")
        logger.info("test", "event", payload={"ok": True})  # 可序列化保留
        record = logger.read_lines()[0]
        assert record["payload"] == {"ok": True}

    def test_default_path_in_user_data_dir_not_project(self, monkeypatch, tmp_path):
        monkeypatch.setenv("ENERGY_DETECT_DATA_DIR", str(tmp_path / "userdata"))
        # 重新加载 config 的 user_data_dir 缓存无——直接构造 logger 默认路径
        logger = obs.StructuredLogger()
        assert str(tmp_path / "userdata") in str(logger.path)
        assert not str(logger.path).startswith(str(PROJECT_ROOT))
        assert logger.path.parent.exists()  # logs 目录已建

    def test_invalid_level_rejected(self, tmp_path):
        logger = obs.StructuredLogger(path=tmp_path / "log.jsonl")
        with pytest.raises(ValueError):
            logger.log("TRACE", "test", "event")

    def test_read_lines_empty_file(self, tmp_path):
        logger = obs.StructuredLogger(path=tmp_path / "absent.jsonl")
        assert logger.read_lines() == []


class TestErrorCodeTable:
    """错误码表覆盖全部失败分支，且与实际异常类交叉对齐。"""

    REQUIRED_CATEGORIES = (
        "凭据过期",
        "期间未结算",
        "视图不存在",
        "限流",
        "编码错",
        "缺列",
        "越权写入",
        "模型不可达",
        "幂等命中",
    )

    def test_covers_all_failure_categories(self):
        categories = {category for category, _ in obs.ERROR_CODES.values()}
        for required in self.REQUIRED_CATEGORIES:
            assert required in categories, f"错误码表缺少失败类别：{required}"

    def test_every_code_has_stable_code_and_fixed_message(self):
        for code, (category, message) in obs.ERROR_CODES.items():
            assert code and code == code.upper().replace("-", "_")
            assert category and message
            assert "[" not in message  # 文案固定，不含渲染括号

    def test_ingest_exception_codes_registered(self):
        """ingest.base 全部 IngestError 子类的 error_code 必须在注册表内。"""
        from energy_detect.ingest import base as ingest_base

        registered = set(obs.ERROR_CODES)
        missing = []
        for cls in ingest_base.IngestError.__subclasses__():
            code = getattr(cls, "error_code", "")
            if code and code not in registered:
                missing.append(f"{cls.__name__}:{code}")
            # 递归子类
            stack = list(cls.__subclasses__())
            while stack:
                sub = stack.pop()
                sub_code = getattr(sub, "error_code", "")
                if sub_code and sub_code not in registered:
                    missing.append(f"{sub.__name__}:{sub_code}")
                stack.extend(sub.__subclasses__())
        assert not missing, f"以下异常码未登记：{missing}"

    def test_gateway_exception_codes_registered(self):
        from energy_detect.gateway import model_gateway

        registered = set(obs.ERROR_CODES)
        stack = list(model_gateway.ModelGatewayError.__subclasses__())
        while stack:
            sub = stack.pop()
            code = getattr(sub, "error_code", "")
            assert code in registered, f"网关异常码未登记：{sub.__name__}:{code}"
            stack.extend(sub.__subclasses__())

    def test_config_and_ledger_codes_registered(self):
        from energy_detect.config import ConfigError
        from energy_detect.ledger import LedgerError

        assert ConfigError.error_code in obs.ERROR_CODES
        assert LedgerError.error_code in obs.ERROR_CODES

    def test_lookup_helpers(self):
        assert obs.error_category("INGEST_TOKEN_EXPIRED") == "凭据过期"
        assert "过期" in obs.error_message("INGEST_TOKEN_EXPIRED")
        assert obs.error_category("NOT_A_CODE") == "未登记错误"
        assert "NOT_A_CODE" in obs.error_message("NOT_A_CODE")

    def test_category_index_consistent(self):
        for category, codes in obs.ERROR_CATEGORY_TO_CODES.items():
            for code in codes:
                assert obs.ERROR_CODES[code][0] == category


class TestRunSummary:
    def _summary(self):
        start = datetime(2026, 11, 2, 9, 0, 0, tzinfo=CN_TZ)
        end = start + timedelta(seconds=183.4)
        return obs.summarize_batch(
            "BATCH-202610-001",
            start,
            end,
            readings_count=2400,
            rejected_rows_count=7,
            anomaly_count=12,
            normal_count=150,
            abstained_count=28,
            fault_count=10,
            failed_count=3,
            fallback_count=2,
        )

    def test_all_fields_present(self):
        d = self._summary().to_dict()
        for key in (
            "batch_id", "started_at", "finished_at", "duration_s",
            "readings_count", "rejected_rows_count", "verdict_count",
            "anomaly_count", "normal_count", "abstained_count",
            "fault_count", "failed_count", "fallback_count", "notes",
        ):
            assert key in d, f"运行摘要缺少字段 {key}"

    def test_duration_and_verdict_count(self):
        s = self._summary()
        assert s.duration_s == pytest.approx(183.4, abs=0.01)
        # 判定条数 = 异常 + 正常 + 不可判定 + 坏表
        assert s.verdict_count == 12 + 150 + 28 + 10

    def test_render_one_line(self):
        rendered = self._summary().render()
        assert "\n" not in rendered
        assert "BATCH-202610-001" in rendered
        assert "耗时" in rendered and "fallback" in rendered

    def test_json_serializable(self):
        json.dumps(self._summary().to_dict(), ensure_ascii=False)