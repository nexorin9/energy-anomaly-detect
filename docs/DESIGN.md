# 设计系统说明（桌面端 · PySide6）

> 面向维护者：这份文档讲清**令牌怎么定的**、**控件覆盖到哪**、**与基线有哪些已知偏离**。
> 界面改色改字号只改 `design-system/tokens.json` 一处，不动 `theme.qss` 与业务代码。

硬约束：`uis/UI_BASELINE.md`（令牌先行、一屏一个主角、七态齐备）。
机检：`python3 ../cf_ui_ref.py --audit .`（当前 0 error）。

---

## 1. 令牌来源与注入机制

| 文件 | 角色 | 谁读它 |
|------|------|--------|
| `design-system/tokens.json` | **唯一设计事实源**：颜色、字号、字重、行高、间距、圆角、阴影、动效时长、焦点环、控件尺寸 | `src/energy_detect/ui/theme.py` |
| `design-system/theme.qss` | **模板**：只写 `{{令牌路径}}` 占位符，不写裸色值 / 裸字号 / 裸间距 | `src/energy_detect/ui/theme.py` |
| `src/energy_detect/ui/theme.py` | 加载器：定位目录 → 读令牌 → 读模板 → 注入 → `QApplication.setStyleSheet` | 桌面程序启动时 |
| `design-system/seed/` | 生成器原始种子（`cf_ui_ref.py --design-system` 产出），保留作溯源，**不参与运行** | 人 |

为什么用模板注入而不是直接写死：QSS 不支持 CSS 自定义属性（基线 §8.2）。
可选方案只有「启动时注入占位符」或「代码里维护字典生成 QSS」，本项目取第一条。
代价是多一个渲染步骤，收益是改色只改一处、QSS 里零裸值、模板与令牌不同步会**立刻报错**
（`ThemeError`）而不是渲染成半成品样式。

启动链路：

```
design-system/tokens.json ──┐
                             ├──> theme.load_theme() ──> theme.qss ──> app.setStyleSheet()
design-system/theme.qss ────┘
```

目录定位顺序：环境变量 `ENERGY_DETECT_THEME_DIR` → 从包目录向上回溯找
`design-system/tokens.json` → 都没有则抛 `ThemeError`（**不静默退回 Qt 默认样式**）。
院内部署时把整个 `design-system/` 随程序分发，用环境变量指过去即可。

## 2. 令牌语义表

### 2.1 颜色（color）

| 令牌 | 取值 | 语义 | 用在哪 |
|------|------|------|--------|
| `color.primary` | `#0891B2` | 机构识别色 | 焦点环、选中指示、链接、图表主系列 |
| `color.primary-strong` | `#0E7490` | 主色加深档 | 实心主按钮底色、选中标签页 |
| `color.primary-strong-hover` | `#0A6A84` | 主按钮悬停态 | `QPushButton[role="primary"]:hover` |
| `color.primary-pressed` | `#08596E` | 主按钮按下态 | `QPushButton[role="primary"]:pressed` |
| `color.primary-soft` | `#E6F6FA` | 主色淡底 | 选中行底色、幽灵按钮悬停底 |
| `color.on-primary` | `#FFFFFF` | 主色上的文字 | 主按钮、焦点环外圈 |
| `color.background` | `#F7F8F8` | 页面底色 | `QMainWindow` / `QDialog` |
| `color.surface` | `#FFFFFF` | 卡片底色 | 表格、卡片、菜单 |
| `color.surface-alt` | `#EFF3F5` | 次级面 | 表头、斑马纹、禁用底 |
| `color.surface-sunken` | `#EDF1F3` | 凹陷面 | 进度条槽、按下态 |
| `color.border` | `#E3E7EA` | hairline 分隔 | 1px 分隔线、表格边框 |
| `color.border-strong` | `#CBD3D9` | 强分隔 | 输入框边框、菜单边框 |
| `color.text` | `#1A1F24` | 正文 | 全局文字色 |
| `color.text-secondary` | `#5B6670` | 次要文字 | 说明、时间、来源、表头 |
| `color.text-placeholder` | `#98A2AC` | 占位 / 禁用 | placeholder、终端截图里的弱化行 |
| `color.text-disabled` | `#B4BCC3` | 禁用文字 | `:disabled` 文字 |
| `color.selection` | `#E6F6FA` | 选中底 | 表格选中行、菜单选中项 |
| `color.skeleton-bar` | `#DFE4E8` | 骨架屏占位条 | 表格与图表的灰度骨架条（骨架阶段唯一的"内容"） |

### 2.2 语义四色（semantic）

| 令牌 | 取值 | 场景 |
|------|------|------|
| `semantic.success` / `-soft` / `on-success` | `#067647` / `#E7F5EE` / `#FFFFFF` | 已闭环、正常、已核查 |
| `semantic.warning` / `-soft` / `on-warning` | `#B54708` / `#FDF0E3` / `#FFFFFF` | 待确认、临界、偏离预警 |
| `semantic.danger` / `-soft` / `on-danger` | `#B42318` / `#FBEAE8` / `#FFFFFF` | 失败、必须处理、破坏性按钮 |
| `semantic.info` / `-soft` / `on-info` | `#175CD3` / `#E8F0FD` / `#FFFFFF` | 提示、说明、只读知会 |
| `semantic.neutral` / `-soft` / `on-neutral` | `#5B6670` / `#EFF3F5` / `#FFFFFF` | 不可判定、坏表挂账等中性态 |

颜色**不单独承载含义**：每个徽标同时带文字（`偏高` / `偏低` / `不可判定`），色盲用户也能读。

### 2.3 字体与排版

| 令牌 | 取值 | 用途 |
|------|------|------|
| `font.sans` | `-apple-system, BlinkMacSystemFont, "PingFang SC", "HarmonyOS Sans SC", "Source Han Sans SC", "Microsoft YaHei", system-ui, sans-serif` | 全局正文（中文系统栈，不联网加载字体） |
| `font.mono` | `"SF Mono", Menlo, Monaco, Consolas, "PingFang SC", monospace` | 数值列、编码列、表格数字列 |
| `font-size.*` | `11 / 12 / 13 / 14 / 16 / 20 / 26 / 32 px` | 界面基数 14px；正文不小于 12px |
| `font-weight.*` | `400 / 500 / 600` | 只用三档，700 以上中文会糊 |
| `line-height.*` | `1.25 / 1.5 / 1.35 / 1.1` | 标题 / 正文 / 表格 / 数字卡 |

### 2.4 间距、圆角、阴影、动效、焦点环、尺寸

| 令牌 | 取值 | 用途 |
|------|------|------|
| `space.*` | `4 / 8 / 12 / 16 / 20 / 24 / 32 / 40 px` | 4 为基数、8 为主格；表格与卡片内边距 |
| `radius.*` | `4 / 6 / 8 / 999 px` | 控件 / 卡片 / 徽标 |
| `shadow.*` | 卡片 / 弹层 / 模态 三级 | QSS 不支持 box-shadow，由代码用 `QGraphicsDropShadowEffect` 消费 |
| `motion.fast / base / panel / view` | `120 / 180 / 240 / 320 ms` | 按钮 / 悬停 / 面板 / 视图切换；**只留这三处动效** |
| `motion.ease-enter / ease-exit / ease-move` | `cubic-bezier(.2,.8,.2,1)` / `cubic-bezier(.4,0,1,1)` / `ease-in-out` | 入场 / 出场 / 位移 |
| `motion.reduced` | `0ms` | 系统开启减弱动效时的时长，只保留透明度变化 |
| `focus.ring-color / ring-width / ring-offset / ring-shadow` | `#0891B2` / `2px` / `2px` / `0 0 0 2px #FFFFFF` | **焦点环四组令牌**，每个可交互控件都要有可见焦点 |
| `size.*` | 控件 `32/36/44`、行高 `36/32/44`、表头 `40`、侧栏 `240`、内容最大宽 `1280`、图标 `14/16/20` | 与基线栅格一致 |

## 3. 控件覆盖清单

`theme.qss` 覆盖 **33 类控件**（`tests/test_theme_tokens.py` 固定抽查其中 26 类），每类可交互控件至少六态：

| 控件 | 默认 | 悬停 | 按下 | 焦点 | 禁用 | 选中 |
|------|------|------|------|------|------|------|
| `QPushButton` | ✓ | ✓ | ✓ | ✓（边框焦点环） | ✓ | — |
| `QPushButton[role="primary"]` | ✓ | ✓ | ✓ | ✓ | ✓ | — |
| `QPushButton[role="danger"]` | ✓ | ✓ | ✓ | ✓ | ✓ | — |
| `QPushButton[role="ghost"]` | ✓ | ✓ | ✓ | ✓ | ✓ | — |
| `QToolButton` | ✓ | ✓ | ✓ | ✓ | ✓ | — |
| `QLineEdit` / `QPlainTextEdit` / `QTextEdit` / `QSpinBox` / `QDateEdit` | ✓ | ✓ | ✓ | ✓ | ✓ | — |
| `QComboBox` | ✓ | ✓ | ✓ | ✓ | ✓ | — |
| `QCheckBox` / `QRadioButton` | ✓ | ✓ | — | ✓ | ✓ | ✓（`:checked`） |
| `QTableView` | ✓ | ✓（行悬停） | — | — | — | ✓（`:selected`） |
| `QHeaderView::section` | ✓ | ✓ | — | — | — | ✓（`:checked`） |
| `QTabBar::tab` | ✓ | ✓ | — | ✓ | ✓ | ✓（`:selected`） |
| `QScrollBar`（纵横） | ✓ | ✓ | ✓ | ✓（handle:focus） | — | — |
| `QListWidget::item` | ✓ | ✓ | — | — | — | ✓（`:selected`） |
| `QMenu::item` | ✓ | ✓（`:selected`） | — | — | ✓ | ✓（`:selected`） |
| `QMenuBar::item` | ✓ | ✓ | — | ✓ | — | — |
| `QToolTip` | ✓ | — | — | — | — | — |
| `QGroupBox` / `QLabel` / `QFrame` / `QMainWindow` / `QDialog` | ✓ | — | — | — | — | — |
| `QStatusBar` / `QProgressBar` / `QSplitter::handle` / `QStackedWidget` / `QTreeView` / `QListWidget` / `QSystemTrayIcon` | ✓ | ✓（handle） | — | ✓（handle:focus） | — | — |

加载态 / 空态 / 错态是**组件级容器**（`src/energy_detect/ui/widgets.py`），颜色从同一批
令牌派生，不另起一套。

一屏一个主角：主屏只有「确认并派单」是 `role="primary"`，其余按钮为默认档或 `ghost` 档。

## 3.1 主屏骨架的组件与角色（id 3 落地）

主屏是三栏工作台，每一栏都是一张 `QFrame#columnSurface` 卡片，标题行统一由
`PanelCard` 生成（标题 + 副标题 + 计数徽标），保证三栏版式完全一致。

| 组件 | 文件 | 承担的事 |
|------|------|----------|
| `MainWindow` | `ui/main_window.py` | 页头 + 三栏 `QSplitter` + 状态栏；不接业务逻辑 |
| `QueueTable` / `QueueTableModel` / `SkeletonDelegate` | `ui/queue_table.py` | 异常队列（7 列）+ 骨架占位绘制 + 分页条（每页 50 条） |
| `DetailPanel` | `ui/detail_panel.py` | 基线折线 + 方向箭头 + 贡献 z 分条 + 证据行表 |
| `DispatchActions` / `DispatchForm` / `ConfirmGate` / `ReceiptHistoryTable` / `PendingQueueView` | `ui/dispatch_panel.py` | 核查单表单 + 人工复核闸门 + 回执历史 + 待发队列 |
| `StatusBadge` / `EmptyState` / `ErrorState` / `LoadingState` / `Toast` / `PanelCard` / `UIPreview` | `ui/widgets.py` | 通用组件与八态预览器 |
| `icon_pixmap` | `ui/icons.py` | 20 个静态 SVG 图标按令牌着色 |

### 三栏与业务状态的对应

| 栏 | 标题 | 内容 | 对应业务段 |
|----|------|------|------------|
| 左 | 本班异常 | 异常队列（表计 / 楼栋 / 期间 / 偏离幅度 / 方向 / 形态 / 异常度） | 待核查候选 |
| 中 | 已派单 | 详情与证据行 + 派单动作（表单 + 闸门 + 确认并派单） | 从待核查走到已派单 |
| 右 | 已核查 | 回执历史 + 待发队列 | 派单后的回执与结案 |

与 `docs/concepts/visual-target.md` 的成形态描述有一处差异：视觉目标把「派单与回执」
整块放在右栏，实际实现把**派单动作**放在中栏（与详情同屏，看完证据就能派单），
右栏只留回执与待发。主角仍是中栏的详情与证据行。

### 骨架屏（skeleton）不是占位符

表格与图表在没有真实数据时画**灰度骨架条**（`color.skeleton-bar`），而不是空白表格：
用户一进主屏就能看清列顺序、列宽、数值列的对齐方向。`QueueTableModel.skeleton`
为真时 delegate 画骨架条；`set_rows()` 灌入真实行后自动切回真实绘制。

### 图标

`assets/icons/*.svg` 由 `scripts/gen_icons.py` 生成（24 网格、2px 线性笔画、
几何形状自绘），`icons.qrc` 编译成 `ui/icons_rc.py` 后可在 QSS 里写
`url(:/icons/check_inverse.svg)`。重新生成：

```bash
python3 scripts/gen_icons.py
pyside6-rcc src/energy_detect/ui/icons.qrc -o src/energy_detect/ui/icons_rc.py
```

图标颜色在运行期由 `icon_pixmap(name, color, size)` 按令牌着色（`SourceIn` 合成，
只保留 alpha），因此改主色时图标一起变；**不用 emoji 当图标**。

## 4. 与 `uis/UI_BASELINE.md` 的已知偏离

| # | 基线条款 | 偏离内容 | 原因与补偿 |
|---|---------|---------|-----------|
| 1 | 焦点环 `outline: 2px solid` | QSS **不支持** `outline`，焦点可见样式改用 `border: 2px solid color.primary` | 任何控件都不出现 `outline: none` 了事；边框加粗会让内边距变化，改用 `padding` 补偿 1px |
| 2 | Web 端 `@media (prefers-reduced-motion)` | QSS **无** transition，也无该媒体查询 | 动效时长走 `motion.*` 令牌，由 `QPropertyAnimation` 消费；`theme.motion_duration_ms()` 在减弱动效时返回 `motion.reduced`（0ms），只保留透明度 |
| 3 | `box-shadow` 分层 | QSS **不支持** box-shadow | 阴影令牌保留在 `tokens.json`，由代码用 `QGraphicsDropShadowEffect` 消费；只保留卡片 / 弹层 / 模态三级，不超过三级 |
| 4 | `font-variant-numeric: tabular-nums` | QSS **不支持**该属性（写了 Qt 会报 `Unknown property`，每次样式解析都刷一遍） | Qt 端等效做法：数值列表格挂动态属性 `numericColumns="true"`，`QTableView[numericColumns="true"]` 换等宽字体族 `font.mono`，列内数字不跳位 |
| 5 | 主色 `#0891B2` 用于主按钮 | `#0891B2` 与白字对比度约 3.7:1，低于正文 4.5:1 | 实心主按钮底色改用同色系加深档 `color.primary-strong`（`#0E7490`，对比度约 5.4:1），`color.primary` 保留给焦点环、选中指示与图表系列 |
| 6 | 间距走 CSS `gap` | QSS **不支持** `gap`，控件间距靠布局 `margin` / `spacing` | 间距令牌仍由 `tokens.json` 统一给出，代码里不写裸值 |
| 7 | 生成器种子（深色玻璃拟态 + Fira Code + `#1E293B`） | **已弃用**，不参与运行 | 按基线逐条改写为浅色 + 中文系统栈 + `#0891B2`；原种子保留在 `design-system/seed/` 仅作溯源 |
| 8 | 勾选框指示器用 `url(:/icons/check.svg)` | 该资产名为 `check_inverse.svg`（反白笔画，才能压在主色实心底上） | QSS 已改指 `check_inverse.svg`；资源在 `ui/icons.py` **导入时**注册，避免控件首次绘制时资源还没注册、对勾画不出来 |

对比度抽检：正文 `#1A1F24` on `#F7F8F8` ≈ 15:1；次要文字 `#5B6670` on `#F7F8F8` ≈ 5.4:1；
主按钮 `#FFFFFF` on `#0E7490` ≈ 5.4:1；语义色文字均取其 `-soft` 淡底上的深色字，均 ≥ 4.5:1。

## 5. 改设计的操作路径

| 想改什么 | 改哪里 | 注意 |
|---------|--------|------|
| 主色 / 语义色 | `design-system/tokens.json` → `color` / `semantic` | 主按钮用 `primary-strong`，别直接改 `primary` |
| 字号阶梯 | `tokens.json` → `font-size` | 正文不小于 12px；表格正文 13px |
| 间距 | `tokens.json` → `space` | 必须是 4 的倍数 |
| 圆角 / 阴影 | `tokens.json` → `radius` / `shadow` | 阴影不超过三级 |
| 动效时长 | `tokens.json` → `motion` | 只保留三处动效（按钮按下、面板进出、视图切换） |
| 某个控件长相 | `design-system/theme.qss` | 只写占位符，不写裸值 |
| 新增控件样式 | 先在 `tokens.json` 补令牌，再在 `theme.qss` 引用 | 不允许在 QSS 里直接写 `#RRGGBB` |

## 6. 自检

```bash
# 令牌与模板一致性（15 条断言：分组、主色、字体栈、语义四色、间距栅格、
# 动效四档、焦点环四组、控件覆盖、六态、无裸色值、占位符全部可解析）
python3 -m pytest tests/test_theme_tokens.py -q

# 主屏骨架（三栏结构、一屏一个主角、确认闸门、八态预览、图标与资源、零裸色值）
python3 -m pytest tests/test_ui_skeleton.py -q

# 机检（裸色值 / emoji 图标 / 焦点态 / Qt QSS 覆盖 / 截图证据）
python3 ../cf_ui_ref.py --audit .

# 重新采集主屏真实截图（真实窗口渲染，不是设计稿）
python3 scripts/capture_ui_skeleton.py
```
