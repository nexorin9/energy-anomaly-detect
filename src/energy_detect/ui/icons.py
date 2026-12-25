"""界面图标：静态 SVG 子集 + 运行期着色。

设计约束
--------
* **禁 emoji 当图标**：emoji 在各系统字形不一、无法跟随主题着色，因此
  本项目只用自己的静态 SVG 子集（24 网格、2px 线性笔画）。
* **图标不写死颜色**：SVG 只保留笔画与几何，颜色在运行期按令牌着色
  （见 :func:`icon_pixmap`），因此界面改主色时图标一起跟着变。
* **资源双路可用**：``icons.qrc`` 编译出的 ``icons_rc`` 模块让 QSS 可以写
  ``url(:/icons/check.svg)``；若该模块不存在，则回退到磁盘资产目录，
  两种情况下 :func:`icon_pixmap` 的结果一致。

资产来源
--------
``assets/icons/*.svg`` 由 ``scripts/gen_icons.py`` 生成，几何形状为本项目
自绘，只借用 24 网格的绘制语言，不含第三方字体字形数据。
"""

from __future__ import annotations

from pathlib import Path
from typing import Iterable, Optional

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

__all__ = [
    "ICON_DIR",
    "ICON_NAMES",
    "IconError",
    "icon_names",
    "icon_path",
    "icon_pixmap",
    "icon_renderer",
    "resource_ready",
]

#: SVG 资产目录
ICON_DIR = Path(__file__).resolve().parent / "assets" / "icons"

#: QSS 里用到的反白图标（主色实心底上的对勾）
INVERSE_ICONS = ("check_inverse",)


class IconError(LookupError):
    """图标名不存在，或资产文件缺失。"""


def _ensure_resource() -> bool:
    """导入编译好的资源模块（若存在），返回资源是否就绪。"""
    try:
        from . import icons_rc  # noqa: F401  # 导入即注册 :/icons/*
    except Exception:  # pragma: no cover - 资源模块缺失时回退磁盘资产
        return False
    return True


_RESOURCE_READY: Optional[bool] = None


def resource_ready() -> bool:
    """``:/icons/*`` 资源是否已注册（QSS 内联图标依赖它）。"""
    global _RESOURCE_READY
    if _RESOURCE_READY is None:
        _RESOURCE_READY = _ensure_resource()
    return _RESOURCE_READY


def icon_names() -> tuple[str, ...]:
    """可用图标名（按字母序）。"""
    if not ICON_DIR.is_dir():
        return ()
    return tuple(sorted(p.stem for p in ICON_DIR.glob("*.svg")))


#: 模块级快照，供静态检查与清单使用
ICON_NAMES: tuple[str, ...] = icon_names()


def icon_path(name: str) -> Path:
    """图标名 → SVG 资产路径。"""
    path = ICON_DIR / f"{name}.svg"
    if not path.is_file():
        raise IconError(f"图标不存在：{name}（预期路径 {path}）")
    return path


def icon_renderer(name: str) -> QSvgRenderer:
    """图标名 → SVG 渲染器。

    优先走 Qt 资源（``:icons/xxx.svg``），资源不可用时回退磁盘文件。
    """
    renderer = QSvgRenderer()
    if resource_ready():
        from PySide6.QtCore import QFile, QIODevice

        data = QFile(f":/icons/{name}.svg")
        if data.open(QIODevice.OpenModeFlag.ReadOnly):
            payload = bytes(data.readAll())
            data.close()
            renderer.load(payload)
            return renderer
    renderer.load(str(icon_path(name)))
    return renderer


def icon_pixmap(name: str, color: QColor, size: int = 20) -> QPixmap:
    """把图标渲染成按 ``color`` 着色的位图。

    着色用 ``CompositionMode_SourceIn``：只保留图形的 alpha，颜色整体替换，
    所以 SVG 里的笔画颜色不影响最终外观。
    """
    if size <= 0:
        raise ValueError(f"图标尺寸必须为正数，实为 {size}")
    renderer = icon_renderer(name)
    if not renderer.isValid():
        raise IconError(f"图标无法解析：{name}")

    ratio = 2  # 2x 位图，兼顾高分屏与截图清晰度
    pixmap = QPixmap(size * ratio, size * ratio)
    pixmap.setDevicePixelRatio(ratio)
    pixmap.fill(Qt.GlobalColor.transparent)

    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    renderer.render(painter, QRectF(0, 0, size * ratio, size * ratio))
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceIn)
    painter.fillRect(pixmap.rect(), color)
    painter.end()
    return pixmap


def missing_icons(required: Iterable[str]) -> tuple[str, ...]:
    """返回 ``required`` 中并不存在的图标名（自检用）。"""
    available = set(icon_names())
    return tuple(name for name in required if name not in available)


# 导入即注册 :/icons/* 资源：QSS 里 ``url(:/icons/check_inverse.svg)`` 这类
# 引用在控件首次绘制时才会被解析，若资源到那时还没注册，勾选框就画不出对勾。
resource_ready()
