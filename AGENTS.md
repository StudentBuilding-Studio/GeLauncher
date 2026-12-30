# GeLauncher 维护指南与工程规范（AGENTS.md）

本文档面向后续维护本项目的 AI Agent 与开发者，记录项目长期必须遵守的设计哲学、架构红线、真实踩坑记录与测试发布规范。任何新增功能、重构或修 Bug 前，请先完整阅读本文件。

---

## 1. 项目定位与技术栈

- **定位**：极简、克制、可靠的 Windows Minecraft: Java Edition 启动器，能直接接管 HMCL / PCL2 / 官方启动器的 `.minecraft`。
- **架构分层**：
  - `gelauncher/core/`：纯标准库无界面核心，**严禁 `import tkinter` 或 `customtkinter`**。
  - `gelauncher/cli.py`：所有核心能力的命令行入口。
  - `gelauncher/ui/`：CustomTkinter + 原生 Tkinter 界面层，只做薄壳与交互编排。
- **运行环境与依赖**：
  - Python 3.11+（本机常用 `%LOCALAPPDATA%\Python\bin\python.exe`，Python 3.15），第三方依赖放在仓库内 `.deps/`（运行时通过 `PYTHONPATH=".deps"` 加载）。
  - 打包方式：`packaging/build_nuitka.ps1` 编译为 Nuitka onefile 单文件绿色版 `dist/GeLauncher.exe`（发布产物附带版本号 `GeLauncher-<ver>.exe` 与 `SHA256SUMS.txt`）。

---

## 2. UI 审美哲学与文本呈现原则

GeLauncher 追求**干净、克制、有桌面原生质感**的界面，**坚决摒弃粗糙的“AI 味”排版与文案**。

### 2.1 拒绝用标点硬拼多维信息
- **反面教材**：在一行长文本里用中点 `·`、竖线 `｜`、斜杠连续堆砌多个不同维度的字段，例如：
  `当前版本：0.1.5 · 新版本：0.1.5.2 · 下载来源：CNB 国内镜像 · 文件大小：12.9 MB`
  这种拼接既不美观，又让用户必须在一整串灰字里逐个找重点。
- **正确做法——用空间、分组与视觉层级代替标点拼接**：
  - **版本流转 / 状态主信息**：优先用简洁直观的视觉组合表达，例如标题或独立小标签展示 `0.1.5.2 → 0.1.5.3`、小胶囊标签（badge）或安静的次级短标签，而不是 `标签：值 · 标签：值`。
  - **多字段元信息（2–4 项）**：用轻量网格、左右对齐的小键值项、或分段微间距排布，让每个字段有独立的锚点，一眼扫过去就能读清。
  - **列表项副标题 / 状态**：如果只有 1 个核心补充信息（如版本号），直接用温和的空格或清晰的主副行层级呈现，不要机械地强塞 `·` 或 `｜`。

### 2.2 文本格式与内容洁癖
- **不要在纯文本控件里裸露 Markdown 语法**：更新日志、提示说明等展示框如果接收来自 GitHub / CNB 的文本，必须做轻量格式化（标题加粗、列表转缩进圆点、剥离原始 `#` / `` ` `` / `**`），或本身就写干净的自然语言纯文本。
- **文案要像人写的，不要像机器生成的**：
  - 按钮短促明确：`打开`、`浏览`、`检测`、`立即更新`、`跳过此版本`、`稍后提醒`。
  - 状态提示讲人话、有动作感，不写废话套话，不滥用感叹号和装饰性 emoji。
  - **严禁将面向人类的文档、README、发布说明、界面文案直接交给执行层子代理（如 DeepSeek）撰写**；必须由主控/人类亲自把关润色。

### 2.3 界面视觉克制与无冗余元素
- **按需显示动态控件**：例如下载进度条、取消按钮等，在未进入下载态时应彻底隐藏（`grid_remove()`），不要把空的进度条（特别是 CTk 在 `0.0` 时会在左端画个蓝点）一直晾在界面上误导用户。
- **四层语义表面色，不画生硬 1px 分割线**：
  - `TITLEBAR = ("#e4e7ec", "#1c1f24")`
  - `SIDEBAR = ("#eceff3", "#16181c")`
  - `BG = ("#f4f6f8", "#111315")`（主内容区 & 弹窗底色）
  - `CARD = ("#ffffff", "#1f2228")`（卡片 & 列表底色）
- 任何新建原生 `tk.Frame` / `tk.Label` / `tk.Canvas` / `tk.Text` / `tk.PanedWindow`，都必须用 `theme.tag_surface(widget, bg_token, fg_token=...)` 或 `theme.on_change` / `theme.off_change` 保证深浅主题切换零残色；固定深色区域（如终端风日志文本区）显式标记 `_theme_fixed_bg = True`。
- 设置项统一复用 `settings_row()`，减少 HWND 数量并保持全站对齐一致。

---

## 3. 架构与高危踩坑红线

以下每一条都是真实踩过的硬坑，修改对应模块时务必严格遵守：

### 3.1 页面切换与防闪烁
- 同容器内的页面/分页在初始化时全部预排在 `(row=0, column=0, sticky="nsew")`，切换只用 `tkraise()` 并包进 `app.transition(work)`（Win32 `WM_SETREDRAW`），严禁反复 `grid_remove()` / `grid()` 拆装 HWND。

### 3.2 对话框 `Dialog`、模态、`_poll()` 与下拉菜单
- 所有弹窗必须继承 `gelauncher/ui/widgets.py` 的 `Dialog`：
  - 必须保留 `_deactivate_windows_window_header_manipulation = True`（防止 `resizable(False, False)` 触发 CTk 延迟 `withdraw()` 导致模态锁死）。
  - 必须保留模块级 `_ACTIVE_DIALOGS` / `_DIALOG_OBSERVED_ROOTS` 常驻 `<Unmap>` / `<Map>` 监听，**严禁在顶层窗口上调用 `owner.unbind("<Map>", funcid)`**（CPython tkinter 的 `unbind` 会清空同一事件下的全部绑定）。
  - **Windows 最小化离屏模态死锁红线**：Windows 最小化窗口坐标为 `(-32000, -32000)` 而 `winfo_width/height` 仍大于 `1`。弹窗定位（`Dialog.center_on_parent`、`DangerConfirmDialog._safe_geometry`）必须同时检测 `state() == "iconic"`、`not winfo_viewable()` 及负离屏坐标并把几何夹紧到屏幕可视区；主窗恢复时 `_restore_owner_dialogs()` 需先重居中再恢复 `grab_set`；`close_later()` 必须先标 `_closing = True` 并 `grab_release()` 再 `withdraw()`，防止过渡期复活或离屏抢占输入。
  - **主线程 `_poll()` 防阻塞与游戏退出收尾红线**：`_poll()` 严禁在消息消费循环内同步进入 `wait_window()` 模态等待；必须先处理完 `stopped` 等状态恢复并在 `finally` 中保证重排（且设单帧消息上限），再通过 `after_idle` 异步弹出崩溃/失败提示。游戏进程退出后须短暂 `join` 日志泵并自动关闭日志 `sink` 与管道流；旧版 Alpha（`AlphaVanillaTweaker`）关窗硬编码 `System.exit(1)`，通过 `launch.is_expected_legacy_exit()` 结合运行时长与日志特征精准识别，不可粗暴吞掉非 0 退出码。
  - 下拉框统一用 `Combo` / `DropdownButton` / `DropdownPopup`，严禁再继承 `ctk.CTkComboBox`；`DropdownPopup._pick()` 必须经由 `after_idle` 异步派发回调，避免在 `<Button-1>` 回调栈内同步进入 `wait_window()`。

### 3.2.1 长列表虚拟滚动与搜索防抖（`InstanceList`）
- `gelauncher/ui/instance_list.py` 的 `InstanceList` 采用**视口虚拟滚动 + 列宽布局缓存 + 二分截断 + `O(1)` 索引**，只绘制当前可视区与缓冲区内的少量行。
- 批量填充列表（如「安装原版」「安装加载器」、已安装实例、目录、账号列表）一律使用 `set_rows()`，严禁循环调用数百上千次 `insert()`；严禁在逐行绘制中遍历全表调 `font.measure()`（会造成 `O(N²)` 主线程卡死）。
- 搜索过滤框统一使用 ~120ms 防抖且仅过滤内存缓存行，严禁在 `<KeyRelease>` 中每次按键同步重读磁盘 JSON / 扫描目录。

### 3.3 Win32 ctypes 与高 DPI 图标
- 所有 Win32 / DWM / Shell32 ctypes 调用必须显式声明 64 位安全的 `argtypes` / `restype`（如 `wintypes.HWND`、`wintypes.HANDLE`、`ctypes.c_ssize_t`）。
- 避免在 UI 线程对自身窗口同步调用会重入 `WndProc` 的 `SendMessage` / `ShowWindow`，优先 `ShowWindowAsync` / `PostMessageW`。
- 主窗口进入 `mainloop()` 前绝不调用 `root.withdraw()`（会触发 CustomTkinter 永久隐藏主窗）。
- 新矢量图标统一加到 `gelauncher/ui/icons.py`（纯标准库解析 SDF 生成抗锯齿 RGBA PNG → `tk.PhotoImage`，零 PIL 依赖）。
  - 接入 `CTkButton` 等 CustomTkinter 控件时，必须通过 `icons.nav_ctk_image()` / `VectorCTkImage`（零 PIL 继承 `ctk.CTkImage`，实现 `create_scaled_photo_image` 回调）实现高 DPI 与深浅色自动适配；不要直接传裸 `tk.PhotoImage`（会触发 CTk 警告），也严禁引入 PIL（`build_nuitka.ps1` 明确 `--nofollow-import-to=PIL`）。
  - 齿轮、多边形等复杂轮廓用精确闭合折线/线段 SDF 绘制，避免极坐标近似梯度造成锯齿毛刺。

### 3.4 老版本与 Java 选择
- 凡涉及判断实例所需 Java 版本，**一律调用 `version.required_java_version()` 与 `java_major_compatible()`**，禁止直接读可能为 `None` 的 `version.java_version` 或手写 `major >= required`（1.16.5 及以下 / LaunchWrapper 实例必须用 Java 8，不能误配 Java 17/21/25）。

### 3.5 网络下载、日志与安全底线
- 所有二进制下载必须先写 `.part`、限制大小上限、校验哈希（SHA-1 / SHA-256）通过后再 `os.replace`，失败/取消立即删 `.part`；缺失校验值宁可拒绝执行也不放行。
- 下载器遵循按文件多源降级与 4xx 快速失败，元数据请求支持 gzip 与断网过期缓存兜底。
- **绝不在任何日志、异常弹窗或 CLI 输出中打印 `access_token`、`refresh_token`、CurseForge API Key 或发布令牌**。
- 启动器自身运行日志统一经由 `gelauncher/core/app_log.py`（`AppLogger`）写入 `%APPDATA%\GeLauncher\logs\gelauncher.log`（20 MB 自动轮转，遵循 `GELAUNCHER_CONFIG_DIR` 隔离），与各实例游戏日志分离。

### 3.6 Nuitka 4.4 单文件打包与自动更新红线
- **运行形态识别**：Nuitka 4.4 onefile **不设置 `sys.frozen`**，也不保证设置 `NUITKA_ONEFILE_BINARY` 环境变量。全项目统一调用 `gelauncher/core/updater.py` 的 `current_executable()`（综合检查 `NUITKA_ONEFILE_BINARY`、`__compiled__` + `sys.argv[0]` / `containing_dir` + 与缓存目录对比、`sys.frozen`），不要在别处重复手写判断。
- **Windows PE 版本号**：`packaging/build_nuitka.ps1` 必须把版本号归一化为严格 4 段整数（如 `0.1.5` → `0.1.5.0`，`0.1.5.1` → `0.1.5.1`），否则 4 段版本号再拼 `.0` 会触发 Nuitka 报错。
- **无脚本自更新与 UAC**：
  - 原地替换采用新 exe 自带 `--apply-update` 模式，在 `entry.py` 与 `cli.py` 中于单实例锁和 `Config.load()` 之前拦截执行；绝不生成 `.bat`/`.ps1` 避免黑框和杀软误报。
  - 更新前必须先调用 `single_instance.release()` 释放命名 Mutex，新进程启动允许短暂 `retry_ms` 重试。
  - 目标目录不可写时通过 `ShellExecuteW("runas")` 请求 UAC 提权（返回值 `5` / `1223` 视为用户取消授权，需重新 `acquire()` 并保持旧进程存活）；提权替换完成后通过 `explorer.exe` 以**普通非管理员权限**拉起新版，防止管理员权限传染给 Minecraft。
  - 带版本号的旧 exe（`GeLauncher-x.y.z.exe`）自动升级为新版本号文件名，裸名 `GeLauncher.exe` 保持原名就地替换。
- **CNB（`cnb.cool`）接口约定**：
  - **匿名读取**：必须请求 `https://cnb.cool/<repo>/-/releases/latest` 并带 `Accept: application/json`，下载必须用 `asset["browser_download_url"]`（或 `https://cnb.cool` + `asset["path"]`）；**切勿用 `https://api.cnb.cool/...` 或 `asset["url"]`**，匿名会返回 401。
  - **鉴权发布**：`scripts/publish_release.py` 走 `https://api.cnb.cool` Swagger 4 步流程（`POST /-/releases` → `POST /asset-upload-url` 带 `ttl: 0` → `PUT upload_url` → `POST verify_url` 必须带 `Accept: application/json` 防 HTTP 406）；令牌需同时具备 `repo-code:rw` 与 `repo-release:rw`。
  - **密钥与脚本安全约定**：
    - CNB 令牌统一存放于仓库外私有文件 `%USERPROFILE%\.gelauncher-secrets\cnb_token`（读取优先级：`--cnb-token-file` → `$env:CNB_TOKEN` / `$env:CNB_ACCESS_TOKEN` → 默认密钥文件）；**严禁把令牌放进仓库、Git URL 或 `.git/config`**。
    - 推送 CNB 分支与标签使用 `git -c http.extraHeader="Authorization: Basic ..."`，任何异常信息必须对令牌原文与 Base64 串做脱敏。
    - 在 PowerShell 7（`pwsh`）下调用 `.cmd` 形态的 `gh` 包装脚本时，子进程需清空 `PSModulePath`，避免 Windows PowerShell 5.1 找不到 `Get-FileHash`；**严禁向 `gh.cmd` 命令行直接传递含换行符的 `--notes`**（`cmd.exe` 会按换行截断参数导致正文不全且丢弃后续附件参数），必须写临时 UTF-8 文件走 `--notes-file`，且发布完成后 CNB 与 GitHub 双源均须执行公开拉取与 SHA-256 校验。
    - 仓库内包含中文字符的 `.ps1` 脚本**必须保存为 UTF-8 with BOM（`EF BB BF`）**，否则 Windows PowerShell 5.1 会按系统 ANSI 解析导致引号错位报错。
- **Windows 工作区 `Low Mandatory Level` 与本地人工测试坑**：
  - 本机工作区目录（`D:\git\GeLauncher`）带有沙盒继承的 `Mandatory Label\Low Mandatory Level:(I)(OI)(CI)(NW)`。在 Windows 上直接双击位于工作区内的 `dist\GeLauncher.exe`，系统会强制以低完整性（Low Integrity）进程运行，导致 Nuitka 解包写入 `%LOCALAPPDATA%\GeLauncher\<ver>` 被拒绝（`Error, failed to open ... for writing.`，退出码 `2`）。
  - 本地人工测试打包产物时，应将 `dist\GeLauncher.exe` **复制**（不要同盘剪切/移动，避免沿用原 ACL）到工作区外的普通目录（如 `F:\GeLauncher\` 或桌面）运行。

---

## 4. 测试安全与发布流程

### 4.1 测试隔离铁律
- **严禁任何测试或调试脚本触碰用户真实配置目录（`%APPDATA%\GeLauncher`）**：启动 `LauncherApp` 或调用 `Config` 前，必须通过 `GELAUNCHER_CONFIG_DIR` 环境变量指向临时目录。
- **Windows Python 3.15 + Tcl 8.6 跑 UI 测试红线**：
  - 运行包含 `tkinter` 的 `pytest` 时务必加 `-s`（关闭 pytest 标准流捕获），否则在无控制台管道环境下多次创建/销毁 `Tk()` 会触发 Tcl 底层 `called Tcl_Close on channel with refCount > 0` 崩溃弹窗。
  - UI 测试夹具中使用 `root.update_idletasks()` 而非 `root.update()`，并在测试中屏蔽 `_preload`、后台自动更新检查等网络副作用。
- 常用回归命令（排除历史遗留的 `tests/test_ui.py`）：
  ```powershell
  $env:PYTHONPATH = ".deps"
  $env:GELAUNCHER_CONFIG_DIR = "$env:TEMP\gelauncher-test-isolated"
  C:\Users\admin\AppData\Local\Python\bin\python.exe -m pytest --ignore=tests/test_ui.py -s
  ```

### 4.2 打包与双源发布
1. 同步更新 `gelauncher/__init__.py`（`__version__`）与 `pyproject.toml`（`version`）。
2. 一键编译并发布到 CNB + GitHub（自动读取 `%USERPROFILE%\.gelauncher-secrets\cnb_token` 或 `$env:CNB_TOKEN`，自动推送 CNB 分支与标签，并做 CNB 公开匿名拉取校验）：
   ```powershell
   # 先预演检查产物与 SHA-256
   powershell -ExecutionPolicy Bypass -File scripts/publish.ps1 -DryRun
   # 编译单文件版并双源发布（也可传 -Target cnb 或 -Target github，以及 -NotesFile <说明文件>）
   powershell -ExecutionPolicy Bypass -File scripts/publish.ps1 -Build -Target all -NotesFile <说明文件>
   ```
   （单独编译可直接跑 `powershell -ExecutionPolicy Bypass -File packaging/build_nuitka.ps1`。）
3. **验证不能只看单测，排障必须证据先行**：
   - 涉及 Nuitka 打包、窗口行为、网络协议（CNB/GitHub/BMCLAPI）与 PowerShell 脚本的改动，必须做真实环境/真实产物验证，发现异常直接定位根因，不得粉饰太平。
   - **排障纪律**：遇到启动失败、卡死或权限拒绝时，**先查第一手事实证据**（`%APPDATA%\GeLauncher\logs\gelauncher.log`、实例日志、`icacls` 权限/完整性级别、真实进程列表与标准错误输出），定位后再验证；**严禁在未核清权限与日志前盲目猜测、反复重编探测产物浪费时间**。

---

## 5. AI Agent 上下文与 Token 节流规范

长对话每多一轮工具调用都会重传全部历史上下文，token 消耗随轮次呈平方级放大。在本仓库协作时，主控 Agent 必须遵守以下上下文工程铁律：

1. **渐进式披露，严禁盲读整文件**：
   - 查阅大文件（如 `app.py`、`pages.py`、`widgets.py`、`instance_list.py`、`install_loader.py`）前，先用关键字/行号搜索定位目标函数，仅读取相关 50–150 行切片，禁止动辄整文件全文读入主上下文。
   - 读取日志文件（`gelauncher.log`、`gelauncher-ui-crash.log`、实例游戏日志）一律只取尾部 30–50 行，绝不从文件头直接读入数十 KB 历史栈帧。
   - 已由系统规则自动注入的文件（如本 `AGENTS.md`）除非确认已变更，否则不重复全文读取。
2. **用好子代理上下文隔离，禁止重复阅读**：
   - 已派发 `dsh` 调研或修改的文件，主控等待期间不得重复全文读取同一批文件；要求 `dsh` 严格按短结构化摘要（≤40 行）回传。
   - 主控验收优先看 `git status --short` + `git diff --stat`，再仅对关键风险片段定向抽查，不把几十 KB 原始 diff 或修改后的整文件原样灌入主上下文。
3. **命令输出本地裁剪后再回传（Output Sandboxing）**：
   - 运行 `pytest -s` 时，将 Tk 销毁后的无害 `invalid command name ...` 背景噪声重定向到临时日志文件（`2> $errLog`），仅回传通过/失败汇总；仅在退出码非 `0` 时查看失败项与尾部报错。
   - Nuitka 打包、事件日志查询、批量检索等高噪声命令只保留末尾汇总行或用 `--json` 抽取关键字段。
4. **证据先行压缩轮次，按里程碑切会话**：
   - 排障先查日志 / `icacls` / 进程表 / 真实 stderr，用 1–2 轮精准定位替代多轮盲猜试错。
   - 单个清晰阶段闭环（如「修完 Bug 提交」「完成功能重构」「完成打包发版」）后，建议及时提示用户使用 `/compact` 或新开对话，避免把多个大阶段堆在同一条超长会话中导致高水位重传与注意力稀释。
