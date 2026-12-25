# 谷歌表格工作表极速归档与固化工具 v3.0 (Windows & macOS 双平台版)

一款基于 Python + PyQt6 的跨平台本地桌面工具（原生支持 **Windows** 与 **macOS**），用于对大型 Google Sheets 进行**批量高速备份、公式彻底固化为真实数值/日期/文本、断点续传、定时自动备份、继承原文档共享权限、双端归档记录溯源以及安全清理母表瘦身**。

## 核心功能

- **🔍 备份前预检模式（Pre-flight）**：正式开始前弹出清晰预检报告，展示待复制工作表数、预估 Google API 读写请求数、是否触发 60 次/分钟冷却等待及预计耗时；勾选删除母表时醒目标注删留明细与高危提醒。
- **🔄 断点续传（Checkpoint & Resume）**：备份过程每复制完一张工作表实时保存进度；遇断网或意外中断时，下次对同一母表发起备份可一键从断点续传，自动跳过已完成的工作表。
- **⏰ 定时自动备份（软件内定时 + 系统级无人值守）**：
  - 内置「⏰ 定时自动备份」标签页，支持设置每周/每天定时计划（为防误删，定时模式强制仅备份不删母表）；
  - 支持 `--run-scheduled` 无界面后台命令行模式，一键生成 Windows 任务计划（`schtasks`）与 macOS `launchd` 配置，关闭软件窗口也能凌晨自动执行。
- **⚡ 批量 API 极速处理 + 60 次/分钟智能配额保护**：三合一原子 `batchUpdate` + 自适应大容量分批写入 + 60 秒滑动窗口主动配额限速器 + 跨分钟 `429`/`5xx` 自动退避重试，稳妥处理 100~200 个工作表的超大表格。
- **🧹 100% 死数据固化（保留真实数字/日期/复选框类型）**：使用 `UNFORMATTED_VALUE` + `SERIAL_NUMBER` 读取原始值并以 `RAW` 回填，彻底清除 `=IMPORTRANGE` 等一切公式的同时，完整保留数字/日期格式与可计算类型（求和、排序、筛选均正常）。
- **📝 双端【备份记录】溯源 + 本地日志落盘**：原母表与新生成的 `-ok` 备份文档末尾同步生成原生超链接【备份记录】（自动取消隐藏、免疫公式注入）；所有运行日志按日持久化至本地安全目录，界面一键打开排查。
- **🔒 零隐私残留本地安全存储**：
  - Windows 存放在 `%LOCALAPPDATA%\google_sheet_backup_tool\`（Win32 DPAPI 系统级加密）；
  - macOS 存放在 `~/Library/Application Support/google_sheet_backup_tool/`（主密钥优先托管于 **macOS 系统钥匙串 Keychain** + `0700`/`0600` 权限隔离）；
  - 源码目录 100% 不含任何个人路径、业务链接或登录凭据。

---

## 项目模块化结构

```text
├── backup_tool_gui.py        # 启动入口（GUI 与 --run-scheduled 命令行模式）
├── core/
│   ├── paths.py              # 跨平台私有目录、资源路径与 Google ID 严格校验
│   ├── security.py           # Windows DPAPI / macOS Keychain+Fernet 加密与日志落盘
│   ├── checkpoint.py         # 断点续传原子持久化管理（防路径穿越）
│   ├── sheets_engine.py      # Google API 核心引擎、预检估算与 60次/分钟限速器
│   └── scheduler.py          # 定时计划计算与 Windows/macOS 系统定时任务生成
├── ui/
│   ├── dialogs.py            # OAuth 置顶授权弹窗 & 备份前预检报告弹窗
│   └── main_window.py        # 三标签主窗口、断点交互与跨平台亮色主题
├── tests/
│   └── test_core.py          # 自动化单元测试与无头 UI 冒烟测试
├── assets/                   # Windows (.ico) / macOS (.icns) / 窗口 (.png) 图标
└── .github/workflows/
    ├── ci.yml                # 每次提交自动在 Win / Mac / Linux 跑单元测试
    └── release.yml           # 打 v* 标签自动编译 Win EXE + Mac DMG 并生成 SHA256
```

---

## 使用方式

### 方式一：直接下载安装包运行（推荐，无需安装 Python）

前往本仓库的 **Releases** 页面按系统下载对应版本：
- **Windows**：下载 `谷歌表格极速归档工具.exe`，双击即可运行。
- **macOS**：下载 `谷歌表格极速归档工具-macOS.dmg`（或 `.zip`），打开后拖入应用程序或双击运行。

> **关于系统安全拦截提示与完整性校验（未购买商业代码签名证书说明）**：
> - **Windows SmartScreen 提示“Windows 已保护你的电脑”**：因个人开源软件未购买商业 EV 签名证书，请点击「**更多信息**」→「**仍要运行**」（也可核对 Releases 附带的 `SHA256SUMS-Windows.txt`：在 PowerShell 运行 `Get-FileHash 谷歌表格极速归档工具.exe -Algorithm SHA256` 比对一致）。
> - **macOS 提示“无法验证开发者”**：请在「**系统设置 → 隐私与安全性**」底部点击「**仍要打开**」（或在终端运行 `shasum -a 256 谷歌表格极速归档工具-macOS.dmg` 与 `SHA256SUMS-macOS.txt` 比对）。

### 方式二：从源码运行

- **Windows**：双击 `一键启动-谷歌表格归档工具.bat`，或运行：
  ```bash
  pip install -r requirements.txt
  python backup_tool_gui.py
  ```
- **macOS**：
  ```bash
  chmod +x 一键启动-Mac版.command
  ./一键启动-Mac版.command
  ```

### 自行打包客户端与运行测试

```bash
# 运行全部自动化单元测试
python -m unittest discover -s tests -v
```

- **Windows 打包**：双击 `build_exe.bat`，产物及 `SHA256SUMS-Windows.txt` 位于 `dist\` 目录。
- **macOS 打包**：运行 `chmod +x build_mac.sh && ./build_mac.sh`，产物位于 `dist/`。
- **GitHub Actions 云端自动双平台打包**：推送 `v*` 标签（如 `git tag v3.0.0 && git push origin v3.0.0`）或在 GitHub `Actions` 页手动运行 `Build Windows & macOS Releases`。

---

## Google 授权凭据说明

首次使用需在界面选择你自己的 Google 授权 JSON 文件（以下二选一）：

1. **OAuth 桌面应用客户端凭据**（推荐个人使用）：在 Google Cloud Console 启用 **Google Sheets API** 和 **Google Drive API**，创建「OAuth 客户端 ID（桌面应用）」并下载 JSON。
2. **服务账号凭据（Service Account）**：下载服务账号 JSON 后，将服务账号邮箱添加到目标表格的「共享 → 编辑者」。

> **安全提醒**：请勿将你自己的 Google 授权 JSON 私钥文件或任何令牌文件上传至公开仓库（`.gitignore` 已默认拦截全部 `.json` 密钥文件，仅放行 `local_config.example.json` 模板）。

## 开源协议

本项目基于 [MIT License](LICENSE) 开源。
