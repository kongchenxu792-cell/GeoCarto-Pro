# GeoCarto-Pro

[![Release](https://img.shields.io/badge/release-v0.8.1-blue.svg)](https://github.com/kongchenxu792-cell/GeoCarto-Pro/releases/tag/v0.8.1)
[![CI](https://github.com/kongchenxu792-cell/GeoCarto-Pro/actions/workflows/ci.yml/badge.svg)](https://github.com/kongchenxu792-cell/GeoCarto-Pro/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![ArcGIS Pro](https://img.shields.io/badge/ArcGIS%20Pro-3.3%20--%203.7-0079C1.svg)](#arcgis-pro-add-in)
[![QGIS](https://img.shields.io/badge/QGIS-3.28%20--%203.44%2B%20(Win%2FMac%2FLinux)-589632.svg)](#install--quick-start)
[![MCP Tools](https://img.shields.io/badge/MCP%20Tools-22-10B981.svg)](#mcp-configuration)
[![HTTP Endpoints](https://img.shields.io/badge/HTTP%20Bridge-17%20Endpoints-6366F1.svg)](#arcgis-pro-add-in)
[![China Ready](https://img.shields.io/badge/China%20Network-Zero%20VPN%20Ready-red.svg)](#国内无梯子开箱指南china-zero-vpn-ready)

**GeoCarto-Pro** 是一套 **开源免费（MIT License）** 的 **AI Agent × ArcGIS Pro / QGIS 双端学术制图引擎与原生活 UI 桥接插件**。
它让任意 AI Agent（Claude Code、Cursor、Codex、Antigravity、Trae、Windsurf、Cherry Studio 等）通过同一套标准 **MCP (JSON-RPC 2.0)** 与 **Localhost HTTP REST（17 端点 `:18765`）** 直接驱动正在运行的 **ArcGIS Pro 3.x（Windows）** 或 **QGIS 3.28–3.44+（Windows / macOS / Linux 全平台）**，在活 UI 界面中自动完成**数据准备、海陆水体判定、自适应分级配色、防碰撞学术排版、多图框三联/小倍图装配、A–A' 地形剖面生成与嵌板、已有布局 0.5 秒指哪打哪原地批量精修以及 300 DPI 出版级出图**，且全部要素均保留为原生可编辑对象。

---

## 核心优势亮点（Why GeoCarto-Pro）

| 能力维度 | 传统纯脚本 / 黑盒插件 | **GeoCarto-Pro v0.8.1（ArcGIS Pro + QGIS 3.28–4.4+ 双端统一）** |
|---|---|---|
| **ArcGIS Pro + QGIS 双宿主统一** | 绑定单一软件或 Win 独占，Mac / Linux / 免费开源用户无法使用 | **一套 22 MCP 工具 + 17 端点 `:18765` 协议同时驱动 ArcGIS Pro（C# `.esriAddinX`）与 QGIS 3.28–4.4+（纯 Python `geocarto_qgis.zip`，`QTcpServer` 主线程 + `supportsQt6=True` 全面兼容 PyQt5/PyQt6）**，开 Pro 控 Pro、开 QGIS 控 QGIS，`setup_mcp.py --host auto\|pro\|qgis` 10 秒跨平台接入 |
| **活 UI 原生编辑 & 指哪打哪热修** | 后台无头导出死图，改一个字号或比例尺就要从头重跑一遍 | **实时驱动打开的活 UI**，内置 **布局透视镜 (`pro_inspect_layout`) + 单事务批量热修 (`pro_batch_tweak_layout`)**，一句话 **0.5 秒原地批量改 6 个标题字体/字号、原地等位热替换比例尺与指北针样式、改图例列数与经纬网**，无需重画地图，**还能直接接管修改你已有的旧 `.aprx` / `.qgz` 布局** |
| **跨 Agent 开放接入** | 绑定单一聊天面板或闭源私有管道 | 内置 **22 个标准 MCP 工具** + **17 个 Localhost HTTP 端点** + 通用指南 [`AGENT_SKILL.md`](AGENT_SKILL.md)（「一句话直出顶刊」+「已有布局原地精修」SOP），WPF 控制台「一键复制 MCP 配置」或双击 `setup_mcp.cmd` 10 秒接入 |
| **顶刊美学默认内核** | 默认白底孤岛、图例印 `"值"`、多面板经纬网互撞、重复 Esri 水印 | 内置 **一键学术山影底图 (`world_hillshade_light`)**、**图例语义标题去 `"值"` 与辅助层自动剔除**、**多面板双线图廓/行距/外圈经纬网自动避让** 与 **原生 `Service Layer Credits` 水印隐藏** |
| **学术出版级算法栈** | 默认等距/生硬断点、小数字尾数脏乱、图例压盖数据 | **T01 偏态自适应分级** + **T05 防碰撞自动排版** + **T21 纯 NumPy 时空演变（重心/SDE/KDE）** + **T23 纯 NumPy 零 matplotlib `A–A'` 地形剖面引擎** + **12 条审图与期刊 QA 质检** |
| **全模板与 9 类 CIM 符号** | 仅支持单一视图与简单分级 | 原生支持 **研究区三联图（含南海十段线）**、**双联引线图**、**多期小倍图**、**顶刊研究区复合图 (`top_journal_composite`)** 以及 **9 类 CIM 渲染器**（含 `raster_stretch` 连续渐变、`polygon_hatch` 斜线填充、9 种科研点记号、沿河弯曲标注与空间统计） |
| **轻量云端与零负担部署** | 动辄数 GB 捆绑数据包或复杂第三方依赖 | **零第三方 NuGet 依赖**自研 C# Add-In（0 Warning / 0 Error），支持免梯子 DataV 行政区划与云端 STAC/COG 按需裁剪，兼容 Pro 3.3–3.7 |

---

## 300 DPI 实机成图画廊（Showcase Gallery）

### 1. 四川省地形格局与川西高原过渡带（v0.8.0 · QGIS 3.44.9 零本地数据实机成图）
> **纯 QGIS 开源栈零本地数据实机验收**：由 `geocarto_qgis.zip`（仅 32 KB 纯 Python 插件，Win/Mac/Linux 通用）在打开的 **QGIS 3.44.9 活 UI** 上通过同一套 17 端点协议自动完成——Copernicus DEM GLO-90 全幅地形 + Multiply 山体阴影（零白底孤岛）+ 阿里云 DataV 免梯子四川省/21 地市州界 + 45° 斜线川西高山峡谷核心区 + 金沙江/岷江/嘉陵江 + 淡蓝海洋满幅中国区位小图 + 右下角 **`A–A'` 川西高原—成都平原地形剖面卡片**（300 DPI）。

![四川省地形格局与川西高原过渡带（QGIS 3.44.9 实机成图）](docs/images/showcase_qgis_sichuan.jpg)

### 2. 陕西省地形区位与地貌剖面复合图（v0.6.0 · ArcGIS Pro 3.7 实机成图）
> 由 GeoCarto-Pro v0.6.0 顶刊智能默认内核在 ArcGIS Pro 3.7 活 UI 实机装配：SRTM 1" 全幅地貌浮雕（零白底孤岛）+ 阿里云 DataV GeoAtlas 免梯子省/市界 + 淡蓝海洋满幅中国区位小图（含南海诸岛插图）+ 紧凑两列图例（零 `"值"` 字与零经纬网压盖）+ 自动隐藏重复 Esri 水印 + 底部双剖面 **`A–A'`（沿 107.8°E：渭北黄土高原→关中平原→秦岭主脊 3323 m→汉中盆地→大巴山）** 与 **`B–B'`（沿 109.3°E：毛乌素沙地→黄土高原→秦岭主脊 2213 m→汉江谷地）** 通过 `POST /layout/add_picture` 无缝嵌入版面（300 DPI）。

![陕西省地形区位与地貌剖面图](docs/images/showcase_shaanxi_profile.jpg)

### 3. 广东省研究区区位、地形高程与土地利用三联图（2023 年）
> 由 `POST /layout/assemble_multipanel` + `position="bottom"` + T15 南海海陆自动识别 + `CIMGeometricEffectDashes` 十段线虚线一次性实机装配（300 DPI，零告警）。

![广东省研究区区位、地形高程与土地利用三联图](docs/images/showcase_guangdong_triple.jpg)

### 4. 浙江省杭州市人口热力分布图（2020 年）
> 由 T15 水体引擎自动检测东海/杭州湾与千岛湖并铺设海陆立体浮雕底图，T01 自动对数封顶分级（`< 5` 到 `> 20 000`），13 个区县水平白晕圈标注 + 浙江省区位插图（300 DPI，零告警）。

![浙江省杭州市人口热力分布图](docs/images/showcase_hangzhou_pop.jpg)

### 5. 甘肃省土地利用类型空间分布浮雕图（2021 年 · 零本地数据免梯子）
> 狭长斜向省域极端几何实机压测：由 T17 `fetch_admin_boundary` 免梯子直连阿里云 DataV GeoAtlas 拉取甘肃省及 14 地州市 Albers 边界 + 开放 ESA WorldCover 2021，`World Hillshade` 置底 + `Multiply` 正片叠底呈现祁连山/河西走廊/黄土高原立体浮雕，T05 自动将图例避让至左下空白区（`BL`）彻底消除庆阳市压盖，14 地州市水平白晕圈中文标注（300 DPI，零告警）。

![甘肃省土地利用类型空间分布浮雕图](docs/images/showcase_gansu_landcover.jpg)

### 6. 黄河流域 50 年居民点时空演变格局（1975—2025 年 · 20 年节点四联图）
> 大尺度流域长时序复杂分析实机案例：结合 WWF HydroBASINS（精准剔除 14.19 万 km² 鄂尔多斯内流区，82.1 万 km² 真实水文边界）+ HydroRIVERS 三级干支流水系 + EU JRC GHSL 50 年四期建成密度（1975 / 1995 / 2015 / 2025，面积扩张 **4.42 倍**）+ 纯 NumPy 1σ 标准差椭圆（SDE）与 50 年重心迁移轨迹（19.8 km），通过 T16 多期小倍图引擎 + `World Hillshade` 正片叠底在活 UI 一次性装配（300 DPI，零告警）。

![黄河流域 50 年居民点时空演变格局](docs/images/showcase_yellow_river_evolution.jpg)

---

## 内置 23 套顶刊与国风低饱和科研色卡（Built-in Scientific Palettes）

零 `.stylx` 臃肿二进制，全部以纯 JSON RGB 节点存储于 `assets/journal-presets.json`，通过 `sample_palette` 任意级数平滑插值并原生驱动 ArcGIS Pro CIM 符号与 `Multiply` 立体地形浮雕（含 Nature/Science/Crameri 感知均匀色带、青绿山水、干旱区焦糖棕↔青绿、水文靛青与莫兰迪 12 色）：

![GeoCarto-Pro 23 套学术出版级科研色卡总览](docs/images/palette_gallery.jpg)

---

## 插件 UI 与 ArcGIS Pro 活 UI 实机界面

### 1. ArcGIS Pro 加载项（Ribbon 入口）
安装 `GeoCartoBridge.esriAddinX` 后，在 ArcGIS Pro 顶部 **加载项（Add-In）** 选项卡即可一键打开监控控制台：

![ArcGIS Pro Ribbon 入口](docs/images/ui_ribbon_addin.png)

### 2. 纯 C# WPF 实时监控与日志控制台
双状态卡片实时展示 **桥接服务在线状态 / 端口 / Pro 版本 / 当前工程 / 请求成功统计** 与 **当前接入的 AI Agent 身份**，中部实时播报中文制图步骤与故障诊断建议，底部完整日志流支持置顶窗口与一键打开日志目录：

![GeoCartoBridge WPF 监控控制台](docs/images/ui_wpf_console.png)

### 3. ArcGIS Pro 3.7 活 UI 可编辑工作区
AI 自动装配完成后，全部地图、图层符号、格网、图例卡片、比例尺与指北针均直接呈现在 ArcGIS Pro 布局视图与左侧“内容”树中，随时可直接鼠标精修：

![ArcGIS Pro 活 UI 可编辑布局工作区](docs/images/ui_pro_live_workspace.jpg)

---

## Six-layer architecture

```text
+-------------------------------------------------------------------+
| 6. Clients: MCP AI Agents / CLI / Scripts / Thesis Notebooks      |
+-------------------------------------------------------------------+
| 5. Interfaces: 22-Tool MCP JSON-RPC + 17-Endpoint Localhost HTTP  |
+-------------------------------------------------------------------+
| 4. Cartography: T01 Breaks, T04 QA, T05 Layout, T15/T21/T23/T27   |
+-------------------------------------------------------------------+
| 3. Data: T03 Cloud STAC/COG + T17 DataV Admin + 23 Palettes       |
+-------------------------------------------------------------------+
| 2. Runtime: C# ArcGIS Pro Add-In + Pure-Python QGIS Plugin (v0.8.1) |
+-------------------------------------------------------------------+
| 1. Output: Live Editable .aprx / .qgz + 300 DPI PNG/PDF/SVG + QA  |
+-------------------------------------------------------------------+
```

---

## 国内无梯子开箱指南（China Zero-VPN Ready）

GeoCarto-Pro 针对国内科研与高校内网环境原生设计了 **三级混合数据路由 + 离线底图兜底**，全程**无需梯子**即可顺畅出图。

**零数据也能起步**：无需预先下载几十 GB 的全国底图包。已有本地边界或专题数据时直接传入路径使用；没有本地数据时，内置 `fetch_admin_boundary` 工具可直接免梯子从阿里云 DataV GeoAtlas 按中文名或 6 位行政区划代码拉取省/市/县边界并写入本地缓存（支持 GeoJSON / Shapefile / GeoPackage 与 WGS84 / CGCS2000 / 中国 Albers / Asia LCC 投影），配合开放地形与底图即可立即开始制图。

1. **L0 本地热缓存 → L1 本地数据目录（100% 离线，零梯子）**：
   - 插件包本身仅 ~70 KB，不捆绑 GB 级数据；只需把本机已有的分省 DEM（如中科院 RESDC / 地理空间数据云 / 国家地球系统科学数据中心）、CLCD/CNLUCC 土地利用、WorldPop 与行政区划放到任意文件夹，配置环境变量 `GEOCARTO_DATA_ROOT=<你的数据目录>`，引擎自动扫描并按研究区裁剪重投影。
2. **L2 国内自建对象存储 COG（阿里云 OSS / 腾讯云 COS / 高校内网 HTTP，满速免梯子）**：
   - 可用内置一行函数 `cloud_data_engine.convert_to_cog(src_tif, dst_cog)` 将全国 CLCD/DEM/WorldPop 转为标准 COG 上传至阿里云 OSS / 腾讯云 COS（几 GB 月费不到 1 元），配置 `GEOCARTO_COG_CATALOG=<catalog.json>` 即可通过 GDAL `/vsicurl/` 国内满速流式按需裁剪，团队/多台电脑共享零重复下载！
3. **纯断网内网离线山体阴影兜底**：
   - Esri 在线底图（`World Hillshade` / `World Ocean Base`）国内大多数网络可直连；如处于纯断网内网，调用 `cloud_data_engine.build_local_hillshade(dem_tif, out_tif)`（纯 GDAL，无需 3D Analyst 许可，1 秒生成）并传入 `water_context.analyze_water_context(..., offline_hillshade_path=out_tif)` 即可无缝离线渲染 3D 地形浮雕。

---

## Install & Quick Start

1. **安装活 UI 桥接插件（ArcGIS Pro / QGIS 二选一或双装，默认均监听 `127.0.0.1:18765`）**：
   - **QGIS 3.28 – 4.4+（Windows / macOS / Linux 全平台免费开源，推荐 Mac 用户）**：直接前往 [Releases v0.8.1](https://github.com/kongchenxu792-cell/GeoCarto-Pro/releases/tag/v0.8.1) 下载 **`geocarto_qgis.zip`** → 在 QGIS 顶部「插件 → 管理并安装插件 → 从 ZIP 安装」选择该 ZIP 安装并勾选启用即可；使用 `python scripts/setup_mcp.py --host qgis --clipboard` 一键生成 MCP 配置。
   - **ArcGIS Pro 3.7（Windows）**：前往 [Releases v0.8.1](https://github.com/kongchenxu792-cell/GeoCarto-Pro/releases/tag/v0.8.1) 下载 **`GeoCartoBridge.esriAddinX`** 双击安装并重启 Pro。
   - **ArcGIS Pro 3.3 – 3.5（及 3.6 过渡版本）**：克隆仓库后运行自动探测构建脚本（见下方 [ArcGIS Pro Add-In](#arcgis-pro-add-in)）。发布验收矩阵重点覆盖 3.3–3.5 与 3.7；3.6 请以构建脚本探测出的 .NET 运行时为准。
2. **Python 环境说明（重要：切勿修改 Pro 默认只读环境）**：
   - **使用 ArcGIS Pro 内置 Python（推荐）**：`arcgispro-py3` 已预装 `numpy`、`osgeo.gdal`、`requests`，**无需执行 `pip install`**，直接跑单测即可：
     ```powershell
     & "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe" -m unittest discover -s tests
     ```
   - **仅在无 Pro 的独立 Python / 虚拟环境运行纯离线算法时**：才需先 `python -m pip install numpy`。
3. **标准 Python 包与 CLI（独立虚拟环境）**：
   ```powershell
   python -m venv .venv
   .\.venv\Scripts\Activate.ps1
   python -m pip install --upgrade pip setuptools wheel
   python -m pip install -e .
   geocarto-mcp --help
   geocarto-setup --help
   geocarto-hygiene
   ```
   三个入口分别对应 MCP stdio 服务、MCP 配置生成器和仓库合规巡检。`pip install -e .` 只安装运行依赖 `numpy`；GDAL/arcpy 仍由 ArcGIS Pro 环境提供，不会通过 pip 拉取。
   > **重要**：不要在 ArcGIS Pro 默认只读的 `arcgispro-py3` 环境里执行 `pip install`。需要完整 GDAL/Pro 数据能力时，继续用 Pro 内置 Python 直接运行 `python scripts/mcp_server.py`；独立 venv 适合纯离线算法、CI 和 CLI 工具。`geocarto-setup` 生成配置时会自动优先指向 Pro Python 与仓库内的 `scripts/mcp_server.py`；没有源码仓库时，则使用当前 CLI 所在解释器执行 `python -m geocarto_pro.mcp_server`。
4. **跨机器 / 任意 Agent 接入完整手册**：请参阅 [`AGENT_SKILL.md`](AGENT_SKILL.md)。

---

## MCP configuration

**最简单方式（免手改路径）**：直接双击仓库根目录的 **`setup_mcp.cmd`**（或运行 `python scripts/setup_mcp.py --clipboard`），脚本会自动从注册表识别你电脑上（C/D/E 盘）的 ArcGIS Pro Python 路径与 `mcp_server.py` 路径，并直接复制完整 JSON 到剪贴板！

> **安全建议**：如果在多人共用或不可信脚本环境下运行，建议使用 `geocarto-setup --generate-token --clipboard`（源码模式也可用 `python scripts/setup_mcp.py --generate-token --clipboard`）一键生成随机 `GEOCARTO_BRIDGE_TOKEN` 并开启鉴权。生成后把同一个 Token 设置为 ArcGIS Pro 进程的 `GEOCARTO_BRIDGE_TOKEN`，重启 Pro 与 MCP 客户端；不要把带 Token 的 JSON 提交到仓库或贴进日志。

手动配置示例（Claude Code / Cursor / Codex / Antigravity / Trae / Windsurf / Cherry Studio 通用，接入全部 **22 个 MCP 工具**）：

```json
{
  "mcpServers": {
    "geocarto-pro": {
      "command": "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\envs\\arcgispro-py3\\python.exe",
      "args": ["<REPO_PATH>\\scripts\\mcp_server.py"],
      "env": {
        "GEOCARTO_BRIDGE_PORT": "18765",
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

---

## Add-In 安装与三档安全级别排障

双击 `GeoCartoBridge.esriAddinX` 后，如果在 ArcGIS Pro 顶部看不到「加载项」标签页，通常不是插件损坏，而是加载项安全策略或 Pro 未重启。按以下顺序检查：

1. **关闭 ArcGIS Pro**，再双击 `.esriAddinX` 完成当前用户安装。
2. 打开 ArcGIS Pro，进入 **工程 → 加载项管理器 → 选项**。这里有三个安全级别，必须选择能加载未签名插件的档位：
   - **仅加载 Esri 提供的加载项（最安全）**：会阻止本项目自编译的未签名插件。
   - **需要加载项由受信任的发布者进行数字签名**：未签名插件同样不会加载。
   - **不受限制地加载所有加载项（最不安全）**：自编译或未签名发布包需要此档才能加载。
3. 选择 **不受限制地加载所有加载项**，确定后 **完全退出并重启 ArcGIS Pro**，再检查顶部「加载项」选项卡。
4. 仍不显示时，依次确认：
   - 安装的 `.esriAddinX` 与当前 Pro 大版本匹配（见下方构建矩阵）；
   - 「加载项管理器 → 已安装」中是否存在 `GeoCartoBridge`；
   - 安装包是否被解压/杀毒软件拦截；
   - 机器管理员是否通过组策略锁定了加载项安全选项（此时普通用户无法改档，需要联系管理员）。
5. 生产或共享机器不建议长期放开未签名加载项：应使用受信任代码签名证书签名后再分发，或只安装组织已批准的构建产物。

参考：[Manage add-ins](https://pro.arcgis.com/en/pro-app/latest/get-started/manage-add-ins.htm)、[Digitally signed add-ins and configurations](https://pro.arcgis.com/en/pro-app/latest/sdk/api-reference/conceptdocs/docs/ProGuide-Digitally-signed-add-ins-and-configurations.html)。

---

## ArcGIS Pro Add-In

```powershell
powershell -ExecutionPolicy Bypass -File geocarto_addin/build_addin.ps1
```

构建脚本会读取 Windows 注册表中的 ArcGIS Pro 安装目录与 `bin\ArcGISPro.runtimeconfig.json`，自动切换目标框架并改写 `Config.daml` 的 `desktopVersion`：

| ArcGIS Pro 版本 | .NET 运行时 | 目标框架 | 构建与发布要点 |
|---|---|---|---|
| **3.3 – 3.5** | .NET 8 | `net8.0-windows` | 使用对应 Pro 3.3–3.5 SDK；在目标 Pro 上编译并验证健康检查、Add-In 标签页与 300 DPI 出图 |
| **3.7** | .NET 10 | `net10.0-windows` | 使用 Pro 3.7 SDK；确认 `Config.daml` 的 `desktopVersion` 为 `3.7`，并重跑完整 300 DPI 实机验收 |

**发布前检查清单**：

1. 在目标 Pro 版本上运行 `geocarto_addin/build_addin.ps1`，保持 **0 Warning / 0 Error**；
2. 核对 `Config.daml` 的 `desktopVersion` 与 `BridgeContract.AddInVersion`；
3. 在干净 Pro 环境双击安装 `.esriAddinX`，确认「加载项」选项卡出现；
4. 启动 Pro 后访问 `GET /health` 与 `GET /status`，确认桥接在线；
5. 跑一次 300 DPI PNG/PDF 导出与 QA 检查；
6. 计算安装包 SHA-256，随 Release 一同发布并记录对应 Pro/.NET 版本。

- 插件仅监听本机回环地址（`127.0.0.1`），支持通过环境变量 `GEOCARTO_BRIDGE_PORT` 自定义端口与 `GEOCARTO_BRIDGE_TOKEN` 开启常量时间 `X-Bridge-Token` 鉴权。
- 安全建议：共享机器使用 `geocarto-setup --generate-token --clipboard` 生成随机 Token，并为 ArcGIS Pro 与 MCP 客户端设置同一个 `GEOCARTO_BRIDGE_TOKEN`。

---

## Thesis benchmarks

```powershell
python scripts/benchmark_experiments.py --out evidence/benchmarks
```

This writes `exp1_classification.csv`, `exp2_layout.csv`, `exp3_storage.csv` and
`benchmark_report.md`.

---

## Tests & Repository Hygiene

```powershell
# 源码模式（无需安装，兼容旧 scripts/ 入口）
python -m compileall -q src scripts tests
python -m unittest discover -s tests
python scripts/repo_hygiene_check.py

# 标准安装后也可用 CLI
geocarto-hygiene
```

测试覆盖打包/版本一致性、资产双布局解析、旧 `scripts/*.py` 三种导入方式、CLI 入口和全量制图算法。CI 在 Python 3.10 / 3.11 上执行同样的可编辑安装、入口冒烟、全量离线单测与仓库合规巡检。

---

## 作者与交流（Author & Support）

- **原作者**：[`kongchenxu792-cell`](https://github.com/kongchenxu792-cell)
- **联系邮箱**：`kongchenxu792@gmail.com`（欢迎科研制图需求反馈、开源协作，以及 **AI Agent / GeoAI** 研发机会交流与内推）
- **官方仓库**：[https://github.com/kongchenxu792-cell/GeoCarto-Pro](https://github.com/kongchenxu792-cell/GeoCarto-Pro)

> 如果 GeoCarto-Pro 帮你的论文或科研项目节省了制图时间，欢迎在右上角点一个 **Star ⭐** 支持持续维护！
