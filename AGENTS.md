# AGENTS.md — nx2ohos (nxohos) 项目指南

本文件面向在本仓库中协作的 AI Agent 与开发者，概述 **nx2ohos** 的架构设计、仓库拓扑、构建打包、真机部署流程与开发约束。

---

## 1. 项目定位与核心原理

**nx2ohos** 将任天堂 Switch 游戏以**原生执行（Native Execution）**方式移植到 **HarmonyOS NEXT / OpenHarmony（ARM64）**：

- **不模拟 CPU**：Switch NSO 可执行码经离线静态重写（`dm/tools/patch_nso.py`，`DM_TARGET=ohos`）后直接在真机 ARM64 上运行，线程槽通过 musl pthread keys（`tpidr_el0 + TPOFF`）访问。
- **Horizon OS HLE**：操作系统服务、线程、内存分区、文件系统、HID 输入、音频、生命周期等由 `dm/host/` 层拦截模拟。
- **图形与着色器链路**：NVN 图形调用经离线/转换工具链翻译为 SPIR-V（`shaders.dmsv`），由平台无关的 Vulkan 重放后端（`dm/gfx/vk/`）通过鸿蒙窗口适配层（`dm/ohos/gfx_vk_present_ohos.c`）经 `OHNativeWindow` / `VkSurfaceOHOS` 渲染上屏。
- **宿主与游戏数据完全解耦（P4.1 Single-Host + Runtime Profile）**：
  - 应用包（HAP，`bundleName: dev.eden_emu.ohos`）仅包含通用宿主 `libdmhost.so`（`--profile runtime`）与 ArkTS 游戏库前端，体积约 3–5 MB。
  - 每个游戏的常量参数（`profile.tsv`）、重写模块（`mods/`）、游戏资产（`RomFS/`、`aoc/`）、着色器（`shaders.dmsv`）和环境配置（`env.txt`、`nx2a-data.json`）打包为独立的 `.nxpk` 文件分发；新增或更新游戏无需重编、重装 HAP。

---

## 2. 仓库拓扑与目录结构

### 2.1 三层仓库关系

| 层级 | 路径 / 远端 | 职责与操作规则 |
|---|---|---|
| 上游 `upstream` | `https://github.com/seedds/nxnative.git` | 通用宿主、HLE、重放后端、工具链与各游戏 profile 来源。**只允许 fetch + merge，严禁 push**。 |
| 内层子模块 `nested` | `nx2ohos/nxnative/`（`.gitmodules` 指向 `hashiqi12138/nxnative.git`） | 鸿蒙移植核心代码所在。对上游共享文件的修改以补丁队列 `dm/ohos/patches/`（当前 27 个 `.patch`）维护，由 `test_ohos_patches.py` 守卫。 |
| 外层 Monorepo `outer` | 仓库根目录 `f:\新建文件夹\`（`origin` 指向 `hashiqi12138/nxohos.git`） | 管理 submodule 指针、`nx2ohos/porter/`、`ohos-port/`、`.github/workflows/` 及文档；GitHub Actions CI 在此运行。 |

> **注意**：克隆外层仓库后需初始化子模块：`git submodule update --init --recursive`。日常开发应优先将鸿蒙特有代码放入新增目录（`dm/ohos/`、`dm/compat/`、`dm/gfx/vk/`），减少对上游共享文件的补丁数量。

### 2.2 核心目录地图

```text
.
├── nx2ohos/
│   ├── nxnative/                   # 核心移植仓库（git submodule）
│   │   └── dm/
│   │       ├── host/               # Horizon OS HLE 运行时（main.c, loader.c, hle_*.c, game_profile_rt.c）
│   │       ├── gfx/                # NVN 捕获/模拟（gfx/nvn/）及共享 Vulkan 重放（gfx/vk/）
│   │       ├── compat/             # POSIX / Darwin 兼容层（darwin_compat.h, OH_QoS_SetThreadQoS 等）
│   │       ├── games/<title_id>/   # 各游戏 profile（game.tsv、patches.py、shader 表）
│   │       ├── tools/              # 重写、打包与同步工具（patch_nso.py, pack_game.py, pack_server.py, daily_sync.py 等）
│   │       └── ohos/               # 鸿蒙平台层
│   │           ├── *.c / *.h       # NAPI 桥接、front_ohos、Vulkan present、OHAudio、hilog 日志
│   │           ├── build_ohos.py   # 交叉编译 libdmhost.so / dmhost（aarch64-linux-ohos）
│   │           ├── mkhap.py        # 复制至纯 ASCII 目录并通过 hvigor 构建、签名 HAP
│   │           ├── devpush.py      # 增量重编并推送 entry HAP 的快速调试脚本
│   │           ├── e2e_smoke.py    # 真机 E2E 冒烟脚本（aa start + hilog 标记校验）
│   │           ├── patches/        # 对上游共享文件的补丁队列（27 个 .patch）
│   │           ├── tests/          # OHOS 工具链 Python 单测（含 90% 覆盖率门禁）
│   │           └── hap/            # DevEco ArkTS 工程（EntryAbility、游戏库、导入、虚拟手柄）
│   ├── porter/                     # python -m porter 一键移植 CLI（platform_ohos.py 等）
│   └── docs/ohos/                  # 鸿蒙构建、设备调试、数据分发与已知问题文档
├── ohos-port/                      # M0/M1 设备能力探针（libprobe.so、T0 单测、G0.1–G1.6 验收记录）
├── .github/workflows/              # CI：ci-ohos.yml / ohos-unit-tests.yml / unit-tests.yml
└── .gamedump/                      # 本地游戏镜像与调试临时目录（git 忽略，禁止提交）
```

---

## 3. 系统架构与运行时数据流

```text
┌─────────────────────────────────────────────────────────────────────────┐
│ ArkTS UI 层 (nx2ohos/nxnative/dm/ohos/hap/entry/src/main/ets/)          │
│  EntryAbility -> LibraryPage（游戏库 / PackImport / RemoteDownloads /    │
│                               SaveData / SettingsPage）                 │
│               -> Index（全屏 XComponent + 虚拟手柄/键盘输入叠加层）       │
└───────────────────┬─────────────────────────────┬───────────────────────┘
                    │ surfaceId / startGame       │ dmhost.setPad（无锁原子）
                    ▼                             ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ NAPI 桥接 & 鸿蒙前端 (napi_bridge.c -> front_ohos.c)                     │
│  - 独立 8 MB 栈 pthread 运行 guest，不阻塞 ArkTS UI 线程                  │
│  - surfaceId -> OHNativeWindow* -> VkSurfaceOHOS (gfx_vk_present_ohos)  │
│  - 注入 DM_ROOT / DM_ROMFS / DM_SAVE(<save>/<title_id>) / DM_VK_SHADERS │
│  - 加载 env.txt 相对路径，默认开启 DM_AUDIO=1，stderr 重定向至 log.txt    │
└───────────────────┬─────────────────────────────────────────────────────┘
                    ▼
┌─────────────────────────────────────────────────────────────────────────┐
│ 核心宿主 & 图形后端 (dm/host/ + dm/gfx/nvn/ + dm/gfx/vk/)                │
│  - host_preload() 首行加载 <root>/profile.tsv（game_profile_rt.c）        │
│  - loader.c 加载 mods/*.patched.bin，HLE 接管系统调用与文件系统            │
│  - Vulkan 后端加载 shaders.dmsv 并重放至 Swapchain                       │
└─────────────────────────────────────────────────────────────────────────┘
```

### 关键架构设计细节

1. **为什么游戏数据走应用内导入（`.nxpk`）而非 `hdc file send` 进沙箱？**
   - SELinux 严格隔离 shell 域与沙箱目录（`debug_hap_data_file`），同时应用也无权读取 `/data/local/tmp`。因此数据必须由 PC 侧通过 HTTP 服务提供或由系统文件选择器选取，再由应用自身流式写入沙箱：
     - 沙箱运行目录：`/data/app/el2/100/base/dev.eden_emu.ohos/haps/entry/files/games/<title_id>/`
     - 下载断点缓存：`/data/app/el2/100/base/dev.eden_emu.ohos/haps/entry/cache/`（`pack.nxpk.part`，支持 `Range` 续传，应用覆盖安装时不丢失）
2. **`.nxpk` 容器与 `stamp` 增量更新机制**
   - 格式：80 字节固定小端头部（`"NXPK"` + version + `title_id` + `stamp` + `tar_size`）+ 标准 `ustar` 流。
   - 应用比对服务端 `/stamp`（仅 80 字节）或包头中的 SHA-1 stamp 与沙箱 `.stamp`，一致则跳过导入；若仅包含部分顶层目录（如仅更新 `shaders.dmsv`），`PackImport.ets` 只替换包内出现的顶层目录，不会清空 `RomFS/`。
3. **NAPI 与多游戏隔离**
   - `napi_bridge.c` 暴露 `setSurfaceId`、`surfaceLost`、`startGame`、`stopGame`、`setPad`、`getFps`、`setAudioVolume`、`setAudioMuted`、`log`。
   - `front_ohos.c` 按 `title_id` 隔离 `DM_SAVE`，确保多游戏存档互不覆盖。
   - 退出游戏时 `stopGame` 调用 `dm_host_shutdown("user quit")`，刷新存档与管线状态后 `_exit(0)`，重新打开应用回到 `LibraryPage`。

---

## 4. 环境要求与部署流程

### 4.1 Windows 开发环境配置

| 依赖 | 要求与说明 |
|---|---|
| Python | 3.13（项目最低 3.11+），需安装 `capstone>=5,<6`（`patch_nso.py` **拒绝 Capstone 6.x**）。 |
| Shell 环境变量 | Windows 控制台默认 cp936，必须设置：<br>`$env:PYTHONUTF8 = "1"`<br>`$env:PYTHONIOENCODING = "utf-8"`<br>建议将 `$env:TEMP` / `$env:TMP` 指向空间充足的磁盘（如 `F:\新建文件夹\.tmp`）。 |
| DevEco Studio & SDK | 提供 `aarch64-linux-ohos` clang、sysroot、`hdc`、Node、hvigor 与 **JBR 21**（签名必需）。需在 DevEco 中打开一次 `nx2ohos/nxnative/dm/ohos/hap` 为 `dev.eden_emu.ohos` 启用自动签名。 |
| `glslc` | 来自 Vulkan SDK（或设置 `$env:GLSLC`），编译 `dm/gfx/vk/shaders/` 内置着色器。 |
| GNU `patch` | Git for Windows 自带（`C:\Program Files\Git\usr\bin\patch.exe`），供补丁守卫使用。 |

PowerShell 常用初始化（工作目录在 `nx2ohos\nxnative`）：

```powershell
cd 'F:\新建文件夹\nx2ohos\nxnative'
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'
$env:DEVECO_HOME = 'E:\Program Files\Huawei\DevEco Studio'
$env:OHOS_SDK = "$env:DEVECO_HOME\sdk\default\openharmony"
$hdc = "$env:OHOS_SDK\toolchains\hdc.exe"
```

---

### 4.2 流程一：构建并部署通用 Runtime HAP（推荐日常路径）

1. **检查补丁队列并编译通用宿主 `libdmhost.so`**
   ```powershell
   # 不传 --game 即构建 --profile runtime 通用宿主（输出 dm/ohos/out/runtime/libdmhost.so）
   python dm\ohos\build_ohos.py --lib --check-patches
   ```
   > 仅在调试未纳入 `profile.tsv` 的实验性单游戏时才传 `--game <TITLE_ID>`；加 `--release` 可输出 stripped Release 包。

2. **打包已签名 HAP（必须通过 `mkhap.py`）**
   ```powershell
   # 先查看设备当前 versionCode，新包必须严格更大（否则安装报 9568263 降级错误）
   & $hdc shell 'bm dump -n dev.eden_emu.ohos' | Select-String '"versionCode"'

   $env:DM_VERSION_CODE = '2099000001'   # 替换为大于设备当前版本的值
   python dm\ohos\mkhap.py --out 'F:\新建文件夹\.tmp\hap_build'
   ```
   - **禁止直接运行 `hvigorw` 或 `assembleApp`**：`hvigor` 不支持中文路径，`mkhap.py` 会自动复制到纯 ASCII 目录 `F:\ohos_build_dmhost_runtime`（可用 `DM_HAP_BUILD_DIR` 覆盖），并配置 DevEco JBR 21 与签名环境。

3. **推送、覆盖安装与启动**
   ```powershell
   & $hdc tconn 192.168.2.158:42213
   & $hdc shell 'aa force-stop dev.eden_emu.ohos'
   & $hdc file send 'F:\新建文件夹\.tmp\hap_build\dmhost-signed.hap' '/data/local/tmp/nx2a-e/entry-default-signed.hap'
   & $hdc shell 'bm install -p /data/local/tmp/nx2a-e -r -w 600'
   & $hdc shell 'aa start -b dev.eden_emu.ohos -a EntryAbility'
   ```
   - 也可使用 `python dm\ohos\mkhap.py --install` 自动完成安装与拉起。
   - `-r` 覆盖安装仅替换应用外壳，沙箱内已导入的游戏数据与存档不受影响。

---

### 4.3 流程二：制作与分发游戏数据包（`.nxpk`）

> **统一存放约定**：所有产出的 `.nxpk` 文件统一放到 **`H:\packed\`** 目录下（执行 `porter port` 时加上 `-o H:\packed`，`pack_server.py` 默认使用 `--games-dir H:\packed`）。

1. **生成数据包目录与 `.nxpk`**（通过 `porter`）：
   ```powershell
   cd 'F:\新建文件夹\nx2ohos'
   python -m porter port <游戏目录> -k <prod.keys路径> --platform hap --nxpk-only -o H:\packed
   ```
   产出包含 `RomFS/`、`mods/main.patched.bin`、`shaders.dmsv`、`env.txt`、`nx2a-data.json`、`profile.tsv` 及 `H:\packed\<GameName>.nxpk`。

2. **打成 `.nxpk` 单文件容器**（手动打包时）：
   ```powershell
   python nxnative\dm\tools\pack_game.py --pack <数据包目录> --title <TITLE_ID> --out H:\packed\<TITLE_ID>.nxpk
   # 可选校验：
   python nxnative\dm\tools\pack_game.py --pack <数据包目录> --title <TITLE_ID> --check H:\packed\<TITLE_ID>.nxpk
   ```

3. **通过 HTTP 下载服务分发给真机**：
   - **局域网模式**（推荐，在 App「库页 -> 可下载」配置服务器地址，如 `192.168.2.2:28899`）：
     ```powershell
     python dm\tools\pack_server.py --games-dir H:\packed --port 28899 --bind 0.0.0.0
     ```
   - **hdc 反向代理模式**（注意使用 **`rport`**，而非 `fport`）：
     ```powershell
     & $hdc rport tcp:28899 tcp:28899
     python dm\tools\pack_server.py --games-dir H:\packed --nxpk H:\packed\<GameName>.nxpk --port 28899 --bind 127.0.0.1
     ```

---

### 4.4 流程三：快速调试与自动化验证

- **一键进可玩场景（route）**：每个游戏的固定时序放在 `scripts/routes/<TITLE_ID>.json`（wait/tap/swipe/key/mark/assert_screen），由 `nxctl` 执行；库页到游戏页仍由布局树自动识别（卡名/启动按钮，必要时自动滚动），只有游戏自己的标题/存档界面写死：
  ```powershell
  python scripts\nxctl.py verify 01007EF00011E000 --route auto
  ```
  `assert_screen` 会在路线末尾截图判定颜色/亮度，黑屏或没走到场景即判路线失败（退出码非 0）。
- **一键上报（存档+日志+画面）**：两种入口。玩家在游戏里点顶部「菜单」→ 滚到「上报问题（存档+日志）」，应用把 `files/save/<title>` 打成 `.nxsave` 连同 crash/env/profile/state 写进可读的 `files/games/<title>/reports/<epoch-ms>/`，PC 侧 `nxreport pull` 收走；或者 PC 主动 `nxreport create`（先跑一次 verify 再导出）：
  ```powershell
  python scripts\nxreport.py pull "Celeste" --note "神庙里画面闪烁"
  python scripts\nxreport.py create "Celeste" --route auto --seconds 60
  python scripts\nxreport.py show .tmp\reports\<...>.nxreport
  ```
  存档目录 0700、shell 读不了，导出必须走应用（`aa start --ps nx2a.cmd export-save` 或游戏内按钮）。
- **一键复现**：`nxreport repro <bundle>` 先校验包内全部哈希，把存档通过本机 HTTP（端口 28899）给应用拉取并导入（shell 也不能往沙箱写），再按同一路线跑一次 verify，输出 `repro.json` 对比 verdict/帧率/崩溃 pc/画面/着色器覆盖率：
  ```powershell
  python scripts\nxreport.py repro .tmp\reports\<...>.nxreport
  ```
- **构建指纹**：verify 报告与 `.nxreport` 都记录 outer/nested 两个 git SHA + dirty、`libdmhost.so` sha256、HAP sha256、数据包 `.stamp`——换构建后能否对比一目了然。
- **输入时间线（帧级回放）**：host 默认把玩家 1 的物理输入录成 `input.keys`（DM_KEYS 的 `f<frame>:keys~f<n>` 步），随上报包收走；`repro` 先把它作为 `replay.keys` 放到游戏目录，应用下一次启动**只回放一次**（随后改名 `.used`），所以不必再写死 route。游戏内「菜单」里显示「录制中 / 已停止」并可开始/停止，停止会把时间线截断在当前位置；`env.txt` 里 `DM_REC=` 可关闭录制；`nxreport repro --route` 仍可强制叠加路线（会与录像重复输入）。
- **崩溃后回到现场**：`nxreport crash <title>` 先拷走 `crash.txt`、崩溃时的 hilog 和前 3 帧（**顺序不能反**：启动应用会用 O_TRUNC 截断 crash.txt），再冷启动应用让它导出崩溃时的存档，并附上最近一份通过证据规则的 verify 报告当对照基线；`symbols` 用本机 `libdmhost.so` 反解宿主帧（偏移只对同一构建有效），`repro` 恢复存档后按录像或路线重跑：
  ```powershell
  python scripts\nxreport.py crash "Celeste" --note "进战斗就退出"
  python scripts\nxreport.py show    .tmp\reports\<...>-crash-<...>.nxreport
  python scripts\nxreport.py symbols .tmp\reports\<...>-crash-<...>.nxreport
  python scripts\nxreport.py repro   .tmp\reports\<...>-crash-<...>.nxreport --route auto
  ```
- **单游戏快速热更循环（`devpush.py`）**：在已完成一次完整部署后，增量编 `.so` 并仅重打 `entry` HAP：
  ```powershell
  python dm\ohos\devpush.py --game <TITLE_ID>
  ```
- **真机 E2E 冒烟验证（`e2e_smoke.py`）**：自动检查 `game thread started`、`nnosInitialize`、`[longframe]`/`frames presented` 及崩溃标记并输出 JSON：
  ```powershell
  python dm\ohos\e2e_smoke.py --game 01007EF00011E000 [--no-install]
  ```
- **查看真机日志**：
  ```powershell
  & $hdc shell 'hilog -r'                                # 启动前清空缓冲
  & $hdc shell 'pidof dev.eden_emu.ohos'                 # 确认当前 PID
  & $hdc shell 'hilog -x -T dmhost'                      # 查看宿主与 ArkTS 转发日志（domain 0x0201）
  & $hdc shell 'snapshot_display -f /data/local/tmp/ui.jpeg'
  & $hdc shell 'uitest dumpLayout -p /data/local/tmp/layout.json'
  ```

---

## 5. CI 门禁与 AI 工程化强约束

外层仓库 `.github/workflows/` 包含四道机器门禁（`ci-ohos.yml`、`ohos-unit-tests.yml`、`unit-tests.yml` 中的 `t0` 与 `scripts` + 不变量守卫）。**所有改动与提交统一通过 `scripts/nxeng.py` 驱动，禁止跳过门禁或靠口头声称"测过了"。**

### 5.0 AI 黄金闭环（改前预测 → 改后门禁 → 负对照 → 真机回归）

1. **改前/改中预测影响面（自动扫外层 + 子模块 diff）**：
   ```powershell
   python scripts\nxeng.py predict                      # 输出风险等级、必跑门禁、是否需要双架构真机回归及具体约束
   python scripts\nxeng.py predict --files <路径...>    # 动手改代码前预先评估影响面
   python scripts\nxeng.py game <TITLE_ID|游戏名>       # 对 490 款游戏任意一款做离线可预测性画像（S1/S2、OHOS 内存预演、P4.1 等价、风险、下一步命令）
   python scripts\nxeng.py matrix [--console s1|s2] [--testable]  # 全量 490 款游戏可预测/可测试矩阵
   ```
2. **改后一键跑全套离线门禁（带射程分母 + SHA-256 封印证据）**：
   ```powershell
   python scripts\nxeng.py check --changed              # 仅跑本次 diff 命中的必跑门禁（加 --fast 跳慢单测，加 --build 叠加编 libdmhost.so）
   python scripts\nxeng.py check --all                  # 提交前全量跑：6 项不变量守卫 + 语法 + 补丁守卫 + 511 program profile 等价 + scripts 100% + ohos >=90% + T0
   python scripts\nxguards.py                           # 单独跑 6 项机器强制不变量（< 1 秒）
   ```
   `scripts/nxguards.py` 将 6.2 节的高频血泪坑固化为离线硬门禁：
   - `signal_safety`：`dm/compat/darwin_compat.c` 所有 `fault path` 函数禁止 `fopen`/`malloc`/`dladdr` 等非信号安全调用；`dm/host/crash.c` 中所有 `stderr` 调用在 `DM_OHOS` 块内必须有对应 `#define` shim。
   - `dual_arch_memory`：`dm/host/dm.h` 必须保持 `DM_OHOS` 下按 `ounce` 拆分 S1（≥64 GiB）/ S2（不走 `DM_SWITCH2_ALIAS` 128 GiB）与 `key_idx[5]`；并自动对全部 490 款 `game.tsv` 预演 OHOS 内存保留区。
   - `napi_contract`：ArkTS 所有 `dmhost.<method>()` 调用必须在 `dm/ohos/napi_bridge.c` 导出表中存在。
   - `arkts_watchdog`：禁止在 ArkTS 中新增 `setTimeout(..., 0)`（既有技术债显式锁定，只许减不许增）。
   - `routes_and_specs`：校验全部 `scripts/routes/*.json`（强制含 `assert_screen`）与 `scripts/baselines/*.json` Schema。
   - `upstream_and_policy`：校验 `ci-ohos.yml` 的 40 位 `UPSTREAM_REF`、git 追踪文件合规红线（禁 ROM/NSO/keys/`.nxpk`）、补丁队列合法性与数量棘轮上限。
3. **每款游戏自动起局、视觉判图、Missing Shader 闭环与双架构回归**：
   ```powershell
   python scripts\nxeng.py autoplay <TITLE_ID|游戏名> --save     # 无人工介入泛化自动起局，自动沉淀 scripts/routes/<tid>.json
   python scripts\nxeng.py vision image <shot.jpeg> [--ref base.jpeg] [--vlm]  # 满屏几何 + 花屏/偏色 + 参考相似度 + 可选 VLM 语义判图
   python scripts\nxeng.py vision red <hilog.txt>                # [RED] 日志按 P0/P1/P2 分级
   python scripts\nxeng.py shaders inspect <hilog|report.json>   # 统计缺失着色器覆盖率与缺失 key
   python scripts\nxeng.py shaders pull <TITLE_ID> [--pkg <dir> --apply]  # 拉取真机 captured_shaders/*.bin（校验 DMSC+SHA256）并增量重编 .nxpk
   python scripts\nxeng.py regress --suite dual-arch --dry-run   # 预览双架构（S1 + S2）回归计划与命令
   python scripts\nxeng.py regress --suite dual-arch             # 真机跑 S1 + S2 并对比 scripts/baselines/<tid>.json（fps/画面/满屏/P0红行/温控回归即非 0）
   python scripts\nxeng.py baseline <verified-report.json>       # 将通过完整性校验的 verify 报告晋升为 scripts/baselines/<tid>.json
   python scripts\nxeng.py install-hooks                         # 安装 pre-push 机械卡点（push 前自动跑 nxeng check --changed --fast）
   ```

### 5.1 一键跑全部门禁

```powershell
cd F:\新建文件夹
$env:PYTHONUTF8 = '1'; $env:PYTHONIOENCODING = 'utf-8'

# 推荐统一入口（涵盖全部 9 项离线门禁：guards + py_syntax + patch_guard + profile_parity + host_c_tests + porter_tests + scripts 100% + ohos >=90% + T0；加 --build 叠加编 libdmhost.so）
python scripts\nxeng.py check --all

# 或分项手动运行（工作目录 F:\新建文件夹\nx2ohos\nxnative）：
# 门禁 1：补丁队列守卫（不通过 = 改过共享文件却没重新导出补丁）
python dm\tools\test_ohos_patches.py
# 门禁 2：511 program runtime profile 等价守卫
python dm\tools\test_game_profile.py
# 门禁 3：C 层 OHOS 宿主与双架构单测（Linux CI 开 ASan/UBSan）
python ..\..\ohos-port\host_tests\run_host_c_tests.py
# 门禁 4：porter 单测（工作目录 F:\新建文件夹\nx2ohos）
python -m pytest porter\tests -q
# 门禁 5：OHOS 工具链单测 + 90% 覆盖率（约 25 秒，304 个用例）
python dm\ohos\tests\run_tests.py
```

全绿基线：`guards 6/6` / `guard: 27 patches checked, 0 failures` / `guard: 511 program(s) checked, 0 with differences` / `host_c_tests 17+ passed` / `porter 10 passed` / `scripts 100% (10 scripts)` / `ohos 304 passed (91.1%)` / `T0 ALL GREEN`。CI 的 `ci-ohos.yml` `host-build` 已切换为 `ubuntu-latest` + 官方公开 OpenHarmony 6.0 (API 20) SDK 镜像自动编译链接 `libdmhost.so`（不再静默跳过）。

### 5.2 各门禁的判据

1. **补丁队列守卫 & Python 语法检查（`ci-ohos.yml`，job `gate`）**
   ```powershell
   python dm\tools\test_ohos_patches.py
   ```
   - 判据：`0 failures`。失败即 `stale`，说明改了共享文件但没跑 `python dm\tools\export_ohos_patches.py` 重新导出。
   - 那 12 个 `drift` 是上游自己改过、本移植不需要打补丁的文件，**属正常状态**，不是失败。
   - 新增补丁行必须含 `OHOS` / `DM_OHOS` 标识，且要能被干净地应用到 `upstream/main`（守卫会实际应用一遍验证）。

2. **OHOS 工具链单测与覆盖率（`ohos-unit-tests.yml`，job `ohos-tools`）**
   ```powershell
   python dm\ohos\tests\run_tests.py
   ```
   - 判据：测试全通过 **且** 行覆盖率 ≥ 90%。当前基线 91.1%（1163 行，103 未覆盖）。
   - 覆盖 `pack_game.py`、`pack_server.py`、`gen_pack_manifest.py`、`fix_utf8_dashes.py`、`daily_sync.py`、`export_ohos_patches.py`、`test_ohos_patches.py`、`build_ohos.py`、`devpush.py`、`e2e_smoke.py`、`integration_test.py`、`mkhap.py`。
   - **改了上述任何一个脚本就必须同步加测试**：覆盖率离门槛只有 1.1 个百分点，新增十几行没被测到的代码就会掉到 90% 以下。覆盖率表输出到 `dm/ohos/tests/cov/summary.md`。

3. **宿主交叉编译（`ci-ohos.yml`，job `host-build`）**
   ```powershell
   python dm\ohos\build_ohos.py --lib
   ```
   - 判据：`compiled 204 sources, 0 failed` 且 `linked ...runtime\libdmhost.so` 成功。CI 与本地编的都是 **runtime 通用库**——就是 HAP 装的那个。per-game 构建（`--game`）不进这道门禁：那是 4.2 说的实验性调试路径，不是发布物。
   - 链接期错误（`undefined symbol`）只有编译这一步能发现：`nvn_owner.m`、`nvn_mtl.m` 这些 Objective-C 文件 OHOS 不编，新增符号必须在本移植层补上实现。
   - 编译**验证不了**两个架构的运行时行为：alias 尺寸、TSD 槽位两个跨架构 bug 都是编译全绿后在真机上爆的（见 6.2）。两个架构各跑一个游戏才是验证。

4. **M0 探针 T0 单测（`unit-tests.yml`，job `t0`）**——只在改 `ohos-port/` 时需要：
   ```powershell
   cd F:\新建文件夹\ohos-port
   python tools\verify\run_unit_tests.py
   python probe\build_probe.py --host-check
   ```

### 5.3 提交前检查清单

- [ ] 三道门禁本地全绿（上面 5.1 的命令）
- [ ] **先量再猜 / 先红后绿**：只信读数（hilog 的具体行、`frames.tsv`、截图统计），一次只变一个量；修一个 bug 先写一条在当前代码上会红的测试并留下红日志，期望值要能脱离被测实现算出来
- [ ] **负对照做过**：把修复回退（或换成典型的错误写法），能守住它的检查必须重新变红；不红说明那个检查「绿着失效」。提交说明里写清回退了哪一处、红在哪。这条来自本会话的教训：`page_writable`、`fputs` 两处修复都通过了编译和 303 个单测，但没有任何东西能证明它们真的修好了问题——只能再跑一次设备
- [ ] **报射程**：任何「全绿 / 0 失败」都要写分母——扫了几个文件、跑了几局、多少帧、几款游戏、哪几种设备。「304 passed」不够，「304 passed，覆盖 dm/ohos 的 12 个脚本」才是读数
- [ ] **真机结论必须可复算**：验证一律走 `python scripts\nxctl.py verify <title id> [--navigate]`（布局导航、300s 上限、卡死判定、着色器覆盖率、截图颜色/亮度判定），报告同时写 `readings`、证据文件 sha256 与 `report_sha256`；手写「测过了」不算证据，别人重算指纹能发现事后改数。判定「已验证 / 冲突 / 工具过期」用 `python scripts\verify_ledger.py`：同一游戏构建 × 设备型号的两份独立报告结论一致才算验证过，不一致记为冲突待人裁定
- [ ] `git status` 干净，没有遗漏的改动留在工作区（**踩过坑**：先 `git commit` 再继续编辑，后加的修复没进提交，`git show <sha>:<file>` 验证才发现）
- [ ] 改了 `dm/host/`、`dm/gfx/` 就按 6.2 节双架构规则：改前算数值、改后真机各跑一个 S1 / S2 游戏
- [ ] 同步上游后：`export_ohos_patches.py` → `test_ohos_patches.py` → 三道门禁 → 更新 `ci-ohos.yml` 的 `UPSTREAM_REF`（40 位完整 SHA）
- [ ] 提交后 `git show <sha>:<file> | Select-String <关键行>` 抽查，确认改动真的进了提交

---

## 6. 上游同步与常见踩坑

### 6.1 上游同步规范
- 日常自动化同步脚本：`python dm/tools/daily_sync.py`（Windows 定时任务 `NxohosDailySync`）。
- 流程：`fetch upstream` → 合入 `upstream/main`（`docs/`、`.github/`、`scripts/` 冲突自动取上游，其余删除冲突保留删除，真实代码冲突中止并人工处理）→ `export_ohos_patches.py` → `test_ohos_patches.py` → `build_ohos.py --lib` → 更新 `.github/workflows/ci-ohos.yml` 中的 40 位 `UPSTREAM_REF` → 推送外层 `origin main`。

### 6.2 高频踩坑清单
- **非 ASCII 路径构建失败**：hvigor 不支持包含中文的路径（如 `F:\新建文件夹`），必须由 `mkhap.py` 复制到纯 ASCII 路径构建。
- **修改 C 源码后未生效**：编辑 `dm/ohos/*.c` 后必须重新执行 `build_ohos.py --lib` 再打包 HAP，只重新运行 hvigor 会把旧 `.so` 打进去。
- **锁屏导致 `aa start` 报错 `10106102`**：WiFi `hdc` 闲置会断连，需先 `hdc tconn`；设备锁屏时 `aa start` 会被拒，需执行 `hdc shell power-shell wakeup` 并手工解锁。
- **ArkTS 主线程看门狗强杀（`THREAD_BLOCK_3S` / `THREAD_BLOCK_6S`）**：在 ArkTS 遍历数万 RomFS 文件或解包 `.nxpk` 时必须分片异步让出（每 1 MB 且每 5 个文件调用 `setTimeout(..., 1)`），`setTimeout(..., 0)` 不足以防止阻塞看门狗。
- **`uitest` 误操作桌面**：`uitest` 对当前前台窗口生效，不要盲目发送 `Back`；操作前应先 `uitest dumpLayout ... -a` 确认根节点的 `bundleName` 为 `dev.eden_emu.ohos`。
- **WiFi `hdc` 与大包超时**：`bm install` 大包必须带 `-w 600`；普通构建尽量不要使用 `mkhap.py --data` 把数十 GB 游戏数据打进多个 feature HAP（签名器非 zip64 感知，单 HAP 上限 4 GB，且会拖慢每次迭代至数十分钟）。
- **`dm/compat/` 的信号安全契约**：`dm/compat/darwin_compat.c` 把 Mach API 假装成 Linux，而崩溃路径会调它——`page_writable` ← `on_fault` ← `on_crash`，加上 `crash_off` 的地址格式化与报告的寄存器/栈读取。信号处理器里**只许**用 async-signal-safe 的东西：`open`/`read`/`close`/`write`、`mprotect`/`mmap`/`munmap`、`process_vm_readv`、`clock_gettime`、`getpid`/`gettid`、纯内存读。**禁止** `malloc`/`free`（含 `fopen`/`fgets`/`fclose`）、stdio 锁、`dladdr`/`dlopen`/`dlsym`（动态加载器锁）、可能被别的线程持有的 `pthread_mutex`、`getenv`。踩过的三个坑，每一个都单独吃掉过一份崩溃报告（Fast Fusion）：`region_at` 用 `fopen("/proc/self/maps")` 拿堆锁；`crash_off` 对 guest 模块外的地址调 `dladdr` 拿加载器锁；`crash.c` 的 stderr shim 漏了 `fputs`，而 `stderr` 是 `((FILE*)0)`，直接解引用空 `FILE`。症状都一样——报告停在中途、后面什么都没有，看起来像「崩溃处理器没跑」。所以：给崩溃路径新增调用前，先看它是否碰上面任何一项；`dm/compat/` 里标记 `fault path` 的函数受这条约束，其余（`vm_remap` 等 mmap 类）不可从信号处理器到达，可以自由分配。
- **共享宿主代码改动前，先算出两个架构的数值**：`dm/host/`、`dm/gfx/vk/` 里的代码同时服务 Switch 1（NVN/Maxwell）与 Switch 2（NVN2/Ampere），一处 `#if` 分支改错会静默毁掉另一个架构。改之前把受影响的量按**两个架构**各算一遍并写进提交说明；改完**真机各跑一个 S1、一个 S2 游戏验证**——编译验证不了这个（见 5.2 门禁 4：本会话里 alias 尺寸、TSD 槽位两个跨架构 bug 都是三目标全编译通过之后才在真机上爆的，per-game 编译一次都没抓到）。典型受害者是 `dm.h` 的 `dm_alias_size_for()`：`g_reserve = mem_reserve - mem_alias + alias`，曾把 OHOS 整体并入 iPhone 分支，Switch 2 能启动（`9.75 GB`），但 Switch 1 的 alias 从 64 GB 掉到 256 MB，塞尔达1 进去黑屏（块从 `67.75 GB` 降到 `4 GB`，地址空间不够布局）。正确形态是按 `ounce` 分开：S1 用 `DM_SWITCH_ALIAS`(64 GB) 下限，S2 用 profile 的 `mem_alias`（128 GB 在手机上预留不了，会 `reserve guest AS (137.50 GiB, errno 12)` 启动即死）。**打包只打 runtime 通用库**（`build_ohos.py --lib` + `mkhap.py --lib dm\ohos\out\runtime\libdmhost.so`，见 4.2）：一个 HAP 跑所有游戏，游戏常量在数据包的 `profile.tsv` 里——装了 per-game 库的 HAP 会让其他游戏用错常量（Fast Fusion 的 builtin 库装进 HAP 后，塞尔达1 用了 9.75 GB 的 S2 常量直接黑屏，实测）。
- **合规红线**：任何情况下禁止将游戏 ROM、NSO、解密固件或 `prod.keys` 写入代码库或上传远端；所有游戏样本与输出仅存放在 `.gamedump/<App>/`（git 忽略）。
- **HLE 语义以 Ryujinx 上游为真值**：遇到 svc / 系统服务 / 着色器语义疑问时，先读 Ryujinx 对应实现（只作语义对照，不移植 C# 代码），我方偏离要在注释或提交说明里写理由；不要凭空猜边界行为。
