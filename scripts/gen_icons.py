#!/usr/bin/env python3
"""生成界面用的静态图标子集（SVG 资产 + .qrc 资源清单）。

为什么要有这个脚本
------------------
桌面端所有图标走**静态子集**：24×24 网格、2px 线性笔画、圆角端点，
由 ``src/energy_detect/ui/icons.py`` 在运行期着色（图标本身不写死颜色）。
好处是：界面改色只改令牌一处，图标不需要重新导出；也没有 emoji 当图标
的隐患（emoji 在不同系统上字形不一，也无法着色）。

图标的**几何形状为本项目自绘**，只借用 Material Symbols 的命名习惯与
24 网格语言，不是从 Google 字体包复制的字形数据，因此没有第三方授权问题。

用法
----
```bash
python3 scripts/gen_icons.py                 # 重新生成 SVG 资产与 icons.qrc
pyside6-rcc src/energy_detect/ui/icons.qrc -o src/energy_detect/ui/icons_rc.py
```

第二步用 ``pyside6-rcc`` 把清单编译成 Python 资源模块，这样 QSS 里可以写
``url(:/icons/check.svg)``，勾选框指示器才能真的画上对勾。
"""

from __future__ import annotations

import argparse
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
UI_DIR = PROJECT_ROOT / "src" / "energy_detect" / "ui"
ICON_DIR = UI_DIR / "assets" / "icons"

SVG_TEMPLATE = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" width="24" height="24"\n'
    '     fill="none" stroke="black" stroke-width="2" stroke-linecap="round"\n'
    '     stroke-linejoin="round">\n{body}\n</svg>\n'
)

#: 图标名 → 图形内容（24 网格内的路径 / 圆弧）
ICON_BODIES: dict[str, str] = {
    # 通用动作
    "check": '  <path d="M4.5 12.5 L9.5 17.5 L19.5 6.5"/>',
    "close": '  <path d="M6 6 L18 18"/>\n  <path d="M18 6 L6 18"/>',
    "refresh": '  <path d="M20 12a8 8 0 1 1-2.34-5.66"/>\n  <path d="M20 4v4h-4"/>',
    "search": '  <path d="M11 4.5a6.5 6.5 0 1 1-0.01 0"/>\n  <path d="M16 16 L20.5 20.5"/>',
    "filter": '  <path d="M3.5 5 H20.5 L14 12.5 V19.5 L10 21 V12.5 Z"/>',
    "list": '  <path d="M9 6 H20"/>\n  <path d="M9 12 H20"/>\n  <path d="M9 18 H20"/>\n'
    '  <path d="M4.5 6h0.01"/>\n  <path d="M4.5 12h0.01"/>\n  <path d="M4.5 18h0.01"/>',
    "chevron_right": '  <path d="M9.5 5.5 L16 12 L9.5 18.5"/>',
    "chevron_down": '  <path d="M5.5 9.5 L12 16 L18.5 9.5"/>',
    "arrow_forward": '  <path d="M4 12 H20"/>\n  <path d="M13 5 L20 12 L13 19"/>',
    # 语义提示
    "warning": '  <path d="M12 3.5 L21.5 20 L2.5 20 Z"/>\n  <path d="M12 10 V14.5"/>\n'
    '  <path d="M12 17.2 V17.3"/>',
    "error": '  <path d="M12 3.5a8.5 8.5 0 1 1-0.01 0"/>\n  <path d="M9 9 L15 15"/>\n'
    '  <path d="M15 9 L9 15"/>',
    "info": '  <path d="M12 3.5a8.5 8.5 0 1 1-0.01 0"/>\n  <path d="M12 11 V16.5"/>\n'
    '  <path d="M12 7.5 V7.6"/>',
    # 业务语义
    "trending_up": '  <path d="M3.5 16.5 L9.5 10.5 L13.5 14.5 L20.5 7.5"/>\n'
    '  <path d="M15 7.5 H20.5 V13"/>',
    "trending_down": '  <path d="M3.5 7.5 L9.5 13.5 L13.5 9.5 L20.5 16.5"/>\n'
    '  <path d="M15 16.5 H20.5 V11"/>',
    "schedule": '  <path d="M12 3.5a8.5 8.5 0 1 1-0.01 0"/>\n  <path d="M12 7 V12 L15.5 14"/>',
    "history": '  <path d="M3.5 12a8.5 8.5 0 1 0 3-6.5"/>\n  <path d="M3.5 3.5 V8 H8"/>\n'
    '  <path d="M12 7.5 V12 L15 14"/>',
    "send": '  <path d="M21 3 L10.5 13.5"/>\n  <path d="M21 3 L14.5 21 L10.5 13.5 L3 10 Z"/>',
    "inbox": '  <path d="M3.5 13.5 L6 4.5 H18 L20.5 13.5 V19.5 H3.5 Z"/>\n'
    '  <path d="M3.5 13.5 H9 L10.5 16 H13.5 L15 13.5 H20.5"/>',
    "speed": '  <path d="M4 17a9 9 0 0 1 16 0"/>\n  <path d="M12 17 L16 10"/>\n'
    '  <path d="M11 17h0.01"/>\n  <path d="M17.5 12.5h0.01"/>',
}

#: 需要反白版本的图标：主色实心底上的对勾（QSS 勾选框指示器用）。
#: 其余图标一律中性笔画，运行期由 ``icon_pixmap`` 按令牌着色。
INVERSE_STROKE: dict[str, str] = {"check_inverse": "white"}

#: 与 :data:`ICON_BODIES` 同形状的反白图标正文
ICON_BODIES_INVERSE: dict[str, str] = {
    "check_inverse": ICON_BODIES["check"],
}


def write_icons(icon_dir: Path) -> list[Path]:
    """把图标正文写成 SVG 文件，返回写出的文件列表。"""
    icon_dir.mkdir(parents=True, exist_ok=True)
    written: list[Path] = []
    for name, body in sorted(ICON_BODIES.items()):
        path = icon_dir / f"{name}.svg"
        path.write_text(SVG_TEMPLATE.format(body=body), encoding="utf-8")
        written.append(path)
    for name, body in sorted(ICON_BODIES_INVERSE.items()):
        path = icon_dir / f"{name}.svg"
        template = SVG_TEMPLATE.replace('stroke="black"', f'stroke="{INVERSE_STROKE[name]}"')
        path.write_text(template.format(body=body), encoding="utf-8")
        written.append(path)
    return written


def write_qrc(ui_dir: Path, icon_dir: Path) -> Path:
    """写出 .qrc 资源清单（供 pyside6-rcc 编译成 Python 资源模块）。"""
    names = sorted(set(ICON_BODIES) | set(ICON_BODIES_INVERSE))
    entries = "\n".join(
        f'    <file alias="icons/{name}.svg">{_relative(icon_dir / f"{name}.svg", ui_dir)}</file>'
        for name in names
    )
    qrc = (
        '<!DOCTYPE RCC><RCC version="1.0">\n'
        "<qresource prefix=\"/\">\n"
        f"{entries}\n"
        "</qresource>\n"
        "</RCC>\n"
    )
    path = ui_dir / "icons.qrc"
    path.write_text(qrc, encoding="utf-8")
    return path


def _relative(target: Path, base: Path) -> str:
    try:
        return target.relative_to(base).as_posix()
    except ValueError:
        return target.as_posix()


def main() -> int:
    parser = argparse.ArgumentParser(description="生成界面图标静态子集")
    parser.add_argument(
        "--no-qrc",
        action="store_true",
        help="只生成 SVG，不写 .qrc 清单",
    )
    args = parser.parse_args()

    written = write_icons(ICON_DIR)
    print(f"图标资产：{len(written)} 个 → {ICON_DIR}")
    if not args.no_qrc:
        qrc = write_qrc(UI_DIR, ICON_DIR)
        print(f"资源清单：{qrc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
