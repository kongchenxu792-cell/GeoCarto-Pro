# GeoCarto-Pro 工程上下文与核心踩坑实录（DEV_CONTEXT）

本文档用于帮助新加入的开发者与新会话中的 AI Agent 在 1 分钟内恢复完整架构记忆、接口契约与已验证的工程决策。

---

## 1. 当前版本快照（v0.3.0）

- **产品定位**：开源免费（MIT）的 **AI Agent × ArcGIS Pro 3.x 学术制图引擎与原生活 UI 桥接插件**。核心竞争力是**实时驱动正在打开的 ArcGIS Pro 活 UI**，输出全部为原生可编辑的地图框、CIM 符号、经纬网、图例、比例尺与指北针。
- **核心交付规模**：
  - **C# ArcGIS Pro Add-In（`geocarto_addin/`）**：零第三方 NuGet 依赖，13 个 Localhost HTTP 端点 + 7 类原生 CIM 符号渲染器 + 多图框学术组合版面引擎 + 纯 C# WPF 非模态实时监控控制台；编译严格保持 **0 Warning / 0 Error**。
  - **Python MCP & 制图算法栈（`scripts/` + `assets/`）**：15 个标准 MCP (JSON-RPC 2.0) 工具，含偏态自适应分级、科研配色与 12 条审图 QA、防碰撞构图优化、国内无梯子三级混合数据路由（本地热缓存 / 本地数据目录 / 自建 OSS-COS COG / 云端 STAC-COG）、128 KB 离线海陆与大湖拓扑引擎、学术模板与通用制图规则库。
  - **测试与 CI**：509 项全离线单元测试 + `repo_hygiene_check.py` 安全合规巡检 + GitHub Actions CI（`.github/workflows/ci.yml`）。

---

## 2. 核心接口清单（速查）

### 2.1 C# Add-In 13 个 Localhost HTTP 端点（默认 `http://127.0.0.1:18765`）
1. `GET /health`
2. `GET /status`（含 `requests_total`、`recent_logs`、`agent_connected`、`current_activity`）
3. `POST /project/ensure`
4. `POST /map/create`
5. `POST /map/add_layer`（支持 `position: "top" | "bottom"`、`transparency`、`blend_mode`）
6. `POST /layout/create`
7. `POST /layout/export`（300 DPI PNG / PDF）
8. `POST /project/save`
9. `POST /arcpy/run`（严格白名单：`clip` / `project` / `build_pyramids` / `calculate_statistics`）
10. `POST /layer/style`（7 类 CIM 渲染器：`raster_classify`、`raster_unique`、`polygon_outline`、`polygon_unique` [Gi_Bin / LISA]、`polygon_graduated` [GWR]、`point_symbol`、`line_symbol` [含 `CIMGeometricEffectDashes` 十段线]）
11. `POST /layout/assemble_academic`（单主图 + 区位插图 + 双线图廓 + 经纬网 + 比例尺/指北针/图例）
12. `POST /layout/save_template`（导出原生 `.pagx`）
13. `POST /layout/assemble_multipanel`（`study_triple` / `study_pair` 引线 / `study_inset` / `small_multiples` 网格，外缘经纬网防重叠）

### 2.2 Python 15 个 MCP 工具（`scripts/mcp_server.py`）
- 数据与环境：`discover_local_data`、`list_journal_presets`、`list_academic_templates`、`recommend_cartography_plan`
- 分类与排版：`compute_classification`、`optimize_layout`、`analyze_water_context`、`run_map_qa`、`render_standalone_map`
- 活 UI 桥接：`pro_bridge_status`、`pro_ensure_project`、`pro_build_map_scene`、`pro_assemble_academic_layout`、`pro_assemble_multipanel_layout`、`pro_export_layout`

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
