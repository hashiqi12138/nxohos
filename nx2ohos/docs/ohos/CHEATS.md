# 金手指使用与技术指南（Atmosphère Cheat VM）

**nx2ohos** 在 HarmonyOS NEXT / OpenHarmony 宿主中原生启用了与上游一致的 **Atmosphère dmnt Cheat VM**（`dm/host/hle_cheats.c`），支持标准 Switch 社区 `.txt` 金手指文件，**无需重新打包 `.nxpk`、无需重启游戏即可热加载生效**。

---

## 1. 支持能力一览

| 能力 | 状态 | 说明 |
|---|---|---|
| **数据段 / 堆内存写入**（指针链 `580F...`、`610F`/`640F` 等） | ✅ 原生支持 | 基于 `process_vm_readv` / `process_vm_writev` 安全读写，未映射地址自动忽略不崩溃 |
| **代码段 ASM 指令修改**（`04000000 <off> <insn>` 等） | ✅ 原生支持 | 自动探测 `/proc/self/mem` 或 `mprotect(RWX)` 写入并刷新 `sys_icache_invalidate`，同时受 `<module>.changed.tsv` 保护，避免破坏静态重写站点 |
| **按键条件触发**（opcode `8` / `C4`） | ✅ 原生支持 | 同时响应虚拟按键、键盘与外接蓝牙/USB 手柄输入 |
| **分组 / Master 主码 / On-Off 配对 / 可调数值** | ✅ 原生支持 | 识别 `[--SectionStart:--]`、`{Master}`、`X - on`/`X - off` 以及可编辑数值项 |
| **热加载与持久化** | ✅ 原生支持 | 启用状态按 Build ID 持久化至 `<build_id>.enabled`，游戏内随时导入并重载 |
| **崩溃安全模式（Safe Mode）** | ✅ 原生支持 | 开启金手指期间若进程异常退出，下次启动自动暂停全部金手指，可在面板一键恢复 |

---

## 2. 如何导入与使用

### 方式一：游戏内热导入（推荐，自动匹配 Build ID）
1. 进入游戏后点击顶部 **「菜单」**（或系统返回键）打开游戏快捷菜单。
2. 点击 **「金手指管理」**，顶部会直接显示当前运行游戏的 **16 位 Build ID**（例如 `B424BE150A8E7D78`）。
3. 点击 **「+ 导入 .txt」**，通过系统文件选择器选中 Atmosphère 格式 `.txt` 金手指文件：
   - 若原文件名已是 16 位十六进制 Build ID，保持原文件名；
   - 若原文件名是任意名称（如 `smo_cheats.txt`），应用会自动按当前游戏的 Build ID 重命名保存至沙箱 `<game_root>/cheats/<BUILD_ID>.txt` 并立即热加载。
4. 在列表中切换单项开关或顶部 **「总开关」**，即时生效。

### 方式二：启动前在游戏库详情页预导入
1. 在 **游戏库** 点击任意游戏卡片打开 **「游戏详情」**。
2. 点击 **「导入金手指 (.txt)」**，选择对应 Build ID 命名的 `.txt` 文件（例如 `B424BE150A8E7D78.txt`）。
3. 启动游戏后引擎会自动加载该文件，并可在快捷菜单的「金手指管理」中随时开关。

---

## 3. OHOS 代码段写入与安全保护机制

在 macOS 上，`hle_cheats.c` 通过 `mach_vm_remap(copy=FALSE)` 建立 `main` 镜像的可写别名；Linux / HarmonyOS 匿名私密映射不支持该调用，因此在 `DM_OHOS` 下实现了零竞态替代路径：

1. **优先尝试 `/proc/self/mem`**：直接 `pwrite()` 写入底层物理页，VMA 权限保持 `PROT_READ | PROT_EXEC`。
2. **自动回退 `mprotect(PROT_READ | PROT_WRITE | PROT_EXEC)`**：写目标页时始终保留 `PROT_EXEC` 位，避免其他正在运行的 guest 线程取指缺页；写完立即调用 `sys_icache_invalidate()` 刷新 ARM64 指令缓存并恢复 `PROT_READ | PROT_EXEC`。
3. **重写指令保护（`main.changed.tsv`）**：所有代码段写入都会经过 `dm_changed_hit()` 校验，若目标偏移落在静态重写器（`patch_nso.py`）修改或搬移过的指令区间内，该条金手指会被自动拦截并提示原因，确保不破坏宿主系统调用/TLS/锁重写站点。

---

## 4. 常见问题排查

- **提示「当前版本尚无可用金手指」或列出「其他版本的金手指文件」**
  - Atmosphère 金手指严格绑定游戏主程序 NSO 的前 16 位 **Build ID**。请确认下载的金手指对应游戏内金手指面板顶部显示的 Build ID。
- **开启后条目下方显示 `(no effect: N accesses out of mapped memory)`**
  - 表示该指针链当前指向未映射内存：在标题画面/加载界面属于正常现象（进关卡后会自动消失并生效）；若进关卡后仍持续增长，通常说明该金手指偏移不属于当前游戏版本。
- **开启后条目显示 `不可用` 并附带 `(off: writes main+0x..., which the rewriter changed or moved)`**
  - 该金手指试图覆盖被静态重写器改写过的指令，宿主已自动禁用以防崩溃。
- **顶部出现黄色「安全模式」横幅**
  - 上次开启金手指期间游戏非正常退出，本次启动默认暂停全部金手指；点击横幅右侧 **「恢复启用」** 即可恢复上次配置。

---

## 5. 真机验证记录

- **测试设备**：HUAWEI Pura 70 Pro+（Kirin 9010 / HarmonyOS NEXT）
- **验证项目**：
  - *Super Mario Odyssey*（`0100000000010000`，Build `B424BE150A8E7D78`）：实机日志确认 `OHOS code writes enabled via mprotect(RWX)` 与 `1326 runs` 保护表加载成功；启用代码段金手指 **无限跳 / 登月跳（`040B0000 00665B64 1E269000`）**、**无限帽跳（`04000000 003AD66C D503201F`）**、**商店免费购（`040B0000 001E4ED4 52800020`）** 均 `0 broken, 3 runnable`，帽之国实机按 B 持续升空生效。
  - *Celeste*（`01002B30028F6000`，Build `9382989AF9636A1E`）：实机验证游戏内 `.txt` 热导入、安全模式恢复、6 万余次越界地址读取安全拦截零崩溃与 60 fps 稳态运行。
