# 真机验证报告：FINAL FANTASY TACTICS - The Ivalice Chronicles（HarmonyOS NEXT / Maleoon 935）

- **日期**：2026-12-30（2027-01-01 更新）
- **版本**：本地构建（v0.8.9 基线 + 修复，代码见 hashiqi12138/nxnative#3；实证 HAP：dmhost-089-zdiag15-stampfix-signed.hap）
- **游戏**：FINAL FANTASY TACTICS - The Ivalice Chronicles（010038B015560000，Update 1.5.1 / v524288，build ACE351A145C07A51）
- **测试设备**：HUAWEI Mate 80 Pro（Maleoon 935，Vulkan 1.3，驱动 0x4fbccf1f）
- **验证结论**：**可玩（Playable），接近完美（非 Verified）** — 标题、菜单、世界地图、战斗均 60 fps；重负载战斗 50 fps 以上；标题不再黑帧；世界地图首次进入 37 ms 读完 9.83 MB 图集且画面干净；横屏自动旋转；已加入系统语言设置与游戏库最近启动排序。

---

## 0. 2027-01-01 更新摘要

- 修复 **标题画面每 3 帧黑 1 帧**（根因：池 materialize 的 dirty stamp 竞态；12/12 次冷启动干净，修复前约 50% 会话坏）。
- 修复 **世界地图首次加载花屏 / 超长加载**：hle_fs 短读 bounce buffer；9.83 MB 图集读取从 28.69 s（3,273,834 次 pread）降到 37 ms，首传 profile 512/640 valid。
- 定位并修复 **v0.8.9 原版进游戏黑屏**（OHOS 缺失实现：mtl_reg_image、mtl_tex_write_subregion、mtl_tex_storage_cpu_written 等，见 §2.1）。
- 性能优化移植后：标题/普通战斗 60 fps，重负载战斗 50 fps 以上。
- 前端新增：**系统语言**（SysLang，写入各游戏 env.txt 的 DM_LANG）与 **游戏库最近启动优先排序**（last-launch）。

---

## 1. 现状与优势

| 项 | 实测数据 / 说明 |
|---|---|
| 执行方式 | 原生 ARM64 重写执行 |
| 标题画面 | 60 fps（截图 56–61 FPS / 16.9–18.4 ms），无黑帧 |
| 世界地图 | 60 fps（截图 60 FPS / 17 ms）；首次进入读取 9.83 MB 图集 37 ms，atlas bc7: 640 units 中 512 valid、0 empty，画面干净 |
| 普通战斗 / 重负载战斗 | 60 fps / 50 fps 以上（截图 60 FPS / 17.1 ms） |
| 行动菜单 / 移动场景 | 约 45 fps / 约 55 fps |
| 屏幕旋转 | HAP manifest 使用 auto_rotation_landscape：横屏下跟随传感器在左右横屏间自动旋转（hashiqi12138/nxnative#2） |
| 系统语言 / 游戏库排序 | 设置页可选系统语言并实时写入每个游戏 env.txt；游戏库按最近启动优先（上次启动的游戏最左并默认聚焦） |
| 解码依赖 | 无宿主解码器：.tex、CRI Mana USM 电影、ADX 音频均由游戏自身 guest 代码执行 |

## 2. 本次修复与根因

### 2.1 v0.8.9 原版进游戏黑屏（已修复）

官方 v0.8.9（hashiqi12138/nxnative main 79fc61bd）在 Mate 80 上进游戏即黑屏；源码对比（官方树 vs 本次构建）定位到 OHOS 后端缺失实现：

1. **dm/ohos/gfx_mtl_compat_ohos.c:182 的 mtl_reg_image 是空实现**（(void)id; (void)t; (void)v;），本构建改为 mtl_reg_tex(id, t, v)。FFT 的整屏 UI 合成通过 nvnTexturePoolRegisterImage 注册的图像句柄 + attachment-less pass 的 storage image 写窗口纹理；空桩导致 image id 不在 vk_tex_by_id 表、storage-image slot 绑到 dummy view、OpImageWrite 落空 → 窗口纹理保持全黑。
2. **dm/gfx/vk/gfx_common.c:43,47 的 mtl_tex_write_subregion / mtl_tex_storage_cpu_written 为非 weak 空桩**，官方 gfx_vk_tex.c 无真实定义；本构建改为 weak 桩并在 gfx_vk_tex.c 提供真实实现（strided 子区域写纹理；CPU 写纹理时清 GPU-written 所有权）。

修复后游戏正常出画面；全部改动见 hashiqi12138/nxnative#3。

### 2.2 标题画面每 3 帧黑 1 帧（已修复）

- **现象**：标题稳定后每 3 个 present 中固定 1 个 mean≈1.4 的暗帧（33.3%），整局持续。
- **证据**：VDUMP 显示坏 slot 的 vbuf（0xdb4efe00/dbaefe00/dc0efe00 随会话变）与 ibuf 的 GPU 读回是旧值（如 ffffffff → ff000000、索引序列错位），guest 内存为正确值；DM_VK_PAGE_LOG 显示真正坏页每次 sync 都 "not written since ... not looked at"（从未标脏），正常槽每 3 次 sync 会被 copied 2 次。
- **根因**：vk_pool_ensure() 在 nvn_dirty_protect() + 64 MB memcpy 之后才设置 p->stamp0 = p->stamp = nvn_dirty_now()；materialize 窗口内 guest 写入触发缺页产生的 generation 被随后的 stamp 覆盖；此后页面已是可写状态不再缺页，永远被判 clean 并保持 GPU 旧内容。
- **修复**：在 protect 之前取 st0 = nvn_dirty_now()，materialize 完成后 p->stamp0 = p->stamp = st0。
- **验证**：DM_VK_HOT/HOT_CMP/STAGED_SYNC 运行期切换均无效、从启动起关 HOT 仍 2/4 坏局（已排除这些路径）；修复后 12/12 次全新启动标题 0 dark/90 presents、VDUMP differing ranges = 0。

### 2.3 世界地图首次加载花屏与加载时间波动（已修复）

- **根因**：OHOS 内核 pread 遇 dirty tracker 只读页返回短读（r=1）而非 EFAULT，旧循环反复重试 dm_guest_write_prepare；v0.8.8 日志记录 9.83 MB 图集读取 3,273,834 次 pread / 28.69 s（另一处 5,764,202 次 / 51.6 s），worker 100% CPU。此前还观察到首绘时 memcpy 只完成 86–290/640 unit 导致花屏。
- **修复**：hle_fs.c read_at 短读后余量走 1 MB bounce buffer（dm_guest_write_prepare + memcpy）。
- **验证**：v0.8.9 日志 ft_add ser=11612 3840x2288 fmt=0x4d size=9830400 → 37 ms 后 read_at big buf units: 640 valid=512 first_bad=512 → atlas bc7: 512 valid, 128 partial, 0 empty; first non-valid 512（干净 profile，无占位/超时）；实测世界地图画面干净（截图见 §3）。

### 2.4 性能（r8fix 移植）

- 移植 r8fix 系列：BC 增量解码、deswizzle 优化、大图集 noprot/watch、staged pool sync、提交合并、CB_DRAWS 分设备默认（Mate 60 910=32 / Mate 80 935=128）等。
- 结果：标题/普通战斗 60 fps，重负载战斗 50 fps 以上。

### 2.5 系统语言与游戏库排序（前端）

- **系统语言**（SysLang.ets）：设置页可选系统语言，选择后立即写入所有已安装游戏 env.txt 的 DM_LANG；首次启动/导入/启动路径也会应用当前设置。
- **游戏库排序**（GameLibrary/LibraryPage/Index）：以 <root>/.last-launch 记录启动时间，列表按最近启动优先排序，左起第一张卡为上次启动的游戏并在进入时默认聚焦。

---

## 3. 真机截图（docs/gallery/fft/）

![标题版本选择：56 FPS / 18.4 ms](../../../docs/gallery/fft/shot_title_select.jpg)
*图 1：标题版本选择（增强版/经典版），56 FPS / 18.4 ms。*

![标题菜单：61 FPS / 16.9 ms](../../../docs/gallery/fft/shot_title_menu.jpg)
*图 2：标题菜单（新游戏/继续/读取游戏/返回游戏选择），61 FPS / 16.9 ms，无黑帧。*

![世界地图：60 FPS / 17 ms，画面干净](../../../docs/gallery/fft/shot_worldmap.jpg)
*图 3：世界地图，60 FPS / 17 ms；首次进入读取 9.83 MB 图集 37 ms，画面无花屏。*

![战斗：60 FPS / 17.1 ms](../../../docs/gallery/fft/shot_battle_60fps.jpg)
*图 4：战斗画面，60 FPS / 17.1 ms；重负载战斗 50 fps 以上。*

---

## 4. 已知限制与待跟进

- 本地构建 gfx_vk_present_ohos.c 沿用 v0.8.8 的 blit present 路径（保留 DM_VK_SHOT_STAT 诊断）；v0.8.9 新增的 present shader 路径未参与本次 FFT 验证，合并时可按需保留。
- DM_VK_POOL_CACHED 默认改为非 cached 是排查标题黑帧时的临时改动（最终根因是 stamp 竞态），建议 A/B 后决定是否恢复官方默认。
- 诊断相关代码（VDUMP/fdiff、shotstat、PAGE_LOG、r4 bigtex、dirty site 归因、read_at 计时等）均为 env 开关、默认关闭，后续可拆分为独立补丁。
- Mate 60（Maleoon 910）复测与 1.5.1 MATCH_STUBS 复核仍待维护者确认；重负载战斗 50 fps 以上为本机实测口径，长时间稳定性/发热未做专项统计。

## 5. 参考

- 代码 PR：hashiqi12138/nxnative#3
- 上一版（2026-12-30）报告内容可在 git 历史中查看。
