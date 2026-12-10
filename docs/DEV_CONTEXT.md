# GeoCarto-Pro 工程上下文与核心踩坑实录（DEV_CONTEXT）

本文档用于帮助新加入的开发者与新会话中的 AI Agent 在 1 分钟内恢复完整架构记忆、接口契约与已验证的工程决策。

---

## 1. 当前版本快照（v0.8.1，ArcGIS Pro + QGIS 3.28–4.4+ 双端稳定版）

- **产品定位**：开源免费（MIT）的 **AI Agent × ArcGIS Pro / QGIS 双端学术制图引擎与原生活 UI 桥接插件**，主要服务中国高校/科研院所研究者及跨平台（Win / Mac / Linux）开源 GIS 用户。核心竞争力是**一套 22 MCP 工具 + 17 端点 `:18765` 协议统一驱动 ArcGIS Pro 与 QGIS + 免梯子零数据开箱即用 + 一句话直出顶刊 + 已有布局 0.5 秒指哪打哪原地批量精修**。
- **核心交付规模**：
  - **C# ArcGIS Pro Add-In（`geocarto_addin/`）**：零第三方 NuGet 依赖，**17 个 Localhost HTTP 端点** + **9 类原生 CIM 符号渲染器** + `LayoutEditEngine.cs` 原地透视与单事务批量编辑 + 顶刊智能默认内核 + 多面板防重叠防线；编译严格保持 **0 Warning / 0 Error**。
  - **纯 Python QGIS 插件（`geocarto_qgis/`，v0.8.0 新增、v0.8.1 加固 QGIS 4.4 / PyQt6）**：仅 **~129 KB** `.zip` 包（含高清透明 PNG 指北针资产），Win / Mac / Linux 全平台通吃；采用社区最佳实践 **`QTcpServer` 主线程事件循环**、`supportsQt6=True` + `qt_compat.py` 全量 PyQt5/PyQt6 作用域枚举兼容（含 `Format.Format_ARGB32`、`CompositionMode.CompositionMode_Multiply`）、零 `exec()` 安全白名单、零 `layout.items()` / `in item.grids()` SIP 6 崩溃免疫、自动 Pro↔QGIS Y 轴换算、图层分组模拟多 Map、全动态图层驱动图例卡、投影 CRS 保护与 Qt 实时控制台；已在 **QGIS 3.44.9 实机零本地数据跑通四川省 300 DPI 地形剖面复合图**（`docs/images/showcase_qgis_sichuan.jpg`）。
  - **标准 Python 包与制图算法栈（`src/geocarto_pro/` + `scripts/` 兼容层 + `assets/`）**：**22 个标准 MCP (JSON-RPC 2.0) 工具**（强制 UTF-8 stdio 免疫中文 Windows `cp936` 乱码）与 3 个 CLI 入口，`setup_mcp.py` 新增 `--host auto|pro|qgis` 跨平台自动探测并默认注入 `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`，含 T23 `terrain_profile.py`、T21 `spatial_evolution.py`、T17 免梯子 DataV 行政区划引擎（离线内置 **34 省级 + 全部 333 地级行政区**）、23 套科研色卡、12 条审图 QA 与 128 KB 离线海陆拓扑。
  - **测试与 CI**：772 项全离线单元测试（Pro Python）+ 30 项真实 QGIS 3.44.9 PyQGIS 单测 + `repo_hygiene_check.py` 0 issues + GitHub Actions CI Python 3.10 / 3.11 矩阵全绿。

---

## 2. 核心接口清单（速查）

### 2.1 双端统一 17 个 Localhost HTTP 端点（默认 `http://127.0.0.1:18765`，ArcGIS Pro / QGIS 共用）
1. `GET /health`
2. `GET /status`（含 `host`、`requests_total`、`recent_logs`、`agent_connected`、`current_activity`）
3. `POST /project/ensure`
4. `POST /map/create`
5. `POST /map/add_layer`（支持 `position: "top" | "bottom"`、`transparency`、`blend_mode`）
6. `POST /layout/create`
7. `POST /layout/export`（300 DPI PNG / PDF）
8. `POST /project/save`
9. `POST /arcpy/run`（严格白名单：`clip` / `project` / `build_pyramids` / `calculate_statistics`）
10. `POST /layer/style`（**9 类渲染器**：`raster_classify`、`raster_unique`、`raster_stretch`、`polygon_outline`、`polygon_unique` [Gi_Bin / LISA]、`polygon_graduated` [GWR]、`polygon_hatch` [斜线阴影]、`point_symbol`、`line_symbol` [含 `CIMGeometricEffectDashes` 十段线]）
11. `POST /layout/assemble_academic`（单主图 + 区位插图 + 双线图廓 + 经纬网 + 比例尺/指北针/图例）
12. `POST /layout/save_template`（导出原生 `.pagx` / `.qpt`）
13. `POST /layout/assemble_multipanel`（`study_triple` / `study_pair` 引线 / `study_inset` / `small_multiples` 网格，外缘经纬网防重叠）
14. `POST /layout/tweak_element`（单元素原地微调位置、字号、文本、可见性与样式）
15. `POST /layout/add_picture`（向活布局嵌入高清图片卡片，如 `A–A'` 地形剖面图或统计子图）
16. `POST /layout/inspect`（只读透视当前布局全部元素清单、边界框与字体属性）
17. `POST /layout/batch_tweak`（单事务批量原地微调多个布局元素）

### 2.2 Python 22 个 MCP 工具（`src/geocarto_pro/mcp_server.py`，兼容 `scripts/mcp_server.py`）
- 数据、边界与环境（5）：`discover_local_data`、`fetch_admin_boundary`、`cloud_cache_stats`、`analyze_water_context`、`list_academic_templates`
- 分级、配色与空间分析（7）：`classify_values`、`get_thematic_preset`、`get_landcover_table`、`sample_palette`、`get_spatial_stats_symbology`、`analyze_spatiotemporal_evolution`、`generate_terrain_profile`
- 排版、质检与独立渲染（4）：`optimize_layout`、`plan_multipanel_layout`、`run_map_qa`、`render_academic_map`
- 双端活 UI 桥接与原地编辑（6）：`pro_bridge_status`、`pro_live_export`、`pro_inspect_layout`、`pro_tweak_layout_element`、`pro_batch_tweak_layout`、`pro_add_layout_picture`

---

## 3. 关键工程踩坑实录（切勿重踩！）

1. **底图劫持地图投影（Web Mercator 覆盖 Albers/LCC）**
   - **现象**：如果先往新建空地图里添加在线 Esri 底图（`World Ocean Base` / `World Hillshade`），地图坐标系会被锁死为 Web Mercator，导致后续研究区投影错位或偏移。
   - **已固化解法**：永远**先加载已投影（Albers / CGCS2000）的本地研究区栅格或矢量**定锚地图坐标系，再用 `POST /map/add_layer` 传入 **`position="bottom"`** 把在线海陆/山体阴影底图置底叠加。
2. **Windows 系统代理（WPAD）拖慢环回请求**
   - **现象**：Python `urllib.request.urlopen` 默认会查询系统代理，导致访问 `127.0.0.1:18765` 出现 `128 ms+` 延迟甚至在开了科学上网代理时直接超时。
   - **已固化解法**：`scripts/pro_http_bridge.py` 强制使用 `_LOOPBACK_OPENER = build_opener(ProxyHandler({})).open`，环回延迟稳定在 **`12–19 ms`**。
3. **沿海/大湖水体判定阈值与离线拓扑索引**
   - **现象**：像杭州这类半沿海城市，视野内海域占比约 `2.6%`，若阈值设为 `5%` 会漏判成纯内陆；且大湖（如千岛湖）需显式纳入离线索引。
   - **已固化解法**：`scripts/water_context.py` 校准 `OCEAN_THRESHOLD = 0.015`，返回键为 **`is_coastal`**（注意不是 `has_ocean`），离线拓扑索引 `assets/china-water-context.json`（128 KB）内置 47 个陆地环 + 5 大海域 + 11 个大型湖泊；支持 `offline_hillshade_path` 纯断网离线兜底。
4. **对数封顶分级首尾标签干净化**
   - **已固化解法**：`scripts/classify_engine.py` 在 `log_ladder*` 方案下对首级生成 `< 5` / `< 50` 开放下界标签，末级生成 `> 20 000` 开放上界标签，避免图例出现丑陋小数尾数。
5. **ArcGIS Pro 3.7（.NET 10）与 3.3–3.5（.NET 8）SDK 差异**
   - **现象**：Pro 3.7 运行在 `.NET 10`，强制引用 `System.Runtime 10.0`；用 `net8.0-windows` 编译会触发 CS1705。同时 Pro 3.7 的 `StyleHelper.SearchGrids` 与 `SetGrids(gridList.ToArray())` 签名严格。
   - **已固化解法**：`geocarto_addin/build_addin.ps1` 自动读取注册表与 `bin\ArcGISPro.runtimeconfig.json` 切换目标框架，并自动改写 `Config.daml` 的 `desktopVersion`。
6. **ArcGIS Pro UI 线程死锁 / MCT 禁忌**
   - **已固化解法**：所有 `ProApp.Panes.CreateMapPaneAsync` / `CreateLayoutPaneAsync` 和工程开关必须经 `OnUiThreadAsync` 派发到 WPF UI 线程，严禁在 `QueuedTask.Run`（MCT）内直接 `await` 窗格创建 API（`tests/test_addin_build.py` 已有静态守护测试）。
7. **切勿修改 ArcGIS Pro 默认 `arcgispro-py3` 环境**
   - **现象**：默认环境位于 `Program Files` 下通常只读，让用户执行 `pip install` 容易报权限错误或破坏 Pro Python。
   - **已固化解法**：全仓核心算法严格只用 Pro 预装的 `numpy`、`requests`、`osgeo.gdal/ogr/osr` 与标准库，零额外 `pip` 依赖。

---

## 4. 已验证的 300 DPI 实机标杆案例

- **广东省研究区三联图（2023 年）**：`docs/images/showcase_guangdong_triple.jpg` —— 4 图框（中国区位 + 南海十段线虚线插图 + 6 级 DEM + CLCD 2023 7 类现存地类），T15 自动识别 46.2% 南海海陆并置底叠加，300 DPI 零告警。
- **杭州市人口热力图（2020 年）**：`docs/images/showcase_hangzhou_pop.jpg` —— T15 自动识别东海/杭州湾（2.6%）与千岛湖，T01 对数封顶分级（`< 5` 到 `> 20 000`），13 个区县水平白晕圈标注，300 DPI 零告警。
- **甘肃省土地利用浮雕图（2021 年 · 零数据免梯子）**：`docs/images/showcase_gansu_landcover.jpg` —— 狭长斜向省域实机压测，T17 DataV GeoAtlas 免梯子直连拉取甘肃 14 市 + 省界 + 全国省级 Albers 边界 + ESA WorldCover 2021，`World Hillshade` 置底 + `Multiply` 正片叠底浮雕融合，T05 将图例置左下空白区（`BL`）彻底避开庆阳市，14 地州市中文标注，300 DPI 零告警。
- **黄河流域 50 年居民点时空演变四联图（1975—2025 年）**：`docs/images/showcase_yellow_river_evolution.jpg` —— 大尺度水文流域（HydroBASINS L3+L5 剔除鄂尔多斯内流区，82.1 万 km²）+ HydroRIVERS 三级水系 + EU JRC GHSL 20 年节点 4 期数据（扩张 4.42 倍）+ 纯 NumPy 1σ 标准差椭圆与重心迁移轨迹（19.8 km），300 DPI 零告警。

### 4.1 T19 实机踩坑与后续微改进备忘
1. **立体浮雕质感必选组合**：栅格专题图务必置底叠加 `World Hillshade`（`position="bottom"`）并对专题栅格开 `blend_mode="Multiply"`（搭配柔和中国学术色表），否则成图会发白发平。
2. **禁止模拟鼠标/键盘戳 Pro 菜单**：`/project/ensure` 默认不强行关闭用户已有工程；若需切工程应先询问用户（后续可在 C# Add-In 增加显式 `switch_project=true` 参数，且 `/layout/assemble_academic` 重跑同一布局时自动清理旧元素防残影）。
