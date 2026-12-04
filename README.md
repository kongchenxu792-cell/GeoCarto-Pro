# GeoCarto-Pro

[![Release](https://img.shields.io/badge/release-v0.3.0-blue.svg)](https://github.com/kongchenxu792-cell/GeoCarto-Pro/releases/tag/v0.3.0)
[![CI](https://github.com/kongchenxu792-cell/GeoCarto-Pro/actions/workflows/ci.yml/badge.svg)](https://github.com/kongchenxu792-cell/GeoCarto-Pro/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![ArcGIS Pro](https://img.shields.io/badge/ArcGIS%20Pro-3.3%20--%203.7-0079C1.svg)](#arcgis-pro-add-in)
[![MCP Tools](https://img.shields.io/badge/MCP%20Tools-15-10B981.svg)](#mcp-configuration)
[![HTTP Endpoints](https://img.shields.io/badge/HTTP%20Bridge-13%20Endpoints-6366F1.svg)](#arcgis-pro-add-in)
[![China Ready](https://img.shields.io/badge/China%20Network-Zero%20VPN%20Ready-red.svg)](#国内无梯子开箱指南china-zero-vpn-ready)

**GeoCarto-Pro** 是一套 **开源免费（MIT License）** 的 **AI Agent × ArcGIS Pro 3.x 学术制图引擎与原生活 UI 桥接插件**。
它让任意 AI Agent（Claude Code、Cursor、Codex、Antigravity、Trae、Windsurf、Cherry Studio 等）通过标准 **MCP (JSON-RPC 2.0)** 或 **Localhost HTTP REST** 直接驱动正在运行的 ArcGIS Pro，在活 UI 界面中自动完成**数据准备、海陆水体判定、自适应分级配色、防碰撞学术排版、多图框三联/小倍图装配与 300 DPI 出版级出图**，且全部要素均保留为 Pro 原生可编辑对象。

---

## 核心优势亮点（Why GeoCarto-Pro）

| 能力维度 | 传统纯脚本 / 黑盒插件 | **GeoCarto-Pro v0.3.0** |
|---|---|---|
| **活 UI 原生编辑性** | 后台无头导出死图，微调一个标注就要重跑脚本 | **实时驱动打开的 ArcGIS Pro 活 UI**，图框、经纬网、图例、比例尺、指北针与 CIM 符号全部原生可鼠标精修 |
| **跨 Agent 开放接入** | 绑定单一聊天面板或闭源私有管道 | 内置 **15 个标准 MCP 工具** + **13 个 Localhost HTTP 端点** + 通用指南 [`AGENT_SKILL.md`](AGENT_SKILL.md)，双击 `setup_mcp.cmd` 10 秒接入，支持跨机 SSH 隧道与 `X-Bridge-Token` 鉴权 |
| **智能海陆与水体识别** | 沿海城市一侧大面积纯白死区，或全靠手动找底图 | 仅 **128 KB** 离线拓扑索引毫秒级识别沿海/海湾/大湖/内陆场景，自动路由 `World Ocean Base` + `World Hillshade (Multiply)` 并用 `position="bottom"` 置底锁死 Albers / LCC 投影 |
| **学术出版级算法栈** | 默认等距/生硬断点、小数字尾数脏乱、图例压盖数据 | **T01 偏态自适应分级**（对数封顶 `< 5` / `> 20 000`、Jenks、跨零双极）+ **T05 防碰撞自动排版** + **12 条审图与期刊 QA 质检** |
| **全模板与空间统计** | 仅支持单一视图与简单分级 | 原生支持 **研究区三联图（含南海十段线）**、**双联引线图**、**多期/多因子小倍图（外缘经纬网防重叠）** 以及 **7 类 CIM 符号**（含 `Gi_Bin` 冷热点、LISA `COType`、GWR 回归、分级水系、双圈驻地） |
| **轻量云端与零负担部署** | 动辄数 GB 捆绑数据包或复杂第三方依赖 | **零第三方 NuGet 依赖**自研 C# Add-In（0 Warning / 0 Error），支持云端 STAC/COG 按需流式裁剪 + 本地热缓存，兼容 Pro 3.3–3.7 |

---

## 300 DPI 实机成图画廊（Showcase Gallery）

### 1. 广东省研究区区位、地形高程与土地利用三联图（2023 年）
> 由 `POST /layout/assemble_multipanel` + `position="bottom"` + T15 南海海陆自动识别 + `CIMGeometricEffectDashes` 十段线虚线一次性实机装配（300 DPI，零告警）。

![广东省研究区区位、地形高程与土地利用三联图](docs/images/showcase_guangdong_triple.jpg)

### 2. 浙江省杭州市人口热力分布图（2020 年）
> 由 T15 水体引擎自动检测东海/杭州湾与千岛湖并铺设海陆立体浮雕底图，T01 自动对数封顶分级（`< 5` 到 `> 20 000`），13 个区县水平白晕圈标注 + 浙江省区位插图（300 DPI，零告警）。

![浙江省杭州市人口热力分布图](docs/images/showcase_hangzhou_pop.jpg)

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
| 5. Interfaces: 15-Tool MCP JSON-RPC + 13-Endpoint Localhost HTTP  |
+-------------------------------------------------------------------+
| 4. Cartography: T01 Breaks, T04 QA, T05 Layout, T15 Water, T16 MP |
+-------------------------------------------------------------------+
| 3. Data: T03 Cloud STAC/COG + Local LRU Cache & Admin Boundaries  |
+-------------------------------------------------------------------+
| 2. Runtime: Original C# ArcGIS Pro Add-In (v0.3.0) + Python GDAL  |
+-------------------------------------------------------------------+
| 1. Output: Live Editable .aprx + 300 DPI PNG/PDF + QA & CSV Logs  |
+-------------------------------------------------------------------+
```

---

## 国内无梯子开箱指南（China Zero-VPN Ready）

GeoCarto-Pro 针对国内科研与高校内网环境原生设计了 **三级混合数据路由 + 离线底图兜底**，全程**无需梯子**即可顺畅出图：

1. **L0 本地热缓存 → L1 本地数据目录（100% 离线，零梯子）**：
   - 插件包本身仅 ~70 KB，不捆绑 GB 级数据；只需把本机已有的分省 DEM（如中科院 RESDC / 地理空间数据云 / 国家地球系统科学数据中心）、CLCD/CNLUCC 土地利用、WorldPop 与行政区划放到任意文件夹，配置环境变量 `GEOCARTO_DATA_ROOT=<你的数据目录>`，引擎自动扫描并按研究区裁剪重投影。
2. **L2 国内自建对象存储 COG（阿里云 OSS / 腾讯云 COS / 高校内网 HTTP，满速免梯子）**：
   - 可用内置一行函数 `cloud_data_engine.convert_to_cog(src_tif, dst_cog)` 将全国 CLCD/DEM/WorldPop 转为标准 COG 上传至阿里云 OSS / 腾讯云 COS（几 GB 月费不到 1 元），配置 `GEOCARTO_COG_CATALOG=<catalog.json>` 即可通过 GDAL `/vsicurl/` 国内满速流式按需裁剪，团队/多台电脑共享零重复下载！
3. **纯断网内网离线山体阴影兜底**：
   - Esri 在线底图（`World Hillshade` / `World Ocean Base`）国内大多数网络可直连；如处于纯断网内网，调用 `cloud_data_engine.build_local_hillshade(dem_tif, out_tif)`（纯 GDAL，无需 3D Analyst 许可，1 秒生成）并传入 `water_context.analyze_water_context(..., offline_hillshade_path=out_tif)` 即可无缝离线渲染 3D 地形浮雕。

---

## Install & Quick Start

1. **安装 ArcGIS Pro 插件**：
   - **ArcGIS Pro 3.7**：直接前往 [Releases v0.3.0](https://github.com/kongchenxu792-cell/GeoCarto-Pro/releases/tag/v0.3.0) 下载 `GeoCartoBridge.esriAddinX` 双击安装并重启 Pro。
   - **ArcGIS Pro 3.3 – 3.6**：克隆仓库后运行自动探测构建脚本（见下方 [ArcGIS Pro Add-In](#arcgis-pro-add-in)）。
2. **Python 环境说明（重要：切勿修改 Pro 默认只读环境）**：
   - **使用 ArcGIS Pro 内置 Python（推荐）**：`arcgispro-py3` 已预装 `numpy`、`osgeo.gdal`、`requests`，**无需执行 `pip install`**，直接跑单测即可：
     ```powershell
     & "C:\Program Files\ArcGIS\Pro\bin\Python\envs\arcgispro-py3\python.exe" -m unittest discover -s tests
     ```
   - **仅在无 Pro 的独立 Python / 虚拟环境运行纯离线算法时**：才需先 `python -m pip install numpy`。
3. **跨机器 / 任意 Agent 接入完整手册**：请参阅 [`AGENT_SKILL.md`](AGENT_SKILL.md)。

---

## MCP configuration

**最简单方式（免手改路径）**：直接双击仓库根目录的 **`setup_mcp.cmd`**（或运行 `python scripts/setup_mcp.py --clipboard`），脚本会自动从注册表识别你电脑上（C/D/E 盘）的 ArcGIS Pro Python 路径与 `mcp_server.py` 路径，并直接复制完整 JSON 到剪贴板！

> **安全建议**：如果在多人共用或不可信脚本环境下运行，建议使用 `python scripts/setup_mcp.py --generate-token --clipboard` 一键生成随机 `GEOCARTO_BRIDGE_TOKEN` 并开启鉴权。

手动配置示例（Claude Code / Cursor / Codex / Antigravity / Trae / Windsurf / Cherry Studio 通用，接入全部 **15 个 MCP 工具**）：

```json
{
  "mcpServers": {
    "geocarto-pro": {
      "command": "C:\\Program Files\\ArcGIS\\Pro\\bin\\Python\\envs\\arcgispro-py3\\python.exe",
      "args": ["<REPO_PATH>\\scripts\\mcp_server.py"],
      "env": {
        "GEOCARTO_BRIDGE_PORT": "18765"
      }
    }
  }
}
```

---

## ArcGIS Pro Add-In

```powershell
powershell -ExecutionPolicy Bypass -File geocarto_addin/build_addin.ps1
```

- 自动读取 Windows 注册表中的 ArcGIS Pro 安装目录与 `.NET` 运行时（Pro 3.3–3.5 → `net8.0-windows`；Pro 3.7 → `net10.0-windows`），以 **0 Warning / 0 Error** 编译并打包 `geocarto_addin/dist/GeoCartoBridge.esriAddinX`。
- 插件仅监听本机回环地址（`127.0.0.1`），支持通过环境变量 `GEOCARTO_BRIDGE_PORT` 自定义端口与 `GEOCARTO_BRIDGE_TOKEN` 开启常量时间 `X-Bridge-Token` 鉴权。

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
python -m unittest discover -s tests
python scripts/repo_hygiene_check.py
```
