"""Task 27 验收：坏表二分（五类判据 + 计划停用区分 + 不进待核查队列）。"""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from energy_detect.models import CN_TZ, MeterChange, MeterReading
from energy_detect.verdict.meter_fault import FAULT_TYPES, FaultResult, detect_faults

_BASE = datetime(2025, 12, 31, 8, 0, tzinfo=CN_TZ)


def _reading(idx: int, value: float, cum: float, status: str = "normal",
             meter_id: str = "E-M-201") -> MeterReading:
    return MeterReading(
        meter_id=meter_id,
        building_code="门诊𬭸楼",
        dept_code="KF-01",
        energy_type="electric",
        unit="kWh",
        read_ts=_BASE + timedelta(days=30 * (idx + 1)),
        cum_value=cum,
        period_value=value,
        multiplier=1.0,
        status=status,
        source_row=101 + idx,
    )


def _series(values: list[float], statuses: list[str] | None = None) -> list[MeterReading]:
    """cum 链自洽的读数序列（cum 差分 = period_value × multiplier）。"""
    out = []
    cum = 40000.0
    for i, v in enumerate(values):
        cum += v
        st = statuses[i] if statuses else "normal"
        out.append(_reading(i, v, cum, status=st))
    return out


# 非恒值尾段的基础序列（避免 constant 判据抢走其他判据的用例）
_NONCONST = [5000.0, 5100.0, 4900.0, 5050.0, 4950.0, 5020.0, 4980.0, 5010.0]


class TestFiveFaultTypes:
    def test_constant_fault(self):
        values = [5000.0, 5100.0, 4900.0, 5050.0, 1234.5, 1234.5, 1234.5]
        r = detect_faults(_series(values))
        assert r.is_fault is True
        assert r.fault_type == "constant"
        assert "1234.5" in r.evidence
        assert r.first_hit_period

    def test_zero_rate_fault(self):
        values = [0.0] * 6 + [5000.0, 5000.0]
        r = detect_faults(_series(values))
        assert r.is_fault is True
        assert r.fault_type == "zero_rate"
        assert "零值率" in r.evidence

    def test_jump_fault(self):
        # cum 差分远超本期用量且非整数倍错位、无换表记录 → jump
        readings = _series(_NONCONST)
        readings[7] = _reading(7, 5000.0, readings[6].cum_value + 17333.0)
        r = detect_faults(readings)
        assert r.is_fault is True
        assert r.fault_type == "jump"
        assert "cum 差分" in r.evidence

    def test_multiplier_mismatch_fault(self):
        # period_value 是 cum 差分×倍率的 3 倍（整数错位），无换表记录 → multiplier_mismatch
        readings = _series(_NONCONST)
        readings[7] = _reading(7, 4500.0, readings[6].cum_value + 1500.0)
        r = detect_faults(readings)
        assert r.is_fault is True
        assert r.fault_type == "multiplier_mismatch"
        assert "倍率" in r.evidence

    def test_meter_change_step_fault(self):
        # 换表点前后用量比值 ≈3.0 > 2.0 → 换表事件挂账（R1，不判用能异常）
        values = [5000.0, 5100.0, 4900.0, 5050.0, 15000.0, 15100.0, 14900.0, 15050.0]
        readings = _series(values)
        change = MeterChange(
            meter_id="E-M-201", old_meter_no="OLD-1", new_meter_no="NEW-1",
            change_date=readings[3].read_ts + (readings[4].read_ts - readings[3].read_ts) / 2,
            multiplier_before=1.0, multiplier_after=1.0, reason="到期轮换",
        )
        r = detect_faults(readings, changes=[change])
        assert r.is_fault is True
        assert r.fault_type == "meter_change_step"
        assert "换表" in r.evidence
        assert "R1" in r.evidence


class TestPlannedShutdown:
    def test_stopped_constant_not_fault(self):
        # 末段恒值但 status='stopped' → 计划停用不判故障，标注停用区间
        values = [5000.0, 5100.0, 4900.0, 5050.0, 1234.5, 1234.5, 1234.5]
        statuses = ["normal"] * 4 + ["stopped"] * 3
        r = detect_faults(_series(values, statuses))
        assert r.is_fault is False
        assert "停用" in r.evidence

    def test_stopped_zero_tail_not_fault(self):
        # 计划停用期读数为 0：零值率 3/8=0.375 ≤ 0.5 → 不判故障
        values = [5000.0] * 5 + [0.0, 0.0, 0.0]
        statuses = ["normal"] * 5 + ["stopped"] * 3
        r = detect_faults(_series(values, statuses))
        assert r.is_fault is False


class TestNormalSeries:
    def test_stable_series_not_fault(self):
        r = detect_faults(_series(_NONCONST))
        assert r.is_fault is False
        assert r.fault_type == ""
        assert r.evidence == ""

    def test_empty_readings_raise(self):
        with pytest.raises(ValueError):
            detect_faults([])


class TestFaultResultContract:
    def test_fault_type_vocabulary(self):
        assert FAULT_TYPES == ("constant", "zero_rate", "jump", "multiplier_mismatch", "meter_change_step")

    def test_is_fault_requires_known_type(self):
        with pytest.raises(ValueError):
            FaultResult(is_fault=True, fault_type="spiral")

    def test_not_fault_requires_empty_type(self):
        with pytest.raises(ValueError):
            FaultResult(is_fault=False, fault_type="constant")

    def test_fault_never_writes_queue(self):
        """坏表不进待核查队列：本模块纯函数，无 ledger/队列/外发副作用。

        分流接线由 id 11 判定内核负责；此处断言模块源码不引用
        ledger / closure / 队列 / httpx。
        """
        import inspect

        from energy_detect.verdict import meter_fault

        source = inspect.getsource(meter_fault)
        for forbidden in ("ledger", "Ledger", "closure", "pending_review", "httpx"):
            assert forbidden not in source, f"meter_fault 不应引用 {forbidden}"