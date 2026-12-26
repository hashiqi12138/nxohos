<div align="center">

# nx2ohos

### **Nintendo Switch & Switch 2 原生执行引擎 · 面向 HarmonyOS NEXT / OpenHarmony (ARM64)**
*Zero CPU Emulation · Native ARM64 Execution · Horizon OS HLE · Vulkan SPIR-V · Single-Host Runtime*

<br />

[![CI Gate](https://github.com/hashiqi12138/nxohos/actions/workflows/ci-ohos.yml/badge.svg)](https://github.com/hashiqi12138/nxohos/actions/workflows/ci-ohos.yml)
[![Unit Tests & Guards](https://github.com/hashiqi12138/nxohos/actions/workflows/unit-tests.yml/badge.svg)](https://github.com/hashiqi12138/nxohos/actions/workflows/unit-tests.yml)
[![OHOS Tools 90%+ Cov](https://github.com/hashiqi12138/nxohos/actions/workflows/ohos-unit-tests.yml/badge.svg)](https://github.com/hashiqi12138/nxohos/actions/workflows/ohos-unit-tests.yml)
[![GitHub Pages](https://github.com/hashiqi12138/nxohos/actions/workflows/pages.yml/badge.svg)](https://hashiqi12138.github.io/nxohos/)
<br />
[![Platform](https://img.shields.io/badge/HarmonyOS_NEXT_%7C_OpenHarmony-ARM64-0A59F7?style=flat-square)](https://hashiqi12138.github.io/nxohos/)
[![Dual Arch](https://img.shields.io/badge/Architecture-Switch_1_%2B_Switch_2_(Ounce)-7C3AED?style=flat-square)](https://hashiqi12138.github.io/nxohos/list/)
[![Profiles](https://img.shields.io/badge/Game_Profiles-788_(707_S1_%2F_81_S2)-0D9488?style=flat-square)](https://hashiqi12138.github.io/nxohos/list/)
[![Verified](https://img.shields.io/badge/Hardware_Verified-9_Games_(SSBU_%C2%B7_SMBW_%C2%B7_MK8D_%C2%B7_SMO_%C2%B7_OoT_S2_%C2%B7_TotK_%C2%B7_BotW_%C2%B7_Celeste_%C2%B7_Fast_Fusion)-16A34A?style=flat-square)](https://hashiqi12138.github.io/nxohos/gallery/)
[![Studio](https://img.shields.io/badge/PC_Studio-Windows_Portable_EXE-38BDF8?style=flat-square)](https://github.com/hashiqi12138/nxohos/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-F59E0B?style=flat-square)](LICENSE)

<br />

**[项目主页](https://hashiqi12138.github.io/nxohos/)** &nbsp;·&nbsp;
**[使用指南](docs/STUDIO_GUIDE.md)** &nbsp;·&nbsp;
**[兼容列表 (788 款)](https://hashiqi12138.github.io/nxohos/list/)** &nbsp;·&nbsp;
**[真机验证画廊](https://hashiqi12138.github.io/nxohos/gallery/)** &nbsp;·&nbsp;
**[协作团队](https://hashiqi12138.github.io/nxohos/team/)** &nbsp;·&nbsp;
**[下载 Releases](https://github.com/hashiqi12138/nxohos/releases)**

</div>

---

## 为什么是原生执行，而不是传统模拟器？

Nintendo Switch 与 Switch 2 的可执行程序本身就是 **ARM64 原生指令**。传统模拟器在移动设备上仍需要复杂的 CPU JIT / 动态翻译链路，不仅带来额外性能与功耗开销，还会受限于移动端严苛的 W^X / 动态代码执行安全策略。

**nx2ohos** 走了一条更直接的系统工程路径——**静态重写 + 原生执行 + HLE + Vulkan 直连重放**：

| 维度 | 传统模拟器 | **nx2ohos 原生执行引擎** |
|---|---|---|
| **CPU 执行方式** | 动态重编译（JIT）或解释执行 | **零 CPU 模拟**：Switch NSO 离线静态重写后直接在鸿蒙 ARM64 SoC 上原生运行 |
| **系统与服务层** | 完整内核/微内核模拟 | **纯 C Horizon OS HLE**（`dm/host/`）直接拦截线程、内存、文件系统、HID、OHAudio 与生命周期 |
| **图形与着色器** | 运行时高开销 GPU 指令模拟 | **NVN / NVN2 → SPIR-V → Vulkan 直连**（`shaders.dmsv` + `OHNativeWindow` / `VkSurfaceOHOS`） |
| **应用分发架构** | 打包臃肿或每次调参重装 | **P4.1 单宿主运行时**：通用 HAP 仅约 **3–5 MB**，每款游戏独立 `.nxpk` 局域网断点分发与增量更新 |
| **主机代际覆盖** | 多数停留在 Switch 1 | **Switch 1 + Switch 2（Ounce / NVN2）双架构**，已在 HarmonyOS NEXT 真机率先跑通 Switch 2 独占 *Fast Fusion* |

---

## 核心指标与实机验证

> **我们的透明原则**：列表严格区分两件事——**「引擎内置了该游戏的配置（Profile only）」** 与 **「在这台鸿蒙真机上真实跑通并留证（Verified）」**。只有具备真机截图、帧率采样与原始日志的条目才会标为 **Verified**，绝不夸大兼容率。

| 指标 | 当前实况 |
|---|---|
| **已收录游戏 Profile** | **790 款**（Switch 1：**709** 款 · Switch 2：**81** 款 · 真机认证：**9** 款）— [在线检索 ↗](https://hashiqi12138.github.io/nxohos/list/) |
| **最新真机认证（Switch 2）** | **塞尔达传说：时之笛（Switch 2 独占重制）**（`0400486024DEC000`）— 标题与开场 AV1 过场 **17–23 fps**（峰值 **36 fps / 28.8 ms**）、3D 科奇里森林与大德库树完整出图（体积光雾、水面反射、萤火虫与字幕全部正常），连续运行 **19 分钟 / 6,377+ 帧**零崩溃、零 RSS 强杀（`VmRSS 4.13 GB`，拆分持久化 Bindless 描述符集将 CPU 描述符写入由 `708 ms` 压至 `77 ms`，`DM_RENDER_SCALE=0.5` 下 3D 实机 `1.5–2.5 fps`），见 [排查与交接经验文档](nx2ohos/docs/ohos/HANDOFF-2026-12-20-OoT-Switch2-Maleoon.md)；**Fast Fusion**（`040041E0212AE000`）— 峰值 **62 fps** · 最佳帧时 **16.6 ms** · 均帧 **34.8 fps**（赛道 120s 稳态 **9–12 fps** 无崩溃/无强杀） |
| **最新真机认证（Switch 1）** | **任天堂明星大乱斗 特别版**（`01006A800016E000`）— v9.0.2 + 76 DLC（`16.69 GB` 大包 / `32,107` 着色器），开场动画 **44 fps**（峰值 **60 fps**）、主菜单 **33–40 fps**、DK vs 皮卡丘实机对战 **27–34 fps**，修复 >8 GiB tar 导入、`spv_strip_viewport_layer` 黑屏、多池贴图重映射并接入 `OH_VideoDecoder` H.264 后端，见 [大乱斗真机验证报告](nx2ohos/docs/ohos/VERIFY-2026-12-26-SSBU-Maleoon.md)；**超级马力欧兄弟 惊奇**（`010015100B514000`）— v0 一次打包零改代码直通 Flower Kingdom 实机关卡，加载峰值 **58–60 fps**、标题/角色界面 **19–22 fps（p50 53.1 ms）**、1080p 关卡实机 **8–9 fps**，音频 0 underrun，见 [惊奇真机验证报告](nx2ohos/docs/ohos/VERIFY-2026-12-25-SMBW-Maleoon.md)；**马力欧赛车8 豪华版（首款 32 位 ARM32）**（`0100152000022000`）— v1.7.1（ARM32 / SDK 4.4.0）实机跑通单人大奖赛 3D 竞速，`1920×1080` 主机模式 **16–22 fps（p50 63.1 ms）**，见 [马车 8 真机验证报告](nx2ohos/docs/ohos/VERIFY-2026-12-25-MK8D-Maleoon.md)；**超级马力欧 奥德赛**（`0100000000010000`）— 标题 **20–21 fps**、帽之国 `1600×900` **10–12 fps**，见 [奥德赛真机验证报告](nx2ohos/docs/ohos/VERIFY-2026-12-24-SMO-Maleoon.md)；**塞尔达传说：王国之泪**（峰值 **61 fps** · 洞穴 **5–6 fps**）；**塞尔达传说：旷野之息**（峰值 **53 fps** · 台地 **8 fps**）；**Celeste（蔚蓝）**（峰值 **61 fps** · 第一章 **36 fps** 零闪烁） |
| **早期真机基线（Switch 1）** | **塞尔达传说：旷野之息**（`01007EF00011E000`）— 早期 Shrine 室内实机出图 **11 fps / 104.7 ms**，见 [G1.6 验证记录](ohos-port/docs/verify/G1.6-BOTW.md) |
| **测试硬件平台** | **HUAWEI Pura 70 Pro+**（Kirin 9010 / Maleoon 910 GPU / HarmonyOS 7.0.0.111 / API 26） |
| **通用宿主 HAP 体积** | 约 **3–5 MB**（一个 HAP 跑所有游戏，游戏参数由 `.nxpk` 中的 `profile.tsv` 运行时加载） |
| **上游侵入面与门禁** | 仅 **28** 个补丁维护上游差异 + **4 道 GitHub Actions CI 门禁** + **6 项离线不变量守卫** |

### 真机实拍画面

<table>
  <tr>
    <td width="50%" valign="top">
      <a href="https://hashiqi12138.github.io/nxohos/gallery/#01006A800016E000">
        <img src="docs/gallery/ssbu/shot_movie.jpeg" alt="任天堂明星大乱斗 特别版 · 鸿蒙真机实拍" />
      </a>
      <p align="center">
        <strong>任天堂明星大乱斗 特别版（Switch 1 实机认证）</strong><br />
        <code>16.69 GB</code> 大包 · 开场动画 <code>44 fps</code> · 对战实机 <code>27–34 fps</code> · <code>OH_VideoDecoder</code> H.264<br />
        <a href="https://hashiqi12138.github.io/nxohos/gallery/#01006A800016E000">查看高清实拍 ↗</a> · <a href="nx2ohos/docs/ohos/VERIFY-2026-12-26-SSBU-Maleoon.md">验证报告 ↗</a>
      </p>
    </td>
    <td width="50%" valign="top">
      <a href="https://hashiqi12138.github.io/nxohos/gallery/#01007EF00011E000">
        <img src="docs/gallery/botw/shot_plateau_v085.jpeg" alt="塞尔达传说：旷野之息 · 初始台地最新鸿蒙真机实拍" />
      </a>
      <p align="center">
        <strong>塞尔达传说：旷野之息（Switch 1 最新复测）</strong><br />
        初始台地实机 <code>8 fps</code> · 时之神殿与草地远景渲染完整 · <code>v0.8.5</code><br />
        <a href="https://hashiqi12138.github.io/nxohos/gallery/#01007EF00011E000">查看高清实拍与原始日志 ↗</a> · <a href="nx2ohos/BOTW鸿蒙性能优化经验.md">性能优化复盘 ↗</a>
      </p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="https://hashiqi12138.github.io/nxohos/gallery/#010015100B514000">
        <img src="docs/gallery/smbw/shot_ingame.jpeg" alt="超级马力欧兄弟 惊奇 · Flower Kingdom 鸿蒙真机实拍" />
      </a>
      <p align="center">
        <strong>超级马力欧兄弟 惊奇（Switch 1 实机认证）</strong><br />
        零改代码一次直通 · 标题 <code>20–22 fps</code> · 峰值 <code>60 fps</code> · Flower Kingdom 实机精准渲染<br />
        <a href="https://hashiqi12138.github.io/nxohos/gallery/#010015100B514000">查看 2 张高清实拍 ↗</a> · <a href="nx2ohos/docs/ohos/VERIFY-2026-12-25-SMBW-Maleoon.md">验证报告 ↗</a>
      </p>
    </td>
    <td width="50%" valign="top">
      <a href="https://hashiqi12138.github.io/nxohos/gallery/#0100152000022000">
        <img src="docs/gallery/mk8d/shot_race.jpeg" alt="马力欧赛车8 豪华版 · 云端巡航 3D 鸿蒙真机实拍" />
      </a>
      <p align="center">
        <strong>马力欧赛车8 豪华版（Switch 1 ARM32 实机认证）</strong><br />
        首款 32 位大作跑通 · <code>1920×1080</code> 3D 竞速 <code>16–22 fps</code> · 音频完整零卡顿<br />
        <a href="https://hashiqi12138.github.io/nxohos/gallery/#0100152000022000">查看高清实拍 ↗</a> · <a href="nx2ohos/docs/ohos/VERIFY-2026-12-25-MK8D-Maleoon.md">验证与调优报告 ↗</a>
      </p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="https://hashiqi12138.github.io/nxohos/gallery/#0100000000010000">
        <img src="docs/gallery/smo/shot_cap.jpeg" alt="超级马力欧 奥德赛 · 帽之国鸿蒙真机实拍" />
      </a>
      <p align="center">
        <strong>超级马力欧 奥德赛（Switch 1 实机认证）</strong><br />
        标题 <code>20–21 fps</code> · 帽之国 <code>1600×900</code> 稳态 <code>10–12 fps</code> · 体积雾清屏与 CPU 描述符缓存深度优化<br />
        <a href="https://hashiqi12138.github.io/nxohos/gallery/#0100000000010000">查看 3 张高清实拍 ↗</a> · <a href="nx2ohos/docs/ohos/VERIFY-2026-12-24-SMO-Maleoon.md">验证与调优报告 ↗</a>
      </p>
    </td>
    <td width="50%" valign="top">
      <a href="https://hashiqi12138.github.io/nxohos/gallery/#0400486024DEC000">
        <img src="docs/gallery/oot/shot_dekutree.jpeg" alt="塞尔达传说：时之笛（Switch 2）· 3D 科奇里森林与大德库树鸿蒙真机实拍" />
      </a>
      <p align="center">
        <strong>塞尔达传说：时之笛（Switch 2 实机认证）</strong><br />
        标题/过场 <code>17–23 fps</code> · 3D 科奇里森林与大德库树完整出图 · 19 分钟 <code>VmRSS 4.13 GB</code> 零崩溃<br />
        <a href="https://hashiqi12138.github.io/nxohos/gallery/#0400486024DEC000">查看 3 张实拍与原始日志 ↗</a> · <a href="nx2ohos/docs/ohos/HANDOFF-2026-12-20-OoT-Switch2-Maleoon.md">排查与交接经验 ↗</a>
      </p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="https://hashiqi12138.github.io/nxohos/gallery/#0100F2C0115B6000">
        <img src="docs/gallery/totk/shot_ingame.jpeg" alt="塞尔达传说：王国之泪 · 海拉鲁城堡地下 3D 洞穴鸿蒙真机实拍" />
      </a>
      <p align="center">
        <strong>塞尔达传说：王国之泪（Switch 1 实机认证）</strong><br />
        峰值 <code>61 fps</code> · 存档界面 <code>32 fps</code> · 3D 洞穴光照、UI 文字与 PBR 粗糙度全部正常<br />
        <a href="https://hashiqi12138.github.io/nxohos/gallery/#0100F2C0115B6000">查看 3 张高清实拍与原始日志 ↗</a>
      </p>
    </td>
    <td width="50%" valign="top">
      <a href="https://hashiqi12138.github.io/nxohos/gallery/#01007EF00011E000">
        <img src="docs/gallery/botw/shot_plateau.jpeg" alt="塞尔达传说：旷野之息 · 初始台地大世界鸿蒙真机实拍" />
      </a>
      <p align="center">
        <strong>塞尔达传说：旷野之息（Switch 1 实机认证）</strong><br />
        初始台地 1080p 稳态 <code>6–7 fps</code> · 加载峰值 <code>53 fps</code> · 天空散射与悬崖黑块已修复<br />
        <a href="https://hashiqi12138.github.io/nxohos/gallery/#01007EF00011E000">查看高清实拍与原始日志 ↗</a> · <a href="nx2ohos/BOTW鸿蒙性能优化经验.md">性能优化复盘 ↗</a>
      </p>
    </td>
  </tr>
  <tr>
    <td width="50%" valign="top">
      <a href="https://hashiqi12138.github.io/nxohos/gallery/#040041E0212AE000">
        <img src="docs/gallery/fastfusion/shot_1.jpeg" alt="Fast Fusion · Switch 2 鸿蒙真机运行" />
      </a>
      <p align="center">
        <strong>Fast Fusion（Switch 2 独占）</strong><br />
        峰值 <code>62 fps</code> · 最佳帧时 <code>16.6 ms</code> · 赛道 120s 稳态 <code>9–12 fps</code><br />
        <a href="https://hashiqi12138.github.io/nxohos/gallery/#040041E0212AE000">查看 4 张高清实拍与原始日志 ↗</a>
      </p>
    </td>
    <td width="50%" valign="top">
      <a href="https://hashiqi12138.github.io/nxohos/gallery/#01002B30028F6000">
        <img src="docs/gallery/celeste/shot_gameplay.jpeg" alt="Celeste · Switch 1 第一章鸿蒙真机实拍" />
      </a>
      <p align="center">
        <strong>Celeste（Switch 1 实机认证）</strong><br />
        峰值 <code>61 fps</code> · 均帧 <code>44.0 fps</code> · 第一章实机 <code>36 fps</code> 零闪烁<br />
        <a href="nx2ohos/docs/ohos/POSTMORTEM-2026-12-09-CelesteFlickerDirtyRelease.md">阅读闪烁根因排查与修复复盘 ↗</a>
      </p>
    </td>
  </tr>
</table>

---

## 最新端侧体验与工程能力

- **`nx2ohos Studio` 独立桌面游戏库与打包器（Windows 免安装 `.exe`）**：采用 Windows 11 **Fluent Design** 视觉（`PyQt-Fluent-Widgets`），内置「我的游戏库」封面卡片网格、「添加游戏」拖放一键合并本体+更新（`--nxpk-only`，不构建 HAP、无需 DevEco/Python）与实时百分比/写入速度进度面板；软件启动即自动开启 **UDP `28898` 局域网自动发现 + HTTP 断点续传分发**，支持添加 `.nxpk` 或一键「只传这款」。
- **双端零配置无线联动 & 首启 3 步新手引导**：鸿蒙端「下载库」直接通过 UDP `28898` 自动扫描同 Wi-Fi 下的电脑主机（优先使用真实 Wi-Fi 来源 IP，自动避开 WSL/VPN 虚拟网卡），无需手动输 IP；PC 与鸿蒙双端均内置首启 3 步交互式新手引导向导。
- **Obsidian Console Glass 主机级交互界面**：横屏 Hero Focus Stage + 毛玻璃分栏详情卡、S1/S2 平台徽章、内置**玩家媒体画廊**；游戏内采用 **Dual-Rim 通用高对比虚拟手柄**（亮/暗画面均清晰可见、纯矢量十字键、20:9 零重叠几何布局）、悬浮胶囊与侧滑快捷抽屉（支持画面比例切换、3 模式 FPS 浮窗与音量/手柄调校）。
- **多游戏无缝切换（Game A → 退出 → 游戏库 → Game B）**：通过异步 NAPI `prepareExit` 在后台线程刷盘存档、管线缓存与录像后调用 HarmonyOS NEXT `ApplicationContext.restartApp(want)` 暗色转场直返游戏库（含 `16000064` 冷却自愈与回退），告别退回桌面并确保每次切游拥有 100% 干净的 S1/S2 虚拟内存与 TLS。
- **端侧一体化调试与故障上报**：无需电脑 `hdc` 即可完成完整诊断闭环——异步信号安全 `host.log` 环形 Tee、崩溃后二次启动自动弹出**崩溃恢复卡片**（`crash_last.txt` 轮转不丢失现场）、**3 模式实时 `DiagHud`**（关闭 / 精简 / 专业：FPS、着色器命中率、RSS、GPU 频率与 `[RED]` 计数）、一键导出/分享 `.nxreport.zip`（`DocumentViewPicker` / `ShareKit`）、局域网 `pack_server.py` `POST /report` 生成短码 `D-XXXX`、PC 端 `nxreport fetch D-XXXX` 拉取复现，以及完全可选的 Cloudflare Worker/R2 中继服务（[`tools/diag-relay/`](tools/diag-relay/README.md)，永不自动静默上传）。
- **Vulkan CPU Replay 深度优化 & 运行模式切换**：`v0.8.1` 起针对 Maleoon 910 落地跨帧持久 Descriptor Set 缓存、256 槽位 O(1) `g_smemo`、持久去重 `drv_shared` 缓冲、24 MB 按 slot 分区的 `vk_ubd_shadow` 持久环形缓冲与 `SETSPLIT`；应用设置页支持一键切换**运行模式（默认配置 / 掌机 720p / 主机 900p+）**，并配套自动化发布校验流水线（`scripts/release.py` 自动校验签名 HAP 完整性、Windows Studio 产物与 `Full Changelog`）。

---

## 系统架构

```mermaid
flowchart TB
    subgraph UI["ArkTS 前端壳 (dev.eden_emu.ohos · ~3-5 MB HAP)"]
        LIB["游戏库 LibraryPage<br/>本地导入 · 局域网 HTTP 断点下载 · 存档管理 · 设置"]
        GAME["全屏游玩页 Index<br/>XComponent Surface · 虚拟手柄 / 键盘叠加层 · 问题上报"]
        LIB --> GAME
    end

    subgraph NAPI["鸿蒙平台适配层 (dm/ohos/)"]
        BRIDGE["napi_bridge.c<br/>无锁原子手柄状态 · startGame / stopGame / setSurfaceId"]
        FRONT["front_ohos.c<br/>8 MB 独立 Guest 线程 · DM_SAVE 按游戏隔离 · OHAudio"]
        PRES["gfx_vk_present_ohos.c<br/>surfaceId → OHNativeWindow* → VkSurfaceOHOS"]
        BRIDGE --> FRONT
        BRIDGE --> PRES
    end

    subgraph CORE["核心原生宿主 (dm/host/ + dm/gfx/)"]
        PROF["game_profile_rt.c<br/>运行时读取 .nxpk/profile.tsv（单宿主解耦）"]
        LOADER["loader.c + Horizon HLE<br/>直跑 ARM64 重写模块 · S1(≥64GiB) / S2(Ounce) 内存模型"]
        VK["dm/gfx/nvn/ → dm/gfx/vk/<br/>离线 SPIR-V (shaders.dmsv) → Vulkan Swapchain 重放"]
        PROF --> LOADER --> VK
    end

    GAME -->|"surfaceId / setPad"| BRIDGE
    FRONT --> PROF
    VK -->|"Present"| PRES
```

### 为什么采用 `.nxpk` 应用内导入？
HarmonyOS NEXT 的 SELinux 策略严格隔离了 `shell` 域与普通应用沙箱（`debug_hap_data_file`），且应用无法读取 `/data/local/tmp`。为此 nx2ohos 设计了 **`.nxpk` 单文件容器**（80 字节固定小端头部 + GNU tar 流）与基于 SHA-1 `stamp` 的应用内流式解包机制：
- **一次构建，全游戏通用**：HAP 仅含通用宿主 `libdmhost.so`，`-r` 覆盖升级不丢失已导入的游戏数据与存档。
- **增量更新 & 断点续传**：缓存支持 HTTP `Range` 续传；增量 `.nxpk`（如仅更新 `shaders.dmsv`）只替换包内实际出现的顶层目录，绝不清空 `RomFS/`。

---

## 快速开始

### 1. 安装通用宿主 HAP（真机）

从 [GitHub Releases](https://github.com/hashiqi12138/nxohos/releases) 下载已签名的 HAP，通过 `hdc` 覆盖安装：

```bash
hdc file send nxohos-signed.hap /data/local/tmp/nx2a-e/entry-default-signed.hap
hdc shell 'bm install -p /data/local/tmp/nx2a-e -r -w 600'
hdc shell 'aa start -b dev.eden_emu.ohos -a EntryAbility'
```

### 2. 制作并无线分发游戏数据包（`.nxpk`）

> 用户需使用**自行合法备份**的游戏数据与 `prod.keys`（存放于本地 `.gamedump/`，已被 `.gitignore` 忽略）。

#### 方式 A：使用 `nx2ohos Studio` 桌面工作台（推荐，免命令行）
- 下载并双击独立的 **`nx2ohos-Studio.exe`**（或运行 `python -m porter gui`），详见完整手册 **[使用指南 (STUDIO_GUIDE.md)](docs/STUDIO_GUIDE.md)**：
  1. **一键打包 `.nxpk`**：拖入游戏目录 + 选择 `prod.keys`，跳过 HAP 构建，直接生成 `.nxpk`（无需 DevEco / OHOS SDK）；
  2. **自动发现无线分发**：启动软件即自动开启 HTTP `28899` + UDP `28898` 局域网广播，支持「+ 添加游戏」或「指定单个游戏」；
  3. **手机端零配置直连**：鸿蒙 App 切到「下载库」自动发现电脑主机，点击即可断点续传导入。

#### 方式 B：命令行打包（开发者）
```bash
# 1) 使用 porter 静态重写 NSO、翻译着色器并仅打包 .nxpk 容器
cd nx2ohos
python -m porter port <游戏目录> -k <prod.keys路径> --nxpk-only

# 2) 启动局域网分发服务（自动开启 UDP 28898 局域网发现，在 App「下载库」自动识别）
python nxnative/dm/tools/pack_server.py --games-dir <nxpk目录> --port 28899 --bind 0.0.0.0
```

> 若通过 USB 线直连调试，可使用 `hdc rport tcp:28899 tcp:28899` 配合 `--bind 127.0.0.1` 反向代理拉取。

### 3. 从源码构建与运行离线工程门禁

克隆仓库时需初始化嵌套子模块：

```bash
git clone --recursive https://github.com/hashiqi12138/nxohos.git
```

Windows PowerShell 环境下构建通用宿主与验证全量门禁：

```powershell
$env:PYTHONUTF8 = '1'
$env:PYTHONIOENCODING = 'utf-8'

# 1) 一键运行全部离线工程门禁（6 项不变量守卫 + 补丁队列 + 511 program profile 等价 + 单测）
python scripts\nxeng.py check --all

# 2) 交叉编译通用 runtime 宿主 libdmhost.so 并通过 mkhap.py 打包签名 HAP（需配置 OHOS_SDK / DevEco）
cd nx2ohos\nxnative
python dm\ohos\build_ohos.py --lib --check-patches
python dm\ohos\mkhap.py --out '..\..\.tmp\hap_build'
```

---

## 工程质量与自动化体系

nx2ohos 将“可复现、可度量、低侵入”作为核心工程原则，所有 PR 均受四道机器门禁约束：

- **补丁队列守卫（`ci-ohos.yml`）**：校验 `dm/ohos/patches/`（27 个补丁）可干净应用于固定上游 SHA 并精确复现工作树，并通过官方公开 OpenHarmony SDK 交叉编译 `libdmhost.so`。
- **不变量守卫与 100% 脚本覆盖率（`unit-tests.yml`）**：`scripts/nxguards.py` 强制检验信号处理安全（`signal_safety`）、全量游戏双架构内存预演（`dual_arch_memory`）、NAPI 导出契约（`napi_contract`）、ArkTS watchdog 防护、路由/基线 Schema 及合规红线；`test_game_profile.py` 覆盖 **771 program** 运行时 profile 等价校验；工程化工具链（`nxeng` / `nxctl` / `nxreport` / `nxvision` / `shader_loop` 等 10 个脚本）维持 **100% 语句覆盖率**。
- **OHOS 工具链单测（`ohos-unit-tests.yml`）**：304+ 用例，强制 **≥ 90% 行覆盖率**。
- **端侧 + PC 闭环诊断（`DiagReport` + `nxreport`）**：端侧一键导出/分享 `.nxreport.zip` 或局域网 `POST /report` 生成短码 `D-XXXX`（亦支持自托管 [`tools/diag-relay/`](tools/diag-relay/README.md)），打包存档、崩溃现场、`host.log` 与帧级输入时间线（`input.keys` → `replay.keys`），PC 端用 `nxreport fetch D-XXXX` 拉取并用 `libdmhost.so` 反解崩溃符号与自动回归比对。

---

## 仓库地图与进阶文档

```text
nxohos/
├── nx2ohos/
│   ├── nxnative/                  # 核心移植子模块（上游 seedds/nxnative + 鸿蒙层）
│   │   └── dm/
│   │       ├── host/              # Horizon OS HLE、loader、运行时 profile
│   │       ├── gfx/               # NVN/NVN2 模拟与 Vulkan SPIR-V 重放后端
│   │       ├── compat/            # POSIX / Darwin 兼容层与信号安全崩溃处理
│   │       ├── games/<title_id>/  # 738 款 Switch 1 & Switch 2 游戏配置
│   │       └── ohos/              # 鸿蒙平台层（NAPI / Present / OHAudio / ArkTS HAP / 27 补丁）
│   ├── porter/                    # python -m porter 一键重写流水线 & nx2ohos Studio 桌面端 (gui.py)
│   └── docs/ohos/                 # 构建、设备调试、数据分发与已知问题手册
├── ohos-port/                     # M0/M1 硬件探针、C 层宿主单测与 G0.1–G1.6 验收记录
├── scripts/                       # 工程化自动化 CLI（nxeng / nxguards / nxctl / nxreport / nxissue / build_studio_exe）
└── docs/                          # GitHub Pages 站点（首页 / 使用指南 / 兼容列表 / 验证画廊 / 协作团队）
```

| 文档 | 内容说明 |
|---|---|
| [docs/STUDIO_GUIDE.md](docs/STUDIO_GUIDE.md) | **玩家向使用指南**：`nx2ohos-Studio.exe` 打包 `.nxpk` 与手机端自动发现无线导入三步手册 |
| [nx2ohos/docs/ohos/BUILDING.md](nx2ohos/docs/ohos/BUILDING.md) | Windows / DevEco / OpenHarmony SDK 从零编译指南 |
| [nx2ohos/docs/ohos/DEVICE.md](nx2ohos/docs/ohos/DEVICE.md) | 真机 hdc 连接、签名、日志与常见设备特性说明 |
| [nx2ohos/docs/ohos/GAMEDATA.md](nx2ohos/docs/ohos/GAMEDATA.md) | `.nxpk` 格式、沙箱路径与增量更新机制详解 |
| [nx2ohos/docs/ohos/CHEATS.md](nx2ohos/docs/ohos/CHEATS.md) | **金手指使用与技术指南**：Atmosphère `.txt` 热导入、数据段/代码段 ASM 修改（`mprotect(RWX)`）与安全模式排查 |
| [nx2ohos/docs/ohos/DESIGN-P4.1-SingleHostRuntimeProfile.md](nx2ohos/docs/ohos/DESIGN-P4.1-SingleHostRuntimeProfile.md) | 单宿主 + 运行时 `profile.tsv` 解耦架构设计 |
| [nx2ohos/docs/ohos/KNOWN-ISSUES.md](nx2ohos/docs/ohos/KNOWN-ISSUES.md) | 真机已知问题与崩溃签名归档 |
| [nx2ohos/docs/ohos/HANDOFF-2026-12-20-OoT-Switch2-Maleoon.md](nx2ohos/docs/ohos/HANDOFF-2026-12-20-OoT-Switch2-Maleoon.md) | Switch 2《时之笛》Maleoon 910 3D 排查、内存治理、描述符拆分与后续提速交接手册 |
| [ROADMAP.md](ROADMAP.md) & [docs/ENGINEERING_PLAN.md](docs/ENGINEERING_PLAN.md) | P0–P3 里程碑路线图与工程化总设计 |
| [docs/S2Arm对比分析.md](docs/S2Arm对比分析.md) | 同路线原生执行项目的架构对比与经验复盘 |
| [docs/team/README.md](docs/team/README.md) | 10 角色 AI 协作团队与交叉评审流程 |
| [tools/diag-relay/README.md](tools/diag-relay/README.md) | 可选 Cloudflare Worker + R2 社区诊断中继部署指南（`D-XXXX`） |

---

## 里程碑进展

| 阶段 | 核心目标 | 状态 |
|---|---|---|
| **M0 / P0** | Maleoon GPU / Vulkan / BCn / mmap / 线程槽探针；BOTW 真机跑通标题与实机画面 | ✅ 已完成 |
| **M1 / P1** | 每日上游同步、4 道 CI 门禁、虚拟手柄与设置页、崩溃归档闭环 | ✅ 已完成 |
| **P2.1–P2.2 / P4.1** | 单宿主通用 HAP（~3–5 MB）+ `.nxpk` 流式导入/局域网下载 + Obsidian Console Glass 游戏库与媒体画廊 | ✅ 已完成 |
| **生命周期 & 端侧诊断** | 异步 `prepareExit` + `restartApp` 多游戏无缝切换；`host.log` 环形 Tee、崩溃恢复卡、3 模式 `DiagHud`、`.nxreport.zip` 与 `D-XXXX` 上报闭环 | ✅ 已完成 |
| **Switch 2 (Ounce)** | 双架构内存与 TSD 槽位适配，*Fast Fusion* 真机跑通 62 fps 峰值、赛道 120s 稳态 | ✅ 已验证 |
| **Top-5 真机验证与 3D 图形攻关** | 完成 **5 款真机认证**（*时之笛 S2*、*王国之泪*、*旷野之息*、*Celeste*、*Fast Fusion*）；补齐 `DM_GAME_RENDER_COND`、Vulkan `bank 25/27`、`tex_dirty_upload`、`read_texels_storage`、`tex_init_fill` 与实体手柄接入 | ✅ 已完成（5/5） |
| **v0.8.0 桌面工作台 & 自动发现联动** | 独立免安装 `nx2ohos-Studio.exe`（Fluent Design 游戏库 + 实时打包进度 + `--nxpk-only`）、UDP `28898` 同 Wi-Fi 自动发现无线分发、双端首启 3 步新手引导与 `STUDIO_GUIDE.md` | ✅ 已发布 |
| **v0.8.3 手柄管理 & 原生金手指** | 专属「手柄管理」页（P1–P4 多手柄槽位、Nintendo/Xbox 互换、自定义改键、死区/扳机/轴反转、双摇杆实时测试台）与原生 Atmosphère Cheat VM（数据段+代码段 `mprotect(RWX)` 写入、游戏内外 `.txt` 热导入与安全模式） | ✅ 已发布 |
| **v0.8.5 大乱斗实机、OH_VideoDecoder 与上游同步** | 跑通《任天堂明星大乱斗 特别版》（16.69 GB 大包导入、`spv_strip_viewport_layer`、多池描述符重映射）、接入 HarmonyOS `OH_VideoDecoder` H.264 后端、合并上游 46 个提交（通用 `game_profile` 运行时、锁竞争短自旋）并移植 4 项 Vulkan 图形改进 | ✅ 已发布 |
| **P2.3–P2.7** | 存档导入/导出体验完善、蓝牙/USB 实体手柄与自动化回归路由覆盖（已含 BotW / TotK / Celeste / Fast Fusion） | ⏳ 进行中 |
| **P3** | 60 fps 推进、Vulkan 管线缓存持久化、超分（NDSR / FSR）、过场视频解码 | ⬜ 规划中 |

---

## 参与贡献

欢迎鸿蒙原生开发、Vulkan / 着色器图形开发、Switch HLE 研究者以及真机测试者加入：

1. **贡献真机验证数据**：使用自己的合法游戏备份跑通后，通过 `nxreport` 收集画面、帧率与日志，提 PR 补充至 `docs/gallery/`，点亮更多 **Verified** 条目。
2. **代码贡献准则**：
   - 鸿蒙特有逻辑优先落在 `dm/ohos/` 等增量文件，保持上游补丁面最小化；
   - 单游戏调校参数写入 `dm/games/<title_id>/`，不污染通用宿主；
   - 提交前请运行 `python scripts/nxeng.py check --changed --fast` 确保所有不变量与单测全绿。

---

## 合规与开源许可

- **严格零版权素材**：本仓库**不包含任何游戏镜像、解密模块、密钥（`prod.keys`）或任天堂固件**；所有敏感后缀已被 `.gitignore` 与 `nxguards.py` 合规门禁强制拦截。
- **用户自备数据**：运行或打包需用户自行合法备份个人游戏与密钥。
- **开源协议**：本仓库采用 **[MIT License](LICENSE)**。核心运行时与工具链衍生自上游 [seedds/nxnative](https://github.com/seedds/nxnative)（MIT）与 [shirai91/nx2ohos](https://github.com/shirai91/nx2ohos)（MIT）；HarmonyOS / OpenHarmony 平台移植层、探针工程与工程化工具链以同等 MIT 协议开源。
