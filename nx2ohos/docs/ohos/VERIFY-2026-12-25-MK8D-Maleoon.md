# 真机验证与调优报告：马力欧赛车8 豪华版（HarmonyOS NEXT / Maleoon 910）

- **日期**：2026-12-25
- **版本**：`v0.8.2`
- **游戏**：Mario Kart 8 Deluxe（`0100152000022000`，Base v0 + Update 1.7.1 / `v589824`，**ARM32 / SDK 4.4.0**）
- **测试设备**：HUAWEI Pura 70 Pro+（Kirin 9010 / Maleoon 910 GPU / HarmonyOS 7.0.0.111 / API 26）
- **验证结论**：**Verified（实机跑通）** — 完整跑通启动 → 标题 → 单人模式 → 大奖赛 50cc 蘑菇杯选人选车 → 3D 赛道实机竞速（云端巡航等），画面与音频完整，修复启动与运行期全部阻塞及并发闪退。

---

## 1. 打包器与 ARM32（32 位 Switch 游戏）首通修复

马车 8 1.7.1 是本项目在 HarmonyOS NEXT 真机上跑通的首款 **32 位 ARM32** Switch 商业大作，全链路打通涉及 PC 打包器、ArkTS 前端与 C 层 HLE/Vulkan 宿主：

### 1.1 PC 打包器（`nx2ohos/porter/`）
- **Windows 中文路径编译 `arm32_xlate` 失败**：MinGW64 `ld` 拒绝非 ASCII 输出路径；在 `porter/toolchain.py` 增加 `find_host_clang()`，在 `porter/upstream.py` 增加 `_win_ensure_arm32_xlate` 纯 ASCII 临时目录编译封装，且在 `porter/pipeline.py` 将 `clang` 所在目录追加到 `PATH` 末尾避免 MSYS2 `python.exe` 覆盖系统 Python 3.13。
- **按键图标字体 `[RED] no fontTools`**：安装 `fonttools` 并在 `scripts/build_studio_exe.py` 增加 `--collect-submodules fontTools`，打出的 `MarioKart8Deluxe.nxpk` 完整内嵌 `nintendo_ext.ttf` 与 `20,085/20,085` 着色器。
- **游戏封面图**：`porter/pipeline.py` 将 `icon.jpg` 打入 `.nxpk`，`porter/gui.py` 解析 `.nxpk` 头部或 sidecar 目录中的 `icon.jpg` 在桌面端卡片直接展示真封面。

### 1.2 ArkTS 游戏库与下载恢复（`dm/ohos/hap/`）
- **ARM32 包误判“数据不完整”**：`GameLibrary.ets` 与 `Index.ets` 原仅检查 64 位 `mods/main.patched.bin`，新增 `mainModulePath(root)` 同时识别 32 位 `mods/main.tr.bin`。
- **断点续传损坏自恢复**：`RemoteDownloads.ets` 在 `importPack` 失败时自动删除损坏的 `tmp_remote_*.nxpk` 并清零 `got`，点击重试即可干净重下。

### 1.3 ARM32 HLE 与音频/视频子系统（`dm/host/`、`dm/compat/`、`dm/ohos/`）
- **加载器跳过 64 位专用校验**：`dm/host/loader.c` 对 `m->is_arm32` 模块跳过 `DM_TARGET=ohos` 重写标记与 64 位 `key_page`/`TPOFF` 检查。
- **HIPC 服务段缺失**：`dm/compat/darwin_compat.c` 补齐 `SECT(swsf)` 与 `"swsf"` 分支，恢复 `audren:u`、`bt`、`btm:u`、`hid`、`irs` 等系统服务注册（修复启动即 `Break`）。
- **SDK 4.4.0 ARM32 线程句柄与 TLS 槽位**：反汇编 `sdk+0xa36a8`（`InternalCriticalSectionImplByHorizon::Enter`）确认 SDK 4.4.0 从 `ThreadType+0xf4` 读取互斥锁 owner handle；`dm/host/hle_arm32.c` 同时写入 `+0xf0` 与 `+0xf4`，并将 `g_keytlr` 读写从 `pthread_get/setspecific` 改为 `dm_tsd_get/set`，彻底消除 `CancelWait invalid handle 0` 与 `ArbitrateLock owner handle names no thread`。
- **菜单 H.264 预览阻塞**：`dm/ohos/movie_avc_ohos.c` 实现 32 槽位 `pts_us` 占位帧队列（输出有效黑帧 NV12/RGBA），解除单人模式菜单等待 `512×608` 预览首帧导致的卡死。

---

## 2. 实机画面排查、卡顿与并发闪退修复

### 2.1 实机逐 Pass 画面核查（`DM_VK_PASSDUMP`）
针对赛道内暗处隧道画面偏亮的反馈，通过 `ctl.txt` 现场抓取 1080p 主机模式完整渲染链（`pass_15` HDR `B10G11R11` → `pass_29` Bloom `240×136` → `pass_30` Tonemap+UI `RGB10A2_UNORM` → `pass_31` 最终 `RGBA8_SRGB`）：
- `pass_15`：0 NaN/Inf，`mean = 0.0983`；`pass_30`：线性空间 `mean = 0.1749`；`pass_31` 与 `sRGB_encode(pass_30)` 数学误差 `0.0032`（`< 1/255`），且与手机截屏像素一致（`±1/255`），确认无双倍 Gamma 或 NaN 爆白，暗处提亮属于游戏自带自动曝光（`1×1` 线性目标 `0x5f1d758080` 回读）与 Bloom/体积光效果。

### 2.2 每 64 帧周期性 700 ms 卡顿修复
- **根因**：`dm/gfx/vk/gfx_vk_core.c` 中 `DM_OHOS` 分支将 `vk_pools_sync_` 热点块冷却周期设为 `sync_n & 63u`（每 64 帧），导致每隔 ~3.5 秒重新写保护约 4.5 MB 热点内存，下一帧集中触发数百次 `SIGSEGV` 缺页故障，实测 `frame 24231 → 24295 → 24359 → 24423` 精确每隔 64 帧卡顿 `648–743 ms`（瞬时掉至 5–8 fps）。
- **修复**：恢复与上游一致的 `sync_n & 1023u`，消除每 3.5 秒一次的大卡顿。

### 2.3 启动期多线程并发闪退修复（`df_add` `SIGSEGV addr=0`）
- **根因**：guest 线程调用 `nvnMemoryPoolFinalize` → `vk_tex_drop_pool` → `vk_defer_free_view` → `df_add` 时，与 Vulkan replay 线程无锁并发读写 `g_cur` 和 `s->df`/`s->capdf`，在 `realloc` 未返回前空指针解引用触发 `SIGSEGV`。
- **修复**：在 `dm/gfx/vk/gfx_vk_core.c` 新增细粒度互斥锁 `g_df_mu` 保护 `df_add`、`df_drain_slot` 及 `g_cur` 切换，并将 `slot_recycle(s)` 提前到发布 `g_cur = idx` 之前。

---

## 3. 实拍留证

- 云端巡航 3D 实机竞速（1920×1080 主机模式，17 fps / 63.1 ms；切换「设置 → 运行模式 → 掌机 720p」可进一步提帧）：[shot_race.jpeg](../../../docs/gallery/mk8d/shot_race.jpeg)
