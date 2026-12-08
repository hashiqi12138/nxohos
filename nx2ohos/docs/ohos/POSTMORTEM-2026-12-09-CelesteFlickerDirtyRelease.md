# 复盘：Celeste 第一章高频闪烁 / 黑屏根因定位与修复（`nvn_dirty_release` 绕过脏页状态机）

- **日期**：2026-12-08 ~ 2026-12-09
- **影响游戏 / 场景**：Celeste（`01002B30028F6000`）第一章玩法（以及所有使用拷贝池并触发 `vk_tex_sweep` / `img_drop` 释放纹理的 OHOS 游戏）
- **测试设备**：HUAWEI Pura 70 Pro+（`HBN-AL80`，HarmonyOS NEXT，Maleoon 910 Vulkan 1.2）
- **核心修复**：`nx2ohos/nxnative/dm/ohos/gfx_mtl_compat_ohos.c`（零上游补丁改动）
- **自动化回归与门禁**：`scripts/repros/01002B30028F6000-celeste-gameplay.nxreport.zip`、`scripts/nxreport.py`、`scripts/tests/test_nxreport.py`

---

## 1. 遇到的问题

### 1.1 真机渲染现象
- 标题界面、3D 选关山体、明信片以及第一章开头约 90 帧均正常渲染（0% 闪烁）。
- 玛德琳跳到第一章中台、左侧路灯滚出画面后，屏幕突然出现高频闪烁与严重画面错乱：
  - `ring` 捕获序列由连续 `R` 骤变为 `BBRRBBRRBBBFBBBFBBBFBBRRBBBRRBBBRR`（200 帧中 30–75 帧黑屏、2–24 帧闪帧）；
  - 现场 8 连拍 `snapshot_display` 中高达 `7/8` 为纯黑帧；
  - 非黑帧中频繁出现前景地形丢失、整张 `4096×4096` 精灵图集以 `UV 0..1` 贴在 `(0,0)`、以及最终后处理画面倒置、偏移且亮度衰减约 12 倍（RGB `0..17`）等错乱现象。

### 1.2 工具链与上报链路盲区
1. **自动化复现门禁缺失**：`scripts/nxreport.py` 的 `cmd_repro` 原先仅校验最终单帧截图和 FPS，未将捕获到的 `ring` / `timeline` 中的黑帧与闪帧纳入失败判定，导致高频闪烁时 `repro` 仍返回退出码 `0`，必须人工肉眼指出。
2. **诊断上报链路缺陷**（同步修复）：
   - `EntryAbility.ets` 的 `downloadFile` 未处理 HTTP 200 但 0 字节响应体；
   - `DiagReport.ets` 在 `dumpFrames` 尚未写完 `frames/frames.json` 前即调用 `zlib.compressFile()` 产生竞态；
   - `ReportSheet.ets` 重开弹窗时未清空 `lastZipPath`，且默认未勾选 `includeFrames`。

---

## 2. 定位过程与所用方法

### 2.1 固化可复现现场
- 将真机诊断上报包 `D-6SR8` 固化为长期自动化回归包 `scripts/repros/01002B30028F6000-celeste-gameplay.nxreport.zip`（含 `ingame/save.nxsave` 与帧级输入录像 `ingame/input.keys` `f321..f2681`），每次回归自动恢复存档并精确回放操作。

### 2.2 逐 Pass 抓图与状态追踪
- 使用 `DM_VK_PASSDUMP=1`、`DM_VK_TRACE_PASS=10/27`、`DM_VK_UBO_LOG=4300f337c29f2945#150` 抓取闪烁帧的各通道输出与 CPU 侧录制状态：
  - `pass_11.ppm`（`pass 10`，`320×180`，绘制 1021 个前景瓦片 quad）画出了整张 `4096×4096` 精灵图集；
  - `pass_30.ppm`（`pass 27`，`1280×720` ColorGrade）将前序渲染结果倒置、偏移并变暗约 12 倍；
  - 但在连续 10 帧（`present 7839..7848`）的 `DM_VK_UBO_LOG` 中，CPU 侧的 UBO 矩阵、管线、索引缓冲区哈希与顶点数据**全部合法且一致**。
- 结论：CPU 录制的数据是正确的，问题出在 **GPU 实际读到了过时或错位的缓冲区数据**。

### 2.3 系统性排除法
通过 `ctl.txt` 实时开关与临时构建依次排除以下假设（均仍稳定复现 `BBRR...` 高频闪烁）：
- `present_thread` 与 `im` 异步竞态（加 4 槽 GPU `snap_capture`）；
- 客体 CPU 与 GPU 跨提交竞态（`DM_NVN_PRESENT_FINISH=1` 及每次 `nvnQueueSubmitCommands` 后强制 `nvn_queue_finish()`）；
- `gfx_vk_exec.c` 全套缓存/拆分/合批优化（`LANDCUT` / `NOSHC` / `NOSETC` / `NODRVC` / `NOSETMEMO` / `NOKEEP` / `NOBC` / `NOCD` / `CB_DRAWS=0` / `SUBMIT_SPLIT=0` / `BATCHW=0` / `RT_DUP=0` / `RT_ALIAS=0`）；
- Timeline Semaphore vs VkFence（`DM_VK_X_FENCES=1`）、`POLLWAIT`、`UBWC=0`、`ZEROCOPY=1`、`VkRenderPass2` 外部子通道依赖、`vkFlushMappedMemoryRanges` + `HOST_WRITE` 屏障。

### 2.4 原地热切换 A/B 矩阵（关键转折点）
将 3 个诊断开关集成到同一构建中（默认关闭，60 fps 跑进闪烁现场），**不重启游戏**，直接通过 `ctl.txt` 原地逐个切换并执行 8 连拍 `snapshot_display` 采样中心区域平均亮度：

| 测试项 | 8 连拍黑帧数 | 中心区域平均亮度 |
|---|---|---|
| `0. baseline`（全关） | `7/8` | `[0.2, 0.2, 0.2, 44.6, 0.2, 0.1, 0.2, 0.1]` |
| `1. DM_VK_X_FULLSYNC=1`（绕过 `nvn_dirty`） | **`0/8`** | **`[42.7, 42.7, 42.6, 42.6, 42.5, 42.5, 42.4, 42.3]`** |
| `2. DM_VK_X_UBO_SCRATCH=1`（关回 `FULLSYNC`） | `4/8` | `[42.3, 0.1, 42.3, 42.3, 0.1, 0.1, 42.3, 0.1]` |
| `3. DM_VK_X_VBIB_SCRATCH=1` | `2/8` | `[7.2, 18.9, 0.1, 43.4, 39.3, 27.7, 39.2, 0.1]` |
| `4. ALL THREE=1`（再开 `FULLSYNC`） | **`0/8`** | **`[40.4, 40.3, 40.3, 40.4, 40.4, 40.4, 40.4, 40.4]`** |

5 秒级对照 100% 证明：**根因就是 `nvn_dirty` 在拷贝池同步路径 `vk_pools_sync_()` 中漏检了脏页**。

### 2.5 `nvn_dirty_describe` X 光探针与全局 `mprotect` 审计
1. 在 `vk_pools_sync_()` 中增加 `DM_VK_X_CHECK_DIRTY=1`：对 `nvn_dirty_since_span()` 判定为“未修改”但 `memcmp(p->shadow, lo, n) != 0` 的 64 KB 块，调用 `nvn_dirty_describe()` 打印脏页状态与内核 VMA 权限，立即抓到铁证：
   ```text
   [DIRTY-MISS] pool=0x5f6baba000+0x400000 off=0xdb2d0  addr=0x5f6bb952d0 stamp0=214529 stamp=214559 st=214593 | slot 87 pool 0x5f6baba000 (kept) prot gen 107550 born 2188; kernel: rw
   [DIRTY-MISS] pool=0x5f6baba000+0x400000 off=0x180000 addr=0x5f6bc3a000 stamp0=214529 stamp=214559 st=214593 | slot 87 pool 0x5f6baba000 (kept) prot gen 0      born 2188; kernel: rw
   ```
   ——`nvn_dirty` 认为这些页处于只读态（`PG_PROT`），甚至 `gen == 0` 从未触发过缺页，但内核实际权限已经是 `rw`！
2. 给 `nvn_dirty.c` 的 `mp()` 加上 `mprotect()` 返回值与 `errno` 监控，确认所有 `mprotect()` 均返回 `0`（排除 `ENOMEM` / VMA 上限失败）。
3. 全局检索 `dm/` 下全部 `mprotect(..., PROT_READ | PROT_WRITE)` 调用点，直接命中 OHOS 独占文件 `dm/ohos/gfx_mtl_compat_ohos.c:233`：
   ```c
   void nvn_dirty_release(const void *addr, size_t len) {
       if (!len) return;
       uintptr_t a = (uintptr_t)addr, p = a & ~(uintptr_t)4095, e = (a + len + 4095) & ~(uintptr_t)4095;
       mprotect((void *)p, e - p, PROT_READ | PROT_WRITE);
   }
   ```
4. **完整因果链闭合**：
   - `vk_tex_sweep()`（每 300 帧运行）或 `img_drop()` 在释放闲置/淘汰纹理时调用 `nvn_dirty_release()`；
   - OHOS 桩函数直接裸调 `mprotect(RW)`，绕过 `nvn_dirty` 状态机把内核 VMA 改回 `rw`，却把 `r->state[i]` 留在 `PG_PROT`、`r->gen[i]` 冻结不变；
   - 当同一 4 MB 拷贝池（`0x5f6baba000`）复用于动态 VB/IB/UBO 时，后续 CPU 写入不再触发写保护缺页中断，`vk_pools_sync_()` 永久跳过同步，GPU 反复读到过期/错位数据，画面剧烈闪烁。

---

## 3. 修复方案

### 3.1 核心修复（OHOS 独占文件，零上游补丁改动）
在 `nx2ohos/nxnative/dm/ohos/gfx_mtl_compat_ohos.c` 中，将 `nvn_dirty_release()` 改为调用 `dm_guest_write_prepare((void *)addr, len)`：

```c
extern void dm_guest_write_prepare(void *addr, size_t len);
void nvn_dirty_release(const void *addr, size_t len) {
    if (!len) return;
    dm_guest_write_prepare((void *)addr, len);
}
```

- `dm_guest_write_prepare()` 会调用 `nvn_dirty.c` 的 `prep_write()`，原子执行 `PG_PROT -> PG_BUSY -> mprotect(RW) -> stamp_page -> PG_NONE`；
- 内核 VMA 权限与 `nvn_dirty` 页状态不变量保持 100% 一致；
- 因为推进了 `gen`，下一次 `vk_pools_sync_()` 会识别该块为脏、同步到 `p->shadow` 并重新设回 `PROT_READ`。

### 3.2 自动化回归与闪烁门禁
- 固化回归包：`scripts/repros/01002B30028F6000-celeste-gameplay.nxreport.zip`。
- 在 `scripts/nxreport.py` 新增 `frame_flicker_issues(analysis)` 并接入 `cmd_repro`：
  - `ring`（高频 200 帧玩法环）：任意 `flash` 帧、正常画面（`rich`）后任意 `black` 帧、或全黑捕获，均判失败（`EXIT_FAIL`）；
  - `timeline`（长时 1 Hz 采样）：`rich` 后出现 `>= 2` 帧 `black`、`>= 3` 帧 `flash`（允许单次正常过场渐黑/白闪）、或全黑捕获，均判失败；
  - 失败时写入 `repro.json["flicker_issues"]` 并打印具体统计。
- 在 `scripts/tests/test_nxreport.py` 新增单测覆盖上述规则与 `cmd_repro` 失败分支。

---

## 4. 验证与测试结果

### 4.1 真机回归（`DM_VERSION_CODE=2099950035`）
- **两轮 70 秒完整 `nxreport.py repro`**：
  ```powershell
  python -u scripts\nxreport.py repro scripts\repros\01002B30028F6000-celeste-gameplay.nxreport.zip --no-rebase --seconds 70
  ```
  - 两轮均完整跑过第一章中台跳跃点（`report.jpeg` 确认玛德琳位于中台且左侧路灯已滚出画面）；
  - 两轮 `ring` 均为 `ring 200 frame(s): rich 198, static 2`（**0 黑帧、0 闪帧**；修复前为 52–75 黑帧 + 7–24 闪帧）。
- **原闪烁现场 8 连拍 `snapshot_display`**：
  - 中心亮度 `[42.7, 42.7, 42.7, 42.8, 42.8, 42.8, 42.8, 42.8]`，**0/8 黑帧**（修复前 `7/8` 黑帧）。
- **门禁正/负对照**：
  - 修复后 `2099950035` 抓帧：`frame_flicker_issues` 返回 `[]`；
  - 修复前 `2099950033` 抓帧：`frame_flicker_issues` 返回 `['ring: 24 flash frame(s)', 'ring: 52 black frame(s) after rich scene', 'timeline: 4 flash frame(s)', 'timeline: 7 black frame(s) after rich scene']`。

### 4.2 离线门禁
- `python -m pytest scripts\tests\test_nxreport.py -q`：`88 passed`
- `python scripts\nxguards.py`：`6/6 passed, 0 failed`
- `python dm\tools\test_ohos_patches.py`：`27 patches checked, 0 failures`

---

## 5. 经验与工程启示

1. **警惕“降速导致的假修复”陷阱**：排查期间使用固定 `--seconds 60` 时，几个拖慢帧率的诊断构建恰好在跳跃触发点前 1–2 秒结束采样，表面呈现“0 闪烁”，核对 `report.jpeg` 与 `ring` 过渡位置才发现并未走到触发场景。**任何真机验证都必须核对画面确实越过了触发点，不能只看统计数字。**
2. **优先做原地热切换 A/B，而不是反复重编重跑启动**：进入稳定复现点后通过 `ctl.txt` 实时切换开关，20 秒内即可在同场景、同帧下完成多组严格控制变量实验，避免加载时长漂移带来的误判。
3. **严禁绕过 `nvn_dirty` 状态机直接调用裸 `mprotect` / `mmap`**：对任何可能落入内存池的地址恢复写权限时，必须经由 `dm_guest_write_prepare` 或 `nvn_dirty` 接口；一旦破坏“状态机 `PG_PROT` ⇔ 内核 `PROT_READ`”不变量，故障会延迟到数百帧后的纹理回收才爆发，且表现为看似无关的图形/驱动错乱。
4. **先补门禁，再修缺陷**：将人工发现的闪烁问题固化为可复现的 `.nxreport.zip` 与 `frame_flicker_issues` 自动化门禁后，定位验证闭环完全客观量化，也能长期守卫后续改动不回退。
