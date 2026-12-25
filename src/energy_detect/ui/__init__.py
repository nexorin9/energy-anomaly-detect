"""桌面端界面层（PySide6）。

模块分工：

* ``theme`` —— 设计令牌加载与 QSS 注入（颜色/字号/间距的唯一来源）
* ``icons`` —— 静态 SVG 图标子集与运行期着色
* ``widgets`` —— 通用组件：状态徽标、空态/错态/加载态、Toast、卡片容器
* ``queue_table`` —— 异常队列表（模型 + 自绘 delegate + 分页条）
* ``detail_panel`` —— 详情面板（基线折线 + 方向箭头 + 贡献条 + 证据行表）
* ``dispatch_panel`` —— 派单与回执（表单 + 确认闸门 + 回执历史 + 待发队列）
* ``main_window`` —— 主窗口（三栏工作台）

``theme`` 与 ``icons`` 之外的模块都依赖 PySide6，因此这里用惰性 ``__getattr__``
暴露，避免只想读令牌时也被迫拉起 Qt 运行时。
"""

from __future__ import annotations

from .theme import Theme, ThemeError, apply_theme, load_theme, motion_duration_ms

__all__ = [
    "MainWindow",
    "Theme",
    "ThemeError",
    "apply_theme",
    "load_theme",
    "motion_duration_ms",
]


def __getattr__(name: str):
    """惰性暴露依赖 Qt 的界面入口。"""
    if name == "MainWindow":
        from .main_window import MainWindow

        return MainWindow
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
