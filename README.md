# Galgame_Manager
所有内容均由 AI 生成制作

简体中文 | [日本語](README_JA.md) | [English](README_EN.md)

面向 SteamOS / Linux 桌面模式（原生支持 Wayland 与 X11）的 Galgame 管理与安装工具，无需 root 权限即可自动完成游戏管理、安装与 Steam 集成

软件内置用户态 FUSE 静默挂载、临时 Proton 容器与注册表自动迁移，支持单盘与多盘光盘镜像、非镜像 EXE 安装文件夹以及已有 Steam 游戏库一键导入，安装后只把干净的游戏本体保存到 `~/Documents/Galgame/`，默认固定使用 VNDB 高清竖版封面并支持多来源简介与跨语言翻译，同时内置桌面模式 CuNNy + Lanczos-2 AR 实时游戏超分与 waifu2x 封面超分，无需 Decky 插件即可一键全屏超分游玩

# 特性

- **光盘镜像、EXE 文件夹与 Steam 游戏导入**
  - 支持 `.iso` / `.mdf` / `.mds` / `.md0` / `.bin` / `.cue` / `.img` / `.nrg` 光盘镜像，也支持直接添加 EXE / MSI 安装文件夹（自动识别嵌套目录）
  - 内置 FUSE 静默挂载，不弹出 KDE 设备通知，必要时自动切换为 `7zz` 解压或 `udisksctl`
  - 多盘镜像无冲突时自动合并，存在同名文件冲突时自动切换为安装中途原地换盘
  - 「添加游戏」界面以封面卡片形式仅列出尚未导入的已安装 Steam 原生游戏，支持蓝框多选一键导入（原地关联，不移动或删除 Steam 文件）

- **隔离安装与干净目录**
  - 在临时 Proton 容器内自动配置日文环境、高分屏 DPI 缩放以及安装程序 CJK 字体映射（覆盖 RichEdit 许可协议等界面），避免安装程序与更新补丁界面出现方块字、乱码或字体过小
  - 使用 Proton 模板缓存与目录大小写折叠（casefold）加快初始化，安装时默认自动优先选用 GE-Proton 11 及以上版本
  - 安装完成后只保留干净的游戏本体到 `~/Documents/Galgame/`，自动迁移注册表并添加到 Steam，Steam 运行时会先询问是否重启

- **桌面模式 CuNNy + Lanczos-2 AR 实时超分与统一启动设置**
  - 内置独立桌面模式 `gamescope-cunny` 与 `cunny-run`，不依赖 Decky 插件，并兼容 Steam 游戏模式直通运行
  - 在 **「更多」→「启动设置」** 中统一配置启动方式（通过 Steam 启动 / 本地启动）、语言环境 UTF-8（`ja_JP.UTF-8` / `zh_CN.UTF-8` / `en_US.UTF-8`）、WineD3D、自定义启动选项与「安装组件」，保存后实时热更新运行中 Steam 客户端的启动项，无需重启 Steam 即刻生效
  - 在 **「更多」→「设置CuNNy」** 中优先显示单游戏设置（分辨率与帧率，优先级高于全局），点击左下角 **「全局」** 可设置全局着色器、分辨率与帧率（默认 `CuNNy-4x16-NVL`、60 帧、720P）
  - 在 **「更多」→「设置Proton」** 中可为当前游戏单独指定 Proton 版本并实时同步到 Steam（仅对该游戏的启动、组件与更新生效，不影响其他游戏与安装程序），左下角提供 **「自动下载Proton」** 一键后台下载 GE-Proton 最新版与常用版本（`GE-Proton10-34`、`9-27`、`8-32`），自动跳过已安装版本并可随时查看下载进度
  - 点击右上角绿色 **「启动游戏」** 后切换为浅蓝 **「运行中」**，实时监测进程并在游戏退出或启动失败时自动恢复

- **不修改 SteamOS 只读系统**
  - 程序文件、Python 虚拟环境、CuNNy 运行文件与辅助工具（`winetricks` / `7zz` / `waifu2x-ncnn-vulkan`）全部保存在 `~/.local/share/Galgame_Manager`，不受系统更新影响

- **VNDB 高清封面、多源简介与 waifu2x 封面超分**
  - 游戏封面默认固定从 VNDB 获取高清竖版封面，同时支持在 **「更多」** 或卡片右键菜单的 **「封面来源」** 中为单游戏切换为 VNDB / 月幕 Galgame，或使用 **「更换本地封面」**
  - 简介与元数据默认按界面语言自动选择信息来源（中文优先国内直连的月幕 Galgame 并自动兜底 VNDB，日文与英文使用 VNDB），缺失当前语言简介时自动探测其他语言并翻译，也可在 **「环境检查」** 中手动切换信息来源
  - 进入任意游戏二级界面时会立即提升该游戏的封面、简介与超分处理优先级，并支持并行缓存加载
  - 界面封面默认使用后台 Vulkan 加速的 `waifu2x-ncnn-vulkan`（`models-cunet` 2x）超分一次并永久缓存（未安装时自动回退到 CuNNy 4x16-NVL OpenGL），不卡顿且保留原画质感

- **游戏库管理、预览图与补丁同步**
  - 启动时自动识别 `~/Documents/Galgame/` 中已安装的游戏并在检测到游戏时自动进入 **「游戏」** 界面，点击右上角 **「添加游戏」** 或拖入游戏文件夹 / `.exe` 即可导入
  - 鼠标悬停游戏卡片时平滑淡入淡出横向预览图（优先 VNDB 截图、Steam 游玩截图与 Steam 商店截图）与游玩时长，自动区分本地启动与 Steam 启动时长，按当前所选启动方式显示对应时长数据
  - 全界面采用清晰粗体排版，所有带滚动条的控件在无操作时自动隐藏滚动条，所有文件与目录选择器默认定位到系统下载目录
  - 通过 **「更新」** 打补丁或手动修改目录后，改动都会自动同步回 `~/Documents/Galgame/` 原游戏目录，点击 **「打开游戏目录」** 直接打开实际游戏位置

- **多语言界面、完整日志导出与命令行模式**
  - 首次启动自动识别系统语言，在 **「安装」** 界面右上角的 **「环境检查」** 中可切换中 / 日 / 英界面、调整信息来源、保存 SteamGridDB API Key 或导出完整诊断日志（默认定位到下载目录并可自选保存位置）
  - 提供仅依赖 Python 标准库的命令行模式，无需安装 PySide6 也能查询、安装或导入注册表

# 安装方式

1. 前往本仓库的 [Releases](https://github.com/Azuuuma/Galgame_Manager/releases) 页面下载压缩包
   - `Galgame_Manager.zip`

2. 在 SteamOS / Linux 桌面模式解压，进入 `Galgame_Manager` 文件夹

3. 双击 **`Galgame_Manager.desktop`** 启动程序
   - 首次运行会自动弹出进度条，在用户目录配置 Python 虚拟环境、PySide6、waifu2x 封面超分组件与快捷方式，全程无需终端和密码

# 使用方法

1. **安装光盘镜像或 EXE**
   - 在 **「安装」** 页面的 **「1. 光盘镜像 / EXE」** 中点击 **「添加文件夹」** 或直接拖入镜像 / EXE 文件夹，确认游戏名称与保存目录
   - 点击 **「开始安装」** 自动准备环境并启动安装程序，多盘需要换盘时直接在界面点击切换
   - 安装结束后选择游戏主程序 `.exe`，程序会自动整理目录、导入注册表、写入封面并在 Steam 运行时询问是否重启

2. **游戏库管理与超分设置**
   - 在 **「游戏」** 封面列表右上角点击 **「添加游戏」** 可导入已有 Steam 游戏或本地游戏，点击封面进入详情页后右上角显示 **「启动游戏」** 与 **「更多」**，右键封面卡片也可直接呼出相同菜单
   - 点击 **「更多」→「启动设置」** 可统一配置启动方式、UTF-8 语言环境、WineD3D、自定义启动选项与安装组件（保存即热更新 Steam，无需重启）
   - 点击 **「更多」→「设置CuNNy」** 可调整单游戏分辨率与帧率（左下角 **「全局」** 配置全局着色器、分辨率与帧率），点击 **「更多」→「设置Proton」** 可单独切换 Proton 版本或一键后台下载 GE-Proton，点击 **「封面来源」** 或 **「更换本地封面」** 可自定义封面，再次点击 **「游戏」** 标签或按 `Esc` 返回列表

3. **命令行模式（可选）**
   - 无需安装 PySide6，可直接在终端运行以下命令

```bash
./run_galgame_manager.sh --cli inspect <镜像或EXE文件夹>
./run_galgame_manager.sh --cli protons
./run_galgame_manager.sh --cli list
./run_galgame_manager.sh --cli import-reg <compatdata目录> <注册表文件.reg>
./run_galgame_manager.sh --cli install <镜像或EXE文件夹...> --name "游戏名称"
```

# 兼容性说明

- 主要面向 SteamOS 桌面模式开发，原生支持 Wayland 与 X11，同时兼容安装有原生版 Steam（非 Flatpak 版）、Proton 与 `/dev/fuse` 的常见 x86_64 桌面 Linux 系统（如 Arch / CachyOS / Bazzite / Fedora / Ubuntu）
- 首次启动会自动在用户目录安装 Python 环境和 PySide6，无需 root 权限，若桌面环境不允许直接双击 `.desktop`，可勾选允许作为程序执行或在终端运行 `./launch.sh`
- 内置的 `gamescope-cunny` 面向较新的 SteamOS / Arch 运行库，较老的 Linux LTS 若缺少新版 `GLIBC` / `GLIBCXX`，普通安装、管理与启动仍可正常使用，超分组件需在本机重新编译替换

# 卸载

- 双击程序目录中的 **`Uninstall_Galgame_Manager.desktop`** 即可卸载
- 卸载会自动清理 Steam 中残留的 `gm-cunny-launch` 启动包装项（保留原有环境变量并确保卸载后仍可在 Steam 端正常启动游戏），同时删除程序文件、虚拟环境、缓存与快捷方式，不会删除 `~/Documents/Galgame/` 中的游戏本体和 Steam 兼容层数据（`compatdata`）
- 如需保留游戏记录、设置、封面和注册表备份，可在终端执行 `./uninstall_steamos.sh --keep-data`

# 开源协议与致谢

本仓库遵循 GPL-3.0 开源协议

感谢以下开源项目与数据服务
- [PySide6](https://doc.qt.io/qtforpython-6/)
- [Proton](https://github.com/ValveSoftware/Proton)
- [Gamescope](https://github.com/ValveSoftware/gamescope)
- [CuNNy](https://github.com/funnyplanter/CuNNy)
- [waifu2x-ncnn-vulkan](https://github.com/nihui/waifu2x-ncnn-vulkan)
- [Winetricks](https://github.com/Winetricks/winetricks)
- [7-Zip](https://www.7-zip.org/)
- [VNDB](https://vndb.org/)
- [月幕 Galgame](https://www.ymgal.games/)
- [SteamGridDB](https://www.steamgriddb.com/)
