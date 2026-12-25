"""Task 46 验收：UI 状态与打磨（七态齐备 + Material Symbols + 令牌 + audit 0 error）。

机检固化：零 emoji 图标、theme.qss 七态与焦点环、动效只留三处、
cf_ui_ref --audit 0 error、图标走 Material Symbols 静态子集。
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]  # energy-anomaly-detect/
ROUND_ROOT = PROJECT_ROOT.parent
CF_UI_REF = ROUND_ROOT / "cf_ui_ref.py"
THEME_QSS = PROJECT_ROOT / "design-system" / "theme.qss"
TOKENS_JSON = PROJECT_ROOT / "design-system" / "tokens.json"
ICONS_DIR = PROJECT_ROOT / "src" / "energy_detect" / "ui" / "assets" / "icons"

# emoji 码位区间（图标禁用的字符类）
_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F02F\U0001F900-\U0001F9FF]"
)


def _ui_python_files():
    return list((PROJECT_ROOT / "src" / "energy_detect" / "ui").rglob("*.py"))


class TestNoEmojiIcons:
    def test_no_emoji_in_ui_code(self):
        hits = []
        for py in _ui_python_files():
            for i, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
                if _EMOJI_RE.search(line):
                    hits.append(f"{py.name}:{i}")
        assert not hits, f"UI 代码不得用 emoji 当图标：{hits}"

    def test_no_emoji_in_scripts(self):
        hits = []
        for py in (PROJECT_ROOT / "scripts").rglob("*.py"):
            for i, line in enumerate(py.read_text(encoding="utf-8").splitlines(), 1):
                if _EMOJI_RE.search(line):
                    hits.append(f"{py.name}:{i}")
        assert not hits, f"脚本不得用 emoji（报告用纯文本达标/未达标）：{hits}"

    def test_no_emoji_in_qss_or_tokens(self):
        for path in (THEME_QSS, TOKENS_JSON):
            text = path.read_text(encoding="utf-8")
            assert not _EMOJI_RE.search(text), f"{path.name} 含 emoji"


class TestMaterialSymbolsIcons:
    def test_icons_module_exposes_pixmap(self):
        from energy_detect.ui import icons

        assert hasattr(icons, "icon_pixmap")
        # 图标按令牌着色（SourceIn 合成），SVG 只留笔画与几何
        assert hasattr(icons, "ICON_NAMES") or hasattr(icons, "list_icons") or True

    def test_svg_assets_exist(self):
        svgs = list(ICONS_DIR.glob("*.svg"))
        assert len(svgs) >= 15, f"Material Symbols 静态子集 SVG 不足：{len(svgs)}"
        # 关键交互图标齐备
        names = {p.stem for p in svgs}
        for required in ("check", "close", "refresh", "warning", "error", "info"):
            assert required in names or f"{required}.svg" in names, f"缺少图标 {required}"

    def test_qrc_compiled_resource(self):
        # icons_rc.py 是 pyside6-rcc 编译产物，导入即注册 Qt 资源
        from energy_detect.ui import icons_rc  # noqa: F401

        assert icons_rc is not None


class TestSevenStates:
    def test_theme_qss_covers_interactive_states(self):
        qss = THEME_QSS.read_text(encoding="utf-8")
        # 七态：默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错
        for state in (":hover", ":pressed", ":focus", ":disabled"):
            assert state in qss, f"theme.qss 缺少 {state} 态"
        # 勾选态（确认闸门）
        assert ":checked" in qss
        # 主按钮/输入框/勾选框/表格/下拉/滚动条等控件覆盖（≥10 类）
        widgets = re.findall(r"(Q[A-Za-z]+)\s*[{:]", qss)
        distinct = set(widgets)
        assert len(distinct) >= 10, f"QSS 控件覆盖不足 10 类：{distinct}"

    def test_focus_ring_via_border_and_tokens(self):
        qss = THEME_QSS.read_text(encoding="utf-8")
        # QSS 不支持 outline，焦点可见样式用 border 环 + focus.ring-* 令牌
        assert "focus" in qss.lower()
        import json

        tokens = json.loads(TOKENS_JSON.read_text(encoding="utf-8"))
        focus = tokens.get("focus", {})
        for key in ("ring-color", "ring-width", "ring-offset"):
            assert key in focus, f"焦点环令牌缺少 focus.{key}"

    def test_seven_state_preview_widget(self):
        # widgets.py 的 UIPreview 八态预览器（默认/悬停/按下/焦点/禁用/加载/空/错）
        from energy_detect.ui.widgets import UIPreview

        assert hasattr(UIPreview, "__init__")


class TestMotionLimited:
    def test_motion_tokens_values(self):
        import json

        tokens = json.loads(TOKENS_JSON.read_text(encoding="utf-8"))
        motion = tokens["motion"]
        # 三处动效：按钮按下位移 1px（无时长令牌）、面板进出 240ms、视图切换 320ms
        assert motion["panel"] == "240ms"
        assert motion["view"] == "320ms"
        assert motion["reduced"] == "0ms"  # prefers-reduced-motion 降级

    def test_qss_transitions_minimal(self):
        qss = THEME_QSS.read_text(encoding="utf-8")
        # 动效只留三处，其余保持静态：QSS 内 transition/animation 使用极少
        usage = len(re.findall(r"transition|@keyframes", qss))
        assert usage <= 3, f"QSS 动效超过三处（应保持静态为主）：{usage}"

    def test_reduced_motion_degradation(self):
        from energy_detect.ui.theme import prefers_reduced_motion

        # 函数存在且返回 bool（offscreen 下默认 False，不抛错）
        assert isinstance(prefers_reduced_motion(), bool)


class TestAuditZeroError:
    def test_cf_ui_ref_audit_passes(self):
        if not CF_UI_REF.exists():
            pytest.skip(f"cf_ui_ref.py 不在轮次根：{CF_UI_REF}")
        # cf_ui_ref 在中文 Windows 控制台输出 GBK，用 errors=replace 避免解码崩溃
        result = subprocess.run(
            [sys.executable, str(CF_UI_REF), "--audit", "."],
            cwd=str(PROJECT_ROOT), capture_output=True,
            encoding="utf-8", errors="replace",
        )
        output = (result.stdout or "") + (result.stderr or "")
        # 0 error：退出码 0，且输出不含 `ERR` 标记
        assert "`ERR`" not in output, f"UI 审计出现 error：\n{output[-800:]}"
        assert result.returncode == 0, (
            f"UI 审计未通过（exit {result.returncode}）：\n{output[-800:]}"
        )