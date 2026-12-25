"""把真实跑批会话渲染成 PNG，落到 ``docs/screenshots/``。

用途：给「概念 / 实测对照 → 实测证据」提供**真实运行画面**。画面里的每一个字
都来自真实子进程的 stdout 与真实导出的产物文件，不手写、不编造。

生成两张图：

* ``cli-run-batch.png`` —— 真实 ``run-batch`` 会话（含命令、真实输出）
* ``verdicts-export.png`` —— 真实导出的判定清单片段

配色全部取自 ``design-system/tokens.json``（本脚本内不写裸色值）。
命令跑失败时脚本以非零码退出，不产出空图充数。

用法::

    python3 scripts/capture_cli_session.py
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Sequence, Tuple

from PIL import Image, ImageDraw, ImageFont

PROJECT_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = PROJECT_ROOT / "src"
SHOTS_DIR = PROJECT_ROOT / "docs" / "screenshots"
SAMPLE = "tests/samples/meter-reading-2026-10.xlsx"

sys.path.insert(0, str(SRC_DIR))

from energy_detect.ui.theme import load_theme, token_value  # noqa: E402

MONO_CANDIDATES = [
    "/System/Library/Fonts/Menlo.ttc",
    "/System/Library/Fonts/Monaco.ttf",
    "/System/Library/Fonts/Courier.ttc",
]
CJK_CANDIDATES = [
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/Supplemental/Songti.ttc",
]

FONT_SIZE = 17
LINE_HEIGHT = 26
PADDING = 28
BG = "color.text"
FG = "color.surface"
MUTED = "color.text-placeholder"
ACCENT = "color.primary"
BORDER = "color.border-strong"


def _load_font(candidates: Sequence[str]) -> ImageFont.FreeTypeFont:
    for path in candidates:
        if Path(path).is_file():
            return ImageFont.truetype(path, FONT_SIZE)
    raise SystemExit(f"找不到可用字体：{candidates}")


def _is_cjk(char: str) -> bool:
    code = ord(char)
    return 0x2E80 <= code <= 0x9FFF or 0xFF00 <= code <= 0xFFEF or 0x3000 <= code <= 0x303F


def _runs(text: str) -> List[Tuple[str, bool]]:
    """把一行拆成「中文段 / 非中文段」，中文用中文字体，其余用等宽字体。"""
    runs: List[Tuple[str, bool]] = []
    for char in text:
        cjk = _is_cjk(char)
        if runs and runs[-1][1] == cjk:
            runs[-1] = (runs[-1][0] + char, cjk)
        else:
            runs.append((char, cjk))
    return runs


def _draw_line(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    mono: ImageFont.FreeTypeFont,
    cjk: ImageFont.FreeTypeFont,
    fill: str,
) -> float:
    for run, is_cjk in _runs(text):
        font = cjk if is_cjk else mono
        draw.text((x, y), run, font=font, fill=fill)
        x += font.getlength(run)
    return x


def render_png(
    out_path: Path,
    title: str,
    lines: Sequence[Tuple[str, str]],
    mono: ImageFont.FreeTypeFont,
    cjk: ImageFont.FreeTypeFont,
    colors: dict,
) -> None:
    """把 (行文本, 行角色) 序列渲染成一张终端风格的 PNG。"""
    width = 1180
    height = PADDING * 2 + 44 + LINE_HEIGHT * (len(lines) + 2)
    image = Image.new("RGB", (width, height), colors[BG])
    draw = ImageDraw.Draw(image)

    draw.rectangle([0, 0, width, 40], fill=colors[BORDER])
    for index, dot in enumerate((colors[ACCENT], colors[MUTED], colors[MUTED])):
        cx = 22 + index * 20
        draw.ellipse([cx - 6, 14, cx + 6, 26], fill=dot)
    draw.text((90, 12), title, font=cjk, fill=colors[MUTED])

    y = PADDING + 26
    for text, role in lines:
        if role == "accent":
            _draw_line(draw, PADDING, y, text, mono, cjk, colors[ACCENT])
        elif role == "muted":
            _draw_line(draw, PADDING, y, text, mono, cjk, colors[MUTED])
        else:
            _draw_line(draw, PADDING, y, text, mono, cjk, colors[FG])
        y += LINE_HEIGHT

    draw.rectangle(
        [0, height - 2, width, height], fill=colors[ACCENT]
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    image.save(out_path, format="PNG")
    print(f"已写入 {out_path.relative_to(PROJECT_ROOT)}（{width}x{height}）")


def run_cli(command: Sequence[str]) -> Tuple[str, float, int]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(SRC_DIR) + os.pathsep + env.get("PYTHONPATH", "")
    started = time.perf_counter()
    proc = subprocess.run(
        list(command),
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
    )
    elapsed = time.perf_counter() - started
    output = proc.stdout + (("\n" + proc.stderr) if proc.stderr.strip() else "")
    return output.rstrip("\n"), elapsed, proc.returncode


def main() -> int:
    theme = load_theme(PROJECT_ROOT / "design-system")
    colors = {
        BG: token_value(theme.tokens, BG),
        FG: token_value(theme.tokens, FG),
        MUTED: token_value(theme.tokens, MUTED),
        ACCENT: token_value(theme.tokens, ACCENT),
        BORDER: token_value(theme.tokens, BORDER),
    }
    mono = _load_font(MONO_CANDIDATES)
    cjk = _load_font(CJK_CANDIDATES)

    command = [
        sys.executable,
        "-m",
        "energy_detect.cli",
        "run-batch",
        "--source",
        SAMPLE,
        "--out",
        "out/verdicts.csv",
    ]
    output, elapsed, code = run_cli(command)
    if code != 0:
        print("跑批失败，不产出截图：", output, file=sys.stderr)
        return code

    session_lines: List[Tuple[str, str]] = [
        ("$ " + " ".join(command[1:]), "accent"),
    ]
    for raw in output.splitlines():
        session_lines.append((raw, "muted" if raw.startswith(" ") else "normal"))
    session_lines.append((f"# 本次跑批耗时 {elapsed:.2f}s（真实计时）", "muted"))
    render_png(
        SHOTS_DIR / "cli-run-batch.png",
        "energy-detect · 真实跑批会话",
        session_lines,
        mono,
        cjk,
        colors,
    )

    export_path = PROJECT_ROOT / "out" / "verdicts.csv"
    if not export_path.is_file():
        print("导出文件不存在，不产出第二张图", file=sys.stderr)
        return 1
    export_lines = export_path.read_text(encoding="utf-8").splitlines()
    shown = export_lines[:12]
    export_render: List[Tuple[str, str]] = [
        (f"# out/verdicts.csv（真实导出，共 {len(export_lines)} 行；以下为前 {len(shown)} 行）", "muted"),
    ]
    for raw in shown:
        export_render.append((raw, "normal"))
    render_png(
        SHOTS_DIR / "verdicts-export.png",
        "energy-detect · 真实判定清单导出片段",
        export_render,
        mono,
        cjk,
        colors,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
