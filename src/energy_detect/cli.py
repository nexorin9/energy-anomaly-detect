"""命令行入口（运维与排障通道）。

本产品的主形态是桌面程序（托盘常驻 + 后台跑批，完整内核判定经
``scheduler.run_kernel_batch``），命令行作为无人值守跑批与排障通道。子命令：

* ``run-batch`` —— 读一份抄表文件，跑一批竖切判定，落判定清单（快速通道）
* ``doctor`` —— 检查运行环境、依赖与凭据位（只读自检，不回显凭据值）
* ``export`` —— 导出异常清单 / 坏表挂账清单 / 月度报表（消费台账，不重新判定）

用法::

    python -m energy_detect.cli run-batch \\
        --source tests/samples/meter-reading-2026-10.xlsx \\
        --out out/verdicts.csv

    python -m energy_detect.cli doctor

    python -m energy_detect.cli export --kind anomaly --period 2026-10 \\
        --out-dir exports/
"""

from __future__ import annotations

import argparse
import importlib
import os
import sys
from pathlib import Path

from . import __version__
from .batch import (
    STATE_ABSTAIN,
    STATE_CANDIDATE,
    STATE_NORMAL,
    run_batch,
)
from .engine.baseline import DEFAULT_DEVIATION_THRESHOLD, MIN_HISTORY_PERIODS


def _cmd_run_batch(args: argparse.Namespace) -> int:
    result = run_batch(
        source=args.source,
        out_path=args.out,
        threshold=args.threshold,
        min_history=args.min_history,
    )
    candidates = result.candidates
    normal = [a for a in result.assessments if a.state == STATE_NORMAL]
    abstained = [a for a in result.assessments if a.state == STATE_ABSTAIN]

    print(f"读数 {len(result.readings)} 条（来源 {result.source}，编码 {result.encoding}）")
    print(f"被拒行 {len(result.rejected_rows)} 行")
    for rejected in result.rejected_rows:
        print(f"  第 {rejected.source_row} 行被拒：{rejected.reason}")
    print(
        f"评估 {len(result.assessments)} 块表计："
        f"异常候选 {len(candidates)} / 正常 {len(normal)} / 不可判定 {len(abstained)}"
    )
    for assessment in candidates:
        verdict = assessment.verdict
        assert verdict is not None
        print(
            f"  [{verdict.period}] {verdict.meter_id}（{verdict.building_code}）"
            f" 偏离 {verdict.dev_pct:+.1f}%（{'偏高' if verdict.direction == 'high' else '偏低'}）"
            f" 实测 {verdict.current_value:.1f}{verdict.unit} / 往期均值 {verdict.baseline_mean:.1f}"
            f" 依据源行 {verdict.source_row}"
        )
    for assessment in abstained:
        print(f"  {assessment.meter_id} 不可判定：{assessment.abstain_reason}")
    print(f"判定清单已写入 {result.output_path}（{result.written_rows} 行）")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    """检查运行环境、依赖与凭据位（只读自检，绝不回显凭据值）。"""
    print(f"energy-anomaly-detect {__version__}")
    print(f"Python {sys.version.split()[0]}")

    # 依赖自检（用 import 名，非 pip 包名：scikit-learn 的 import 名是 sklearn）
    deps = ["openpyxl", "pandas", "httpx", "numpy", "sklearn"]
    missing_deps = []
    for dep in deps:
        try:
            importlib.import_module(dep)
        except ImportError:
            missing_deps.append(dep)
    print("运行时依赖：" + ("齐全" if not missing_deps else f"缺失 {missing_deps}"))
    try:
        importlib.import_module("PySide6")
        print("桌面壳 PySide6：在位")
    except ImportError:
        print("桌面壳 PySide6：缺失（命令行通道不受影响，桌面主屏不可用）")

    # 凭据位自检（只报在位/缺失，不回显值）
    from .config import CREDENTIAL_VARS, MODEL_VARS

    print("凭据位（环境变量，一律只读不回显）：")
    for name in (*CREDENTIAL_VARS, *MODEL_VARS):
        status = "在位" if os.environ.get(name, "").strip() else "缺失（用到该通道时需配置）"
        print(f"  {name}: {status}")

    # 台账自检
    try:
        from .ledger import Ledger, default_db_path

        db = default_db_path()
        ledger = Ledger(db)
        ledger.migrate()
        n = len(ledger.query_readings())
        print(f"台账：{db}（可读写，现有读数 {n} 条）")
        ledger.close()
    except Exception as exc:  # noqa: BLE001 - 自检失败显式报告
        print(f"台账：检查失败（{type(exc).__name__}: {exc}）")
        missing_deps.append("ledger")

    ok = not missing_deps
    print("自检结果：" + ("通过" if ok else f"未通过（{missing_deps}）"))
    return 0 if ok else 1


def _cmd_export(args: argparse.Namespace) -> int:
    """导出异常清单 / 坏表挂账清单 / 月度报表（消费台账，不重新判定）。"""
    from .ledger import Ledger, default_db_path
    from .reporting.ledger_export import export_anomaly_list, export_fault_list
    from .reporting.monthly_report import build_monthly_report, export_monthly_report

    db_path = Path(args.db) if args.db else default_db_path()
    if not db_path.exists():
        print(f"错误：台账不存在 {db_path}（请先 run-batch 或跑批建库）", file=sys.stderr)
        return 2
    ledger = Ledger(db_path)
    ledger.migrate()
    out_dir = Path(args.out_dir)
    try:
        if args.kind == "anomaly":
            path = export_anomaly_list(ledger, args.period, out_dir)
        elif args.kind == "fault":
            path = export_fault_list(ledger, args.period, out_dir)
        else:  # monthly
            previous = args.previous or None
            report = build_monthly_report(ledger, args.period, previous_period=previous)
            path = export_monthly_report(report, out_dir)
    finally:
        ledger.close()
    print(f"已导出 {args.kind} 清单（期间 {args.period}）：{path}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="energy_detect",
        description="分项用能异常检测系统 · 命令行通道",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run-batch", help="读一份抄表文件并跑一批，输出判定清单")
    run.add_argument("--source", required=True, help="抄表文件路径（.xlsx / .csv）")
    run.add_argument("--out", default="out/verdicts.csv", help="判定清单落盘路径")
    run.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_DEVIATION_THRESHOLD,
        help=f"偏离倍数阈值，默认 {DEFAULT_DEVIATION_THRESHOLD}",
    )
    run.add_argument(
        "--min-history",
        type=int,
        default=MIN_HISTORY_PERIODS,
        help=f"往期最少期数，默认 {MIN_HISTORY_PERIODS}",
    )
    run.set_defaults(func=_cmd_run_batch)

    doctor = sub.add_parser("doctor", help="检查运行环境")
    doctor.set_defaults(func=_cmd_doctor)

    export = sub.add_parser("export", help="导出异常/坏表/月度报表（消费台账）")
    export.add_argument("--kind", required=True, choices=("anomaly", "fault", "monthly"),
                        help="导出种类：异常清单 / 坏表挂账清单 / 月度报表")
    export.add_argument("--period", required=True, help="期间（YYYY-MM）")
    export.add_argument("--out-dir", default="exports", help="导出目录（默认 exports/）")
    export.add_argument("--db", default=None, help="台账路径（默认用户数据目录）")
    export.add_argument("--previous", default=None, help="月度报表的上期对比期间（YYYY-MM，可空）")
    export.set_defaults(func=_cmd_export)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "command", None):
        parser.print_help()
        return 2
    try:
        return int(args.func(args))
    except FileNotFoundError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001
        print(f"错误：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
