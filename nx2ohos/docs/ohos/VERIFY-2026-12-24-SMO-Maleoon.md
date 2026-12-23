# 真机验证与性能优化报告：超级马力欧 奥德赛（HarmonyOS NEXT / Maleoon 910）

- **日期**：2026-12-21 ~ 2026-12-24
- **版本**：`v0.8.1`（`nxnative@898dcef05` / `nxohos@b0216f3b`）
- **游戏**：Super Mario Odyssey（`0100000000010000`，v1.3.0 / `v262144`，由 1.4.1 注册 profile 派生打包）
- **测试设备**：HUAWEI Pura 70 Pro+（Kirin 9010 / Maleoon 910 GPU / HarmonyOS 7.0.0.111 / API 26）
- **验证结论**：**Verified（实机跑通）** — 标题界面 `20–21 fps (50.8–52.8 ms)`，帽之国 `1600×900` 主机模式 `10–12 fps (94.7–118.4 ms)`，画面完整清晰、零崩溃。

---

## 1. 阻塞与画面问题排查记录

### 1.1 派生/临时 Profile 打包失败（`nsp.refine_after_rewrite`）
- **现象**：使用 1.3.0 (`v262144`) 本体+更新打包时，因上游移除 `nsp.refine_after_rewrite` 导致 `porter` 报 `[RED] this porter expects nsp.refine_after_rewrite`。
- **修复**：在 `nx2ohos/porter/pipeline.py` 中兼容处理缺失该步骤的场景，派生/临时 profile 可正常完成重写与 `.nxpk` 打包。

### 1.2 启动报 `[RED] cannot open the standard shared font`
- **现象**：游戏未内嵌标准共享字体时，启动阶段报错阻塞。
- **修复**：`dm/ohos/front_ohos.c` 在未指定 `DM_FONT` 且无游戏自带字体时，自动回退至鸿蒙系统内置字体 `/system/fonts/HarmonyOS_Sans.ttf`（342 KB TrueType）。

### 1.3 帽之国全黑 / 蓝屏与马力欧周围白斑（Maleoon 910 `RGBA16F` Clear Bug）
- **现象**：进入帽之国后场景全黑或纯蓝，仅有 UI 显示；尝试通用清屏规避后马力欧周围出现闪烁白斑。
- **根因**：通过 `DM_VK_PASSDUMP` 逐 Pass 排查定位到 **Maleoon 910（`vendorID == 0x19e5`）在 `VkRenderPass(loadOp=CLEAR)` 折叠 `ClearColor` 时，会对 `VK_FORMAT_R16G16B16A16_SFLOAT` 丢弃非零 alpha（强制清为 0.0）**。奥德赛将 `320×360 RGBA16F` 半分辨率体积雾透射率缓冲清为 `(0, 0, 0, 1.0)`，被驱动清成 `alpha=0.0` 后，后续合成 Pass（`dst * srcAlpha`）直接把整个 HDR 场景乘 0 抹黑。
- **修复**：在 `dm/gfx/vk/gfx_vk_exec.c` 的 `clear_color()` 中，针对 `DM_OHOS && vendorID == 0x19e5 && cfmt == VK_FORMAT_R16G16B16A16_SFLOAT && c->rgba[3] != 0.0f` 直接走 `vkCmdClearColorImage`（保留精确 RGBA，且限定条件避免影响其他 Pass）。修复后帽之国月亮、云海、高塔、地形与马力欧全部正常出图。

### 1.4 掌机/主机运行模式切换
- **现象**：强制 `DM_OPMODE=0`（掌机 720p 动态分辨率）在奥德赛下画面较糊；默认 `'auto'`（主机 `1600×900`）画面锐利清晰。
- **实现**：在 `napi_bridge.c`、`front_ohos.c`、`SettingsPage.ets` 与 `Index.ets` 中新增 `setOpMode` 接口与「设置 → 运行模式（默认配置 / 掌机 720p / 主机 900p+）」开关，默认 `'auto'`，玩家可按清晰度或帧率需求自由切换。

---

## 2. 性能剖面与 CPU Replay 深度优化实测

### 2.1 初始瓶颈剖析（`hiperf` + `DM_VK_PROF_SLOW`）
优化前帽之国 `1600×900` 实测单帧耗时 `124–145 ms`（`8–9 fps`）：
- **GPU（Maleoon 910）**：`p50 47.7 ms`（1600×900 像素填充硬件负载）；
- **CPU `NVN queue replay`**：`55–62 ms/帧`，其中：
  - `stage_set`（Descriptor Set 收集、哈希、分配与 `vkUpdateDescriptorSets`）：`~19.3 ms/帧`（每帧新建 ~400 个 set，复用率仅 ~47%，`g_smemo` 仅 8 槽位频繁踩踏）；
  - `cs_skip_hmma` + `memmem`：每次 compute dispatch 重复扫描数百 KB SPIR-V，占 replay 线程 `5.3%`；
  - `vk_ubd_shadow`：`NC=64` 哈希冲突导致反复 `vk_ubd_read` + `memcpy`，且使用每帧轮换的 `vk_scratch` 缓冲导致动态 UBO 无法跨帧复用 Descriptor Set。

### 2.2 阶梯优化与真机 A/B 实测对比（帽之国同场景，1600×900 主机模式）

| 阶段 | 优化内容 | 标题界面 | 帽之国单帧耗时 | 帽之国 FPS | 结论 |
|---|---|---|---|---|---|
| 基线 | `v0.8.0` + 雾效修复 | `58.4 ms (19 fps)` | `134–145 ms` | `8–9 fps` | 基线 |
| A/B 负对照 | 关闭 Maleoon `DM_VK_CB_DRAWS=128` 拆包（`=0`） | `50.8 ms (21 fps)` | `158–169 ms` | `7–8 fps` | ❌ **已回退**（失去 CPU/GPU 重叠反降帧） |
| 阶段 1 | `cs_skip_hmma` 结果缓存 + `vk_ubd_shadow` `NC 64→1024` | `54.8 ms (20 fps)` | `134–145 ms` | `8–9 fps` | ✅ 保留（零补丁纯 CPU 减负） |
| 阶段 2 | 跨帧持久 Descriptor Set 缓存（`vk_pframe_set_*` + `vk_destroy_gen`）+ 4 MB 持久去重 `drv_shared` + 256 槽位 O(1) `g_smemo` + Maleoon 默认 `SETSPLIT=1` | `52.8 ms (20 fps)` | `118–132 ms` | `9–10 fps` | ✅ 保留（净降 ~15–20 ms） |
| **阶段 3** | **`vk_ubd_shadow` 24 MB 按 slot 分区全局持久环形缓冲（每 slot 4 MB，复用 `slot_recycle` fence 零锁同步，动态 UBO 跨帧命中持久缓存）** | **`51.2 ms (21 fps)`** | **`108.6–118.4 ms`** | **`10–11 fps`（高地 `12 fps / 94.7 ms`）** | ✅ **最终落地（累计净降 ~25–35 ms，+25%~30%）** |

---

## 3. 实拍留证

- 帽之国全景：[shot_cap.jpeg](../../../docs/gallery/smo/shot_cap.jpeg)
- 帽之国高地：[shot_hilltop.jpeg](../../../docs/gallery/smo/shot_hilltop.jpeg)
- 标题界面：[shot_title.jpeg](../../../docs/gallery/smo/shot_title.jpeg)
