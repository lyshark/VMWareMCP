# VMware vmrun MCP Server

基于 **FastMCP** 的 Python MCP 服务端，把 VMware Workstation / Fusion / Player 的 `vmrun` 命令做了全量封装，提供 **54 个 MCP 工具**，覆盖开关机、重启/重置、快照、Guest 命令执行、文件上传下载、屏幕截图、网络适配器、共享文件夹、端口转发、设备、变量、克隆/删除等操作。

已在 Windows + VMware Workstation 17（`vmrun 1.17.0 build-20089737`）、Python 3.13、FastMCP 4.2.10 上测试通过。

## 功能特性

- **vmrun 全量命令封装**：VMware Workstation Pro 17 文档/帮助中列出的 51 个 vmrun 命令全部有对应工具（含 4 个网络适配器命令；个别 vmrun 版本可能未实现这些命令，以实际 `vmrun` 返回为准），另提供 `vm_reboot` 重启别名、`vmrun_raw` 原始透传（默认禁用）和 `vmrun_info` 诊断工具。
- **屏幕截图**：`guest_capture_screen` 通过 `captureScreen` 保存 PNG 到宿主机，并通过 MCP image content 内嵌返回图片；也支持只返回文件路径。按 VMware 文档，`captureScreen` 需要有效的 Guest 登录凭据。
- **Guest 命令执行**：支持 `runProgramInGuest` / `runScriptInGuest`，支持 `-noWait`、`-activeWindow`、`-interactive` 和独立超时。
- **文件上传下载**：`guest_upload_file`（宿主机 → Guest）与 `guest_download_file`（Guest → 宿主机），下载时自动创建宿主机父目录。
- **凭据处理**：Guest 用户名密码、加密虚拟机密码可通过环境变量预设，也可每次调用通过 `auth` 覆盖；密码不会出现在返回的命令、日志或错误信息中。
- **安全控制**：可选 `VMRUN_ALLOWED_ROOTS` 限制可访问的 VMX 与宿主机文件路径；`vm_delete` 必须显式 `confirm=true`；`vm_clone` 拒绝覆盖已有目标；`vmrun_raw` 默认关闭。
- **两种传输方式**：默认 stdio（适合 Claude Desktop、Cursor 等），也支持 Streamable HTTP / SSE。
- **可测试性**：执行器可注入，测试覆盖全部工具的命令构造与截图图片返回；真实 `vmrun` 只读冒烟测试与 stdio 端到端测试在未安装 VMware 时自动跳过。

## 目录结构

```text
vmware/
├── vmware_mcp_server.py          # MCP 服务端（单文件入口）
├── requirements.txt              # 运行依赖
├── pyproject.toml                # 打包与 CLI 入口
├── README.md
└── tests/
    └── test_vmware_mcp_server.py # 自动化测试
```

## 环境要求

- Python >= 3.10
- 已安装 VMware Workstation / Fusion / Player，且存在 `vmrun` 可执行文件
- 大部分 Guest 内操作（命令执行、文件上传下载、进程/目录管理、截图、`guestEnv` 变量等）需要虚拟机已开机、VMware Tools 正在运行，以及有效的 Guest 用户名和密码；`getGuestIPAddress`、`runtimeConfig/guestVar` 变量等不需要 Guest 登录

服务端默认按以下顺序自动查找 `vmrun`：

1. 环境变量 `VMRUN_PATH`
2. `PATH` 中的 `vmrun`
3. Windows：`C:\Program Files (x86)\VMware\VMware Workstation\vmrun.exe`、`C:\Program Files\VMware\VMware Workstation\vmrun.exe`、VMware Player 对应路径
4. macOS：`/Applications/VMware Fusion.app/Contents/{Library,Public}/vmrun`
5. Linux：`/usr/bin/vmrun`、`/usr/local/bin/vmrun`、`/opt/vmware/bin/vmrun`

也可以直接运行检查命令确认环境：

```powershell
python vmware_mcp_server.py --check
```

输出 JSON 示例：

```json
{
  "ok": true,
  "vmrun_path": "C:\\Program Files (x86)\\VMware\\VMware Workstation\\vmrun.exe",
  "vmrun_version": "vmrun version 1.17.0 build-20089737",
  "host_type": "ws",
  "guest_credentials_configured": false,
  "vm_password_configured": false,
  "allowed_roots": [],
  "timeout_seconds": 300.0,
  "allow_raw": false
}
```

## 安装

```powershell
cd C:\Users\Admin\Desktop\vmware
python -m pip install -r requirements.txt
```

也可以作为包安装（会注册 `vmware-vmrun-mcp` 命令）：

```powershell
python -m pip install -e .
vmware-vmrun-mcp --check
```

## 启动

### stdio（默认，推荐给 MCP 客户端）

```powershell
python C:\Users\Admin\Desktop\vmware\vmware_mcp_server.py
```

### Streamable HTTP

```powershell
python C:\Users\Admin\Desktop\vmware\vmware_mcp_server.py --transport http --host 127.0.0.1 --port 8000
```

默认端点为 `http://127.0.0.1:8000/mcp`，可用 `--path` 自定义。

> HTTP/SSE 模式本身不提供身份认证。默认只监听 `127.0.0.1`；不要在没有反向代理/鉴权的情况下绑定到 `0.0.0.0` 或公网地址。

### SSE（旧客户端兼容）

```powershell
python C:\Users\Admin\Desktop\vmware\vmware_mcp_server.py --transport sse --host 127.0.0.1 --port 8000
```

默认端点为 `http://127.0.0.1:8000/sse`。

## MCP 客户端配置示例

以下配置适用于 Claude Desktop、Cursor 等使用 `mcpServers` 格式的客户端。将 `python` 路径替换为实际安装了 `fastmcp` 的解释器路径。

```json
{
  "mcpServers": {
    "vmware-vmrun": {
      "command": "python",
      "args": [
        "C:\\Users\\Admin\\Desktop\\vmware\\vmware_mcp_server.py"
      ],
      "env": {
        "VMRUN_PATH": "C:\\Program Files (x86)\\VMware\\VMware Workstation\\vmrun.exe",
        "VMRUN_HOST_TYPE": "ws",
        "VMRUN_GUEST_USER": "Administrator",
        "VMRUN_GUEST_PASSWORD": "your-guest-password",
        "VMRUN_ALLOWED_ROOTS": "C:\\Users\\Admin\\Documents\\Virtual Machines",
        "VMRUN_TIMEOUT": "300"
      }
    }
  }
}
```

说明：

- 建议使用绝对路径填写 `command` 和脚本路径，避免 MCP 客户端启动时工作目录不同导致找不到 Python/脚本。
- 如果不想在配置文件中保存密码，可以不设置 `VMRUN_GUEST_USER` / `VMRUN_GUEST_PASSWORD`，调用 Guest 工具时通过 `auth` 参数传入。
- `VMRUN_ALLOWED_ROOTS` 在 Windows 下用分号 `;` 分隔多个目录；不设置则不限制宿主机路径。

## 环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `VMRUN_PATH` | 自动查找 | `vmrun` 可执行文件绝对路径 |
| `VMRUN_HOST_TYPE` | `ws`（macOS 为 `fusion`） | `-T` 参数：`ws`、`fusion`、`player` |
| `VMRUN_GUEST_USER` | 无 | 默认 Guest 用户名（`-gu`） |
| `VMRUN_GUEST_PASSWORD` | 无 | 默认 Guest 密码（`-gp`） |
| `VMRUN_VM_PASSWORD` | 无 | 加密虚拟机密码（`-vp`） |
| `VMRUN_ALLOWED_ROOTS` | 空（不限制） | 允许访问的宿主机目录，多个目录用系统路径分隔符分隔（Windows `;`，Linux/macOS `:`） |
| `VMRUN_TIMEOUT` | `300` | 普通命令超时秒数 |
| `VMRUN_MAX_OUTPUT_CHARS` | `50000` | stdout/stderr 最大保留字符数，超出会截断并标记 `truncated=true` |
| `VMRUN_MAX_SCREENSHOT_MB` | `10` | 截图为内嵌图片返回的最大大小（MB），代码硬上限 20MB |
| `VMRUN_ALLOW_RAW` | `false` | 是否启用 `vmrun_raw` 原始透传 |
| `VMRUN_SCREENSHOT_DIR` | 见说明 | 截图默认保存目录。未设置时：有 `VMRUN_ALLOWED_ROOTS` 则保存到第一个允许目录下的 `vmware-mcp-screenshots`，否则保存到系统临时目录的 `vmware-mcp-screenshots` |

`VMRUN_ALLOWED_ROOTS` 会同时约束 VMX 路径、上传源文件、下载目标路径、截图路径、共享文件夹宿主机目录、克隆目标路径和 `downloadPhotonVM` 目标路径。

## 工具清单

### 电源与生命周期

| 工具 | vmrun 命令 | 说明 |
|---|---|---|
| `vm_start` | `start <vmx> [gui\|nogui]` | 启动虚拟机，默认 `gui` |
| `vm_stop` | `stop <vmx> [soft\|hard]` | 关闭虚拟机，默认 `soft`（需 VMware Tools），`hard` 强制断电 |
| `vm_reset` | `reset <vmx> [soft\|hard]` | 重置虚拟机，默认 `hard` |
| `vm_reboot` | `reset <vmx> [soft\|hard]` | 重启别名，默认 `soft`；`hard` 为强制重启 |
| `vm_suspend` | `suspend <vmx> [soft\|hard]` | 挂起虚拟机，默认 `soft` |
| `vm_pause` | `pause <vmx>` | 暂停虚拟机执行 |
| `vm_unpause` | `unpause <vmx>` | 恢复已暂停的虚拟机 |
| `vm_list_running` | `list` | 列出运行中的虚拟机并解析 `running_vms` / `count` |

> `vmrun` 没有独立的 `reboot` 子命令，本服务用 `reset` 实现重启：`vm_reboot` 默认 `soft`，`vm_reset` 默认 `hard`。

### 快照管理

| 工具 | vmrun 命令 | 说明 |
|---|---|---|
| `snapshot_list` | `listSnapshots <vmx> [showTree]` | 列出快照，`show_tree=true` 显示树形结构 |
| `snapshot_create` | `snapshot <vmx> <name>` | 创建快照 |
| `snapshot_delete` | `deleteSnapshot <vmx> <name> [andDeleteChildren]` | 删除快照，可一并删除子快照；按 VMware 文档，删除前虚拟机需已关机或挂起 |
| `snapshot_revert` | `revertToSnapshot <vmx> <name>` | 恢复到快照（当前未保存状态会丢失）；同名快照可用 `Snap1/Snap2` 路径 |

### 虚拟机网络适配器

| 工具 | vmrun 命令 | 说明 |
|---|---|---|
| `network_adapter_list` | `listNetworkAdapters <vmx>` | 列出虚拟机网络适配器 |
| `network_adapter_add` | `addNetworkAdapter <vmx> <type> [hostNetwork]` | 添加适配器，`type` 为 `nat`、`hostOnly`、`bridged` 或 `custom`；`custom` 必须提供 `host_network` |
| `network_adapter_set` | `setNetworkAdapter <vmx> <index> <type> [hostNetwork]` | 修改指定索引的网络适配器 |
| `network_adapter_delete` | `deleteNetworkAdapter <vmx> <index>` | 删除指定索引的网络适配器 |

> 网络适配器命令来自 VMware Workstation Pro 17 文档；本机测试的 `vmrun 1.17.0 build-20089737` 帮助中未列出这些命令，调用时会原样返回 `Unrecognized command`，换用支持的 vmrun 版本即可使用。

### 宿主机网络与端口转发

> 按 VMware 文档，宿主机网络命令仅在 Windows 版 Workstation Pro 中支持，Linux 版 Workstation Pro 不支持。

| 工具 | vmrun 命令 | 说明 |
|---|---|---|
| `host_list_networks` | `listHostNetworks` | 列出宿主机虚拟网络 |
| `host_list_port_forwardings` | `listPortForwardings <network>` | 列出指定网络的端口转发 |
| `host_set_port_forwarding` | `setPortForwarding <network> <proto> <hostPort> <guestIp> <guestPort> [description]` | 新增/更新端口转发，协议为 `tcp` 或 `udp` |
| `host_delete_port_forwarding` | `deletePortForwarding <network> <proto> <hostPort>` | 删除端口转发 |

### Guest 命令执行与进程

| 工具 | vmrun 命令 | 说明 |
|---|---|---|
| `guest_run_program` | `runProgramInGuest <vmx> [flags] <program> [args...]` | 在 Guest 中运行程序，支持 `no_wait`、`active_window`、`interactive`、`timeout_seconds` |
| `guest_run_script` | `runScriptInGuest <vmx> [flags] <interpreter> <script>` | 在 Guest 中运行脚本文本，支持多行脚本 |
| `guest_list_processes` | `listProcessesInGuest <vmx>` | 列出 Guest 进程 |
| `guest_kill_process` | `killProcessInGuest <vmx> <pid>` | 按 PID 结束进程 |
| `guest_type_keystrokes` | `typeKeystrokesInGuest <vmx> <text>` | 向 Guest 输入键盘字符 |
| `guest_get_ip` | `getGuestIPAddress <vmx> [-wait]` | 获取 Guest IP，`wait=true` 等待 Tools 就绪；不需要 Guest 登录凭据 |

### Guest 文件、上传下载与截图

| 工具 | vmrun 命令 | 说明 |
|---|---|---|
| `guest_file_exists` | `fileExistsInGuest <vmx> <path>` | 检查 Guest 文件是否存在 |
| `guest_dir_exists` | `directoryExistsInGuest <vmx> <path>` | 检查 Guest 目录是否存在 |
| `guest_delete_file` | `deleteFileInGuest <vmx> <path>` | 删除 Guest 文件 |
| `guest_create_dir` | `createDirectoryInGuest <vmx> <path>` | 创建 Guest 目录 |
| `guest_delete_dir` | `deleteDirectoryInGuest <vmx> <path>` | 删除 Guest 目录 |
| `guest_create_temp_file` | `CreateTempfileInGuest <vmx>` | 在 Guest 创建临时文件并返回路径 |
| `guest_list_dir` | `listDirectoryInGuest <vmx> <path>` | 列出 Guest 目录内容 |
| `guest_rename_file` | `renameFileInGuest <vmx> <old> <new>` | 重命名 Guest 文件/目录 |
| `guest_upload_file` | `CopyFileFromHostToGuest <vmx> <hostPath> <guestPath>` | 上传：宿主机 → Guest |
| `guest_download_file` | `CopyFileFromGuestToHost <vmx> <guestPath> <hostPath>` | 下载：Guest → 宿主机，自动创建父目录 |
| `guest_capture_screen` | `captureScreen <vmx> <hostPath>.png` | 截图并返回路径；固定 PNG，需要 Guest 凭据，默认内嵌图片 |

`guest_upload_file` / `guest_download_file` 的 `host_path` 指的是**运行 MCP 服务的宿主机上的路径**，不是 MCP 客户端所在机器的路径（除非客户端和服务端在同一台机器上）。

### 共享文件夹

| 工具 | vmrun 命令 | 说明 |
|---|---|---|
| `shared_folders_enable` | `enableSharedFolders <vmx> [runtime]` | 启用共享文件夹 |
| `shared_folders_disable` | `disableSharedFolders <vmx> [runtime]` | 禁用共享文件夹 |
| `shared_folder_add` | `addSharedFolder <vmx> <shareName> <hostPath>` | 添加共享文件夹，`hostPath` 必须是已存在目录；虚拟机需正在运行才会生效 |
| `shared_folder_remove` | `removeSharedFolder <vmx> <shareName>` | 移除共享文件夹；虚拟机需正在运行才会生效 |
| `shared_folder_set_state` | `setSharedFolderState <vmx> <shareName> <hostPath> writable\|readonly` | 修改共享目录状态 |

> `enableSharedFolders` / `disableSharedFolders` 的设置会在 Guest 关机重启后生效。

### 设备与变量

| 工具 | vmrun 命令 | 说明 |
|---|---|---|
| `device_connect` | `connectNamedDevice <vmx> <device>` | 连接指定虚拟设备 |
| `device_disconnect` | `disconnectNamedDevice <vmx> <device>` | 断开指定虚拟设备 |
| `variable_write` | `writeVariable <vmx> <type> <name> <value>` | 写入变量，`type` 为 `runtimeConfig`、`guestEnv` 或 `guestVar` |
| `variable_read` | `readVariable <vmx> <type> <name>` | 读取变量 |

> 按 VMware 文档，只有 `guestEnv` 变量需要 Guest 登录凭据（Linux 下写入 `guestEnv` 还需要 root 登录）；`runtimeConfig` 存储在 `.vmx` 中，`guestVar` 是运行时变量，均不需要 `-gu/-gp`。

### 通用 VM 操作

| 工具 | vmrun 命令 | 说明 |
|---|---|---|
| `vm_check_tools_state` | `checkToolsState <vmx>` | 检查 VMware Tools 状态 |
| `vm_install_tools` | `installTools <vmx>` | 安装 VMware Tools |
| `vm_upgrade` | `upgradevm <vmx>` | 升级虚拟机文件格式和虚拟硬件 |
| `vm_delete` | `deleteVM <vmx>` | 永久删除虚拟机，必须传 `confirm=true` |
| `vm_clone` | `clone <src> <dst> full\|linked [-snapshot=...] [-cloneName=...]` | 克隆虚拟机，目标已存在时拒绝执行 |
| `vm_download_photon` | `downloadPhotonVM <path>` | 下载 Photon OS 虚拟机 |

### 诊断与原始透传

| 工具 | 说明 |
|---|---|
| `vmrun_info` | 查看 vmrun 路径、版本、超时、允许目录等配置（不含密码） |
| `vmrun_raw` | 原始参数透传，默认禁用；需 `VMRUN_ALLOW_RAW=1`，且不允许直接传 `-T/-gu/-gp/-vp` |

## 返回格式

除 `guest_capture_screen` 外，工具成功调用后返回结构化 JSON（同时作为 MCP structured content 和文本 content）：

```json
{
  "ok": true,
  "exit_code": 0,
  "stdout": "...",
  "stderr": "",
  "error": null,
  "timed_out": false,
  "truncated": false,
  "duration_ms": 385,
  "command": ["vmrun", "-T", "ws", "start", "C:\\VMs\\Win11\\Win11.vmx", "gui"]
}
```

- `ok` 仅在 `vmrun` 退出码为 0、未超时且无执行器错误时为 `true`。
- `vmrun` 返回非零退出码时，工具仍返回正常 JSON，但 `ok=false`，具体错误在 `stderr` 中；参数校验失败、找不到 `vmrun` 等则作为 MCP 工具错误（`isError=true`）返回。
- `command` 仅用于展示，**不包含** `-gu/-gp/-vp` 等凭据参数；密码也不会写入日志。
- `guest_capture_screen` 返回 `ToolResult`：`structured_content` 为同上的结果 JSON（含 `host_path`、`size_bytes`），`content` 为文本块和可选的 `image` 块。若截图超过大小限制或无法构造图片，会给出 `image_omitted_reason` 并仍返回文件路径。

## 使用示例

### 1. 开机 → 执行命令 → 截图 → 关机

```json
// vm_start
{"vmx": "C:\\VMs\\Win11\\Win11.vmx", "mode": "nogui"}

// guest_run_program（Guest 凭据使用环境变量预设）
{
  "vmx": "C:\\VMs\\Win11\\Win11.vmx",
  "program_path": "C:\\Windows\\System32\\cmd.exe",
  "arguments": ["/c", "ver > C:\\Temp\\ver.txt"],
  "interactive": true
}

// guest_capture_screen（需要 Guest 凭据；host_path 可省略，自动保存为 PNG）
{"vmx": "C:\\VMs\\Win11\\Win11.vmx"}

// vm_stop
{"vmx": "C:\\VMs\\Win11\\Win11.vmx", "mode": "soft"}
```

### 2. 文件上传与下载

```json
// 上传
{
  "vmx": "C:\\VMs\\Win11\\Win11.vmx",
  "host_path": "D:\\data\\input.zip",
  "guest_path": "C:\\Temp\\input.zip"
}

// 下载
{
  "vmx": "C:\\VMs\\Win11\\Win11.vmx",
  "guest_path": "C:\\Temp\\result.log",
  "host_path": "D:\\data\\result.log"
}
```

### 3. 快照管理

```json
// 创建快照
{"vmx": "C:\\VMs\\Win11\\Win11.vmx", "snapshot_name": "before-update"}

// 查看快照树
{"vmx": "C:\\VMs\\Win11\\Win11.vmx", "show_tree": true}

// 恢复快照
{"vmx": "C:\\VMs\\Win11\\Win11.vmx", "snapshot_name": "before-update"}
```

### 4. 单次调用覆盖凭据 / 加密虚拟机密码

```json
{
  "vmx": "C:\\VMs\\Win11\\Win11.vmx",
  "program_path": "C:\\Windows\\System32\\cmd.exe",
  "arguments": ["/c", "whoami"],
  "auth": {
    "guest_username": "Administrator",
    "guest_password": "your-password",
    "vm_password": "encrypted-vm-password"
  }
}
```

`auth` 中未填写的字段会回退到环境变量；`host_type` 也可以放在 `auth` 中覆盖 `VMRUN_HOST_TYPE`。

## 安全说明

- **路径限制**：生产环境建议设置 `VMRUN_ALLOWED_ROOTS`，只允许服务访问虚拟机目录。未设置时服务可以访问本机任意路径（受运行用户权限限制）。
- **删除保护**：`vm_delete` 不传 `confirm=true` 会直接拒绝；`vm_clone` 目标已存在时拒绝覆盖。
- **原始透传**：`vmrun_raw` 默认禁用。启用后可以绕过专用工具的参数与路径校验，请仅在可信环境使用。
- **密码保护**：返回的 `command`、`vmrun_info` 和日志都不包含密码；但 `auth` 中的密码会通过 MCP 请求传输，请确保 MCP 传输通道可信。
- **HTTP 模式**：无内置认证，默认监听 `127.0.0.1`。如需远程访问，请放在带认证的反向代理后面，并限制来源。
- **Guest 凭据**：环境变量对同机其他进程可能可见；高安全场景建议使用每次调用的 `auth` 参数或受限的 MCP 配置。

## 测试

```powershell
python -m pip install -r requirements.txt pytest
python -m pytest
```

测试内容：

- 54 个工具的注册、注解与输入 schema
- 电源、快照、网络适配器、宿主机网络、Guest 执行、Guest 文件系统、共享文件夹、设备、变量、克隆、删除、Photon 下载、raw 透传等全部命令的参数构造
- 凭据解析、凭据脱敏、超时、截断、非零退出码、路径白名单校验
- 截图返回 PNG 图片 content 并检测超大图片省略逻辑
- 真实 `vmrun` 的 `--check`、`vm_list_running`、`host_list_networks` 只读冒烟测试
- 通过 `PythonStdioTransport` 启动真实子进程的 stdio 端到端测试

未安装 VMware（找不到 `vmrun`）时，真实 `vmrun` 相关测试会自动跳过。

## 实现说明与限制

- 服务端是 `vmrun` 的封装，不直接调用 VMware API；虚拟机路径需要调用方提供 `.vmx` 绝对路径（服务端会解析为绝对路径并校验扩展名）。
- `vmrun list` 只能列出**正在运行**的虚拟机，不能枚举全部已注册虚拟机。
- Guest 内操作依赖虚拟机已开机、VMware Tools 运行正常、Guest 凭据有效；`soft` 关机/重启/挂起也依赖 VMware Tools。按 VMware 文档，`captureScreen` 需要 Guest 登录凭据且固定输出 PNG，`deleteSnapshot` 前虚拟机需关机或挂起。
- 网络适配器命令（`listNetworkAdapters` / `addNetworkAdapter` / `setNetworkAdapter` / `deleteNetworkAdapter`）来自 Workstation Pro 17 文档，部分 `vmrun` 版本（如本机测试的 1.17.0）未实现，调用会返回 `Unrecognized command`。
- 不同 VMware/vmrun 版本对个别命令（如 `suspend soft`、`clone -snapshot=...`）的支持可能有差异；服务端会原样返回 `vmrun` 的 `stdout` / `stderr` / 退出码，便于定位。
- 普通命令默认超时 300 秒；`vm_clone`、`vm_delete`、`vm_download_photon`、`guest_upload_file`、`guest_download_file` 在未显式传入 `timeout_seconds` 时默认至少 1800 秒。
- 超时后会终止 `vmrun` 进程并返回 `ok=false`、`timed_out=true`；`vmrun` 无法回滚已经执行的 Guest/VM 操作。