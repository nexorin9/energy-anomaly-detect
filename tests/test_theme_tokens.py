"""设计令牌与 QSS 模板的一致性测试。

守住三条硬约束：

1. 令牌文件存在且分组齐全，主色/字体/语义色/间距/动效/焦点环按基线取值；
2. ``theme.qss`` 里没有裸色值与裸字号，全部走 ``{{令牌路径}}`` 占位符；
3. 模板里的每个占位符都能在令牌里找到，渲染后无残留占位符。
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path

import pytest

from energy_detect.ui import theme as theme_mod

PROJECT_ROOT = Path(__file__).resolve().parents[1]
THEME_DIR = PROJECT_ROOT / "design-system"
TOKENS_PATH = THEME_DIR / "tokens.json"
TEMPLATE_PATH = THEME_DIR / "theme.qss"

#: theme.qss 必须覆盖的控件类（uis/UI_BASELINE.md §8.1 要求十类以上）
REQUIRED_WIDGETS = [
    "QMainWindow",
    "QWidget",
    "QLabel",
    "QGroupBox",
    "QPushButton",
    "QToolButton",
    "QLineEdit",
    "QComboBox",
    "QSpinBox",
    "QCheckBox",
    "QRadioButton",
    "QTableView",
    "QHeaderView",
    "QTreeView",
    "QListWidget",
    "QTabWidget",
    "QTabBar",
    "QScrollBar",
    "QToolTip",
    "QMenu",
    "QMenuBar",
    "QStatusBar",
    "QProgressBar",
    "QSplitter",
    "QStackedWidget",
    "QSystemTrayIcon",
]

#: 六个必备状态伪类
REQUIRED_STATES = [":hover", ":pressed", ":focus", ":disabled", ":checked", ":selected"]


@pytest.fixture(scope="module")
def tokens() -> dict:
    assert TOKENS_PATH.is_file(), f"缺少令牌文件：{TOKENS_PATH}"
    return json.loads(TOKENS_PATH.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def template() -> str:
    assert TEMPLATE_PATH.is_file(), f"缺少主题模板：{TEMPLATE_PATH}"
    return TEMPLATE_PATH.read_text(encoding="utf-8")


def test_tokens_file_has_all_groups(tokens: dict) -> None:
    for group in (
        "color",
        "semantic",
        "font",
        "font-size",
        "font-weight",
        "line-height",
        "space",
        "radius",
        "shadow",
        "motion",
        "focus",
        "size",
    ):
        assert group in tokens, f"令牌缺少分组：{group}"
        assert isinstance(tokens[group], dict) and tokens[group], f"分组为空：{group}"


def test_primary_color_and_font_stack_follow_baseline(tokens: dict) -> None:
    assert tokens["color"]["primary"] == "#0891B2"
    sans = tokens["font"]["sans"]
    for family in ("PingFang SC", "HarmonyOS Sans SC", "Source Han Sans SC", "Microsoft YaHei"):
        assert family in sans, f"中文字体栈缺 {family}"
    assert "Fira" not in json.dumps(tokens, ensure_ascii=False), "生成器种子的技术感字体未清除"


def test_semantic_four_colors_present(tokens: dict) -> None:
    semantic = tokens["semantic"]
    assert semantic["success"] == "#067647"
    assert semantic["warning"] == "#B54708"
    assert semantic["danger"] == "#B42318"
    assert semantic["info"] == "#175CD3"
    for name in ("success", "warning", "danger", "info"):
        assert f"{name}-soft" in semantic
        assert f"on-{name}" in semantic


def test_spacing_grid_is_four_px_base(tokens: dict) -> None:
    for key, raw in tokens["space"].items():
        value = raw.replace("px", "").strip()
        assert float(value).is_integer(), f"间距不是整数像素：{key}={raw}"
        assert int(value) % 4 == 0, f"间距不落在 4px 栅格：{key}={raw}"
    assert tokens["space"]["2"] == "8px"


def test_motion_durations_and_focus_ring(tokens: dict) -> None:
    motion = tokens["motion"]
    assert motion["fast"] == "120ms"
    assert motion["base"] == "180ms"
    assert motion["panel"] == "240ms"
    assert motion["view"] == "320ms"
    assert motion["reduced"] == "0ms"
    focus = tokens["focus"]
    assert len(focus) == 4, "焦点环应为四组令牌"
    for key in ("ring-color", "ring-width", "ring-offset", "ring-shadow"):
        assert key in focus


def test_font_size_ladder_starts_at_11(tokens: dict) -> None:
    sizes = tokens["font-size"]
    assert sizes["2xs"] == "11px"
    assert sizes["base"] == "14px"
    assert sizes["3xl"] == "32px"
    for key, raw in sizes.items():
        assert raw.endswith("px")
        assert int(raw[:-2]) >= 11, f"字号低于 11px：{key}"


def test_theme_template_has_no_bare_hex_or_px_font(template: str) -> None:
    assert not re.search(r"#[0-9a-fA-F]{6}\b", template), "模板里出现裸色值"
    assert not re.search(r"font-size\s*:\s*\d+px", template), "模板里出现裸字号"


def test_theme_template_covers_widgets_and_states(template: str) -> None:
    covered = set(re.findall(r"\b(Q[A-Za-z]+)\b", template))
    missing = [w for w in REQUIRED_WIDGETS if w not in covered]
    assert not missing, f"theme.qss 未覆盖控件：{missing}"
    assert len(REQUIRED_WIDGETS) >= 10
    for state in REQUIRED_STATES:
        assert state in template, f"theme.qss 缺状态：{state}"


def test_every_placeholder_resolves(template: str, tokens: dict) -> None:
    keys = theme_mod.PLACEHOLDER_RE.findall(template)
    assert keys, "模板里没有占位符，令牌根本没被使用"
    for key in set(keys):
        assert theme_mod.token_value(tokens, key) != ""
    assert len(set(keys)) >= 30, f"占位符只有 {len(set(keys))} 个，令牌覆盖不足"


def test_render_qss_has_no_leftover_placeholder(template: str, tokens: dict) -> None:
    rendered = theme_mod.render_qss(template, tokens)
    assert "{{" not in rendered
    assert tokens["color"]["primary"] in rendered
    assert tokens["font"]["sans"] in rendered


def test_render_qss_reports_missing_token(template: str, tokens: dict) -> None:
    broken = template.replace("{{color.primary}}", "{{color.does-not-exist}}", 1)
    with pytest.raises(theme_mod.ThemeError) as excinfo:
        theme_mod.render_qss(broken, tokens)
    assert "color.does-not-exist" in str(excinfo.value)


def test_load_theme_from_project_root() -> None:
    loaded = theme_mod.load_theme(THEME_DIR)
    assert loaded.directory == THEME_DIR
    assert loaded.value("color.primary") == "#0891B2"
    assert "QPushButton" in loaded.qss


def test_find_theme_dir_walks_up_from_package() -> None:
    found = theme_mod.find_theme_dir(Path(__file__).resolve().parent)
    assert found == THEME_DIR


def test_motion_duration_ms_and_reduced_motion(tokens: dict, template: str) -> None:
    loaded = theme_mod.load_theme(THEME_DIR)
    assert theme_mod.motion_duration_ms(loaded, "motion.fast", reduced=False) == 120
    assert theme_mod.motion_duration_ms(loaded, "motion.panel", reduced=False) == 240
    assert theme_mod.motion_duration_ms(loaded, "motion.view", reduced=True) == 0


def test_template_documents_reduced_motion_and_tabular_nums(template: str) -> None:
    assert "prefers-reduced-motion" in template
    assert "tabular-nums" in template


def test_rendered_qss_parses_in_qt_without_error(capfd) -> None:
    """渲染出的 QSS 必须能被 Qt 真正解析（离屏跑一遍控件）。"""
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtWidgets import QApplication, QPushButton, QTableView

    app = QApplication.instance() or QApplication([])
    loaded = theme_mod.load_theme(THEME_DIR)
    theme_mod.apply_theme(app, loaded)

    button = QPushButton("确认并派单")
    button.setProperty("role", "primary")
    table = QTableView()
    button.show()
    table.show()

    captured = capfd.readouterr()
    noise = " ".join([captured.out, captured.err])
    assert "Could not parse stylesheet" not in noise
    assert "Unknown property" not in noise
    assert app.styleSheet() == loaded.qss

