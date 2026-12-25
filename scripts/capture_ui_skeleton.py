#!/usr/bin/env python3
"""采集主屏灰度骨架的**真实运行截图**。

截图来自离屏渲染的真实主窗口（``MainWindow.grab()``），不是设计稿，也不是
手写图片；落到 ``docs/screenshots/``，供 README 的「概念 / 实测对照」引用。

同时在终端打印「一屏一个主角」的自检结果：主屏上 ``role="primary"`` 的按钮
必须只有一个，且是「确认并派单」。

用法
----
```bash
python3 scripts/capture_ui_skeleton.py
```
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from PySide6.QtWidgets import QApplication  # noqa: E402

from energy_detect.ui.main_window import MainWindow  # noqa: E402
from energy_detect.ui.theme import apply_theme, default_theme  # noqa: E402

SHOTS_DIR = PROJECT_ROOT / "docs" / "screenshots"


def capture(app: QApplication, size: tuple[int, int], filename: str, focus_primary: bool = False) -> Path:
    """渲染主窗口并保存截图，返回文件路径。"""
    window = MainWindow()
    window.resize(*size)
    window.show()
    if focus_primary:
        # 勾上人工复核闸门 → 主按钮点亮 → 聚焦它，截到真实焦点环
        window.dispatch_actions.gate.set_confirmed(True)
        window.dispatch_actions.dispatch_button.setFocus()
    for _ in range(8):
        app.processEvents()

    primary = window.primary_buttons()
    enabled = [b.text() for b in primary if b.isEnabled()]
    print(f"  主按钮数：{len(primary)} → {[b.text() for b in primary]}（可用：{enabled}）")

    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    target = SHOTS_DIR / filename
    pixmap = window.grab()
    if not pixmap.save(str(target)):
        raise RuntimeError(f"截图保存失败：{target}")
    print(f"  已保存 {target.relative_to(PROJECT_ROOT)}（{pixmap.width()}x{pixmap.height()}）")
    window.close()
    window.deleteLater()
    return target


def main() -> int:
    app = QApplication.instance() or QApplication([])
    apply_theme(app, default_theme())

    print("采集主屏灰度骨架截图：")
    capture(app, (1440, 900), "ui-skeleton-1440x900.png")
    capture(app, (1440, 900), "ui-skeleton-confirm-gate.png", focus_primary=True)
    capture(app, (1280, 800), "ui-skeleton-1280x800.png")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
