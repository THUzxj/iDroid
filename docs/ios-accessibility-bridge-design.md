# iOS 控件树桥接设计方案（面向 Fastbot / Kea2 / DroidBot 与 Android UI 测试生态）

关联文档：[探索式 GUI 测试 agent 设计方案](gui-agent-design.md)、[问题全景与测试优先级](test-priorities.md)。

## 1. 背景与目标

当前在 Android 侧运行 iDroid 时，整个 iOS 画面渲染在 `app/src/dev/idroid/panel/PanelView.java`（继承 `SurfaceView`）中。对于 Android 系统而言，`PanelView` 只是一个没有子节点的单块画布：

- `adb shell uiautomator dump` 只能看到 iDroid 的 Android 外壳（`SetupActivity`、`SettingsActivity`、`InstallActivity`、`MainActivity` 弹窗等），看不到 iOS 内部任何控件；
- **Fastbot、Kea2、DroidBot** 等自动化探索工具依赖 Android 控件树构建状态图和挑选可交互控件，在无控件树时会退化成盲目随机点击；
- **Maestro、Mobile MCP、`uiautomator2`** 进入 iOS 后只能退回坐标点按，容易因机型分辨率、留边和界面位置变化而失稳。

本方案的目标是：**在不修改 iOS 固件的前提下，将 iOS 内部无障碍（Accessibility）控件树桥接到 Android 的 `AccessibilityNodeProvider`**，让 Android 生态中主流 UI 测试与探索工具都能直接识别和操作 iOS 内部控件。

> **默认关闭与零性能影响原则（普通用户不可感知）**：
> 本功能严格面向开发者与自动化测试场景，**普通用户日常使用时默认完全关闭，不产生任何性能、内存或功耗开销**：
> 1. **iOS 侧零进程、零常驻**：`tools/fwprep/launchd.go` 仅在二进制 `/usr/libexec/idroid-axbridge` **和**显式开启标志 `/private/var/idroid/ax-bridge-enabled` **同时存在**时才向 `launchd.plist` 注册 `dev.idroid.axbridge`（且标志移除后自动清理）。普通用户启动时 `launchd` 根本不会拉起该守护进程；即便进程被误触发，若无开启标志也会在加载任何 AX 框架前直接以状态 0 退出（`KeepAlive: {SuccessfulExit: false}` 不重启），任何 iOS App 都不会加载 `*.axbundle`。
> 2. **Android 侧零线程、零开销**：`MainActivity` 仅在开发者通过 `run-as dev.idroid.panel` 主动放置 app 私有目录权威开关文件（`files/ax-bridge` / `files/ax-bridge-mock`）时，才创建 `AxLink` 线程与 `PanelAccessibilityProvider`（导出 `MainActivity` 刻意忽略外部 Intent extra，防止第三方应用误开或持久化测试状态）。`GuestFiles.install()` 在每次启动前以 `files/ax-bridge` 为准同步或清理当前设备根目录的 `ax-bridge-enabled` 标志。普通用户运行时 `PanelView.accessibilityProvider == null`，不建线程、不开 socket、不挂虚拟控件树，`onFrame` / `onTouchEvent` 只有一次空指针判断，不影响帧率与触控延迟。
> 3. **只有主动打开才启用**：开发者/测试脚本通过 `adb` 显式打开开关后才生效，测试结束删除开关文件即彻底恢复默认零开销状态。

## 2. Fastbot / Kea2 / DroidBot 获取控件树的共同机制

虽然这三个工具形态不同，但底层读取 Android UI 层次走的是**同一条 Android 系统无障碍通道（`AccessibilityManagerService` → `AccessibilityNodeInfo`）**：

| 工具 | 获取控件树的方式 | 底层来源 |
| --- | --- | --- |
| **Fastbot**（Fastbot_Android） | 在设备端以 `app_process` 运行，直接调用 `UiAutomation.getRootInActiveWindow()`，通过本地 Binder 读取内存中的 `AccessibilityNodeInfo` 树 | Android `AccessibilityManagerService` |
| **Kea2** | 基于 Fastbot2 进行探索，配合 Python `uiautomator2` 检查属性断言和执行动作 | `UiAutomation` / `AccessibilityService` |
| **DroidBot** | 通过 `DroidBotApp`（`AccessibilityService`）或 `uiautomator` 调用 `getRootInActiveWindow()` 并构建 UTG 状态图 | Android `AccessibilityManagerService` |
| **Maestro / Mobile MCP / `uiautomator dump`** | 通过 `uiautomator` / 无障碍服务拉取窗口节点树 | Android `AccessibilityManagerService` |

Android 为自定义绘制视图（如 `SurfaceView`、游戏引擎、WebView、Flutter）提供了标准扩展点 **`View.getAccessibilityNodeProvider()`**。只要 `PanelView` 实现 `AccessibilityNodeProvider` 并将 iOS 控件映射为虚拟 `AccessibilityNodeInfo` 树，上述所有工具都能**免修改**直接看到 iOS 内部控件。

## 3. iOS 控件树与 Android 控件树的详细对比

iDroid 桥接的核心难点，不只是“把 JSON 从 iOS 传给 Android”，而是**两套操作系统的控件树在设计哲学、树形结构、属性语义、坐标系和缓存模型上存在本质差异**。理解这些差异，才能正确设计映射规则并避开 Fastbot / Kea2 / DroidBot 的适配坑。

### 3.1 设计哲学与底层来源的差异

- **Android 控件树（`AccessibilityNodeInfo`）——偏“布局树投影”**：
  - 直接由应用进程内的 `View` 层次树（以及 Jetpack Compose 的 `SemanticsNode`、自定义视图的 `AccessibilityNodeProvider`）经 `ViewRootImpl` 通过 Binder 投影到 `AccessibilityManagerService`。
  - 节点与真实 UI 布局容器（`LinearLayout`、`FrameLayout`、`RecyclerView`、`Button`、`TextView`）高度一一对应，保留大量纯布局嵌套容器，树通常较深。
- **iOS 控件树（`AXUIElement` / `AXElement`）——偏“语音朗读语义树”**：
  - **不是**直接暴露 `UIView` / `CALayer` 层次，而是开启无障碍后，由 UIKit / SwiftUI / WebKit 加载 `*.axbundle` 按 VoiceOver 交互语义动态构造的抽象树，经 `AXRuntime` 的 Mach IPC 对外提供。
  - 当某个父控件设了 `isAccessibilityElement = YES`（例如一个由图标 + 标题 + 副标题拼成的列表 Cell 或按钮）时，iOS 会将内部多个视觉子 `UIView` **聚合成单个无障碍节点**，同时隐藏纯装饰性容器。因此 iOS 控件树往往比 Android 更扁平、更偏逻辑语义。

### 3.2 核心维度逐项对比

| 对比维度 | iOS 控件树（`AXUIElement` / `AXElement`） | Android 控件树（`AccessibilityNodeInfo`） | 对 iDroid 桥接的影响 |
| --- | --- | --- | --- |
| **底层 IPC 与核心服务** | `AXRuntime` + Mach Port，跨进程协调经过 `backboardd` / `SpringBoard` | Binder IPC，统一由 `AccessibilityManagerService` 聚合 | 必须在 iOS 内建 `guest/axbridge` 走 Mach 拉树，再经 Unix socket 喂给 Android 侧 `PanelView` |
| **默认开启状态** | **默认惰性关闭**：普通运行时 App 不加载 `*.axbundle`，需开启 `_AXSApplicationAccessibilitySetEnabled(true)` 或 VoiceOver/Automation 后才构造树 | **常驻就绪**：只要有 `AccessibilityService` 或 `UiAutomation` 连接即可随时抓取 | iDroid 侧需做“测试模式开关”，常规用户模式不开启以避免 `*.axbundle` 带来的内存与 jetsam 开销 |
| **应用与页面边界** | 以 **进程 / `bundleId` + `UIWindow` / `UIWindowScene`** 划分，**没有 Activity 概念** | 以 **`packageName` + `Activity` 类名 + `Window`** 划分 | Fastbot/DroidBot 依赖 `packageName` 与 `Activity` 判重，桥接时 `packageName` 需固定为 `dev.idroid.panel`，并把 iOS `bundleId` 编码进 `viewIdResourceName` |
| **节点类型表达** | **位掩码组合特征（`UIAccessibilityTraits`）**，如 `Button \| Selected \| Adjustable` 可多选叠加（XCTest 层再归类为 `XCUIElementType` 枚举） | **单一 Java 类名（`className`）**，如 `android.widget.Button`、`android.widget.EditText`、`android.widget.ScrollView` | 需要在桥接层制定确定性优先级规则，把 traits 位掩码降维成标准 Android `className` + 布尔状态位 |
| **控件唯一标识（ID）** | `accessibilityIdentifier`（纯开发者手写字符串，无强制格式，系统与三方 App 中大量节点为空） | `viewIdResourceName`（`package:id/name` 格式，由 `R.id` 编译生成，标准布局覆盖率高） | `identifier` 为空时需按 `bundleId + 稳定路径/索引` 生成合成 ID，保证状态签名稳定 |
| **文本与语义字段** | 拆分为 `accessibilityLabel`（简短名称）、`accessibilityValue`（当前值，如开关状态/滑块进度/输入框内容）、`accessibilityHint`（操作说明） | 拆分为 `text`（显示或输入文本）、`contentDescription`（无障碍描述）、`hintText`（提示语）、`stateDescription`（状态说明） | 需按控件类型合理合并映射：普通按钮/文本将 `label` 填 `text`；输入框将 `value` 填 `text`、`label` 填 `contentDescription` |
| **坐标系与单位** | **逻辑点（pt）**（需乘以 `scale` 才是物理像素），相对 iOS 画面左上角，随当前界面方向旋转 | **屏幕绝对物理像素（px）**（`boundsInScreen`），包含 Android 状态栏、导航栏与 `PanelView` 留边偏移 | 绝不能直接传 pt；iOS 侧先除以逻辑屏宽高归一化到 `0..1`，Android 侧再用 `PanelView.screen(RectF)` + `getLocationOnScreen()` 换算为绝对 px |
| **交互能力与动作** | 很多节点没有显式 `clickable` 布尔位，需结合 `traits`（如 `Button`/`Link`/`KeyboardKey`）、`accessibilityActivationPoint` 和 `accessibilityCustomActions` 推断；支持 `increment` / `decrement` 等语义动作 | 有显式布尔位（`clickable`、`longClickable`、`scrollable`、`checkable`、`checked`、`editable`、`focusable`）和标准 `AccessibilityAction` 列表 | 必须把 iOS 的 traits 与可命中区域显式翻译为 Android 布尔位和 `ACTION_*`，否则 Fastbot/DroidBot 不会去点这些节点 |
| **多窗口与系统覆盖层** | 软键盘、系统 Alert、通知中心、控制中心、SpringBoard Dock 往往位于独立窗口或独立进程（如 SpringBoard、输入法进程） | `AccessibilityManagerService` 通过 `getWindows()` 统一汇总应用窗口、输入法窗口与系统弹窗 | `guest/axbridge` 不能只抓单个前台 App 进程，需从 system-wide / `AXSpringBoardServer` 层面合并活跃覆盖窗口，否则看不到弹窗和软键盘 |
| **刷新与缓存模型** | 以**按需拉取（pull）**为主，可选监听 `AXObserver`（如 `LayoutChanged` / `ScreenChanged`） | **事件驱动 + 客户端缓存**：`AccessibilityInteractionClient` 会缓存整棵树，直到收到 `TYPE_WINDOW_CONTENT_CHANGED` 等事件才失效 | `AxLink` 在后台刷新快照后，必须在主线程向 `PanelView` 主动补发子树变更事件，否则测试工具会一直读到旧树 |
| **自定义画布 / 游戏覆盖** | UIKit / SwiftUI / WKWebView 自动进入 AX 树；纯 Metal / OpenGL / 自定义画布默认不可见 | 原生 View / Jetpack Compose / WebView 自动进入；`SurfaceView` / `TextureView` / 游戏引擎默认只有一个空壳节点，需靠 `AccessibilityNodeProvider` 暴露虚拟树 | 两者在纯 GPU/游戏画布上都有盲区，因此桥接后仍需保留截图与多模态视觉判定 |

### 3.3 桥接中需要特别处理的 4 处“语义鸿沟”

1. **扁平聚合 vs 深层嵌套**：iOS 节点更扁平对探索工具反而是优势（噪音容器更少），但遇到 iOS 把整行 Cell 聚合成一个大节点而内部还有多个可点子操作（如右侧开关或详情按钮）时，需注意检查 `accessibilityElements` 或 `customActions`，避免漏掉次级按钮。
2. **Traits 多标签 → 单一 Android `className` 优先级**：iOS 一个节点可同时带多个 traits（例如同时是 `Button` 和 `Selected`，或同时是 `Header` 和 `StaticText`）。桥接层应按固定优先级映射（如 `SearchField`/`TextField` → `EditText` > `Switch` → `Switch` > `Button`/`Link`/`TabBar` → `Button` > `Scrollable` → `ScrollView` > `StaticText` → `TextView` > 默认 `View`），其余 trait 转为 `selected`/`enabled`/`checked` 等状态位。
3. **逻辑点（pt）→ 归一化 `0..1` → 物理像素（px）**：通过“iOS 归一化 → Android `PanelView` 反投影”两段式换算，天然隔离 iPhone/iPad/Watch 不同 `scale`（2x/3x）、不同 Android 手机分辨率和黑边比例，也兼容 iPad 缩放（`zoom`）。
4. **跨进程弹窗与键盘合并**：如果只按前台 App 的 `pid` 查询 `AXUIElementCreateApplication(pid)`，弹出的系统权限框或系统键盘可能会丢失；需要同时查询 system-wide / SpringBoard 顶层覆盖窗口，按 Z-order 叠加在快照中。

## 4. 整体架构与数据流

```mermaid
flowchart TB
    IOS[iOS 前台 App<br>UIKit / SwiftUI / WebKit] -->|AXRuntime Mach IPC| AXD[guest/axbridge<br>iOS 侧测试守护进程]
    AXD -->|Unix Socket 快照<br>JSON / 二进制| LINK[AxLink.java<br>Android 后台线程 + volatile 缓存]
    LINK -->|读取最新不可变快照| PROV[PanelView.java<br>AccessibilityNodeProvider]
    PROV -->|iOS 0..1 坐标换算 + 属性映射| AMS[Android AccessibilityManagerService]
    AMS --> FB[Fastbot<br>UiAutomation]
    AMS --> K2[Kea2<br>Fastbot2 + uiautomator2]
    AMS --> DB[DroidBot<br>AccessibilityService]
    AMS --> OTHER[Maestro / Mobile MCP / uiautomator dump]
    FB & K2 & DB & OTHER -->|触摸注入 / ACTION_CLICK| PV[PanelView.onTouchEvent]
    PV -->|panel 链路| IOS
```

## 5. 模块详细设计

### 5.1 iOS 侧控件树采集服务（`guest/axbridge/`）

#### 现有代码基础
iDroid 仓库已经具备实现 iOS 侧采集服务所需的前置条件：

1. **私有 entitlements 可直接使用**：`kernel/codesign.cpp` 读取 Mach-O 内嵌的 XML entitlements 且不校验签名，ad-hoc 签名即可携带 `platform-application`、`com.apple.private.security.no-sandbox` 及无障碍相关权限（参见 `guest/installer/entitlements.plist`）。
2. **已有调用私有无障碍框架的先例**：`guest/installer/idroid-installd.m` 已在运行时通过 `dlopen` 加载 `/System/Library/PrivateFrameworks/AccessibilityUtilities.framework/AccessibilityUtilities`（调用 `AXSpringBoardServer`）和 `/usr/lib/libAccessibility.dylib`（调用 `_AXSAssistiveTouchSetEnabled` 并发送 Darwin 通知）。
3. **已有 Guest ↔ Host 通信范式**：`guest/` 下已有 `installer`、`clipboard`、`audio`、`camera`、`dns` 等守护进程，可通过 `ikernel` 虚拟设备（`/dev/idroid-*`）或 Unix socket 与 Android App 通信（参见 `kernel/hostlink.h`）。

#### 采集方式与合规要求
- **严格主动开启，普通用户零开销**：普通用户启动时，`tools/fwprep/launchd.go` 不会在 `launchd.plist` 中注册 `dev.idroid.axbridge`，守护进程不会被拉起，任何 App 都不会加载 `*.axbundle`；即便手动执行 `idroid-axbridge`（包括 `--once` 单次模式），在未传 `--enable` 且不存在 `/private/var/idroid/ax-bridge-enabled` 时也会立即以退出码 0 退出，绝不调用 `_AXSApplicationAccessibilitySetEnabled(1)`。只有在开发者主动创建开关文件或显式传入 `--enable` 后，才激活无障碍采集。
- **洁净室写法**：遵守 `AGENTS.md` / `CONTRIBUTING.md`，仅在运行时通过 `dlopen`、`dlsym`、`NSClassFromString` 和最小 Obj-C `@interface` 前向声明调用 `AXRuntime.framework` / `AccessibilityUtilities.framework`，不从固件提取私有头文件或反编译代码；新源文件头加 `SPDX-License-Identifier: GPL-3.0-or-later`。
- **抓取内容**：
  - 通过 `AXSpringBoardServer` / `AXElement` 获取当前前台应用的 `pid` 和 `bundleId`（同时解决 [gui-agent-design.md](gui-agent-design.md) 中的“前台 App 识别”问题）。
  - 递归遍历前台窗口的可见 `AXElement` 树，丢弃完全不可见或零面积节点，限制最大深度与节点数上限（例如深度 ≤ 32、节点数 ≤ 512）以防超长列表卡顿。

#### 快照数据结构（示例）

```json
{
  "seq": 42,
  "timestampMs": 1734230400123,
  "bundleId": "com.apple.mobileslideshow",
  "screenTitle": "Photos",
  "nodes": [
    {
      "id": 1,
      "parentId": 0,
      "children": [2, 3],
      "role": "container",
      "identifier": "PhotosRoot",
      "label": "",
      "value": "",
      "rect": [0.0, 0.0, 1.0, 1.0],
      "clickable": false,
      "scrollable": true,
      "editable": false,
      "enabled": true,
      "dangerous": false
    },
    {
      "id": 2,
      "parentId": 1,
      "children": [],
      "role": "button",
      "identifier": "Edit",
      "label": "Edit",
      "value": "",
      "rect": [0.82, 0.05, 0.96, 0.10],
      "clickable": true,
      "scrollable": false,
      "editable": false,
      "enabled": true,
      "dangerous": false
    }
  ]
}
```

- `id`：正整数，用作 Android `virtualViewId`（`0` 表示挂在 `PanelView` 宿主节点 `View.NO_ID` 下）。
- `rect`：归一化到 iOS 画面内的 `[x1, y1, x2, y2]`（范围 `0..1`，原点左上角），与 `tools/panel.py` 和 `PanelView` 的坐标约定一致。
- `dangerous`：命中危险操作黑名单（如“抹掉所有内容”“还原”“退出登录”“删除 App”“Erase All Content”等）的节点在采集层即标记，便于 Android 侧屏蔽点击。

### 5.2 Guest ↔ Android 通信与异步缓存（`AxLink.java`）

Fastbot 轮询控件树的频率很高（最高约每秒 10 次），且 Android `AccessibilityManagerService` 对单次 Binder 查询有严格超时限制。因此**严禁在 `createAccessibilityNodeInfo()` 中同步阻塞等待 iOS IPC**。

推荐采用**异步拉取 + 不可变内存快照**设计：

1. **传输通道**：参考 `kernel/hostlink.h` 的电池/手电筒 Unix socket 机制（置于 App 私有目录，校验 `SO_PEERCRED`），由 `AxLink.java` 的独立后台线程连接 `guest/axbridge`。
2. **不可变快照**：`AxLink` 维护 `private volatile AxSnapshot latestSnapshot`。每次收到新快照后整体替换引用（连同 `SparseArray<AxNode>` 索引），UI 线程和 Binder 线程无锁读取。
3. **刷新时机（按需 + 节流）**：
   - `PanelView` 收到画面更新并稳定（或距上次拉取超过节流间隔，如 150 ms）；
   - `PanelView.onTouchEvent` 完成一次触摸抬起（`ACTION_UP`）后延迟 100–200 ms 触发一次刷新；
   - `createAccessibilityNodeInfo(HOST_VIEW_ID)` 被外部测试工具调用时，若当前快照年龄超过阈值（如 150 ms），立即返回当前快照并向后台线程发一个异步刷新信号。
4. **缓存失效通知**：每次 `latestSnapshot` 替换为不同内容（节点树哈希变化）时，切回主线程向 Android 发送子树变更事件（见 5.3 节）。

### 5.3 Android 侧虚拟控件树（`PanelView.java`）

在 `app/src/dev/idroid/panel/PanelView.java` 中实现 `AccessibilityNodeProvider`（仅在测试开关启用且 `AxLink` 活跃时返回虚拟树，常规用户模式保持原样）：

1. **启用视图无障碍**：
   - 测试桥接开启时调用 `setImportantForAccessibility(IMPORTANT_FOR_ACCESSIBILITY_YES)`。
2. **宿主节点（`virtualViewId == View.NO_ID`）**：
   - 创建 `PanelView` 自身 `AccessibilityNodeInfo`，遍历 `latestSnapshot` 的顶层节点（`parentId == 0`），逐个调用 `info.addChild(PanelView.this, node.id)`。
3. **虚拟节点坐标换算（`setBoundsInScreen`）**：
   - `PanelView` 已有 `screen(RectF out)`（表示 iOS 画面在 View 内的显示矩形，已涵盖宽高比留边与 iPad `zoom`）。结合 `getLocationOnScreen(loc)` 即可得到绝对屏幕坐标：
     ```java
     RectF panelRect = new RectF();
     screen(panelRect);
     int[] loc = new int[2];
     getLocationOnScreen(loc);
     int left   = loc[0] + Math.round(panelRect.left + node.x1 * panelRect.width());
     int top    = loc[1] + Math.round(panelRect.top  + node.y1 * panelRect.height());
     int right  = loc[0] + Math.round(panelRect.left + node.x2 * panelRect.width());
     int bottom = loc[1] + Math.round(panelRect.top  + node.y2 * panelRect.height());
     info.setBoundsInScreen(new Rect(left, top, right, bottom));
     ```
   - 需对 Watch 姿态变换（`pose` 矩阵）做兼容处理；任何裁剪后宽高 ≤ 0 的节点应跳过，避免 `UiAutomator` / Fastbot 将其视为异常节点或丢弃整棵子树。
4. **字段映射规则**：

| Android `AccessibilityNodeInfo` 字段 | 映射来源与规则 |
| --- | --- |
| `packageName` | **必须固定为 `"dev.idroid.panel"`**（不能填 iOS 的 `bundleId`，原因见第 6 节） |
| `className` | 按 iOS `role/traits` 映射为标准 Android 控件类名：`button` → `android.widget.Button`，`textfield` → `android.widget.EditText`，`scroll` → `android.widget.ScrollView`，`switch` → `android.widget.Switch`，`text` → `android.widget.TextView`，其余 → `android.view.View` |
| `viewIdResourceName` | `"dev.idroid.panel:id/" + sanitize(bundleId) + "__" + sanitize(identifierOrId)` |
| `text` | `node.label`（输入框可优先放 `node.value`，或将 `label` 放 `contentDescription`） |
| `contentDescription` | `node.label` 或辅助语义描述；根节点可附带 `bundleId` 与页面标题 |
| 状态位 | `visibleToUser = true`，`enabled = node.enabled && !node.dangerous`，`clickable = node.clickable && !node.dangerous`，`scrollable = node.scrollable`，`focusable = node.editable` |
| `AccessibilityAction` | 按能力添加 `ACTION_CLICK`、`ACTION_LONG_CLICK`、`ACTION_SCROLL_FORWARD` / `BACKWARD`、`ACTION_SET_TEXT` |

5. **强制刷新 Android 侧节点缓存**：
   Android 的 `AccessibilityInteractionClient` 会缓存控件树。快照变化后必须在主线程发出事件：
   ```java
   AccessibilityEvent ev = AccessibilityEvent.obtain(AccessibilityEvent.TYPE_WINDOW_CONTENT_CHANGED);
   ev.setPackageName(getContext().getPackageName());
   ev.setContentChangeTypes(AccessibilityEvent.CONTENT_CHANGE_TYPE_SUBTREE);
   ev.setSource(PanelView.this);
   ViewParent parent = getParent();
   if (parent != null) {
       parent.requestSendAccessibilityEvent(PanelView.this, ev);
   }
   ```
6. **动作执行（触摸 vs `performAction`）**：
   - Fastbot、DroidBot 和大部分 `uiautomator2` 动作会直接向 `boundsInScreen` 中心注入 Android `MotionEvent`，触摸会自然经过 `PanelView.onTouchEvent` → `panel` 链路 → iOS，**同时测试真实的 Android 输入路径**。
   - 若工具调用了 `AccessibilityNodeProvider.performAction(virtualViewId, action, args)`：
     - `ACTION_CLICK`：换算为该节点中心点的 `0..1` 坐标，通过 `PanelLink` 下发一次 down + up 触摸；
     - `ACTION_SET_TEXT`：通过按键转发或 `guest/clipboard` 桥接完成文字输入。

## 6. 适配 Fastbot / Kea2 / DroidBot 的关键注意事项

### 6.1 包名过滤陷阱（Fastbot）
Fastbot 启动时通过 `-p dev.idroid.panel` 约束被测应用范围。如果虚拟节点的 `packageName` 填成了 iOS 的 `com.apple.mobileslideshow`，Fastbot 会认为当前焦点跳出了被测应用，立即尝试拉回或重启 `dev.idroid.panel`。因此**所有虚拟节点的 `packageName` 必须统一为 `"dev.idroid.panel"`**。

### 6.2 单 Activity 状态混淆问题（Fastbot / DroidBot）
Fastbot 和 DroidBot 的状态模型通常使用 `Activity 名称 + 控件树结构` 生成状态签名。在 iDroid 中，无论 iOS 处于主屏、Photos 还是 Settings，Android 侧的 Activity 永远都是 `dev.idroid.panel/.MainActivity`。

对策：
- 在顶层虚拟节点和所有子节点的 `viewIdResourceName` 中嵌入 `bundleId` 前缀（如 `dev.idroid.panel:id/com_apple_mobileslideshow__Edit`）；
- 确保不同 iOS App、不同子页面的控件树哈希天然区分，不依赖 Android Activity 切换来区分状态。

### 6.3 危险控件与破坏性操作防护
自动探索工具会高频点击所有 `clickable=true` 的节点，必须在两层做防护：
- **桥接层过滤（强制）**：在 `guest/axbridge` / `AxLink` 中对命中黑名单关键词（“抹掉所有内容”“还原”“退出登录”“删除 App”“Erase”“Reset”“Sign Out”等）的节点置 `clickable=false`、`enabled=false`（或直接不暴露为可交互节点）；
- **工具层黑名单（补充）**：在 Fastbot 的 `max.widget.black` 或 Kea2 规则中同步配置黑名单，避免点击系统危险区或退出 iDroid 的 Android 外壳控件。

### 6.4 Android `BACK` 键与跳出应用
Fastbot 和 DroidBot 会频繁发送 Android `BACK` 键。在 iDroid 上，Android `BACK` 会回到 iOS 主屏，连按或划到系统导航栏则可能退到 Android 桌面：
- 配合 Fastbot 的 `-p dev.idroid.panel` 自动拉回机制；
- 必要时在测试模式下调低随机返回键权重（Fastbot 支持通过 `--throttle` 和事件比例参数配置）。

### 6.5 结合 iDroid 专用判定器与 Kea2 属性断言
Fastbot / DroidBot 默认只能感知 Android 层的 Crash / ANR，无法直接捕获 iOS 内部的崩溃与 GPU 管线拒绝。使用时需要组合：

- **后台日志监控**：宿主机并行监听 `ikernel.log` 和 `gpu-host` 日志（复用 `scripts/triage-log.sh` 的崩溃、abort、jetsam、`pipeline refused`、`IOSurface create refused` 正则），记录带时间戳的异常并关联当前操作序列；
- **Kea2 属性断言**：借助已暴露的 `viewIdResourceName`（含 `bundleId`）和节点文本，可以直接用 `uiautomator2` 编写面向 iOS App 的前置条件与属性检查（例如“在 Photos 选中图片进入 Edit 并切换滤镜后，日志无新增崩溃/管线拒绝且画面不全黑”）。

## 7. 代码落点与仓库目录映射

按仓库现有约定（参照 `guest/installer`、`guest/dns`、`kernel/torch.*`、`app/.../TorchLink.java`），各模块代码分布在以下 5 个区域（新建源码文件须加 `SPDX-License-Identifier: GPL-3.0-or-later` 头）：

| 模块 | 路径 | 职责与说明 |
| --- | --- | --- |
| **iOS Guest 采集服务** | `guest/axbridge/idroid-axbridge.c`<br>`guest/axbridge/entitlements.plist`<br>`guest/axbridge/sign_entitlements.py` | arm64e 可移植 C99 + `dlopen`/`objc_msgSend` 测试守护进程（支持 macOS `xcrun` 与 Linux NDK `clang`/`ld64.lld` 交叉编译）与 XML+DER ad-hoc 签名器 |
| **构建与打包脚本** | `scripts/build-axbridge.sh`<br>`scripts/install-axbridge.sh`<br>`scripts/build-apk.sh` | 编译并签名到 `build/guest-axbridge/idroid-axbridge`；推送到 `$D/root/usr/libexec/idroid-axbridge` 快速迭代；`build-apk.sh` 可选打包到独立目录 `assets/daemons-opt/`，由 `GuestFiles.java` 仅在主动开启测试开关时安装 |
| **`launchd` 注册** | `tools/fwprep/launchd.go`<br>`tools/fwprep/launchd_test.go` | 仅当 `/usr/libexec/idroid-axbridge` 与 `/private/var/idroid/ax-bridge-enabled` 同时存在时注册 `dev.idroid.axbridge`（`KeepAlive: {SuccessfulExit: false}`）；普通用户默认完全不注册 |
| **跨侧传输通道** | 共享 Unix domain socket：`root/private/var/idroid/ax.sock`（零内核改动） | 直接复用 guest Data 卷与 Android App 共享目录，无需改动 `kernel/` |
| **Android App 侧** | `app/src/dev/idroid/panel/AxSnapshot.java`<br>`app/src/dev/idroid/panel/AxLink.java`<br>`app/src/dev/idroid/panel/PanelAccessibilityProvider.java`<br>`app/src/dev/idroid/panel/PanelView.java`<br>`app/src/dev/idroid/panel/MainActivity.java`<br>`app/src/dev/idroid/panel/GuestFiles.java` | `AxSnapshot` 为纯 Java 不可变快照、JSON 解析与坐标旋转映射模型；`AxLink` 负责后台 socket 拉取与节流；`PanelAccessibilityProvider` 负责 `AccessibilityNodeProvider` 与 `ACTION_CLICK`；`GuestFiles` / `MainActivity` / `PanelView` 严格按 opt-in 开关启停 |
| **单测与宿主机工具** | `tests/host/AxSnapshotTest.java`<br>`tools/explore/log_oracle.py`<br>`tools/explore/bridge_ctl.py`<br>`tools/explore/run_explore.py`<br>`tools/explore/configs/*`<br>`tools/explore/test_explore_tools.py`<br>`work/explore/`（git 忽略） | 主机 JVM 单测验证映射、过滤、JSON 解析与坐标换算；宿主机 Python 套件提供 `ikernel.log` + `gpu-host.log` 增量日志判定与证据归档、设备开关控制、Fastbot/Kea2/Maestro 统一驱动与安全黑名单模板；运行产物全部放 git 忽略的 `work/explore/` |

## 8. 分阶段验证与落地计划

| 阶段 | 内容 | 验证方式与完成标准 |
| --- | --- | --- |
| **Phase 0：Android 侧假节点验证** | 新建 `AxSnapshot.java`、`PanelAccessibilityProvider.java` 并在 `PanelView.java` 接入，先用写死的假虚拟节点和固定 `0..1` 坐标验证映射、事件刷新和 `performAction`（无需改动 `guest/`、`kernel/` 与 `tools/fwprep/`） | `adb shell uiautomator dump` 可看到 `PanelView` 下的虚拟节点和准确 `bounds`；Fastbot / DroidBot 能识别并准确点击假节点；主机 JVM 单测通过 |
| **Phase 1：iOS 侧 `guest/axbridge` 原型** | 实现独立的 arm64e 测试守护进程，开启 `_AXSApplicationAccessibilitySetEnabled(true)` 并抓取前台 `bundleId` 与 `AXElement` JSON | 在模拟器与真机上能稳定导出至少 3 个系统 App（Settings、Photos、Safari）的控件树；用 `--log missing` 确认无阻塞性缺失接口；确认是否需要解禁 `tools/fwprep/launchd.go` 中禁用的 `com.apple.AccessibilityUIServer` / `com.apple.accessibility.axassetsd` |
| **Phase 2：端到端联调与坐标校准** | 接通 `guest/axbridge` ↔ `AxLink.java` ↔ `PanelView.java`，补齐缓存节流、危险节点过滤、横竖屏旋转与留边坐标换算 | 在不同宽高比设备上，通过 Maestro / `uiautomator2` 按文本点击 iOS 按钮命中率 ≥ 95%，无明显主线程卡顿或 jetsam 恶化 |
| **Phase 3：接入探索与回归工具** | 用 Fastbot / Kea2 / DroidBot 对 `dev.idroid.panel` 跑长时探索，外挂 `ikernel.log` / `gpu-host` 日志监控与截图视觉抽检 | Fastbot / DroidBot 能在 iOS 内部持续构建多页面状态图并稳定运行 ≥ 2 小时；能复现 [gui-agent-design.md](gui-agent-design.md) 中的评估样本 |

## 9. 已验证发现与待验证技术风险

### Phase 0 / Phase 1 / Phase 2 / Phase 3 实测已确认（Xiaomi 13 Ultra，iOS 27.2.1）
1. **无需解禁 `AccessibilityUIServer` / `axassetsd`**：保持 `tools/fwprep/launchd.go` 原有禁用列表即可，`com.apple.iphone.axserver-systemwide`、`AXSpringBoardServer`、`AXBackBoardServer` 均正常在线，实测可稳定导出 `com.apple.springboard`（133 节点）、`com.apple.Preferences`（103 节点）、`com.apple.mobileslideshow`（81 节点）、`com.apple.mobilesafari`（56 节点）的真实控件树与前台 `bundleId`，未见新增 jetsam 或崩溃。
2. **DER 权限块为刚需**：iOS 27 `backboardd` / `SpringBoard` 通过 `csops(16)` 读取 DER 编码权限（`0xFADE7172`，外层 `0x70` + 字典标签 `0xB0` + 布尔真值 `0xFF`），仅写 XML（`0xFADE7171`）会返回 `-25211`（`kAXErrorAPIDisabled`）。
3. **运行身份与启动时机**：`idroid-axbridge` 需以 `UserName: mobile` 运行，且须等待 `/private/var/idroid/home-ready` 出现后再加载无障碍框架并开启 `_AXSApplicationAccessibilitySetEnabled(1)`，避免与早期启动阶段竞争。
4. **前台 App 识别方式**：iOS 27 上 system-wide 属性 `1000` 经常指向 `SpringBoard` 状态栏，需优先使用 `AXUIElementCopyElementAtPosition` 命中屏幕中心点获取前台进程 PID，再通过 `_AXUIElementCreateAppElementWithPid` + `+[AXElement elementWithAXUIElement:]` 遍历完整 `children` 树。
5. **Android 侧 `AxLink` 异步 Unix socket 通道已验证**：`AxLink.java` 通过 `LocalSocket`（`Namespace.FILESYSTEM`）异步拉取快照、零依赖 `AxSnapshot.parseJson()` 解析并驱动 `PanelAccessibilityProvider`，实测 `adb shell uiautomator dump` 完整呈现 103 个 iOS 设置节点，点击后 180 ms 节流刷新并触发 `TYPE_WINDOW_CONTENT_CHANGED`，即时切换至 81 个 iOS 照片节点；`PanelView.tapNormalized()` 已按 `quarterTurns` 校准旋转映射。
6. **Phase 3 可选打包与宿主机探索套件已落地验证**：`scripts/build-apk.sh` 将可选构建出的 `idroid-axbridge` 放入独立 `assets/daemons-opt/`，`GuestFiles.java` 仅在测试开关存在时安装；`tools/explore/{log_oracle.py,bridge_ctl.py,run_explore.py}` 与 `configs/`（Fastbot 黑名单、`fastbot-max.config`、Maestro smoke flow、Kea2 属性测试模板）已在 Xiaomi 13 Ultra 实机验证——`bridge_ctl.py` 可无残留启停测试开关，`log_oracle.py --adb --target app` 实测扫描 1.16 MB 真实 `ikernel.log` + `gpu-host.log` 并自动按去 ASLR/UUID 签名去重归档，`run_explore.py` 跑通基线记录 → 工具执行 → 截图 + `uiautomator dump` → 增量日志判定全链路。
7. **真实 ByteDance Fastbot 实机探索闭环验证（Xiaomi 13 Ultra / Android 16 + iOS 27.2.1）**：使用真实 Fastbot（`monkeyq.jar` + `libfastbot_native.so`）驱动实时桥接的 iOS 27.2.1 画面，实测发现并合入 5 项实战优化——为 `AXUIElement` 设置 `0.5s` 消息超时且只探测主前台 App（防止挂起的桌面小组件阻塞查询）、将 `AxLink` 读超时放宽至 `4000 ms`（适配 `SpringBoard.axbundle` 冷加载）、过滤 `AXElement` 字面量 `"0"` 标识符并追加唯一节点后缀（解决 Fastbot Q 表撞车）、合成根节点不标 `scrollable=true`（提升有效点击占比至 73%）、新增 `configs/fastbot-max.config` 关闭随机边缘拖拽/`AppSwitch` fuzz（防止全面屏手势退出 iDroid）。优化后 1 分钟实机探索稳定注入 `579` 个事件（`52 CLICK`，0 丢包，0 次退出 iDroid），自主点进 iOS 日历（`com.apple.mobilecal`）、拉起 131 节点的 iOS 中文拼音键盘完成打字与搜索，增量 `gpu-host.log` 零管线拒绝。

### 仍待后续阶段验证的风险
1. **开启无障碍的长期副作用**：需在 Phase 2/3 长时间探索中评估全局开启 `_AXSApplicationAccessibilitySetEnabled(1)` 对重型三方 App / WebKit 内存占用和帧率的影响，确保测试开关关闭时零开销。
2. **长列表与复杂 SwiftUI 页面的查询延迟**：验证大树截断策略（最大深度 24 / 最大节点数 512）在 Photos 大相册网格或长网页中的响应耗时。
3. **坐标变换边界**：验证横屏旋转、非全屏留边、iPad `zoom` 缩放和 Watch `pose` 旋转场景下的 `boundsInScreen` 精度。

## 10. 边界说明

- **控件树不能替代视觉判定**：游戏、Metal 自定义画布（如 Notes 墨迹）、相机预览，以及黑屏、花屏、颜色通道错位、纹理缺失等渲染问题不会体现在控件树中。控件树用于大幅提升**定位精度、状态覆盖与工具复用率**，最终测试体系仍需与 [gui-agent-design.md](gui-agent-design.md) 中的日志判定和多模态视觉判定配合使用。
- **支持范围与已验证边界**：
  - **设备档位**：目前仅在 **iPhone (`iPhone14,7`, iOS 27.2.1)** 上完成完整真机验证；`GuestFiles.java`、`bridge_ctl.py` 与 `log_oracle.py` 已按 `files/device` 适配 **iPad (`iPad14,1`, `files/pad/`)** 的开关、路径同步与彻底清理（iPad 硬件待实测）；Apple Watch (`watchOS`) 与 Mac (`macOS`) 不在本次无障碍桥接支持范围内。
  - **单前台 App vs 多窗口/键盘**：当前 `idroid-axbridge` 实测并默认采用**单主前台 App 探测**（含前台 App 内弹出的系统中文/英文软键盘节点，如日历搜索实测 131 节点）；多窗口（如 iPad Split View / Slide Over）和跨进程浮层弹窗聚合属于后续可选演进，不在当前已验证能力内。
- **严格仅在主动开启时生效，普通用户零性能影响**：对非开发者普通用户，该桥接处于完全关闭状态——`launchd.plist` 不注册 `dev.idroid.axbridge`（零 guest 进程、零 `*.axbundle` 加载、零额外内存/jetsam 压力），Android 侧不创建 `AxLink` 线程与 `PanelAccessibilityProvider`（零 socket、零帧率与触控开销）。只有开发者/自动化测试主动写入 app 私有目录开关文件 `files/ax-bridge` 时，相关功能才会激活；移除该文件后，`GuestFiles` 会在下次启动前自动清理各设备档位下派生的 `ax-bridge-enabled` 并注销 `launchd` 任务。
