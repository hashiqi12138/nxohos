# 真机验证报告：超级马力欧兄弟 惊奇（HarmonyOS NEXT / Maleoon 910）

- **日期**：2026-12-25
- **版本**：`v0.8.2`
- **游戏**：Super Mario Bros. Wonder（`010015100B514000`，Base v0 / 1.0.0，从注册配置 `v327680` 派生打包）
- **测试设备**：HUAWEI Pura 70 Pro+（Kirin 9010 / Maleoon 910 GPU / HarmonyOS 7.0.0.111 / API 26）
- **验证结论**：**Verified（实机一次跑通）** — 零源码补丁改动一次打包、局域网下载解包并启动跑通标题 → 存档/角色选择 → Flower Kingdom 开场可玩关卡，画面、按键图标字体与音频全部正常，零崩溃。

---

## 1. 打包与运行概况

| 项 | 实测数据 |
|---|---|
| **数据包产物** | `SMBWMobile.nxpk`（`4.04 GB`，全流程打包耗时 `4m24s`） |
| **可执行模块** | `main`、`sdk`（64 位 ARM64，1 program / 2 modules） |
| **着色器翻译** | `12,811 / 12,811` SPIR-V（`500 MB`，100% 翻译） |
| **RomFS 文件数** | `19,012` 文件（含 `nintendo_ext.ttf` 按键图标字体与游戏封面 `icon.jpg`） |
| **内存与显存** | `vk_mem: pool 23 MB, img_alloc 128 MB, scratch 48 MB, df_pending 0 MB`，0 纹理驱逐，`copied pools 0.58 MB/submission` |
| **音频** | `audren` 48 kHz / 240 samples（`render time mean 0.95 ms / max 3.74 ms`），稳态 `0 underruns` |

---

## 2. 实机帧率读数（1920×1080 主机模式）

| 场景 | 实测帧率 / 帧时 | 备注 |
|---|---|---|
| **标题界面** | `20–22 fps`（`p50 53.09 ms`，`GPU p50 25.68 ms`） | 3D 角色动画、`L` + `R` 按键图标与文字清晰完整 |
| **存档与角色选择** | `19–22 fps`（`52–56 ms`） | 模糊背景、文字与光标响应正常 |
| **加载 / 场景过渡** | 峰值 **`58–60 fps`**（`17.3–17.8 ms`） | 无卡死 |
| **Flower Kingdom 开场关卡** | `8–9 fps`（`132–148 ms`） | 蓝奇诺比奥、闲聊花花、瀑布、前景景深虚化花丛、远处城堡与对话框精准渲染；可在设置切「掌机 720p」提帧 |

---

## 3. 实拍留证

- Flower Kingdom 开场实机关卡：[shot_ingame.jpeg](../../../docs/gallery/smbw/shot_ingame.jpeg)
- 标题界面（20 fps · 按键图标字体正常）：[shot_title.jpeg](../../../docs/gallery/smbw/shot_title.jpeg)
