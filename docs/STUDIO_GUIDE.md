# nx2ohos 使用指南（PC 桌面工作台 & 鸿蒙端自动发现）

本指南面向普通用户，介绍如何在 **3 分钟内**完成鸿蒙端安装、PC 端游戏打包（`.nxpk`）以及同局域网自动发现无线导入。

---

## 整体流程一览

```text
[1] 鸿蒙设备安装通用 HAP (仅 3–5 MB，装一次即可)
          │
          ▼
[2] 电脑双击打开 nx2ohos-Studio.exe（免装环境，启动即自动开启无线分发）
    - 已有 .nxpk：在「无线分发」点击「+ 添加游戏」或「指定单个游戏」
    - 原始 NSP/XCI：在「一键打包」拖入游戏目录 + 选择 prod.keys → 一键生成 .nxpk
          │
          ▼  (同一 Wi-Fi · UDP 28898 自动发现 · HTTP 28899 断点续传)
[3] 手机打开 nx2ohos → 切换到顶部「下载库」
    - 自动发现电脑主机，无需手动输入 IP，点击下载即可导入开玩
```

---

## 第一步：在鸿蒙设备安装通用宿主 HAP

1. 前往 [GitHub Releases](https://github.com/hashiqi12138/nxohos/releases) 下载最新已签名的通用宿主 HAP（`dev.eden_emu.ohos`，体积仅约 3–5 MB）。
2. 通过 `hdc` 安装并启动（后续新增或更新游戏**无需重装 HAP**）：
   ```powershell
   hdc file send nxohos-signed.hap /data/local/tmp/nx2a-e/entry-default-signed.hap
   hdc shell "bm install -p /data/local/tmp/nx2a-e -r -w 600"
   hdc shell "aa start -b dev.eden_emu.ohos -a EntryAbility"
   ```

---

## 第二步：使用电脑端 `nx2ohos Studio`

`nx2ohos Studio` 是专为玩家设计的独立桌面工作台，**只负责游戏 `.nxpk` 打包与无线分发，不构建 HAP，也不依赖 DevEco Studio / OHOS SDK**。

### 启动方式
- **推荐（免安装独立版）**：从 Releases / Actions 下载 `nx2ohos-Studio-windows-x64.zip`，解压后直接双击 **`nx2ohos-Studio.exe`**（内置全部运行依赖，无需安装 Python）。
- **源码运行**：双击 [nx2ohos/一键打包工具.bat](../nx2ohos/一键打包工具.bat) 或在 `nx2ohos/` 目录执行 `python -m porter gui`。

### 场景 A：已有 `.nxpk` 游戏包，直接传给手机
1. 打开 `nx2ohos Studio` 后，后台会**自动启动无线分发服务**并开启 UDP `28898` 局域网自动发现广播。
2. 点击左侧 **「无线分发」**：
   - 点击 **「+ 添加游戏 (.nxpk)」** 可多选导入游戏包到共享库（同盘采用零拷贝硬链接，瞬间完成）；
   - 点击 **「指定单个游戏」** 或卡片上的 **「仅分发此游戏」** 可只向手机推送单个游戏；
   - 点击 **「切换目录」** 可直接指定已有 `.nxpk` 文件夹作为共享源。

### 场景 B：从自行备份的 NSP / XCI / NSZ / XCZ 一键打包 `.nxpk`
> 请仅使用本人合法备份的游戏镜像与 `prod.keys`。

1. 点击左侧 **「一键打包」**，将游戏文件夹（包含主体、更新补丁与 DLC）直接**拖入顶部虚线卡带区**（或按 `Ctrl+O` 选择），工作台会自动识别游戏名称、Title ID 与 Switch 1 / Switch 2 架构。
2. 选择你的 `prod.keys`（首次选择后自动记住）。
3. 按需点选胶囊开关（如 `60 FPS 补丁`、`实验性游戏`），点击 **「一键打包 .nxpk」**（快捷键 `Ctrl+Enter`）。
4. 打包完成后，`.nxpk` 会自动落入默认分发目录，无需重启即可被手机端发现。

---

## 第三步：鸿蒙 App 自动发现并下载游戏

1. 确保鸿蒙手机/平板与电脑连接在**同一个 Wi-Fi 局域网**下。
2. 打开鸿蒙端 `nx2ohos`，点击顶部标签切换至 **「下载库」**。
3. App 会自动扫描同局域网内正在运行的 `nx2ohos Studio`：
   - 发现 1 台电脑时：**自动直连**并列出全部可下载 `.nxpk` 游戏包；
   - 发现多台电脑时：展示主机卡片，点选即可直连；
   - 点击游戏旁的下载按钮即可流式下载并导入沙箱（支持 HTTP Range 断点续传与 SHA-1 增量更新）。
4. 手机连上后，电脑端工作台右下角会同步亮起绿色 **「已联动手机 · <IP>」** 徽章。

---

## 常见问题排查

| 现象 | 排查与解决方法 |
|---|---|
| 手机提示「未找到电脑端 nx2ohos Studio」 | 1) 确认手机与电脑在**同一 Wi-Fi**（避免手机连 5G 蜂窝或访客隔离 Wi-Fi）；<br>2) 确认 Windows 防火墙允许 `nx2ohos-Studio.exe` 访问**专用网络**（需放行 UDP `28898` 与 TCP `28899`）；<br>3) 点击手机端「重新扫描」。 |
| 电脑开了 VPN / WSL 虚拟网卡会连错 IP 吗？ | 不会。鸿蒙端优先使用实际收到 UDP 报文的真实局域网来源 IP，电脑端也会按来访手机路由自动选择真实 Wi-Fi 出口 IP。 |
| 打包时提示缺少 `.NET SDK` | 仅从 NSP/XCI 拆包时需要 `.NET 10 SDK`（`nx_extract`）；已有 `.nxpk` 直接无线分发无需任何外部工具。 |
| 游戏内如何调画面比例和 FPS 浮窗？ | 游戏内点击顶部「菜单」胶囊，在右侧毛玻璃抽屉可直接切换 **画面比例（全屏 / 16:9 / 4:3 / 21:9）**、**性能浮窗（简洁 / 专业 / 关闭）**、虚拟手柄透明度与音量。 |
