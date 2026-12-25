"""Task 8 + Task 24 验收：受限候选集选型 / 越界即拒 / 优先级轴 / 禁用清单。

对照纪律（plan.md 风险预案：pyod 院内离线不可安装 → 自建最小 KB，但
选型/越界即拒/解释三件套的行为契约照旧，用对照测试守住）：

- 越界即拒：fake llm_client 选到候选集外检测器（如 'lstm_ad'）→
  plan_detection 回落规则路由（source='rule-fallback' + RuntimeWarning）；
  llm_strict=True（或 ENERGY_DETECT_LLM_STRICT=1）→ 重抛 RoutingParseError；
  绝不静默扩候选集（照源 ad_engine.py:585 _plan_via_llm + :599-611）。
- 优先级轴：三档各自产出确定计划（同一画像两次运行相等）；
  few_false_positive top_k=2、另两档 3；排序依据不同档不同 → 主检测器随档变化。
- 禁用清单：命中项不出现在候选/计划；exclude_reasons 记原因；空清单行为不变。
- torch 纪律：time_series_od 默认不进候选；显式开关才进且 torch_enabled 留痕；
  disabled_in_hospital 条目永不出现在 shipped 候选。
- 计划自审：audit_plan 正常计划问题列表空；越界/禁用/缺条目计划报错非空。
- 模态严格过滤：data_type='tabular' 时 time_series-only 检测器被过滤
  （照源 ad_engine.py:346 get_kb_for_routing 的 data_type_strict=True 语义）。
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from energy_detect import config as cfg
from energy_detect.engine.kb import (
    MISSING_RANK_SENTINEL,
    KnowledgeBase,
    eval_condition,
    evaluate_rules,
    load_kb,
    rule_matches,
)
from energy_detect.engine.planning import (
    EXCLUDE_REASON_HOSPITAL_LIST,
    RoutingParseError,
    DetectionPlan,
    audit_plan,
    build_routing_prompt,
    default_priority_from_config,
    hospital_exclude_list,
    parse_routing_response,
    plan_detection,
)
from energy_detect.engine.profile import profile_meter
from energy_detect.models import CN_TZ, MeterReading

PROJECT_ROOT = Path(__file__).resolve().parents[1]
KB_PATH = PROJECT_ROOT / "src" / "energy_detect" / "engine" / "kb_data.json"
CONFIG_TOML = PROJECT_ROOT / "config.toml"

#: 院内裁剪后的 shipped time_series 候选（Task 8 step 4 主判定集合）
SHIPPED_TS = {"kshape", "matrix_profile", "spectral_residual", "iforest", "ecod"}
#: 需 torch 的深度检测器（院内禁用清单条目，永不应进候选）
DISABLED_DEEPS = {"lstm_ad", "anomaly_transformer", "sand"}


@pytest.fixture(scope="module")
def kb() -> KnowledgeBase:
    return load_kb()


def _ts_profile(meter_id: str = "E-M-201") -> dict:
    """time_series 模态画像（MeterProfile.to_dict 形状）。"""
    return {
        "meter_id": meter_id,
        "data_type": "time_series",
        "profile_source": "explicit",
        "n_samples": 10,
        "n_features": 1,
        "missing_rate": 0.0,
        "insufficient": False,
        "granularity": "monthly",
        "seasonality": "weak",
        "available_history_periods": 9,
        "energy_type": "electric",
        "unit": "kWh",
    }


def _tabular_profile() -> dict:
    p = _ts_profile()
    p["data_type"] = "tabular"
    return p


def _fake_llm(choices: list[str], justifications: list[str] | None = None):
    """(prompt: str) -> str 形状的假模型客户端（ModelGateway.complete 同形）。"""

    def client(prompt: str) -> str:
        return json.dumps(
            {
                "detector_choices": choices,
                "justifications": justifications or ["理由"] * len(choices),
            },
            ensure_ascii=False,
        )

    return client


def _names_in_plan(plan: DetectionPlan) -> list[str]:
    return [plan.detector_name] + [str(a["detector_name"]) for a in plan.alternatives]


# --------------------------------------------------------------------------
# KB 加载与查询
# --------------------------------------------------------------------------


class TestKBLoadAndQuery:
    def test_load_default_kb_data_json(self, kb):
        assert kb.version == 1
        assert kb.path == KB_PATH
        names = {d["name"] for d in kb.detectors}
        assert SHIPPED_TS | {"time_series_od"} | DISABLED_DEEPS <= names

    def test_load_missing_file_raises(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_kb(tmp_path / "no_such_kb.json")

    def test_load_invalid_json_raises(self, tmp_path):
        bad = tmp_path / "bad.json"
        bad.write_text("{not json", encoding="utf-8")
        with pytest.raises(ValueError):
            load_kb(bad)

    def test_load_bad_version_or_status_raises(self, tmp_path):
        p = tmp_path / "kb.json"
        p.write_text(
            json.dumps({"version": 2, "detectors": [], "priority_axes": {}}),
            encoding="utf-8",
        )
        with pytest.raises(ValueError):
            load_kb(p)

    def test_get_algorithm_case_sensitive(self, kb):
        assert kb.get_algorithm("iforest") is not None
        assert kb.get_algorithm("IForest") is None  # 大小写敏感（源 make_plan 纪律）
        assert kb.get_algorithm("not_exist") is None

    def test_list_detectors_shipped_filters_disabled(self, kb):
        shipped = kb.list_detectors(status="shipped")
        shipped_names = {d["name"] for d in shipped}
        assert shipped_names == SHIPPED_TS
        # disabled_in_hospital / unavailable_no_torch 都不在 shipped 集
        assert not (shipped_names & DISABLED_DEEPS)
        assert "time_series_od" not in shipped_names

    def test_list_detectors_by_data_type(self, kb):
        ts = {d["name"] for d in kb.list_detectors(data_type="time_series")}
        tab = {d["name"] for d in kb.list_detectors(data_type="tabular")}
        assert SHIPPED_TS <= ts
        assert tab == {"iforest", "ecod"}  # 只有通用兜底支持 tabular

    def test_priority_axes_contract(self, kb):
        assert set(kb.priority_axes) == {
            "few_false_positive",
            "few_false_negative",
            "balanced",
        }
        assert kb.priority_axes["few_false_positive"]["top_k"] == 2
        assert kb.priority_axes["few_false_positive"]["sort_key"] == "precision_rank"
        assert kb.priority_axes["few_false_negative"]["top_k"] == 3
        assert kb.priority_axes["few_false_negative"]["sort_key"] == "recall_rank"
        assert kb.priority_axes["balanced"]["top_k"] == 3
        assert kb.priority_axes["balanced"]["sort_key"] == "TSB_AD_overall"

    def test_every_entry_has_contract_fields(self, kb):
        required = {
            "name",
            "category",
            "data_types",
            "status",
            "requires_torch",
            "accepts_random_state",
            "default_contamination",
            "benchmark_rank",
        }
        for entry in kb.detectors:
            assert required <= set(entry), f"{entry.get('name')} 缺契约字段"


# --------------------------------------------------------------------------
# get_kb_for_routing（源 :346 语义：模态严格过滤 + 硬排除 + 基准排序）
# --------------------------------------------------------------------------


class TestGetKbForRouting:
    def test_time_series_sorted_by_tsb_rank(self, kb):
        snap = kb.get_kb_for_routing(_ts_profile(), top_k=3)
        names = [d["name"] for d in snap["available_detectors"]]
        # TSB_AD_overall 质量分降序：matrix_profile .78 > kshape .72 > iforest .70
        # > spectral_residual .65 > ecod .60；time_series_od 默认被 torch 纪律挡掉
        assert names == [
            "matrix_profile",
            "kshape",
            "iforest",
            "spectral_residual",
            "ecod",
        ]
        assert snap["top_k_requested"] == 3
        assert snap["n_available"] == 5
        assert snap["task_profile"]["data_type"] == "time_series"

    def test_data_type_strict_filters_tabular_only(self, kb):
        snap = kb.get_kb_for_routing(_tabular_profile())
        names = {d["name"] for d in snap["available_detectors"]}
        # time_series-only 检测器（kshape/matrix_profile/spectral_residual）被过滤
        assert names == {"iforest", "ecod"}
        for d in snap["available_detectors"]:
            assert d["modality_match"] is True

    def test_data_type_strict_false_keeps_all_modalities(self, kb):
        snap = kb.get_kb_for_routing(
            _tabular_profile(), constraints={"data_type_strict": False}
        )
        names = {d["name"] for d in snap["available_detectors"]}
        assert SHIPPED_TS <= names  # time_series-only 也进来（显式关掉严格过滤）

    def test_exclude_detectors_hard_filter(self, kb):
        snap = kb.get_kb_for_routing(
            _ts_profile(), constraints={"exclude_detectors": ["kshape", "ecod"]}
        )
        names = [d["name"] for d in snap["available_detectors"]]
        assert "kshape" not in names
        assert "ecod" not in names
        assert names[0] == "matrix_profile"

    def test_torch_switch_controls_unavailable_no_torch(self, kb):
        off = kb.get_kb_for_routing(_ts_profile())
        assert "time_series_od" not in {d["name"] for d in off["available_detectors"]}
        on = kb.get_kb_for_routing(_ts_profile(), allow_torch_detectors=True)
        names = [d["name"] for d in on["available_detectors"]]
        # TSB 0.80 最高 → 显式启用后排第一
        assert names[0] == "time_series_od"
        assert "time_series_od" in names

    def test_disabled_in_hospital_never_available(self, kb):
        snap = kb.get_kb_for_routing(_ts_profile(), allow_torch_detectors=True)
        names = {d["name"] for d in snap["available_detectors"]}
        assert not (names & DISABLED_DEEPS)

    def test_missing_rank_key_sorts_last_with_sentinel(self):
        mini = KnowledgeBase(
            {
                "version": 1,
                "detectors": [
                    {
                        "name": "no_rank",
                        "category": "statistical",
                        "data_types": ["time_series"],
                        "status": "shipped",
                    },
                    {
                        "name": "with_rank",
                        "category": "statistical",
                        "data_types": ["time_series"],
                        "status": "shipped",
                        "benchmark_rank": {"TSB_AD_overall": 0.5},
                    },
                ],
                "priority_axes": {
                    "balanced": {"top_k": 2, "sort_key": "TSB_AD_overall"}
                },
                "routing_rules": [],
            }
        )
        snap = mini.get_kb_for_routing({"data_type": "time_series"})
        names = [d["name"] for d in snap["available_detectors"]]
        # 缺排序键 → 999 哨兵排最后（照源 :438-444、:463）
        assert names == ["with_rank", "no_rank"]
        no_rank = snap["available_detectors"][1]
        assert no_rank["resolved_rank"] is None
        assert no_rank["resolved_rank_key"] is None
        assert MISSING_RANK_SENTINEL == 999.0

    def test_profile_must_be_dict(self, kb):
        with pytest.raises(ValueError):
            kb.get_kb_for_routing(["not", "a", "dict"])  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 规则引擎（源 _kb_router.py 语义）
# --------------------------------------------------------------------------


class TestRuleEngine:
    def test_conditions_are_and(self, kb):
        rule = {
            "conditions": [
                {"field": "data_type", "op": "eq", "value": "time_series"},
                {"field": "priority", "op": "eq", "value": "balanced"},
            ]
        }
        assert rule_matches(rule, _ts_profile(), "balanced") is True
        assert rule_matches(rule, _ts_profile(), "few_false_positive") is False
        assert rule_matches(rule, _tabular_profile(), "balanced") is False

    def test_missing_profile_field_fails_match(self, kb):
        rule = {"conditions": [{"field": "seasonality", "op": "eq", "value": "strong"}]}
        assert rule_matches(rule, {"data_type": "time_series"}, "balanced") is False

    def test_evaluate_rules_desc_confidence_and_dedup(self, kb):
        recs = evaluate_rules(_ts_profile(), "balanced", kb)
        confs = [r["confidence"] for r in recs]
        assert confs == sorted(confs, reverse=True)
        names = [r["detector"] for r in recs]
        assert len(names) == len(set(names))  # 同检测器只留最高 confidence
        assert recs[0]["_reason"] == "时序模态默认序"
        assert recs[0]["_evidence"] == ["kb_default"]

    def test_evaluate_rules_priority_specific(self, kb):
        recs = evaluate_rules(_ts_profile(), "few_false_positive", kb)
        by_name = {r["detector"]: r for r in recs}
        # FP 档：kshape 取 FP 规则的 0.85（高于默认规则的 0.70）
        assert by_name["kshape"]["confidence"] == pytest.approx(0.85)
        assert by_name["kshape"]["_reason"] == "少误报档：精确率优先（巡检班场景）"

    def test_evaluate_rules_no_match_returns_empty(self, kb):
        assert evaluate_rules(_tabular_profile(), "balanced", kb) == []

    def test_eval_condition_operators(self):
        assert eval_condition(5, "eq", 5) is True
        assert eval_condition(4, "lt", 5) is True
        assert eval_condition(5, "lte", 5) is True
        assert eval_condition(6, "gt", 5) is True
        assert eval_condition(5, "gte", 5) is True
        assert eval_condition("time_series", "in", ["time_series", "tabular"]) is True
        assert eval_condition(1, "unknown_op", 1) is False  # 未知算子 → False


# --------------------------------------------------------------------------
# 规则路由主路径（Task 8 step 1/4 + Task 24 优先级轴）
# --------------------------------------------------------------------------


class TestPlanDetectionRulePath:
    def test_balanced_default(self, kb):
        plan = plan_detection(_ts_profile(), kb=kb)
        assert plan.detector_name == "matrix_profile"  # TSB 0.78 最高
        assert plan.contamination == pytest.approx(0.10)  # KB default_contamination
        assert plan.source == "priority-axis"
        assert plan.routing_mode == "rule"
        assert plan.priority == "balanced"
        assert [a["detector_name"] for a in plan.alternatives] == ["kshape", "iforest"]
        assert len(_names_in_plan(plan)) == 3  # top_k=3

    def test_three_axes_give_different_primaries(self, kb):
        primaries = {}
        for priority in ("balanced", "few_false_positive", "few_false_negative"):
            primaries[priority] = plan_detection(_ts_profile(), priority, kb=kb).detector_name
        # 均衡→matrix_profile（TSB）/ 少误报→kshape（precision）/ 少漏报→ecod（recall）
        assert primaries == {
            "balanced": "matrix_profile",
            "few_false_positive": "kshape",
            "few_false_negative": "ecod",
        }

    def test_axis_top_k(self, kb):
        p_fp = plan_detection(_ts_profile(), "few_false_positive", kb=kb)
        p_fn = plan_detection(_ts_profile(), "few_false_negative", kb=kb)
        p_bal = plan_detection(_ts_profile(), "balanced", kb=kb)
        assert len(_names_in_plan(p_fp)) == 2  # 少误报档 top_k=2
        assert len(_names_in_plan(p_fn)) == 3
        assert len(_names_in_plan(p_bal)) == 3

    def test_top_k_override(self, kb):
        plan = plan_detection(_ts_profile(), "balanced", top_k=1, kb=kb)
        assert len(_names_in_plan(plan)) == 1
        assert plan.alternatives == ()

    def test_determinism_same_profile_twice(self, kb):
        for priority in ("balanced", "few_false_positive", "few_false_negative"):
            first = plan_detection(_ts_profile(), priority, kb=kb)
            second = plan_detection(_ts_profile(), priority, kb=kb)
            assert first == second, f"{priority} 档两次运行不一致"

    def test_unknown_priority_raises(self, kb):
        with pytest.raises(ValueError, match="未知优先级档"):
            plan_detection(_ts_profile(), "speed", kb=kb)

    def test_tabular_pool_fallback_kb_default(self, kb):
        # tabular 画像无路由规则命中 → 回落 KB 默认序（源 :291-319 兜底语义）
        plan = plan_detection(_tabular_profile(), kb=kb)
        assert plan.source == "kb_default"
        assert plan.routing_mode == "rule"
        assert plan.detector_name == "iforest"  # ADBench 0.68 > ecod 0.62
        assert [a["detector_name"] for a in plan.alternatives] == ["ecod"]

    def test_modality_strict_filters_in_plan(self, kb):
        # data_type_strict=True（默认）：time_series-only 检测器不进 tabular 计划
        plan = plan_detection(_tabular_profile(), kb=kb)
        assert not (set(_names_in_plan(plan)) & {"kshape", "matrix_profile", "spectral_residual"})
        snap = kb.get_kb_for_routing(_tabular_profile())
        assert {d["name"] for d in snap["available_detectors"]} == {"iforest", "ecod"}

    def test_shape_preference_reorders(self, kb):
        # id 29 形态输入：spike → SHAPE_DETECTOR_PREFERENCE ('ecod','iforest') 排前
        plan = plan_detection(_ts_profile(), "balanced", observed_shape="spike", kb=kb)
        assert plan.detector_name == "ecod"
        assert plan.observed_shape == "spike"
        assert [a["detector_name"] for a in plan.alternatives] == ["iforest", "matrix_profile"]

    def test_shape_none_keeps_axis_order(self, kb):
        plan = plan_detection(_ts_profile(), "balanced", observed_shape="none", kb=kb)
        assert plan.detector_name == "matrix_profile"

    def test_unknown_shape_string_is_tolerated(self, kb):
        plan = plan_detection(_ts_profile(), "balanced", observed_shape="banana", kb=kb)
        assert plan.detector_name == "matrix_profile"

    def test_every_plan_detector_exists_in_kb(self, kb):
        for priority in ("balanced", "few_false_positive", "few_false_negative"):
            plan = plan_detection(_ts_profile(), priority, kb=kb)
            assert kb.get_algorithm(plan.detector_name) is not None
            for alt in plan.alternatives:
                assert kb.get_algorithm(str(alt["detector_name"])) is not None

    def test_meter_profile_object_accepted(self, kb):
        # id 22 画像对象（MeterProfile.to_dict 路径）直接喂选型
        readings = [
            MeterReading(
                meter_id="E-M-201",
                building_code="门诊楼",
                dept_code="KF-01",
                energy_type="electric",
                unit="kWh",
                read_ts=datetime(2026, 1, 28, 8, 0, tzinfo=CN_TZ) + timedelta(days=30 * i),
                cum_value=50000.0 + 5000.0 * (i + 1),
                period_value=5000.0 + (i % 3) * 40,
                source_row=101 + i,
            )
            for i in range(10)
        ]
        profile = profile_meter(readings)
        assert profile.data_type == "time_series"
        plan = plan_detection(profile, kb=kb)
        assert plan.detector_name == "matrix_profile"
        # dict 形态与对象形态产出一致
        assert plan == plan_detection(profile.to_dict(), kb=kb)

    def test_invalid_profile_type_raises(self, kb):
        with pytest.raises(ValueError):
            plan_detection(["not", "a", "profile"], kb=kb)  # type: ignore[arg-type]


# --------------------------------------------------------------------------
# 院内禁用清单（Task 24 step 2/4）
# --------------------------------------------------------------------------


class TestHospitalExcludeList:
    def test_excluded_hits_removed_and_traced(self, kb):
        plan = plan_detection(
            _ts_profile(),
            "balanced",
            constraints={"exclude_detectors": ["kshape"]},
            kb=kb,
        )
        assert "kshape" not in _names_in_plan(plan)
        assert plan.excluded == ("kshape",)
        assert plan.exclude_reasons == {"kshape": EXCLUDE_REASON_HOSPITAL_LIST}
        # 剔除后顶替：matrix_profile 仍第一，备选顺延
        assert plan.detector_name == "matrix_profile"
        assert [a["detector_name"] for a in plan.alternatives] == ["iforest", "spectral_residual"]

    def test_empty_candidate_set_raises_naming_excluded(self, kb):
        all_five = sorted(SHIPPED_TS)
        with pytest.raises(ValueError) as exc_info:
            plan_detection(
                _ts_profile(),
                "balanced",
                constraints={"exclude_detectors": all_five},
                kb=kb,
            )
        message = str(exc_info.value)
        assert "受限候选集为空" in message
        for name in all_five:
            assert name in message, f"报错未点名被排除项 {name}"

    def test_empty_list_behavior_unchanged(self, kb):
        # exclude=[] 与不传 exclude 的候选集/计划完全相同（不因空配置改变行为）
        plan_explicit = plan_detection(
            _ts_profile(), "balanced", constraints={"exclude_detectors": []}, kb=kb
        )
        plan_absent = plan_detection(_ts_profile(), "balanced", kb=kb)
        assert plan_explicit == plan_absent
        snap_explicit = kb.get_kb_for_routing(
            _ts_profile(), constraints={"exclude_detectors": []}
        )
        snap_absent = kb.get_kb_for_routing(_ts_profile())
        assert [d["name"] for d in snap_explicit["available_detectors"]] == [
            d["name"] for d in snap_absent["available_detectors"]
        ]

    def test_constraints_override_config(self, kb, monkeypatch):
        # constraints 给了 exclude_detectors → 不再读 config.toml [priority]
        def _boom():
            raise AssertionError("constraints 已提供时不应读 config")

        monkeypatch.setattr(
            "energy_detect.engine.planning.load_app_config", _boom
        )
        plan = plan_detection(
            _ts_profile(),
            "balanced",
            constraints={"exclude_detectors": ["ecod"]},
            kb=kb,
        )
        assert "ecod" not in _names_in_plan(plan)
        assert plan.excluded == ("ecod",)

    def test_exclude_unknown_name_does_not_break(self, kb):
        # 排除清单里的非候选名（如禁用深度检测器）不影响候选集
        plan = plan_detection(
            _ts_profile(),
            "balanced",
            constraints={"exclude_detectors": ["lstm_ad"]},
            kb=kb,
        )
        assert plan.detector_name == "matrix_profile"
        assert plan.excluded == ()  # 不在合格全集里 → 无剔除留痕

    def test_config_priority_section_read(self):
        app_cfg = cfg.load_app_config(CONFIG_TOML)
        assert app_cfg.priority.axis == "balanced"
        assert app_cfg.priority.exclude_detectors == []
        assert default_priority_from_config() == "balanced"
        assert hospital_exclude_list() == []

    def test_config_priority_parsed_from_tmp(self, tmp_path):
        toml = tmp_path / "c.toml"
        toml.write_text(
            '[priority]\naxis = "few_false_positive"\n'
            'exclude_detectors = ["kshape", "ecod"]\n',
            encoding="utf-8",
        )
        app_cfg = cfg.load_app_config(toml)
        assert app_cfg.priority.axis == "few_false_positive"
        assert app_cfg.priority.exclude_detectors == ["kshape", "ecod"]

    def test_config_missing_priority_section_defaults(self, tmp_path):
        toml = tmp_path / "c2.toml"
        toml.write_text('[paths]\ndb_name = "x.sqlite3"\n', encoding="utf-8")
        app_cfg = cfg.load_app_config(toml)
        assert app_cfg.priority.axis == "balanced"
        assert app_cfg.priority.exclude_detectors == []


# --------------------------------------------------------------------------
# 越界即拒 + LLM 路由（Task 8 step 2，源 :255-273 / :585 / :599-611）
# --------------------------------------------------------------------------


class TestLlmRoutingAndRejectOutOfBound:
    def test_llm_in_candidate_set_succeeds(self, kb):
        plan = plan_detection(
            _ts_profile(),
            "balanced",
            llm_client=_fake_llm(["iforest", "ecod"], ["通用兜底", "尖峰召回好"]),
            kb=kb,
        )
        assert plan.source == "llm"
        assert plan.routing_mode == "llm"
        assert plan.detector_name == "iforest"
        assert plan.contamination == pytest.approx(0.10)
        assert [a["detector_name"] for a in plan.alternatives] == ["ecod"]
        assert plan.reason == "通用兜底"
        assert "llm_routing" in plan.evidence
        assert plan.confidence == pytest.approx(0.7)

    def test_llm_out_of_bound_falls_back_with_warning(self, kb):
        # 候选集外检测器名（院内禁用条目 'lstm_ad'）→ 拒绝并回落规则路由
        with pytest.warns(RuntimeWarning, match="falling back to rule routing"):
            plan = plan_detection(
                _ts_profile(),
                "balanced",
                llm_client=_fake_llm(["lstm_ad"]),
                kb=kb,
            )
        assert plan.source == "rule-fallback"
        assert plan.routing_mode == "rule-fallback"
        assert plan.detector_name == "matrix_profile"  # 回落 = KB 默认序
        assert any("llm_routing_failed" in e for e in plan.evidence)
        # 不推进状态：LLM 的越界选择没有进入计划
        assert "lstm_ad" not in _names_in_plan(plan)

    def test_llm_out_of_bound_strict_reraises(self, kb):
        with pytest.raises(RoutingParseError):
            plan_detection(
                _ts_profile(),
                "balanced",
                llm_client=_fake_llm(["lstm_ad"]),
                llm_strict=True,
                kb=kb,
            )

    def test_llm_strict_env_var_reraises(self, kb, monkeypatch):
        monkeypatch.setenv("ENERGY_DETECT_LLM_STRICT", "1")
        with pytest.raises(RoutingParseError):
            plan_detection(
                _ts_profile(),
                "balanced",
                llm_client=_fake_llm(["lstm_ad"]),
                kb=kb,  # llm_strict=None → 读环境变量
            )

    def test_llm_env_strict_not_one_falls_back(self, kb, monkeypatch):
        monkeypatch.setenv("ENERGY_DETECT_LLM_STRICT", "0")
        with pytest.warns(RuntimeWarning):
            plan = plan_detection(
                _ts_profile(),
                "balanced",
                llm_client=_fake_llm(["lstm_ad"]),
                kb=kb,
            )
        assert plan.source == "rule-fallback"

    def test_llm_explicit_strict_false_overrides_env(self, kb, monkeypatch):
        monkeypatch.setenv("ENERGY_DETECT_LLM_STRICT", "1")
        with pytest.warns(RuntimeWarning):
            plan = plan_detection(
                _ts_profile(),
                "balanced",
                llm_client=_fake_llm(["lstm_ad"]),
                llm_strict=False,  # 显式形参优先于环境变量（照源 :242-246）
                kb=kb,
            )
        assert plan.source == "rule-fallback"

    def test_llm_selecting_excluded_detector_rejected(self, kb):
        # 源 :599-611 的两层校验：parse 只查全局 KB，受限上下文查排除清单。
        # matrix_profile 在 KB 里是 shipped（parse 过），但被 exclude 挡在
        # 受限上下文外 → allowed 校验拒绝 → 回落。
        with pytest.warns(RuntimeWarning):
            plan = plan_detection(
                _ts_profile(),
                "balanced",
                constraints={"exclude_detectors": ["matrix_profile"]},
                llm_client=_fake_llm(["matrix_profile"]),
                kb=kb,
            )
        assert plan.source == "rule-fallback"
        assert plan.detector_name != "matrix_profile"

    def test_llm_selecting_wrong_modality_rejected(self, kb):
        # tabular 画像下 kshape（time_series-only）越出受限上下文 → 拒绝回落
        with pytest.warns(RuntimeWarning):
            plan = plan_detection(
                _tabular_profile(),
                "balanced",
                llm_client=_fake_llm(["kshape", "iforest"]),
                kb=kb,
            )
        assert plan.source == "rule-fallback"
        assert "kshape" not in _names_in_plan(plan)

    def test_llm_gateway_exception_falls_back(self, kb):
        def broken_client(prompt: str) -> str:
            raise RuntimeError("模型网关 500")

        with pytest.warns(RuntimeWarning, match="RuntimeError"):
            plan = plan_detection(
                _ts_profile(), "balanced", llm_client=broken_client, kb=kb
            )
        assert plan.source == "rule-fallback"
        assert any("llm_routing_failed:RuntimeError" in e for e in plan.evidence)

    def test_llm_malformed_json_raises_parse_error(self, kb):
        with pytest.raises(RoutingParseError):
            plan_detection(
                _ts_profile(),
                "balanced",
                llm_client=lambda prompt: "这不是 JSON",
                llm_strict=True,
                kb=kb,
            )

    def test_llm_empty_choices_rejected(self, kb):
        with pytest.raises(RoutingParseError):
            plan_detection(
                _ts_profile(),
                "balanced",
                llm_client=lambda prompt: json.dumps(
                    {"detector_choices": [], "justifications": []}
                ),
                llm_strict=True,
                kb=kb,
            )

    def test_parse_routing_response_truncates_and_dedups(self, kb):
        response = json.dumps(
            {
                "detector_choices": ["iforest", "ecod", "iforest", "kshape"],
                "justifications": ["a", "b", "c", "d"],
            }
        )
        names, justs = parse_routing_response(response, kb, top_k=3)
        assert names == ["iforest", "ecod", "kshape"]  # 去重保序 + 截断 top_k
        assert justs == ["a", "b", "c"]

    def test_parse_routing_response_unknown_name(self, kb):
        with pytest.raises(RoutingParseError, match="不存在"):
            parse_routing_response(
                json.dumps({"detector_choices": ["not_exist"]}), kb, top_k=3
            )

    def test_parse_routing_response_disabled_name(self, kb):
        with pytest.raises(RoutingParseError, match="禁用"):
            parse_routing_response(
                json.dumps({"detector_choices": ["lstm_ad"]}), kb, top_k=3
            )

    def test_parse_routing_response_bare_array_tolerated(self, kb):
        names, justs = parse_routing_response(json.dumps(["ecod", "iforest"]), kb, 3)
        assert names == ["ecod", "iforest"]
        assert justs == ["", ""]

    def test_build_routing_prompt_deterministic_and_constrained(self, kb):
        snap = kb.get_kb_for_routing(_ts_profile(), top_k=3)
        p1 = build_routing_prompt(snap, top_k=3)
        p2 = build_routing_prompt(snap, top_k=3)
        assert p1 == p2  # 确定性渲染（审计可复跑）
        for name in SHIPPED_TS:
            assert name in p1
        assert "time_series_od" not in p1  # 默认 torch 纪律：不在受限上下文
        assert "detector_choices" in p1
        assert "越界" in p1  # prompt 明示越界即拒纪律
        assert "至多 3" in p1


# --------------------------------------------------------------------------
# torch 纪律（Task 8 step 3）
# --------------------------------------------------------------------------


class TestTorchDiscipline:
    def test_od_not_in_default_candidates(self, kb):
        plan = plan_detection(_ts_profile(), "balanced", kb=kb)
        assert "time_series_od" not in _names_in_plan(plan)
        assert plan.torch_enabled is False
        snap = kb.get_kb_for_routing(_ts_profile())
        assert "time_series_od" not in {d["name"] for d in snap["available_detectors"]}

    def test_od_enters_candidates_with_switch_and_traces(self):
        # 清空路由规则 → 走 KB 默认序候选池回落，显式开关后 time_series_od 进候选
        data = json.loads(KB_PATH.read_text(encoding="utf-8"))
        data["routing_rules"] = []
        kb_no_rules = KnowledgeBase(data)
        plan = plan_detection(
            _ts_profile(), "balanced", allow_torch_detectors=True, kb=kb_no_rules
        )
        assert plan.detector_name == "time_series_od"  # TSB 0.80 最高
        assert plan.torch_enabled is True  # 留痕
        assert "torch_detector_enabled" in plan.evidence
        assert plan.source == "kb_default"

    def test_od_excluded_again_without_switch(self):
        data = json.loads(KB_PATH.read_text(encoding="utf-8"))
        data["routing_rules"] = []
        kb_no_rules = KnowledgeBase(data)
        plan = plan_detection(_ts_profile(), "balanced", kb=kb_no_rules)
        assert plan.detector_name == "matrix_profile"
        assert "time_series_od" not in _names_in_plan(plan)
        assert plan.torch_enabled is False

    def test_llm_cannot_smuggle_od_without_switch(self, kb):
        # 模型越权选 time_series_od（开关未开）→ 越界即拒回落
        with pytest.warns(RuntimeWarning):
            plan = plan_detection(
                _ts_profile(),
                "balanced",
                llm_client=_fake_llm(["time_series_od"]),
                kb=kb,
            )
        assert "time_series_od" not in _names_in_plan(plan)
        assert plan.source == "rule-fallback"

    def test_llm_with_switch_may_select_od(self, kb):
        plan = plan_detection(
            _ts_profile(),
            "balanced",
            allow_torch_detectors=True,
            llm_client=_fake_llm(["time_series_od"], ["深度对比学习综合排序最高"]),
            kb=kb,
        )
        assert plan.detector_name == "time_series_od"
        assert plan.torch_enabled is True
        assert plan.source == "llm"

    def test_disabled_deeps_never_in_shipped_candidates(self, kb):
        shipped_names = {d["name"] for d in kb.list_detectors(status="shipped")}
        assert not (shipped_names & DISABLED_DEEPS)
        # 即便显式 torch 开关，disabled_in_hospital 也永不进候选
        snap = kb.get_kb_for_routing(_ts_profile(), allow_torch_detectors=True)
        assert not ({d["name"] for d in snap["available_detectors"]} & DISABLED_DEEPS)
        # 模型点名禁用条目 → parse 层即拒
        with pytest.raises(RoutingParseError):
            parse_routing_response(
                json.dumps({"detector_choices": ["anomaly_transformer"]}), kb, 3
            )


# --------------------------------------------------------------------------
# 计划自审（Task 8 step 3）
# --------------------------------------------------------------------------


class TestAuditPlan:
    def test_normal_plan_passes(self, kb):
        for priority in ("balanced", "few_false_positive", "few_false_negative"):
            plan = plan_detection(_ts_profile(), priority, kb=kb)
            assert audit_plan(plan, kb) == []

    def test_llm_plan_passes(self, kb):
        plan = plan_detection(
            _ts_profile(), "balanced", llm_client=_fake_llm(["iforest", "ecod"]), kb=kb
        )
        assert audit_plan(plan, kb) == []

    def test_unknown_detector_flagged(self, kb):
        plan = DetectionPlan(
            detector_name="not_exist",
            contamination=0.10,
            source="kb_default",
            priority="balanced",
        )
        issues = audit_plan(plan, kb)
        assert issues, "越界计划必须报错非空"
        assert any("not_exist" in i for i in issues)

    def test_disabled_detector_in_plan_flagged(self, kb):
        plan = DetectionPlan(
            detector_name="lstm_ad",
            contamination=0.10,
            source="kb_default",
            priority="balanced",
        )
        issues = audit_plan(plan, kb)
        assert any("disabled_in_hospital" in i for i in issues)

    def test_unavailable_no_torch_without_trace_flagged(self, kb):
        plan = DetectionPlan(
            detector_name="time_series_od",
            contamination=0.10,
            source="kb_default",
            priority="balanced",
            torch_enabled=False,
        )
        issues = audit_plan(plan, kb)
        assert any("time_series_od" in i for i in issues)
        # torch 留痕成立 → 状态项通过
        plan_traced = DetectionPlan(
            detector_name="time_series_od",
            contamination=0.10,
            source="kb_default",
            priority="balanced",
            torch_enabled=True,
        )
        assert audit_plan(plan_traced, kb) == []

    def test_alternatives_audited_too(self, kb):
        plan = DetectionPlan(
            detector_name="iforest",
            contamination=0.10,
            source="kb_default",
            priority="balanced",
            alternatives=({"detector_name": "ghost", "contamination": 0.1},),
        )
        issues = audit_plan(plan, kb)
        assert any("ghost" in i for i in issues)

    def test_bad_contamination_flagged(self, kb):
        plan = DetectionPlan(
            detector_name="iforest",
            contamination=1.5,
            source="kb_default",
            priority="balanced",
        )
        assert any("contamination" in i for i in audit_plan(plan, kb))

    def test_bad_priority_and_source_flagged(self, kb):
        plan = DetectionPlan(
            detector_name="iforest",
            contamination=0.10,
            source="magic",
            priority="speed",
        )
        issues = audit_plan(plan, kb)
        assert any("priority" in i for i in issues)
        assert any("source" in i for i in issues)

    def test_plan_detection_refuses_dirty_plan(self, kb, monkeypatch):
        # 自审非空 → plan_detection 拒绝产出（抛 ValueError），不降级出脏计划
        monkeypatch.setattr(
            "energy_detect.engine.planning.audit_plan", lambda plan, kb_: ["人为注入的问题"]
        )
        with pytest.raises(ValueError, match="自审未通过"):
            plan_detection(_ts_profile(), "balanced", kb=kb)


# --------------------------------------------------------------------------
# 计划落盘可复核（Task 8 step 2/5）
# --------------------------------------------------------------------------


class TestPlanSerialization:
    def test_round_trip_to_dict_from_dict(self, kb):
        plan = plan_detection(
            _ts_profile(),
            "few_false_positive",
            constraints={"exclude_detectors": ["ecod"]},
            kb=kb,
        )
        d = plan.to_dict()
        restored = DetectionPlan.from_dict(d)
        assert restored == plan
        # JSON 安全（落盘 verdict.detector_plan / audit detail 用）
        assert json.loads(json.dumps(d, ensure_ascii=False)) == d

    def test_round_trip_required_keys(self, kb):
        plan = plan_detection(_ts_profile(), kb=kb)
        d = plan.to_dict()
        for key in ("detector_name", "contamination", "source"):
            assert key in d and d[key] is not None
        assert d["detector_name"] == "matrix_profile"
        assert d["contamination"] == pytest.approx(0.10)
        assert d["source"] == "priority-axis"

    def test_from_dict_missing_required_raises(self):
        with pytest.raises(ValueError, match="缺必填键"):
            DetectionPlan.from_dict({"detector_name": "iforest"})

    def test_from_dict_rejects_non_dict(self):
        with pytest.raises(ValueError):
            DetectionPlan.from_dict(["not", "a", "dict"])  # type: ignore[arg-type]

    def test_plan_is_frozen(self, kb):
        plan = plan_detection(_ts_profile(), kb=kb)
        with pytest.raises(Exception):
            plan.detector_name = "hacked"  # type: ignore[misc]