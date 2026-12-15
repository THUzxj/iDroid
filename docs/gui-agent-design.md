# 探索式 GUI 测试 agent 设计方案

依据：[自动化 GUI 测试调研（2025–2026）](https://claude.ai/artifact/XKsECxZrkDNQame75jqtsC)、[问题全景与测试优先级](test-priorities.md)，以及 `origin/main`（`11744a3`）上的 `tools/panel.py`、`scripts/triage-log.sh`、`gpu/perf/drag.sh`、`guest/installer/idroid-installd.m`、`app/src/dev/idroid/panel/PanelView.java` 和 ikernel、gpu-host 的日志格式。

## 概要

agent 在已经启动的 iDroid 上自动操作 iOS（及 Android 外壳界面），发现崩溃、卡死、渲染错误与系统行为异常后，自动保存证据、去重，并缩减出最短复现步骤。

核心设计选择：

- **效果和复用优先，不以低成本作为硬约束。** 允许 agent（Claude Code / Codex 等具备多模态能力的 Coding Agent）高频甚至逐步骤看图、规划动作和做视觉判定，优先保证覆盖率、深层交互能力和视觉检出率，不再硬性限制 agent 的介入比例。
- **优先复用现有手机 UI 测试工具，自研只补 iDroid 独有部分。** 操作与回归尽量复用 Mobile MCP、Maestro / Maestro MCP、Airtest、OpenCV 等成熟工具；iDroid 侧重点建设“设备桥接（ADB / panel 链路）、iOS 控件树桥接、`ikernel.log` / `gpu-host` 日志判定、证据归档与缩减”。
- **两条执行路径互补。**
  - **Agent 主动驱动**：由 Coding Agent 通过 MCP / CLI 直接看画面（以及未来的 iOS 控件树）完成深度功能探索、视觉巡检和定向复现，并将有效路径固化为 Maestro YAML 或 `repro.sh` 回归用例。
  - **无人值守自动遍历**：本地状态图探索（或接入控件树后的 Fastbot / Kea2 / DroidBot）负责长时间压力遍历；遇到新页面、卡住或可疑画面时随时交给 agent 处理。
- **继续保留两条与成本无关的工程原则：**
  1. **判定和探索分开**（GUITester / GUIPilot）：动作选择与缺陷判定解耦，避免探索策略影响判定口径。
  2. **能用日志判定的不用截图**：iDroid 的崩溃、abort、管线被拒、jetsam 都有固定格式的日志行，日志判定更快、无歧义，视觉判定则重点覆盖日志看不到的渲染和显示缺陷。

本方案依赖 P1 巡检脚本里的设备控制和日志判定，可以在 P1 基础上逐步演进；短期内也可以先用 Mobile MCP + ADB + 日志脚本快速跑通定向调试闭环。

## 目标与范围

| 目标 | 指标 |
| --- | --- |
| 发现 P1 固定路径之外的崩溃、卡死、显示错误 | 每次运行发现的新签名数 |
| 覆盖系统 App 及重点三方 App 的深层交互路径 | 每个 App 覆盖的页面/状态数与任务完成率 |
| 每个发现都能复现 | 复现率：回放 3 次中成功的次数 |
| 误报少到值得人工过目 | 每小时误报数，目标 ≤ 1 |

不做的事：

- 不判断 App 的业务规则是否符合产品预期，只关注 iDroid 能负责的问题：崩溃、卡死、渲染、输入与系统行为。
- 不自动开 GitHub issue，只生成草稿，由人确认后提交。

## 约束

| 约束 | 影响 | 对策 |
| --- | --- | --- |
| 当前 Android 侧看不到 iOS 控件树 | `PanelView` 是 `SurfaceView`，`uiautomator dump` 只能看到 Android 外壳视图，看不到 iOS 内部控件 | 短期走纯视觉（多模态 agent 看图 + OCR + 图像匹配）；中期在 iDroid 内补齐 **iOS AX 控件树桥接**（见下文），让主流 Android 测试工具也能直接识别 iOS 控件 |
| 有些手机限制 ADB 注入输入 | `drag.sh` 注释写明某机型上 `adb shell input` 不能注入，要用 `su` | 先探测 `input tap` 是否生效；不行就改用 `su -c input`，或退回 panel 链路的 `touch()` |
| 截图坐标要换算 | `screencap` 截的是整个 Android 屏幕，包括状态栏、导航栏和 iOS 画面外的留边 | 启动时自动找出 iOS 画面矩形；动作统一用 iOS 画面内的 0–1 坐标，再换算成屏幕坐标 |
| 每步都要等画面稳定 | `screencap` 约几百毫秒，panel 的 `settled()` 最多等 1.5 秒 | 常规步进约 1–2 秒；渲染/动画场景结合 panel 帧到达时间判断稳定 |
| 长跑会话上下文会膨胀 | 不限成本后仍需避免单会话上下文过长导致推理质量下降 | 状态图、经验记忆、发现记录都存文件，不堆在上下文里；按 App 或轮次切分会话 |
| 状态会被污染 | 探索会改设置、删数据 | 每轮从干净 Data 卷开始，设置危险区黑名单（OCR 或控件树文本匹配） |
| 仓库规则与隐私合规 | 截图和图像模板含 Apple 界面，不能提交进仓库，也应避免随意上传给不受控的第三方云服务 | 产物和模板全部放 `work/explore/`；视觉判定优先用当前 Coding Agent 自身的多模态能力；代码文件加 `SPDX-License-Identifier: GPL-3.0-or-later` |

## iOS 控件树接入可行性与方案

> 面向 Fastbot / Kea2 / DroidBot 及 Android 测试生态的详细桥接架构、字段映射与分阶段验证计划，见单独文档：[iOS 控件树桥接设计方案](ios-accessibility-bridge-design.md)。

### 1. 常规 iOS 测试中能否获取控件树

**可以，且这是 iOS UI 自动化测试的标准机制。** XCUITest、WebDriverAgent（Appium / Maestro iOS 底层）并不是直接读目标 App 的 `UIView` 内存，而是通过 iOS 的 **Accessibility（AX）IPC 机制**：

- 开启应用级无障碍（`_AXSApplicationAccessibilitySetEnabled(true)`）后，UIKit、SwiftUI、WebKit 进程会自动加载系统无障碍 bundle（如 `UIKit.axbundle`），通过 `AXRuntime` 的 Mach 端口对外暴露 `AXUIElement` 树。
- 外部进程（如 `testmanagerd`、VoiceOver）通过 `AXRuntime.framework` / `AccessibilityUtilities.framework`（`AXUIElementCreateSystemWide`、`AXElement`、`AXSpringBoardServer`、`AXBackBoardServer`）跨进程查询当前前台应用及所有可见控件的 `label`、`identifier`、`value`、`traits`、屏幕 `frame` 和父子层级。

### 2. 加到 iDroid 项目里的可行性

**技术上可行，且 iDroid 已有关键基础设施：**

1. **无签名与私有 entitlement 壁垒**：`kernel/codesign.cpp` 读取 Mach-O 的 XML entitlements 但不校验签名，ad-hoc 签名即可携带 `platform-application`、`com.apple.private.security.no-sandbox` 及无障碍相关私有 entitlement（参考 `guest/installer/entitlements.plist`）。
2. **已有 guest 进程调用私有无障碍框架的先例**：`guest/installer/idroid-installd.m` 已经直接 `dlopen` `/System/Library/PrivateFrameworks/AccessibilityUtilities.framework/AccessibilityUtilities`（调用 `AXSpringBoardServer` 打开控制中心/通知中心）和 `/usr/lib/libAccessibility.dylib`（调用 `_AXSAssistiveTouchSetEnabled` 并发送 Darwin 通知）。
3. **已有成熟的 Guest ↔ Host 通道**：`guest/` 下已有 `installer`、`clipboard`、`audio`、`camera`、`dns` 等守护进程，可通过 `ikernel` 虚拟设备（`/dev/idroid-*`）、FIFO 或本地 socket 与 Android App / 宿主机工具通信。

### 3. 两阶段接入方案

- **阶段 A：Guest AX 导出服务（改动小，优先验证）**
  - 在 `guest/` 新增轻量测试守护进程（或作为测试模式开关，默认关闭），调用 `_AXSApplicationAccessibilitySetEnabled(true)`，通过 `dlopen` / `NSClassFromString` 访问 `AXRuntime` / `AccessibilityUtilities`：
    - 查询当前前台应用（PID、Bundle ID）——顺带彻底解决“如何可靠知道当前前台 App”的问题；
    - 递归抓取当前窗口的 `AXElement` 树，序列化为 JSON（含控件类型、label、identifier、value、归一化 0–1 坐标、可点击状态），通过本地 socket / 管道暴露给宿主机测试脚本或 MCP。
  - **合规写法**：与 `guest/installer/idroid-installd.m` 一致，仅在运行时通过 `dlopen` / `dlsym` / Obj-C 前向声明调用，不从固件复制任何私有头文件或源码。
- **阶段 B：桥接到 Android `AccessibilityNodeProvider`（复用整个 Android 测试生态）**
  - 在 `app/src/dev/idroid/panel/PanelView.java`（继承 `SurfaceView`）中重写 `getAccessibilityNodeProvider()`，将阶段 A 传来的 iOS 控件树按 `PanelView` 的显示矩形、留边和缩放矩阵换算为 Android 屏幕绝对坐标，作为虚拟 `AccessibilityNodeInfo` 节点暴露出来。
  - 完成后，`adb shell uiautomator dump` 即可直接看到 iOS 内部控件树，**Maestro、Mobile MCP、Appium、uiautomator2、Fastbot、Kea2** 等依赖 Android 控件树的工具都能直接定位和操作 iOS 界面。

### 4. 边界与待验证风险

- **系统 daemon 依赖**：`tools/fwprep/launchd.go` 当前禁用了 `com.apple.AccessibilityUIServer` 和 `com.apple.accessibility.axassetsd`。`AXRuntime` 查询前台 App 主要走 `backboardd`、`SpringBoard` 和目标 App 自身端口，但需在 iOS 27.2.1 固件上实测是否需要解禁其中某个 daemon，以及 `ikernel` 是否存在缺失的 Mach/MIG 接口（用 `--log missing` 检查）。
- **默认完全关闭，普通用户零性能影响**：开启无障碍会让 App 加载 `*.axbundle` 并增加少量内存/CPU 开销，可能影响性能基准或边界 jetsam 行为。因此整个桥接做成**严格显式 opt-in 开关**：普通非开发者用户使用时，`fwprep` 不在 `launchd.plist` 注册 `dev.idroid.axbridge`（不拉起进程、不加载 `*.axbundle`），Android 侧也不创建 `AxLink` 与 `PanelAccessibilityProvider`，对帧率、内存与触控零影响；只有开发者/测试主动创建开关文件或传测试参数时才启用。
- **无法替代视觉判定**：游戏、Metal 自定义画布（如 Notes 墨迹）、相机预览、黑屏/花屏/通道错位等渲染问题不会反映在控件树中，因此最终形态是 **“控件树负责精确定位与状态理解 + 截图与多模态负责视觉缺陷判定”**。

## 可以复用和借鉴的手机 UI 测试工具

区分 **iDroid Android 外壳**（`app/` 里的引导、下载固件、IPA 安装、设置页——本身是标准 Android 原生控件）与 **iOS 画面内部**，现有工具的复用方式如下：

### 1. 立即可复用（无需等待 iOS 控件树）

| 工具 | 适用范围 | 复用方式 | 注意事项 |
| --- | --- | --- | --- |
| **Mobile MCP** | 定向调试、Agent 主动探索、Android 外壳 | 直接接入 Claude Code / Codex，提供截屏、点击、滑动、按键、读 Android 控件树；适合在自建工具完善前立刻形成“改代码 → 编译部署 → 操作真机 → 查日志和截图”闭环 | 需额外挂载 iDroid 的 `ikernel.log` / `gpu-host` 日志收集与判定；进 iOS 后暂走坐标操作 |
| **Maestro / Maestro MCP** | Android 外壳测试、固定路径回归、复现用例固化 | 测试 `app/` 原生界面直接全功能可用；在 iOS 内先用坐标 + 截图固化回归流程（YAML），后续接入 iOS 控件树后可直接升级为语义定位 | `assertWithAI` / `assertNoDefectsWithAI` 需权衡截图上传外部服务的合规与隐私问题，优先用当前 Coding Agent 本地看图断言 |
| **Airtest**（Apache-2.0） | 固定路径视觉定位、非标准渲染界面 | 仅复用其 ADB 封装与 OpenCV 图像模板匹配（`touch(Template(...))`），解决不同分辨率/留边或图标位置变化导致的坐标漂移 | 不使用依赖控件树的 Poco；模板图片含 Apple UI，只能放 `work/` 不提交 |
| **OpenCV + ADB** | 画面裁切、视觉预处理与规则判定 | 自动检测 `screencap` 中的 iOS 画面矩形边界、黑屏/纯色占比、局部异常检测，配合 `imagehash`、`RapidOCR`、`odiff` 使用 | — |

### 2. 接入 iOS 控件树后可直接复用

当阶段 B（`PanelView` + `AccessibilityNodeProvider`）落地后，以下工具对 iOS 内部界面也将从“只能盲点”升级为“全功能可用”：

| 工具 | 复用方式 |
| --- | --- |
| **Maestro / Maestro MCP / Mobile MCP** | 直接按控件文本、ID、层级定位点击和断言，稳定性和跨机型兼容性大幅提升 |
| **Fastbot / Kea2 / DroidBot** | 具备真实的 UI 状态图与控件集合，可直接用于大规模无人值守探索和属性测试，只需外挂 iDroid 的日志判定器与危险按钮过滤 |
| **Google ARTEMIS / Mobilerun / uiautomator2** | 可作为可选的外部 Agent 或驱动层接入（仍需补充 `ikernel.log` / `gpu-host` 日志采集） |

### 3. 仍不适用或仅参考思路的工具

- **不适用**：`XCUITest`（依赖 Xcode / `testmanagerd` 签名测试通道）、`Espresso` / `Detox` / `Patrol`（需目标 App 源码或特定跨端框架）、`Appium`（协议栈重，无明显优势）、`Applitools Eyes`（商业闭源且需上传 Apple 界面截图到云端）。
- **仅参考思路、不复制代码**：无许可证的研究代码（`DroidAgent`、GUITestBench、LTGDroid、LDMDroid）以及开源纯视觉参考项目（[Midscene](https://github.com/web-infra-dev/midscene) MIT、[AppAgent](https://github.com/TencentQQGYLab/AppAgent) MIT、[Mobile-Agent](https://github.com/X-PLUG/MobileAgent) MIT、[AndroidWorld](https://github.com/google-research/android_world) Apache-2.0）。

## 架构

```mermaid
flowchart LR
    A[Coding Agent<br>看图 + 控件树 / 规划 / 视觉判定] -->|MCP / CLI| C[测试控制层<br>Mobile MCP / Maestro MCP / explore CLI]
    C -->|截图 + 控件树 + 日志事件| A
    subgraph 工具与桥接层
        C --> M1[主动模式<br>Agent 步进 / 固定 YAML 回归]
        C --> M2[遍历模式<br>状态图探索 / Fastbot·Kea2]
        M1 --> D[设备层<br>ADB input·screencap<br>panel 链路 + AX 控件树]
        M2 --> D
        O[观察器<br>AX 树 / 截图哈希 / OCR / OpenCV] --> M2
        J[判定器<br>ikernel·gpu-host 日志 → 视觉规则 / Agent 看图] --> R[记录器<br>证据 / 去重]
        R --> X[复现与缩减<br>Maestro YAML / repro.sh / ddmin]
    end
    D --> Dev[(手机上的 iDroid<br>PanelView + ikernel + iOS)]
    Dev -->|截图 / 帧 / AX 树| O
    Dev -->|ikernel.log / gpu-host 日志| J
    X -->|回放| D
```

核心分工：

- **通用 UI 操控与回归**尽量借力 Mobile MCP、Maestro、Airtest 等工具；
- **iDroid 专用能力**由轻量 Python 工具 `tools/explore/explore.py`（及可选的薄 MCP 封装）统一承载，包括 `panel.py` 帧流与输入回退、AX 控件树拉取、iDroid 日志增量监控、崩溃栈符号化、证据归档与缩减。

### 1. 控制接口（CLI + MCP）

agent 可通过命令行 `tools/explore/explore.py`（或同等封装的 MCP tool）驱动测试，也可以在定向调试时直接组合使用 Mobile MCP / Maestro MCP：

| 命令 | 作用 |
| --- | --- |
| `explore start --app <名称或 Bundle ID>` | 开始一轮：回主屏，打开 App（接入 AX/LaunchServices 后可直接按 Bundle ID 启动），建立本轮目录 |
| `explore observe` | 获取当前状态：截图路径、iOS 控件树（若已启用）、OCR 文本、最新日志摘要 |
| `explore act tap X Y`、`act tap-node <id>`、`act swipe …`、`act longpress X Y S`、`act key home`、`act text "…"` | 执行动作，支持 iOS 0–1 坐标和控件节点 ID |
| `explore run --max-steps N` | 启动本地自动驾驶遍历，直到出现事件或走满 N 步；返回事件、截图、控件树和最近动作 |
| `explore verdict <发现编号> confirm\|reject "<理由>"` | agent 记录对视觉/行为异常的判定与理由 |
| `explore intent add "<意图>"` | 记下测试意图，动作按意图归组，便于后续导出为 Maestro YAML 回归用例 |
| `explore memory show\|note <app> …` | 读写该 App 的经验记忆 |
| `explore findings`、`explore repro <编号>`、`explore report` | 查看发现、回放并缩减、生成报告 |

长时间运行可用 `/loop` 或按 App 拆分独立会话，状态和记忆全部持久化在文件中，避免单会话上下文退化。

### 2. 设备层

动作优先走 ADB（兼容 Mobile MCP、Maestro、Fastbot 等 Android 工具，且触摸经过 `PanelView` 的真实 Android 输入路径，能测出 #87 手势冲突、#1606 输入优先级等问题），不足之处由 `panel.py` 链路兜底：

| 动作 | ADB 实现 | 补充 / 回退 |
| --- | --- | --- |
| 点按 | `input tap X Y` | 机型限制 ADB 注入时改用 `su -c input` 或 panel `touch()` |
| 长按 | `input swipe X Y X Y 毫秒` | |
| 滑动 | `input swipe X1 Y1 X2 Y2 毫秒` | 包括左边缘返回、底部上滑 |
| 按键 | `input keyevent HOME / BACK / POWER / VOLUME_UP …` | KNOWN-ISSUES 写明 Android 的 Back 会被当作回到 iOS 主屏 |
| 文字 | `input text` | 需验证文字能否传进 iOS 输入框（#1350 已支持回车键转发）；不可用时可用 `guest/clipboard` 粘贴兜底 |
| 多指 | 无 | 走 panel `touch()` 的 `finger` 参数 |

截图有两个来源：

- `adb exec-out screencap -p`：无需额外配置，包含 Android 叠加层，也是 Mobile MCP / Maestro / Airtest 的默认来源。
- panel 链路的帧：纯 iOS 画面，无状态栏/留边干扰，带帧序号和到达时间，适合判断“画面是否还在更新”以及保存出事前约 10 秒的原始帧环形缓冲。

### 3. 观察器

- **iOS 控件树（优先，接入 AX 桥接后）**：直接拿到当前前台 App 的 Bundle ID、控件文本/ID、状态和精确点击区域，兼做危险按钮拦截和结构化状态签名。
- **视觉状态签名**：用 [imagehash](https://github.com/JohannesBuchner/imagehash)（BSD-2）计算 64 位 dHash（遮掉顶部状态栏），用于纯视觉阶段或非控件画布（游戏、图片查看、绘图页）的去重。
- **文字与模板**：无控件树时用 [RapidOCR](https://github.com/RapidAI/RapidOCR)（Apache-2.0）识别文字与危险按钮黑名单（“抹掉所有内容”“还原”“退出登录”“删除 App”等）；固定路径可用 Airtest 模板匹配辅助定位。
- **画面预处理**：用 OpenCV 自动识别 `screencap` 中的 iOS 画面区域，并计算黑屏/纯色/异常色块特征。

### 4. 探索与驱动模式

不再强行压低 agent 介入比例，而是按测试目标选用合适模式：

1. **模式 A：Agent 主动探索与任务执行（适合深层交互与渲染缺陷）**
   - agent 查看 `observe` 返回的截图（+ 控件树），结合该 App 的经验记忆提出 2–5 个具体测试意图（例如 Photos 进编辑切滤镜、Notes 手写与撤销、Safari 打开页面滚动、多任务划掉 App），逐步用 `act`（或 Mobile MCP / Maestro MCP）操作并检查每步渲染结果。
   - 对确认有价值的交互路径，直接导出为 Maestro YAML 或 `repro.sh`，纳入后续回归。
2. **模式 B：长时自动遍历（适合通宵稳定性与 Crash 挖掘）**
   - 接入 `AccessibilityNodeProvider` 前：用 `explore run` 的状态图（持久化在 `work/explore/<run>/graph.json`，参考 DroidBot UTG 结构）结合“OCR 文字框 + 6 × 12 网格 + 滑动 + 按键”自动遍历。
   - 接入 `AccessibilityNodeProvider` 后：优先基于真实控件节点遍历，并可直接评估对接 **Fastbot / Kea2** 跑大规模探索。
   - 遇到以下事件时交由 agent 处理：

| 事件 | 条件 | agent 要做的 |
| --- | --- | --- |
| `stuck` | 连续 K 步（初值 8）在同一状态，或在 ≤ 2 个状态间打转 N 步（初值 20） | 看截图和控件树，给出脱困动作 |
| `new_app_screen` | 进入没见过的 App 首屏或关键子页面 | 提出测试意图并主动执行深层交互 |
| `suspect` | 视觉规则命中，或按固定步数抽检到达关键页面 | 看图确认画面渲染是否正常，用 `verdict` 记录 |
| `finding` | 日志类判定命中（崩溃、abort、管线被拒、jetsam 等） | 已自动记录，决定是否立即 `repro` |
| `budget` | 本 App 步数或时间用完（默认 10 分钟） | 换下一个 App |

App 的轮换顺序：先测 P1 的系统 App 列表，再测已安装的三方 App。过去发现过问题的 App 多分一些时间。

### 5. 判定器

| 层级 | 谁来判 | 信号和规则 |
| --- | --- | --- |
| 日志 | 脚本，每步 | 增量读取 `ikernel.log`，正则和 `triage-log.sh` 一致：`ikernel: guest … signal … pc`、`ikernel: abort_with_payload`、`ended without notice: host signal 9`、`ikernel: os_fault_with_payload`；另外查 `pipeline refused: client …`、`IOSurface create refused`、`ikernel: jetsam: pid …` |
| 系统重启 | 脚本 | 日志里出现新的启动过程，或者画面回到开机画面；具体日志标志在 M1 确认 |
| 卡死 | 脚本 | 动作后长时间没有新帧或画面不变，同时 `guest-ps.sh` 显示有进程 CPU 持续升高；超过 T 秒（初值 10）判为卡死，并自动用 `sample-guest.sh` 采样 |
| 截图规则（快筛） | 脚本 | OpenCV 计算亮度均值/方差、最大单色区域占比，配合 [odiff](https://github.com/dmtrKovalenko/odiff)（MIT）与基线对比；命中标记为 `suspect` |
| 多模态视觉判定（主检） | agent（或可选 Maestro AI 断言） | 不仅复核 `suspect`，在模式 A 的关键交互步骤和模式 B 的新页面/抽检节点上直接看图判断是否存在黑屏、通道错位、纹理缺失、花屏、墨迹不刷新（#880）等简单统计规则容易漏检的渲染错误 |

日志类发现直接成立。视觉类发现统一经过多模态看图确认（对比动作前后或间隔 2 秒的两张图），以排除加载中、转场动画和深色主题带来的误报。

### 6. 记录与去重

每个发现保存在 `work/explore/findings/<签名>/` 下：

| 文件 | 内容 |
| --- | --- |
| `meta.json` | 配置（设备、GPU、驱动、渲染方式）、ikernel、gpu-host 和 App 版本、时间、出现次数，以及 agent 的判定理由 |
| `actions.jsonl` | 从本轮起点到出事的完整动作序列（含 0–1 坐标与可选的控件节点标识），标明执行来源 |
| `frames/` | 出事前约 10 秒的帧，加上出事后的截图 |
| `log.txt` | 相关时间段的 ikernel 和 gpu-host 日志 |
| `stack.txt` | 对相关进程 `kill -30` 后用 `scripts/sym.sh` 符号化的栈；卡死类附 `sample-guest.sh` 的热点 |
| `repro.sh` / `repro.yaml` | 缩减后可以直接回放的 `adb shell input` 脚本（以及可选的 Maestro YAML 用例） |
| `issue.md` | 按 `.github/ISSUE_TEMPLATE/bug.yml` 格式写好的草稿，由 agent 填写描述 |

签名的构成：

- **崩溃**：程序名、信号，加上符号化后栈顶的函数名（不用原始 PC，因为每次启动的地址滑动可能不同）。
- **abort**：程序名加原因。
- **管线被拒**：client 加管线名。
- **显示和卡死**：App、状态签名加类型。

签名重复出现时只计数，不重复保存证据。

### 7. 复现与缩减

1. **回放**：重置到主屏，从本轮起点执行 `actions.jsonl`（或对应 Maestro YAML），检查同一签名是否再次出现。回放 3 次，记录复现率。
2. **缩减**：用 [picire](https://github.com/renatahodovan/picire)（BSD-3）对动作序列做 ddmin，每次删掉一段后回放检查。总时间上限 30 分钟。
3. **显示类发现的缩减判定**：不限制调用 agent，缩减过程中也可以直接用多模态看图（配合状态签名初筛）确认渲染异常是否仍然复现，减少近似规则误判导致的缩减失败。
4. **复现不了时**：保留完整序列，标记为“偶发”，复现率写进报告。

### 8. 经验记忆

每个 App 一个记忆文件 `work/explore/memory/<app>.json`，由 agent 通过 `memory note` 写入，借鉴 MemoDroid 的分层记忆：

- **页面**：已知的状态签名、关键控件路径和进入方式。
- **意图**：哪些测试意图找到过问题，哪些无效。
- **已知问题**：已经记录的签名，再遇到时只计数。

每条记忆都记下它来自哪个 ikernel 和 gpu-host 版本（AdaptiTest 的做法）。版本更新后，“已知问题”类记忆要重新验证：复现不了就撤回，并在报告里注明“已修复”。

记忆存在文件里而不是上下文里，所以切分会话后仍可延续历史经验。

## 报告

每次运行结束后生成 `work/explore/<run>/report.md`：

- 新发现列表：签名、类型、复现率、证据目录。
- 重复发现和计数。
- 已修复的问题：旧签名在本轮复现不了的。
- 覆盖情况：每个 App 的状态数、步数、时长、执行的意图。
- 回归脚本产出：新固化出的 `repro.sh` / Maestro YAML 清单。

## 评估

把已修复问题的修复回退，看 agent 能否在规定时间内重新发现（GUI Testing Arena 的“注入缺陷”思路）。

| 候选 | 设置 | 期望的判定 |
| --- | --- | --- |
| #472 / #1800 从多任务界面关 App 导致 iOS 重启 | Mali-G615，或回退相关处理 | 系统重启 |
| #880 Notes 墨迹不刷新 | Adreno 740 + Turnip，回退 IOSurface 对齐修复 | agent 确认的显示错误 |
| #193 Photos 大图显示黑色 | 仍未修复，直接当正样本 | 截图规则加 agent 确认 |
| #1695 CPU 渲染下相机循环崩溃 | 模拟器（CPU 渲染），回退修复 | 日志：反复崩溃 |
| #1138 osu! 的 thread_get_state flavor 17 | 回退修复，并安装该 App | 日志：崩溃，同时出现在 `--log missing` 汇总里 |

记录发现用时、每小时误报数、复现率。前期可以在 arm64 Android 模拟器上用 CPU 渲染的候选调试，模拟器同样支持 ADB。

## 里程碑

| 阶段 | 内容 | 完成标准 |
| --- | --- | --- |
| M0 | 快速闭环 + 公共基础：接入 Mobile MCP / Maestro（先覆盖定向调试与 Android 外壳）；从 P1 抽出设备层（ADB + panel）和日志判定模块 | Agent 能直接操作真机并结合 `triage-log.sh` 复现已知问题；P1 与 explore 共用设备/日志模块 |
| M1 | iOS 控件树原型验证（阶段 A）：在 `guest/` 验证 `_AXSApplicationAccessibilitySetEnabled` + `AXRuntime` 导出前台 App 与控件树 JSON | 在模拟器/真机上稳定导出至少 3 个系统 App 的控件树和前台 Bundle ID，确认无明显 jetsam 或崩溃 |
| M2 | Agent 主动探索 + 视觉判定 + 证据归档：`observe` / `act` / `verdict` / `findings` / 经验记忆 | 能主动完成多步深层交互并重新发现 #193、#880、#1695，每小时误报 ≤ 1 |
| M3 | 回放、ddmin 缩减、报告、issue 草稿、Maestro YAML / `repro.sh` 固化 | 每个发现都有可执行的复现脚本和 3 次回放复现率 |
| M4 | 控件树桥接到 Android `PanelView`（阶段 B，`AccessibilityNodeProvider`）+ 长时自动遍历（`explore run` / 评估对接 Fastbot、Kea2） | `uiautomator dump` 可见 iOS 控件；Maestro 可按控件语义操作 iOS；无人值守连续跑 2 小时稳定运行 |
| M5 | 接入 P1 设备矩阵，结合 `/loop` 定期在多 GPU 家族上运行 | 多种 GPU 配置（Adreno / Turnip / Mali / PanVK / PowerVR / CPU）均可自动跑通 |

代码放在 `tools/explore/`（Python）、guest AX 服务放在 `guest/`（Objective-C）、Android 桥接在 `app/src/dev/idroid/panel/`（Java）。运行产物与模板全部放在 `work/explore/`。

## 待定问题

1. **iOS 控件树依赖项验证**：在 iOS 27.2.1 上通过 `AXRuntime` / `AccessibilityUtilities` 查询前台控件树，是否需要解禁 `tools/fwprep/launchd.go` 中的 `com.apple.AccessibilityUIServer` / `com.apple.accessibility.axassetsd`，以及 `ikernel` 是否需要补齐新的 Mach/MIG 例程。
2. **开启无障碍的副作用**：全局开启 `_AXSApplicationAccessibilitySetEnabled(true)` 后对内存占用（jetsam）、启动速度和帧率的影响，以及如何做成仅测试时启用的开关。
3. **Android `AccessibilityNodeProvider` 坐标与刷新**：`PanelView` 旋转、留边、iPad 缩放（`zoom`）和 Watch 姿态变换时的虚拟节点坐标映射与 `AccessibilityEvent` 刷新频率。
4. **ADB 输入与文字注入**：确认常用测试机上 `adb shell input` 是否需要 `su`，以及 `input text` 能否直接传入 iOS 输入框（不行则验证通过 `guest/clipboard` 粘贴）。
5. **iOS 画面矩形定位**：无 panel 链路时，通过 OpenCV 从 `screencap` 自动识别 iOS 画面边界，并兼容横屏与旋转。
6. **系统重启日志标志**：在 M0/M2 阶段从真实日志中确认一条稳定标识“iOS 重启”的日志行。
7. **长跑会话切分策略**：多 App 连续测试时，按单个 App 开独立会话还是定时重置上下文，需要在 M2 实测对比。
