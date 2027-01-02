# Ge Launcher

[简体中文](README.md) | English

A minimal Minecraft: Java Edition launcher made for a few friends. Python 3.11+ / CustomTkinter
(`pip install -r requirements.txt`) — no build step required.

Supports Vanilla / Fabric / Forge / NeoForge, offline accounts, and Microsoft accounts via the
device-code flow. It can take over an existing `.minecraft` created by HMCL, PCL2, or the official
launcher.

Design notes (Chinese): [简化启动器方案.md](简化启动器方案.md).

## Features

### Launching & instances

- Parses version JSON, merges `inheritsFrom`, filters libraries by rules, extracts natives,
  and builds the `java` command line
- Automatically forwards active HTTP/HTTPS system proxies to the Minecraft JVM (without hijacking
  raw TCP multiplayer sockets, and falling back to direct connections if a loopback proxy is down),
  preventing startup timeouts in mods like `SerializationIsBad` that fetch remote configs
- **An instance is a folder**: `versions/<instance>/`, with the real game version stored in
  `clientVersion`; duplicate instance names are rejected
- Version isolation by default: mods, saves, and options.txt live inside the instance folder
- Per-instance settings: memory, Java, window size, log window (off by default), JVM arguments,
  process priority
- Instance settings can be reset to global defaults
- "Repair missing files" repairs both vanilla/loader files (including `inheritsFrom` and missing
  asset indexes) and missing/unresolved modpack files

### Loader installation

- Fabric / Forge / NeoForge, always installed into the existing instance (same idea as HMCL patches)
- Automatically checks loader compatibility for the instance's Minecraft version, with manual refresh
  and offline stale-cache fallback
- Pick a loader version from a list before installing
- Forge / NeoForge install through `install_profile` / processors and do not rely on the installer's
  `--installClient`
  - Legacy Forge (1.6.4 / 1.7.10 / 1.12.2) and 1.20.1 NeoForge are supported via `install_profile`
  - The original instance JSON is backed up as `<id>.json.vanilla-backup`; uninstalling restores it
  - Only one loader per instance at a time
- An installer JAR is executed only after its **sha1 checksum is verified**. If no checksum is
  available, the launcher falls back to profile-based installation instead of running the JAR

### Modpack import

- Modrinth `.mrpack`, CurseForge `manifest.json`, MCBBS, MultiMC/Prism, HMCL exports, and plain
  `.minecraft`-style zips
- Detects game version and loader automatically, then installs vanilla, installs the loader,
  concurrently resolves and downloads manifest files, and extracts overrides
- Persists structured file entries (`manifestFiles`, including CurseForge `projectId`/`fileId` and
  hashes) in `gelauncher-modpack.json`, so partially failed imports can be resumed later via
  "Repair missing files"
- The detected game version is read-only by default; click "Edit" if detection is wrong
- CurseForge resolves concurrently in batches through `mod.mcimirror.top` by default (no API key).
  You can also configure `GE_CURSE_API_KEY` or `curse_api_key` to use the official API

### Downloads & proxy

- **Configurable concurrency & Keep-Alive**: adjust concurrent file downloads in Settings (default
  16, range 4–64); bulk downloads reuse persistent worker connections and schedule larger files
  first, while live speed and progress stay in the log window status bar without spamming log files
- **Large-file split acceleration**: files ≥ 4 MB automatically download in parallel 2 MB HTTP
  `Range` chunks with hedged retries on slow tail chunks, falling back seamlessly to single-stream
  downloads if a server does not support `206` (toggleable in Settings)
- **Three-mode download proxy**: Auto (direct for domestic mirrors `bangbang93.com`,
  `mcimirror.top`, `cnb.cool`; system proxy for everything else), Direct (bypass proxy for all
  launcher downloads), or System (follow system proxy for all hosts), honoring `NO_PROXY` and
  Windows `ProxyOverride` independently from in-game JVM proxy forwarding
- Automatically invalidates cached source health when proxy settings or proxy mode change

### Java

- Separates hard incompatibilities from soft recommendations: legacy versions (≤ 1.12.2 /
  `LaunchWrapper` / legacy Forge) strictly require Java 8; pure vanilla 1.13–1.16.5 recommends
  Java 8 in auto mode but allows manual selection of newer Java (such as Java 21) without blocking
- **Cache-first Java checks before launch**: checks the startup-cached Java list first and rescans
  local installations only when no compatible runtime is present; if a manually chosen Java is
  incompatible but a compatible local runtime already exists, offers a one-click switch instead of
  prompting to download Temurin JDK again
- Offers to download Temurin JDK automatically only when no compatible runtime is found on disk
- Downloaded Java lives in `%APPDATA%\GeLauncher\java\`, not inside the game directory

### UI

- CustomTkinter with three pages: Versions / Accounts / Settings; main sidebar and sub-navigation
  rails use a single-Canvas `NavList` (zero child HWNDs, zero-PIL analytical SDF vector icons) with
  scoped, erase-free page transitions to eliminate selection-box and page-switch flicker
- Light / Dark / Follow system themes layered with four semantic surface colors
- Custom title bar with a high-DPI icon, adjustable fonts, minimize / close, and dragging
- Confirmation dialogs use zero-PIL antialiased vector badge icons and a 3-second countdown guard
  when deleting an instance
- Instance details are split into Instance Settings / Auto Install / Browse / Manage, with a
  scrollable right-hand panel
- Settings and instance settings share the same row layout; choice-only dropdowns are read-only

### Auto-update & diagnostics log

- Checks stable releases from the [CNB mirror](https://cnb.cool/studentbuilding-studio/GeLauncher)
  first and automatically falls back to GitHub Releases
- Silent background check on startup, "skip this version", and manual checks under Settings → About
- Script-free in-place replacement for single-file Nuitka builds (enforcing SHA-256 and PE header
  verification with automatic `.old` rollback), with Windows UAC elevation for read-only folders and
  non-elevated relaunch
- Dedicated launcher log window under Settings → Environment → Diagnostics & Directories, persisted
  to `%APPDATA%\GeLauncher\logs\gelauncher.log` (rotated at 20 MB)

### Reliability & security

- sha1 / sha256 verification for all downloads, multi-source fallback, fast-fail on 4xx, `.part`
  temp files, and a 4 GB per-file limit
- Installer JARs must pass sha1 verification before execution
- Download and extraction size/file-count limits to prevent zip bombs and disk exhaustion
- `--accessToken` is redacted in log windows
- Rolling `.bak` backup on every `config.json` save; corrupt configs are backed up as
  `.corrupt-<timestamp>` and recovered automatically when possible
- Windows single-instance lock so two launchers cannot overwrite configs or install into the same
  instance concurrently
- Install/import tasks can be cancelled (including by closing the task window); partial files
  created by the task are cleaned up
- If the game fails to start or exits with a non-zero code, a dialog appears with access to the log

## Quick start

```bash
# List versions in a game directory
python -m gelauncher versions --game-dir "D:\Minecraft\.minecraft"

# Open the GUI (or double-click 启动界面.bat in the repo root)
python -m gelauncher ui

# Environment check (Java / assets / libraries)
python -m gelauncher doctor
```

Common commands:

```bash
python -m gelauncher install --version-id 1.21.8 --game-dir <dir>
python -m gelauncher install --version-id 1.21.8 --instance-name Survival --game-dir <dir>
python -m gelauncher install-loader --loader fabric --mc 1.21.8
python -m gelauncher install-loader --loader forge  --mc 1.21.8
python -m gelauncher install-loader --loader neoforge --mc 26.3
python -m gelauncher remove-loader  --loader fabric --mc 1.21.8
python -m gelauncher import-modpack --file pack.mrpack --instance-name MyPack
python -m gelauncher launch --version-id 1.21.8 --dry-run
python -m gelauncher launch --version-id 1.21.8
```

## Directory layout

- **Version isolation**: the game working directory defaults to `versions/<id>/`
- The `.minecraft` root only contains `libraries/`, `assets/`, and `versions/`
- Launcher config: `%APPDATA%\GeLauncher\config.json` (with `.bak` backup)
- Launcher log: `%APPDATA%\GeLauncher\logs\gelauncher.log` (rotated to `.1` at 20 MB)
- Shared metadata cache: `%APPDATA%\GeLauncher\cache\meta\`
- Auto-installed Java: `%APPDATA%\GeLauncher\java\`
- Game log: `<game dir>/logs/gelauncher-<instance>.log` (rotated to `.1` at 20 MB)

## Accounts

- **Offline account**: only letters, digits, and underscores, up to 16 characters.
  UUID is derived from `md5("OfflinePlayer:<name>")`
- **Microsoft account**: device-code login, approved by Mojang. Tokens are refreshed automatically
  and multiple accounts can be switched on the Accounts page.
  Setup notes: [msa-setup.md](msa-setup.md) (Chinese)

> Account tokens are stored only in the local `config.json` and are never uploaded.
> Do not share your `config.json` with others.

## FAQ

**Old versions (1.12.2, etc.) crash with `ClassCastException: AppClassLoader`**

That means Forge is running on Java 9+. The launcher automatically chooses Java 8 for versions that
require it; you can also set Java 8 manually in the instance settings.

**Forge installation says "cannot get installer sha1"**

For safety, the launcher refuses to execute installer JARs without a checksum. If the version ships
an `install_profile`, the launcher automatically uses profile-based installation instead. Otherwise
check whether your network can reach BMCLAPI.

**Downloads hang / I need a proxy**

Set `HTTPS_PROXY` / `HTTP_PROXY`, or rely on the Windows system proxy. Use `NO_PROXY` to exclude
local hosts.

**Windows SmartScreen warns on first run**

Release builds are not code-signed. Click "More info → Run anyway". See
[packaging/signing.md](packaging/signing.md).

## Known limitations

- Installing very old Forge versions depends on `install_profile` inside the installer. If an
  installer has neither a usable profile nor a verified checksum, only already-installed instances
  can be launched
- The official CurseForge API is blocked by Cloudflare on some networks; the third-party proxy
  `mod.mcimirror.top` is used by default and its availability is outside this project's control
- No multiplayer hosting, mod management, or skins
- Automatic Java installation and in-place self-update are Windows x64 only

## Development

Maintenance rules and UI design guidelines (Chinese): [AGENTS.md](AGENTS.md).

```bash
python -m pip install -r requirements.txt   # runtime dependency (customtkinter)
python -m pip install pytest                # test dependency
# Run isolated regression tests (always set GELAUNCHER_CONFIG_DIR to avoid touching real config)
GELAUNCHER_CONFIG_DIR=/tmp/ge-test python -m pytest --ignore=tests/test_ui.py -s   # 337 tests
```

Code structure:

```
gelauncher/
├── core/                    # UI-free core, does not import tkinter
│   ├── app_log.py           # launcher runtime log (ring buffer + rotating file)
│   ├── updater.py           # CNB / GitHub auto-update, SHA-256 check, UAC self-replace
│   ├── cancel.py            # cooperative cancellation (CancelToken)
│   ├── java.py              # locate Java, choose by version
│   ├── java_scan.py         # scan system/launcher Java, deduplicate
│   ├── java_install.py      # download Temurin JDK (sha256 verified)
│   ├── forge_processors.py  # Forge/NeoForge processors and install_profile
│   ├── install_loader.py    # Fabric / Forge / NeoForge installation & compatibility checks
│   ├── install_vanilla.py   # vanilla installation
│   ├── modpack.py           # modpack detection and import
│   ├── models.py            # version JSON → dataclasses
│   ├── layout.py            # .minecraft directory conventions
│   ├── rules.py             # rules[] evaluation
│   ├── libraries.py         # Maven coordinates / classpath / natives
│   ├── inherit.py           # inheritsFrom merging
│   ├── natives.py           # natives extraction (zip-slip protected)
│   ├── command.py           # placeholders / offline UUID
│   ├── net.py               # downloader: concurrency / Range split hedging / Keep-Alive / proxy modes / cache
│   ├── process_priority.py  # Windows process priority
│   ├── repair.py            # repair missing files (vanilla / loader / inheritsFrom / modpack)
│   ├── microsoft.py         # Microsoft device-code login
│   ├── accounts.py          # selected account → launch account
│   ├── logfmt.py            # log4j XML → readable log lines
│   └── launch.py            # checks + command building + process + log pump
├── cli.py                   # command-line entry point
└── ui/                      # CustomTkinter UI
    ├── app.py               # main window / navigation / tasks / single instance / updates
    ├── pages.py             # versions, accounts, settings pages
    ├── icons.py             # pure-stdlib analytical SDF high-DPI vector icons (no PIL)
    ├── titlebar.py          # custom title bar
    ├── winframe.py          # native caption removal / high-DPI icon / DWM theme sync
    ├── theme.py             # themes and four-layer semantic palette
    ├── instance_list.py     # canvas-drawn list
    ├── scrollbar.py         # lightweight scrollbar
    ├── widgets.py           # Card/Combo/Dropdown/NavList/SmoothScrollFrame/MemoryStatusBar/Dialog
    ├── confirm.py           # confirmation dialog (vector badge icons + danger countdown)
    ├── single_instance.py   # single-instance lock (with release & handoff retry)
    ├── log_window.py        # standalone log window (game log / launcher log)
    ├── update_dialog.py     # update prompt (progress & lightweight Markdown rendering)
    ├── install_dialog.py / loader_dialog.py / import_dialog.py
    ├── offline_dialog.py / msa_login.py
    └── dpi.py               # DPI awareness
```

## Packaging & publishing

The primary distribution is a single-file portable Nuitka executable (no `_internal/` folder;
cached extraction makes subsequent launches fast):

```powershell
# Build single-file dist/GeLauncher.exe
powershell -ExecutionPolicy Bypass -File packaging/build_nuitka.ps1

# Build and publish to CNB mirror + GitHub Releases (generates versioned exe + SHA256SUMS.txt)
powershell -ExecutionPolicy Bypass -File scripts/publish.ps1 -Build -Target all
```

- CNB publish token is read from `%USERPROFILE%\.gelauncher-secrets\cnb_token` or `$env:CNB_TOKEN`
- Legacy PyInstaller directory build script remains available at `packaging/build.ps1`
- Icon: `packaging/GeLauncher.ico` is generated from `icon瓜.png` (16–256 px, nearest-neighbor),
  regenerate with `python packaging/make_icon.py`
- Code signing: see [packaging/signing.md](packaging/signing.md)

## Progress

- [x] M0 skeleton + fixtures + pytest
- [x] M1 offline launch of Vanilla / Fabric / Forge
- [x] M2 vanilla installation (manifest + mirrors + sha1)
- [x] M3 Fabric (meta profile)
- [x] M4 Forge / NeoForge (processors / install_profile)
- [x] M5 UI (CustomTkinter)
- [x] M5.5 themes, cancellation, auto Java, preloading
- [x] M6 packaging & distribution (Nuitka single-file portable)
- [x] M7 single instance, system proxy, download limits, log rotation, security checks
- [x] M8 loader compatibility checks, global launcher log, CNB / GitHub auto-update (with UAC), and custom SDF vector icons
- [x] M9 Range-split parallel downloads & bulk Keep-Alive optimization, modpack repair, three-mode download proxy & JVM proxy forwarding, tiered Java compatibility checks, and flicker-free single-Canvas navigation

## Disclaimer

This is an **unofficial** tool. It is not affiliated with or endorsed by Mojang Studios or Microsoft.

- It does not contain or distribute any Minecraft game files
- You must own Minecraft: Java Edition to use it
- Downloaded metadata, libraries, and assets come from public APIs and remain the property of their
  respective owners
- Follow the [Minecraft EULA](https://www.minecraft.net/en-us/eula) and Microsoft's terms

## License

[MIT](LICENSE)
