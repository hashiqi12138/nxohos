# 真机验证报告：任天堂明星大乱斗 特别版（HarmonyOS NEXT / Maleoon 910）

- **日期**：2026-12-26
- **版本**：`v0.8.5`
- **游戏**：Super Smash Bros. Ultimate（`01006A800016E000`，Update `9.0.2` / `v1310720` + 76 DLC）
- **测试设备**：HUAWEI Pura 70 Pro+（Kirin 9010 / Maleoon 910 GPU / HarmonyOS 7.0.0.111 / API 26）
- **验证结论**：**Verified（真机实机对战跑通）** — 16.69 GB 大包断点续传/tar 解析导入成功，完整跑通开场动画 → 主菜单 → 角色选择 → `DONKEY KONG Vs. PIKACHU` 实机对战（27–34 fps），无黑屏、无贴图缺失、无崩溃。

---

## 1. 打包与运行概况

| 项 | 实测数据 |
|---|---|
| **数据包产物** | `SuperSmashBrosUltimate.nxpk`（`16.69 GB`，统一输出至 `H:\packed\`） |
| **可执行模块** | `main`、`subsdk0`、`subsdk1`、`subsdk2`、`sdk`（64 位 ARM64，95 个重写模块） |
| **着色器翻译** | `32,107` 阶段全量翻译为 SPIR-V |
| **共享字体** | 生成无 hint `standard.ttf`（`2,024,276` 字节，修复 `HarmonyOS_Sans.ttf` 缺 `U+25A1` 导致的启动空指针崩溃） |

---

## 2. 本次联合修复项

1. **超大 `.nxpk`（> 8 GiB）导入与失败保护**：[PackImport.ets](../../nx2ohos/nxnative/dm/ohos/hap/entry/src/main/ets/pages/PackImport.ets) 支持 GNU base-256 tar 尺寸解析；[RemoteDownloads.ets](../../nx2ohos/nxnative/dm/ohos/hap/entry/src/main/ets/components/RemoteDownloads.ets) 在导入失败时保留已校验的本地缓存包以支持直接重试。
2. **Maleoon 910 视口/图层导出剥离**：在 [gfx_vk_shader.c](../../nx2ohos/nxnative/dm/gfx/vk/gfx_vk_shader.c) 新增 `spv_strip_viewport_layer`，对不支持 `shaderOutputViewportIndex` 的 GPU 自动剥离输出装饰，解决游戏启动后全黑屏问题。
3. **多描述符池槽位重映射**：在 [gfx_vk_exec.c](../../nx2ohos/nxnative/dm/gfx/vk/gfx_vk_exec.c) 实现 `OP_SET_TEX_POOL` / `OP_SET_SAMP_POOL` 绑定句柄基址重映射，修复 UI 与战斗角色贴图缺失。
4. **HarmonyOS H.264 视频解码后端**：在 [movie_avc_ohos.c](../../nx2ohos/nxnative/dm/ohos/movie_avc_ohos.c) 基于 `OH_VideoDecoder`（AVCodecKit buffer 模式）实现完整 H.264 解码与 EOS 排空，并在 [game_profile.c](../../nx2ohos/nxnative/dm/host/game_profile.c) 补充旧版 `profile.tsv` 向后兼容解析。

---

## 3. 实机帧率读数

| 场景 | 实测帧率 / 帧时 | 备注 |
|---|---|---|
| **开场动画** | **`44 fps`**（峰值 `60 fps / 17.3 ms`） | `92,807` 色彩、平均亮度 `130.7`，零 `[RED]` 报错 |
| **主菜单与选人** | `33–40 fps`（峰值 `59 fps`） | UI 贴图、字体与音频完整 |
| **对战实机（DK vs 皮卡丘）** | `27–34 fps` | 3D 场景、人物模型与技能特效完整渲染 |

---

## 4. 实拍留证

- 开场动画实拍（44 fps）：[shot_movie.jpeg](../../../docs/gallery/ssbu/shot_movie.jpeg)
- 同步复测《塞尔达传说：旷野之息》初始台地（`v0.8.5`）：[shot_plateau_v085.jpeg](../../../docs/gallery/botw/shot_plateau_v085.jpeg)
