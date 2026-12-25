#!/usr/bin/env python3
"""采集主屏**真实运行截图**（task 14）。

截图来自离屏渲染的真实主窗口（``MainWindow.grab()``）与真实状态组件，
数据来自真实跑批（``run_kernel_batch`` 消费规模数据集 → 台账 → 队列），
不是设计稿、不是概念图、不连生产。落到 ``docs/screenshots/``，供 README
「概念 / 实测对照」引用。

采集清单：
- 主屏满数据（待核查队列有数据 + 详情面板展开 + 派单表单带出）× 四档窗口
  尺寸（1440×900 / 1280×800 / 1920×1080 / 1024×768，验证布局不塌）；
- 空态（台账无待核查 → QueuePanel 的 EmptyState 行动文案）；
- 错态 / 加载态（真实状态组件 ErrorState / LoadingState，本地替身制造，不连生产）；
- 托盘常驻角标（TrayIcon 真实绘制的危险色数字角标）。

用法::

    python3 scripts/capture_ui_states.py            # 全量采集
    python3 scripts/capture_ui_states.py --quick    # 仅满数据 1440 + 空态（快速自检）
"""

from __future__ import annotations

import argparse
import os
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from PySide6.QtCore import QItemSelectionModel  # noqa: E402
from PySide6.QtWidgets import QApplication, QVBoxLayout, QWidget  # noqa: E402

from energy_detect.closure.confirm import ConfirmationGate  # noqa: E402
from energy_detect.closure.itsm_client import ItsMClient  # noqa: E402
from energy_detect.ledger import Ledger  # noqa: E402
from energy_detect.scheduler import run_kernel_batch  # noqa: E402
from energy_detect.ui.main_window import MainWindow  # noqa: E402
from energy_detect.ui.theme import apply_theme, default_theme  # noqa: E402
from energy_detect.ui.widgets import ErrorState, LoadingState  # noqa: E402
from energy_detect.verdict.attribution import attribute  # noqa: E402
from energy_detect.verdict.ticket import derive_anomaly_type, generate_ticket  # noqa: E402

SHOTS_DIR = PROJECT_ROOT / "docs" / "screenshots"


def _generate_scale_data(out_dir: Path) -> Path:
    """用修复后的 gen_scale_dataset.py 生成规模数据（source=synthetic，cum 自洽）。

    不复用 tests/stress/scale/ 的既有产出——那是 benchmark 早期生成的，
    可能含 cum off-by-one 修复前的数据；这里重新生成保证内核 R2 自洽。
    """
    import importlib.util

    scripts_dir = PROJECT_ROOT / "scripts"
    spec = importlib.util.spec_from_file_location(
        "gen_scale_dataset", scripts_dir / "gen_scale_dataset.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    out_dir.mkdir(parents=True, exist_ok=True)
    mod.main(["--seed", "42", "--out", str(out_dir), "--meters", "200", "--periods", "12"])
    return out_dir / "readings.csv"


def _load_readings(csv_path: Path):
    """解析规模集 readings.csv → MeterReading 列表（跳过脏行/缺失/汇总）。

    规模集是 MeterReading.to_row() 的英文列格式（非院内中文表头抄表文件），
    故直接解析载入，不经 file_adapter 的院内格式探测——内核判定管线不变。
    """
    import csv as _csv

    from energy_detect.models import MeterReading

    out = []
    with open(csv_path, encoding="utf-8", newline="") as f:
        for r in _csv.DictReader(f):
            meter_id = (r.get("meter_id") or "").strip()
            if not meter_id or meter_id == "待核" or (r.get("building_code") == "合计"):
                continue
            if not r.get("period_value") or (r.get("flags") or "").startswith("dirty:"):
                continue
            out.append(
                MeterReading(
                    meter_id=meter_id,
                    building_code=r.get("building_code", ""),
                    dept_code=r.get("dept_code", ""),
                    energy_type=r.get("energy_type", "electric"),
                    unit=r.get("unit", "kWh"),
                    read_ts=datetime.fromisoformat(r["read_ts"]),
                    cum_value=float(r["cum_value"]),
                    period_value=float(r["period_value"]),
                    multiplier=float(r.get("multiplier", 1.0)),
                    meter_model=r.get("meter_model", ""),
                    status=r.get("status", "normal"),
                    source_row=int(r.get("source_row", 0)),
                    flags=tuple(x for x in (r.get("flags") or "").split("|") if x),
                )
            )
    return out


def _ticket_provider(ledger: Ledger):
    """队列选中 → 核查单：台账 verdict + 模板归因（gateway=None 降级路径）。"""

    def provider(meter_id: str, period: str):
        verdict = ledger.query_verdict(meter_id, period)
        if verdict is None:
            return None
        anomaly_type = derive_anomaly_type(verdict.shape or "", verdict.direction or "")
        source_rows = [e.source_row for e in verdict.evidence_rows]
        att = attribute(anomaly_type, verdict.direction or "high", source_rows, gateway=None)
        # attribution.next_checks 是「逐候选一组动作」，核查单要扁平清单
        flat_checks = tuple(check for group in att.next_checks for check in group)
        return generate_ticket(
            verdict,
            hypothesis=att.hypothesis,
            next_checks=flat_checks or ("建议核查该楼层用能记录",),
            reported_by="能源管理岗-采集",
        )

    return provider


def _seed_window(app: QApplication, ledger: Ledger, size: tuple[int, int], select_first: bool = True) -> MainWindow:
    """构建主窗口 + 接业务 + 刷新队列 + 选中首行（详情面板展开）。"""
    window = MainWindow()
    window.resize(*size)
    gate = ConfirmationGate(ledger)
    client = ItsMClient(ledger, base_url="http://127.0.0.1:9", token="capture-not-real",
                        sleep=lambda s: None)  # 不可达端点：截图不派单，仅展示界面
    window.attach_business(ledger=ledger, gate=gate, client=client,
                           ticket_provider=_ticket_provider(ledger))
    window.refresh_queue()
    if select_first and window.queue_panel.table.model.rowCount() > 0:
        # 选中首行 → 触发 _on_queue_selection_changed → 详情面板 + 派单表单带出
        idx = window.queue_panel.table.model.index(0, 0)
        window.queue_panel.table.selectionModel().setCurrentIndex(
            idx, QItemSelectionModel.SelectionFlag.Select
        )
    for _ in range(10):
        app.processEvents()
    return window


def _grab(window: QWidget, filename: str) -> Path:
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    target = SHOTS_DIR / filename
    pixmap = window.grab()
    if not pixmap.save(str(target)):
        raise RuntimeError(f"截图保存失败：{target}")
    print(f"  已保存 {target.relative_to(PROJECT_ROOT)}（{pixmap.width()}x{pixmap.height()}）")
    return target


def _capture_state_card(app: QApplication, widget: QWidget, filename: str) -> Path:
    """把真实状态组件（错态/加载态）放进同宽上下文窗口渲染截图。"""
    host = QWidget()
    host.resize(720, 360)
    layout = QVBoxLayout(host)
    layout.setContentsMargins(24, 24, 24, 24)
    layout.addWidget(widget)
    apply_theme(app, default_theme())
    host.show()
    for _ in range(8):
        app.processEvents()
    return _grab(host, filename)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--quick", action="store_true", help="仅满数据 1440 + 空态")
    args = parser.parse_args()

    app = QApplication.instance() or QApplication([])
    apply_theme(app, default_theme())

    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    scale_dir = Path(tempfile.mkdtemp(prefix="capture_scale_"))
    ledger_path = SHOTS_DIR / ".capture_ledger.sqlite3"
    empty_ledger_path = SHOTS_DIR / ".capture_empty.sqlite3"
    ledger = None
    empty_ledger = None
    try:
        # 真实跑批：规模数据集（synthetic，cum 自洽）→ 解析读数 → 内核判定 → 台账
        scale_csv = _generate_scale_data(scale_dir)
        readings = _load_readings(scale_csv)
        print(f"跑批种子数据：{len(readings)} 条读数（{scale_csv.name}，source=synthetic）")
        ledger = Ledger(ledger_path)
        ledger.migrate()
        result = run_kernel_batch(readings=readings, ledger=ledger, period="2026-10",
                                  trigger="capture")
        print(f"  批次 {result.batch_id}：判定 {result.summary.verdict_count} "
              f"（异常 {result.summary.anomaly_count} / 正常 {result.summary.normal_count} / "
              f"拒判 {result.summary.abstained_count} / 坏表 {result.summary.fault_count}）")

        # 1. 主屏满数据 × 四档窗口尺寸
        sizes = [(1440, 900), (1280, 800), (1920, 1080), (1024, 768)]
        if args.quick:
            sizes = [(1440, 900)]
        for w, h in sizes:
            window = _seed_window(app, ledger, (w, h))
            _grab(window, f"ui-main-full-{w}x{h}.png")
            window.close()
            window.deleteLater()

        # 2. 空态（台账无待核查 → QueuePanel EmptyState 行动文案）
        empty_ledger = Ledger(empty_ledger_path)
        empty_ledger.migrate()
        empty_window = _seed_window(app, empty_ledger, (1440, 900), select_first=False)
        _grab(empty_window, "ui-main-empty.png")
        empty_window.close()
        empty_window.deleteLater()
        empty_ledger.close()

        if not args.quick:
            _capture_states(app, ledger)
    finally:
        # 清理采集用临时台账与规模数据（不入库）——先关连接再删文件（Windows 文件锁）
        for led in (ledger, empty_ledger):
            try:
                if led is not None:
                    led.close()
            except Exception:  # noqa: BLE001
                pass
        for p in (ledger_path, empty_ledger_path):
            for suffix in ("", "-wal", "-shm"):
                sp = Path(str(p) + suffix)
                if sp.exists():
                    try:
                        sp.unlink()
                    except PermissionError:
                        pass
        shutil.rmtree(scale_dir, ignore_errors=True)

    print("截图采集完成。")
    return 0


def _capture_states(app: QApplication, ledger: Ledger) -> None:
    """错态 / 加载态 / 托盘角标（真实状态组件，本地替身制造，不连生产）。"""
    # 3. 错态 / 加载态
    error_card = ErrorState(
        title="数据源不可用",
        description="能源平台连接失败（INGEST_DB_CONNECT）。请检查网络与凭据后重试，"
                    "或改用抄表文件投递通道。",
    )
    _capture_state_card(app, error_card, "ui-state-error.png")

    loading_card = LoadingState(theme=default_theme())
    _capture_state_card(app, loading_card, "ui-state-loading.png")

    # 4. 托盘常驻角标（TrayIcon 真实绘制的危险色数字角标）
    from energy_detect.ui.tray import TrayIcon

    tray = TrayIcon(ledger=ledger, theme=default_theme())
    count = len(ledger.query_pending_review("2026-10"))
    badge = tray._badge_pixmap(count)
    badge_target = SHOTS_DIR / "ui-tray-badge.png"
    badge.save(str(badge_target))
    print(f"  已保存 {badge_target.relative_to(PROJECT_ROOT)}（托盘角标：本轮 {count} 条待确认）")
    tray.deleteLater()


if __name__ == "__main__":
    raise SystemExit(main())