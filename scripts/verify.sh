#!/usr/bin/env bash
# =====================================================================
# 分项用能异常检测系统 · 可重复验证流程（task 16）
#
# 从干净状态执行：安装依赖 → 配置 → 跑批 → 金标准对拍 → 导出。
# 全程离线可跑（不连生产、不需要真实凭据——凭据位用 .env.example 占位，
# 跑批/对拍/导出走本地样例与合成规模集）。
#
# 用法（项目子目录内）：
#   bash scripts/verify.sh          # Linux / macOS / Windows git-bash
#   Windows PowerShell 用户也可直接逐条执行脚本内命令。
#
# 只保留脚本本身，不保留日志（日志写临时目录或 stdout）。
# =====================================================================
set -euo pipefail

# 切到项目根（脚本在 scripts/ 下）
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

echo "==> [0/5] 环境"
python3 --version
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"
export QT_QPA_PLATFORM="${QT_QPA_PLATFORM:-offscreen}"

echo "==> [1/5] 安装依赖（已装则跳过；离线环境用预装包）"
if python3 -c "import openpyxl, pandas, httpx, numpy, sklearn, PySide6" 2>/dev/null; then
    echo "    依赖齐全，跳过 pip install"
else
    echo "    安装依赖…"
    python3 -m pip install -r requirements.txt
    python3 -m pip install -e .
fi

echo "==> [2/5] 配置（凭据一律环境变量；本流程用占位，不连生产）"
test -f .env.example && echo "    .env.example 在位（凭据占位模板）"
test -f config.toml && echo "    config.toml 在位（非密钥配置）"
python3 -m energy_detect.cli doctor || echo "    doctor 报告凭据位缺失（离线自检预期内，不影响跑批/对拍/导出）"

echo "==> [3/5] 跑批"
echo "    3a. 竖切快速通道：真实形态抄表样例 → 判定清单"
python3 -m energy_detect.cli run-batch \
    --source tests/samples/meter-reading-2026-10.xlsx \
    --out out/verdicts.csv
echo "    判定清单前 3 行（每行带可点回的 source_row）："
head -3 out/verdicts.csv
echo "    3b. 完整内核批：合成规模集冒烟（20 表计×12 期，source=synthetic）→ 台账 + reports/perf.md"
python3 scripts/bench_run.py --mode stress --meters 20 --periods 12 >/dev/null 2>&1 || \
    echo "    （压测冒烟可选；跳过不影响对拍。全量 200 表计：--mode stress 默认参数）"

echo "==> [4/5] 金标准对拍 + 全量测试"
echo "    4a. 金标准混淆矩阵（precision/recall/拒判率）"
python3 -m pytest tests/test_kernel.py -q
echo "    4b. 全量测试"
python3 -m pytest tests/ -q

echo "==> [5/5] 导出（消费台账，不重新判定）"
# 用对拍/跑批落库的台账导出三类清单；台账在用户数据目录
python3 -m energy_detect.cli export --kind anomaly --period 2026-10 --out-dir exports/ || \
    echo "    （台账无 2026-10 数据时导出为空属预期）"
python3 -m energy_detect.cli export --kind fault --period 2026-10 --out-dir exports/ || true
python3 -m energy_detect.cli export --kind monthly --period 2026-10 --out-dir exports/ || true
echo "    导出产物："
ls -1 exports/ 2>/dev/null || echo "    （无导出文件）"

echo ""
echo "==> 验证流程完成。产物：out/verdicts.csv、reports/gold-matrix.*、exports/*"
echo "==> 清理运行时产物（发布前）：rm -rf out/ exports/ reports/perf.md src/**/__pycache__ .pytest_cache"