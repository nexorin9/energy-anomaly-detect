"""设计令牌加载与 QSS 注入（PySide6 桌面端主题层）。

职责边界
--------

* ``design-system/tokens.json`` 是**唯一**的设计事实源：颜色、字号、间距、圆角、
  阴影、动效时长、焦点环全部在里面。
* ``design-system/theme.qss`` 是**模板**：只写 ``{{令牌路径}}`` 占位符，不写裸色值。
* 本模块在运行期把令牌注入模板，得到最终 QSS，再交给 ``QApplication.setStyleSheet``。

为什么用模板而不是直接写死色值
-------------------------------

QSS 不支持 CSS 自定义属性（uis/UI_BASELINE.md §8.2）。可行的做法只有两条：
启动时注入占位符，或在代码里维护一份字典生成 QSS。本项目取第一条，
好处是「改色只改 tokens.json 一处」，QSS 里不会出现散落的裸值，
也能被机检（``cf_ui_ref.py --audit``）逐条核对。

动效与减弱动效
--------------

QSS 没有 transition 属性，动效时长走 ``motion.*`` 令牌，由代码里的
``QPropertyAnimation`` 消费。系统开启减弱动效（prefers-reduced-motion）时，
:meth:`motion_duration_ms` 返回 ``motion.reduced``（0ms），界面只保留透明度变化。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

__all__ = [
    "Theme",
    "ThemeError",
    "default_theme",
    "find_theme_dir",
    "font_families",
    "load_tokens",
    "load_theme",
    "motion_duration_ms",
    "prefers_reduced_motion",
    "render_qss",
    "to_qcolor",
    "token_value",
]

TOKENS_FILENAME = "tokens.json"
TEMPLATE_FILENAME = "theme.qss"
THEME_DIR_ENV = "ENERGY_DETECT_THEME_DIR"
REDUCED_MOTION_ENV = "ENERGY_DETECT_REDUCED_MOTION"

#: ``{{color.primary}}`` 这类占位符；键路径用点号分层。
PLACEHOLDER_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.\-]+)\s*\}\}")

_MOTION_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*ms\s*$", re.IGNORECASE)

#: ``rgba(r, g, b, a)`` 形式的令牌（``color.overlay`` 用），Qt 不直接认这种写法。
_RGBA_RE = re.compile(
    r"rgba\(\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*(\d{1,3})\s*,\s*([0-9]*\.?[0-9]+)\s*\)",
    re.IGNORECASE,
)


class ThemeError(RuntimeError):
    """令牌缺失、模板占位符无法解析、或渲染结果残留占位符时抛出。"""


@dataclass(frozen=True)
class Theme:
    """加载后的主题：令牌字典 + 已渲染的最终 QSS。"""

    directory: Path
    tokens: Dict[str, Any]
    template: str
    qss: str

    def value(self, key: str) -> str:
        """按点号路径取令牌值。"""
        return token_value(self.tokens, key)


def _candidate_dirs(start: Path) -> List[Path]:
    """从 ``start`` 向上逐级找含 design-system/tokens.json 的目录。"""
    found: List[Path] = []
    for parent in [start, *start.parents]:
        candidate = parent / "design-system"
        if (candidate / TOKENS_FILENAME).is_file():
            found.append(candidate)
    return found


def find_theme_dir(start: Optional[Path] = None) -> Path:
    """定位 ``design-system`` 目录。

    查找顺序：环境变量 ``ENERGY_DETECT_THEME_DIR`` → 从 ``start``（默认本文件所在
    包目录）向上逐级回溯 → 抛 :class:`ThemeError`。找不到就报错，不静默退回默认样式。
    """
    env_dir = os.environ.get(THEME_DIR_ENV)
    if env_dir:
        candidate = Path(env_dir).expanduser().resolve()
        if (candidate / TOKENS_FILENAME).is_file():
            return candidate
        raise ThemeError(
            f"环境变量 {THEME_DIR_ENV} 指向 {candidate}，但里面没有 {TOKENS_FILENAME}"
        )

    base = (start or Path(__file__).resolve().parent).resolve()
    candidates = _candidate_dirs(base)
    if not candidates:
        raise ThemeError(
            f"找不到 design-system/{TOKENS_FILENAME}（从 {base} 向上回溯未命中）；"
            f"可用 {THEME_DIR_ENV} 显式指定目录"
        )
    return candidates[0]


def load_tokens(theme_dir: Path) -> Dict[str, Any]:
    """读取令牌 JSON。文件缺失或格式非法都抛 :class:`ThemeError`。"""
    path = Path(theme_dir) / TOKENS_FILENAME
    if not path.is_file():
        raise ThemeError(f"令牌文件不存在：{path}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ThemeError(f"令牌文件读取失败：{path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise ThemeError(f"令牌文件顶层必须是对象：{path}")
    return data


def token_value(tokens: Mapping[str, Any], key: str) -> str:
    """按点号路径取令牌值，例如 ``color.primary``。"""
    node: Any = tokens
    for part in key.split("."):
        if not isinstance(node, Mapping) or part not in node:
            raise ThemeError(f"令牌路径不存在：{key}（缺 {part}）")
        node = node[part]
    if isinstance(node, (Mapping, list)):
        raise ThemeError(f"令牌 {key} 不是标量值")
    return str(node)


def render_qss(template: str, tokens: Mapping[str, Any]) -> str:
    """把模板里的 ``{{令牌路径}}`` 全部替换成令牌值。

    任何一个占位符在令牌里找不到，或替换后仍有残留占位符，都抛
    :class:`ThemeError`——模板与令牌不同步时必须立刻暴露，不能渲染成半成品样式。
    """
    missing: List[str] = []

    def _replace(match: "re.Match[str]") -> str:
        key = match.group(1)
        try:
            return token_value(tokens, key)
        except ThemeError:
            missing.append(key)
            return match.group(0)

    rendered = PLACEHOLDER_RE.sub(_replace, template)
    if missing:
        raise ThemeError("令牌缺失：" + "、".join(sorted(set(missing))))
    leftover = PLACEHOLDER_RE.search(rendered)
    if leftover:
        raise ThemeError(f"渲染后仍有未解析占位符：{leftover.group(0)}")
    return rendered


def load_theme(theme_dir: Optional[Path] = None) -> Theme:
    """加载主题：定位目录 → 读令牌 → 读模板 → 渲染 QSS。"""
    directory = Path(theme_dir).resolve() if theme_dir else find_theme_dir()
    tokens = load_tokens(directory)
    template_path = directory / TEMPLATE_FILENAME
    if not template_path.is_file():
        raise ThemeError(f"主题模板不存在：{template_path}")
    template = template_path.read_text(encoding="utf-8")
    return Theme(
        directory=directory,
        tokens=tokens,
        template=template,
        qss=render_qss(template, tokens),
    )


def to_qcolor(theme: Theme, key: str) -> Any:
    """按令牌路径取 Qt 颜色（``QColor``）。

    支持三种写法：``#RRGGBB``、具名色、``rgba(r, g, b, a)``（``color.overlay``）。
    Qt 的 ``QColor`` 不认 ``rgba()`` 字符串，这里手工解析，保证令牌里的写法
    与 UI 代码里的取色方式一致——界面代码因此不需要出现任何裸色值。
    """
    from PySide6.QtGui import QColor

    value = token_value(theme.tokens, key)
    match = _RGBA_RE.fullmatch(value.strip())
    if match:
        red, green, blue, alpha = match.groups()
        color = QColor(int(red), int(green), int(blue))
        color.setAlphaF(float(alpha))
        return color
    color = QColor(value)
    if not color.isValid():
        raise ThemeError(f"令牌 {key} 不是合法颜色：{value}")
    return color


@lru_cache(maxsize=1)
def default_theme() -> Theme:
    """进程内共享的默认主题（按项目目录定位 ``design-system``）。"""
    return load_theme()


def font_families(theme: Theme, key: str) -> List[str]:
    """把 CSS 风格的字体栈令牌拆成 Qt 的字体族列表。

    ``font.sans`` 是 ``-apple-system, BlinkMacSystemFont, "PingFang SC", …``，
    Qt 需要的是列表，且要剥掉引号。
    """
    raw = token_value(theme.tokens, key)
    families: List[str] = []
    for part in raw.split(","):
        name = part.strip().strip('"').strip("'")
        if name and name not in families:
            families.append(name)
    return families


def prefers_reduced_motion() -> bool:
    """是否按「减弱动效」处理。

    桌面端读环境变量 ``ENERGY_DETECT_REDUCED_MOTION``（1/true/yes 视为开），
    供在没有系统级设置接口时由运维显式降级。
    """
    raw = os.environ.get(REDUCED_MOTION_ENV, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def motion_duration_ms(theme: Theme, key: str, reduced: Optional[bool] = None) -> int:
    """取动效时长（毫秒）。

    ``key`` 取 ``motion.fast`` / ``motion.base`` / ``motion.panel`` / ``motion.view``；
    减弱动效开启时返回 ``motion.reduced``（0ms）。
    """
    if reduced is None:
        reduced = prefers_reduced_motion()
    name = "motion.reduced" if reduced else key
    raw = token_value(theme.tokens, name)
    match = _MOTION_RE.match(raw)
    if not match:
        raise ThemeError(f"动效令牌 {name} 的值不是毫秒数：{raw}")
    return int(float(match.group(1)))


def apply_theme(app: Any, theme: Optional[Theme] = None) -> Theme:
    """把渲染后的 QSS 应用到 ``QApplication``。

    ``app`` 传入的是 Qt 应用对象，本模块不直接依赖厂商 SDK 之外的 Qt API，
    方便在无显示环境下用 ``QT_QPA_PLATFORM=offscreen`` 做离屏验证。
    """
    resolved = theme or load_theme()
    app.setStyleSheet(resolved.qss)
    return resolved
