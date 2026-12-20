# Switch 2《塞尔达传说：时之笛》HarmonyOS NEXT / Maleoon 910 实机排查、优化与交接经验文档

> **日期**：2026-12-20  
> **目标游戏**：*The Legend of Zelda: Ocarina of Time*（Switch 2 / Ounce，`0400486024DEC000`，28.1 GB）  
> **测试硬件**：HUAWEI Pura 70 Pro+（Kirin 9010 / Maleoon 910 / Vulkan 1.2.309 / HarmonyOS 7.0.0.111 / API 26）  
> **对应版本**：`v0.7.0`（上游同步至 `seedds/nxnative@bab514f13`，真机实测 HAP `2099950810` → `2099950812`）

---

## 1. 当前验证里程碑与实机数据

在 `HAP 2099950812`（通用 runtime 宿主，已合并上游最新代码并完成全套内存/描述符集架构改造）下，*Ocarina of Time*（Switch 2）已在 Pura 70 Pro+ 上达成 **3D 主世界完整出图 + 长时间零崩溃稳态运行**：

| 阶段 / 指标 | 优化前基线（3D 刚亮屏） | 当前实测（HAP `2099950812`） | 备注 |
|---|---|---|---|
| **标题页 / 开场 AV1 过场** | 崩溃 / 花屏 / 无视频 | **17–23 fps**（`47–60 ms`） | dav1d 软解 + `OHAudio` 零欠载 |
| **3D 科奇里森林画面** | 3D 过场 SPIR-V 崩 / 体积雾黑块 / 强杀 | **全 3D 光照、德库树、体积光雾、水面反射、萤火虫与字幕完整正常** | 零品红杂点、零黑块（见 [实拍图](../../../docs/gallery/oot/shot_dekutree.jpeg)） |
| **长时间稳定性 & 内存** | 启动即被 `RSS_THRESHOLD_KILLER`（`killId=4004`）查杀 | **连续运行 19 分钟（6,377+ 帧）零崩溃、零强杀** | 稳态 `VmRSS = 4.13 GB`、`native heap ≈ 192 MB`（距 ~6.2 GB 红线余量 > 2 GB） |
| **CPU 描述符集（`alloc+write`）** | `~708 ms/帧`（`+1,160` 新 bindless set/帧） | **`~77 ms/帧`**（**9× 提速**） | 拆分持久化 bindless set + 动态 SSBO |
| **GPU 帧耗（`[dprof]`）** | `489 ms`（Docked 1080p）→ `345 ms`（Handheld 810p） | **`213–225 ms`**（`DM_OPMODE=0` + `DM_RENDER_SCALE=0.5`） | 内部 3D `732×412` → 引擎内升采样上屏 |
| **3D 整帧耗时 / 帧率** | `1,250–1,480 ms`（`~0.8 fps`） | **`363–835 ms`（`~1.5–2.5 fps`）** | 剩余大头已精确定位（见第 4 节） |

---

## 2. 本轮已落地的核心架构修复与排障经验

### 2.1 鸿蒙 `MUSL-SIGCHAIN` 拦截与假崩溃消除
- **现象**：`nvn_dirty` 写保护触发的正常 `SIGSEGV` 在 HarmonyOS NEXT 上被系统 `DFX_SignalHandler` 抢先截获并记录为 `APP_CRASH`，导致频繁异常退出。
- **根因**：鸿蒙 musl 启用了信号链机制，普通 `sigaction()` 排在 `DFX_SignalHandler` 之后。
- **修复**：在 `dm/host/crash.c`（同步维护 `dm/ohos/patches/host/crash.c.patch`）中通过 `add_special_signal_handler()` 将 `dm_sigchain_fault` 注册在 `DFX_SignalHandler` 之前，命中 `nvn_dirty` 写保护页直接放行恢复。

### 2.2 鸿蒙 `RSS_THRESHOLD_KILLER`（`killId=4004`）真实口径与内存治理
- **关键实测发现**（来自设备 `fault_ohos.json`）：
  - HarmonyOS `killId=4004`（`RESOURCE_OVERLIMIT / rss_memory`）统计的是 **`anon_page_other + native heap + .so + ...`**，阈值约 **`~6.5M kB`（~6.20 GB）**；
  - **`"gpu": 0`——Vulkan `GL` 显存并不计入 `rss_memory` 查杀线**（但仍受 GPU 驱动上限 `GPU_OVER_LIMIT` 约束）。
- **导致早期秒杀的 4 个真凶及对应修复**：
  1. **`gmem_map` 预提交爆炸**：默认 `DM_VK_GMEM_EAGER_MB` 会一次性 `vkAllocateMemory()` 3,169 块池（`mat 3169 new`，虚增 ~750 MB `AnonPage`/`GL`）。在 `dm/gfx/vk/gfx_vk_core.c` 将 `DM_OHOS` 默认改为 **`DM_VK_GMEM_EAGER_MB = 0`**，依赖按需 `vk_buf_at()` + `vk_gmem_discover()`/`vk_gmem_admit_ptr()`，使 `gmem_map` 从 `3,451 ranges / 1,132 MB` 降至 **`281–283 ranges / 303–309 MB`**。
  2. **`libbishenggpucompiler` `native heap` 暴涨（1.48–1.74 GB）**：Maleoon 驱动冷编管线后不主动向内核归还 jemalloc/musl 堆页；且 `async_pipe` 原先起 2 条后台线程并发编译导致双倍峰值。
     - 修复：在 `dm/gfx/vk/gfx_vk_exec.c` 冷编（`> 50 ms`）后调用 `mallopt(M_FLUSH_THREAD_CACHE, 0); mallopt(-101, 0);`，将稳态 `native heap` 从 **`1,481 MB` 压到 `192 MB`**；
     - `prewarm_thread` 与 `async_pipe_thread` 在 `DM_OHOS` 上均限为 **1 线程**，且增加冷编预算上限（`cold_n >= 12 || cold_ms >= 3000 ms`）；
     - 在 `pipe_record_thread` 中增加 **增量持久化 `vk_pipeline_cache.bin`**（`pipe_pcache_kick()`），避免应用被杀时缓存丢失（当前真机缓存已稳定沉淀至 **8.2+ MB**）。
  3. **帧捕获环形缓冲过大**：`dm/ohos/gfx_vk_present_ohos.c` 默认 `10 fps × 20 s`（175 MB）缩减为 `5 fps × 10 s`（**43 MB**，直接省下 132 MB 匿名页）。
  4. **VRAM 池与贴图尺寸收紧**：`SCRATCH_FREE_CAP = 8`（64 MB）、`bigimg_recycle` 上限 64 MB / 32 项、`vk_image_memory` 子分配块 8 MB；`dm/gfx/vk/gfx_vk_tex.c` 将 `bc_mip_skip` 扩展至所有 `>= 512×512` 压缩 mipmap 贴图。

### 2.3 Compute SSBO `copy-back` 降载 106×（`53.1 MB → 0.5 MB/帧`）
- **根因**：Switch 2 大量 GPU-to-GPU 计算着色器（蒙皮、剔除、meshlet）输出数 MB SSBO，原逻辑一律标记 `vk_gpu_wrote` 并在每提交完成后从非缓存 `HOST_VISIBLE` 影子里回拷回 CPU 内存，既阻塞帧循环 ~300 ms，又反过来把页标脏触发 `hot` 块反复重同步。
- **修复**：在 `dm/gfx/vk/gfx_vk_exec.c` 引入 `DM_VK_CB_CS_MAX_KB`（`DM_OHOS` 默认 `256` KB），保留小 SSBO、显式 `CopyBufferToBuffer`/`CopyImageToBuffer`/`FillBuffer` 与 XFB 回拷，过滤多 MB 纯 GPU 计算输出，每提交回拷耗时压到 **`0.15–0.22 ms`**。

### 2.4 拆分持久化 Bindless 描述符集 + 动态 SSBO（`708 ms → 77 ms/帧`）
- **根因**：Live `DM_VK_PROF_SLOW=1` 抓出单帧 3D 科奇里森林中 `descriptor sets` 独占 **`+708 ms`**（单帧新建 `+1,160` 个描述符集）：
  - 每个 bindless 着色器带有 `8,192 (2D) + 8,192 (2D_ARRAY) + 1,024 (SAMPLER) = 17,408` 个描述符；
  - 每次绘制只要任意 SSBO 偏移、`RK_TEX` 或第 5 个 UBO 变动（或跨提交 `g_set_epoch++`），就会分配新 `VkDescriptorSet` 并重写全部 **17,408** 个描述符！
- **修复**（`gfx_vk.h` / `gfx_vk_core.c` / `gfx_vk_shader.c` / `gfx_vk_exec.c`）：
  1. **Per-stage 拆分 Bindless Pool Set**（`DM_VK_SPLIT_POOL=1` 默认开启，Maleoon `maxBoundDescriptorSets = 6`）：将每个着色器的 `RK_TEX_POOL`/`RK_IMG_POOL`/`RK_SAMP_POOL` 及 `seen_binding` 保持原 `binding` 编号不变，仅将 SPIR-V `OpDecorate DescriptorSet` 迁入独立集（`VS=Set 3`、`FS=Set 4`、`CS=Set 1`），恰好落入现有 5-set `vk_pipeline_layout` 框架内，零绑定冲突；
  2. **跨提交持久化缓存**：新增 `vk_alloc_persist_set` / `vk_free_persist_set`（带 `VK_DESCRIPTOR_POOL_CREATE_FREE_DESCRIPTOR_SET_BIT`）与 `stage_pool_set()` 按 `(pool_sig, g_tex_gen, g_samp_gen)` 跨提交/跨帧复用，旧集按 `vk_fence_done()` 安全延迟回收；空占位阶段复用单例 `empty_set_for()`；
  3. **动态 SSBO**（`DM_VK_DYN_SSBO=1` 默认开启）：对 `RK_SBUF` / `RK_UBO_PTR` 启用 `VK_DESCRIPTOR_TYPE_STORAGE_BUFFER_DYNAMIC`（`DP_CAP` / `dp_used` / `vk_dsl_register` 扩展至 10 槽），配合已有 `SB_ALIGN = 256` 与 `spv_sbuf_lead_offset()` 消除 SSBO 偏移变动导致的集失效。
- **实测踩坑与修复（品红杂点）**：
  - 持久化 `stage_pool_set()` 跨帧命中后不再调用 `vk_tex_()`，导致活跃 bindless 纹理的 `im->used` 停滞；原 `DM_VK_IMG_BUDGET_MB=768` + `min_age=2` 在第 30 帧一次性驱逐了 105 张活跃科奇里森林贴图，触发品红/缺失材质。
  - 修复：因 `GL` 显存不触发 `RSS_THRESHOLD_KILLER`，将 `DM_OHOS` 默认 `DM_VK_IMG_BUDGET_MB` 提至 **`1536` MB** 并将 `min_age` 调为 `30–60` 帧后，连续运行 19 分钟 **0 驱逐、0 品红杂点**。

### 2.5 Maleoon 910 着色器与渲染正确性修复
- `spv_shrink_pool_arrays()` 对不写 `FragDepth`、无 `OpKill` 的不透明 bindless 片元着色器补回 `EarlyFragmentTests`，避免 `pool_seen` SSBO 写入导致 TBDR 隐藏面消除（HSR）失效；
- `spv_sbuf_lead_offset()` 注入 bank 27 `before = (off % 256) >> 2` 字偏移适配 Maleoon `minStorageBufferOffsetAlignment=256`；
- `spv_halve_cs_local_y()` 与 `spv_fix_single_lane_cas()` 修复 Maleoon 计算工作组上限（512）与单线程 CAS 问题。

---

## 3. 详细实机性能剖析（HAP `2099950812`）

在 `DM_OPMODE=0` + `DM_RENDER_SCALE=0.5`（内部 `732×412`）+ `DM_VK_PROF_SLOW=1` 下，典型稳态 3D 帧（present `6364–6377`）耗时分布如下：

| 模块 | 耗时（每帧） | 来源与实测证据 |
|---|---|---|
| **GPU 渲染** | **`213–225 ms`** | `[dprof]`：226 events（RP 91 = `141.7 ms`，CS 135 = `78.9 ms`） |
| ├ `#1 RP 9f36b8ee91e736c6` | `37.9 ms` | `732×412` draws=15（透明/水面） |
| ├ `#2 RP 9aa7f545bb5abcae` | `34.7 ms` | `732×412` **draws=1**（全屏延迟光照） |
| ├ `#3 RP a1c546f8e6814bda` | `29.2 ms` | `732×412` draws=264（GBuffer） |
| ├ `#4 RP e2f868a2799ed178` | `12.5 ms` | `732×412` draws=6（后处理/AO/SSR） |
| └ `CS × 135` | `78.9 ms` | Top: `a5aec04a` 9.4 ms / `92247831` 8.0 ms / `9ed48d10` 7.0 ms / `510c344f` 5.7 ms / `9e6b00b0` 5.5 ms |
| **CPU 普通描述符集** | **`70–120 ms`** | `+896` new sets/帧（`alloc+write ~77 ms` + `collect ~31 ms`） |
| **隐藏黑洞：`mtl_wait` + `vk_pools_sync`** | **`~250–400 ms`** | **重大发现（见第 4.1 节）**：运行在 `vk_exec_reset()` 清零 `g_prof_ns` 之前，对 `slow replay` 完全隐身！ |
| **合计墙钟帧时** | **`363–835 ms`** | 对应 **`1.5–2.5 fps`** |

---

## 4. 下一步优化交接路线图（目标：推向 8–15+ fps）

以下 3 项瓶颈均已通过日志与源码交叉验证，接手者可直接按 P0 → P1 → P2 顺序实施：

### P0（最高收益，预计省 `250–350 ms/帧`）：解决 `vk_pools_sync()` 非缓存拷贝 + 逐提交串行等待
- **代码位置**：`nx2ohos/nxnative/dm/gfx/vk/gfx_vk_core.c`
  - **问题 1（统计盲区）**：`mtl_sub_begin()` 在调用 `vk_exec_reset()`（会清零 `g_prof_ns` 并重启 `g_prof_t0`）**之前**执行 `mtl_wait(g_fence, ~0ull)` 和 `vk_pools_sync(NULL)`，导致 `slow replay` 永远打印 `pools sync 0.0 ms`，掩盖了真实开销。
  - **问题 2（非缓存 `p->shadow` 写带宽雪崩）**：`vk_pool_ensure()`（第 452 行）分配 `p->shadow` 时传 `prefer = 0`（仅要求 `HOST_VISIBLE | HOST_COHERENT`，未优先 `HOST_CACHED`）。而每提交同步 `9.7 MB × 13–25 提交/帧 = 125–250 MB/帧`，且 `vk_gmem_discover()` 每帧也从 `p->shadow` 读数十 MB！
    - **直接改法**：① 在 `vk_pool_ensure()` 传入优先 `VK_MEMORY_PROPERTY_DEVICE_LOCAL_BIT | VK_MEMORY_PROPERTY_HOST_CACHED_BIT`（Maleoon 为 UMA 统一内存，先在 `vk_init()` 打印 `V.mem.memoryTypes` 确认同时支持 `HOST_COHERENT | HOST_CACHED` 的槽位）；② 给 `vk_pools_sync_()` 增加 `g_sync_ns` 计时并打印在 `copied pools:` 行。
  - **问题 3（`p->hot[bi]` 过度无条件整块拷）**：`vk_pools_sync_()` 中只要某 64 KB 块写过 2 次即标为 `hot >= 2`，随后 64 次提交无论字节是否变化都整块 `memcpy`，把原本 ~2 MB/帧的写入放大成 125–250 MB/帧。可改为 4 KB 子页脏检测或跳过无 CPU 写入的纯计算/后处理提交。
  - **问题 4（`mtl_wait(g_fence)` 强串行化）**：当前每提交开始无条件等上一个提交彻底完成，CPU/GPU 零重叠；若上一提交无 `s->ngw > 0` 且仅对需要更新的动态缓冲双缓冲/ring 化，可释放 CPU/GPU 并行度。

### P1（预计省 `60–90 ms/帧`）：消除 `vk_gmem_discover()` 重复扫描与剩余 `+896` 普通集
- **代码位置**：`nx2ohos/nxnative/dm/gfx/vk/gfx_vk_exec.c`
  1. `vk_gmem_discover()` 在每次 `stage_set()` 未命中时对所有 SSBO 扫描 `4 KB shadow（非缓存！）+ 4 KB guest RAM`，是 `collect +31 ms/帧` 的主因。应缓存已扫描的 `(addr, size)` 或直接跳过已存在的非虚拟池 `p->shadow` 读取。
  2. 用 `DM_VK_MEMO_PROF=1` 检查剩余 `+896` 个普通集/帧的来源（Maleoon `maxDescriptorSetUniformBuffersDynamic = 8` → 每阶段上限 4；排查是否因第 5+ 个 UBO、`RK_SBUF_UBO` 或每 draw `RK_TEX` 导致 `set_memo` 频繁 miss，以及跨提交 `g_set_epoch++` 反复重建相同普通集）。

### P2（预计把 GPU `213 ms` 压向 `< 100 ms`）：Maleoon 910 GPU 侧优化
- **`pool_seen` 稳态零开销**：`#2 RP 9aa7f545bb5abcae` 单 draw 耗时 `34.7 ms`（810p 下 `85.4 ms`），检查其是否注入了 `pool_seen` 写入；可在场景纹理发现稳定后支持关闭 `pool_seen` 写入（或做无 `seen` 变体）。
- **动态分辨率**：`dm/games/0400486024DEC000/patches.py` 已内置 `DM_DYNAMIC_RESOLUTION=1` + `DM_FPS_TARGET=30` 与 `DM_RENDER_SCALE`，后续可结合 P0/P1 落地后实测 `DM_RENDER_SCALE=0.5~0.67` 与 DRS 组合表现，并推进开场德库树独白结束进入林克可操作状态后的手柄/视角交互实测。

---

## 5. 真机调试速查与已知工程坑

```powershell
$hdc = 'D:\dev-echo\open-sdk\20\toolchains\hdc.exe'
$t   = '192.168.2.158:59681'   # 以当前 hdc list targets 为准

# 保持亮屏（防锁屏触发前后台切换）
& $hdc -t $t shell 'power-shell wakeup; power-shell timeout -o 600000'

# 推荐 OoT 掌机模式 + 0.5 渲染缩放 env.txt
# /data/app/el2/100/base/dev.eden_emu.ohos/haps/entry/files/games/0400486024DEC000/env.txt
# DM_LANG=en-US
# DM_FS=1
# DM_OPMODE=0
# DM_RENDER_SCALE=0.5

# 运行时热开关（ctl.txt 必须带 env 前缀！）
# env DM_VK_PROF_SLOW=1
# env DM_VK_PROF_MS=20
```

**必须牢记的 5 条坑**：
1. **禁止对 `mkhap.py` 使用 `2>&1`**（PowerShell 5.1 会把 stderr 警告当报错或截断输出），且必须设置 `$env:DM_VERSION_CODE` 严格大于设备当前版本。
2. **`hdc shell` 中慎用含 `|` 的引号表达式**（如 `grep -E "A|B"` 在 PowerShell → hdc 转发中易被拆成远端管道并挂死），优先 `hdc file recv` 拉到本地再用 `Select-String`。
3. **`ctl.txt` 修改环境变量必须写 `env KEY=VAL`**，直接写 `KEY=VAL` 会被解析为未知按键名。
4. **严禁向 `upstream`（`seedds/nxnative.git`）执行 `git push`**，只允许从 `upstream` `fetch + merge`，推送仅面向 `origin`。
5. 修改上游共享文件后务必执行 `python dm\tools\export_ohos_patches.py` 并通过 `python -u scripts\nxeng.py check --all --build`。
