# GeoCarto-Pro 独立演进路线图与任务分派（v0.4.0 Sprint）

GeoCarto-Pro 聚焦 **AI Agent × ArcGIS Pro 活 UI 学术出版级制图** 核心赛道。以下为 v0.4.0 阶段的独立研发任务清单与多 Agent 分派边界。

---

## T17｜免梯子开放行政区划与研究区边界引擎（分派：`code-buddy` · **已验收合入 `main`**）

- **目标**：彻底消除制图流程对外部本地底图包的依赖，让任意用户零数据开箱即用即可获取中国省/市/县三级标准研究区边界。
- **核心交付（已完成）**：
  1. 零扫盘 O(1) 三级链路：显式用户本地文件（`local_path`）→ 确定性本地缓存（`~/.geocarto_pro/cache/admin_boundaries`）→ 国内直连免梯子阿里云 DataV GeoAtlas；
  2. 支持按中文名称（如 `"杭州市"`、`"甘肃省"`）或 6 位行政区划代码拉取边界，利用延迟导入的 `osgeo.ogr/osr` 自动转为 Shapefile/GeoPackage 并投影至 CGCS2000 / 中国 Albers / Asia LCC；
  3. 已注册为第 16 个 MCP 工具 `fetch_admin_boundary`，全离线单测全绿。

---

## T18｜标准 Python 包结构重构与 Pro 3.3–3.5 兼容性加固（分派：`dsh` · **已验收合入 `main`**）

- **目标**：补齐成熟开源项目的工程基建，支持 `pip install -e .` 标准安装与更低上手门槛。
- **核心交付（已完成）**：
  1. 搭建标准 `src/geocarto_pro/` 包结构并暴露 3 个 CLI 入口（`geocarto-mcp`、`geocarto-setup`、`geocarto-hygiene`），保留 `scripts/*.py` 100% 向后兼容转发层与 `assets/*.json` 双布局一致性守护；
  2. 完善 GitHub Actions CI（Python 3.10 / 3.11 矩阵 + `pip install --no-build-isolation -e .` + CLI 冒烟 + 全量离线单测 + `repo_hygiene_check.py`）；
  3. 在 `setup_mcp.py` 强化 `generate_bridge_token()` 安全引导，在 `README.md` 补齐中文 Pro Add-In 三档安全级别排障指引与 Pro 3.3–3.5 / 3.7 构建发布清单。

---

## T19｜极端几何与长时序复杂场景 300 DPI 压测与 `v0.4.0` 发布（负责：Antigravity · **已发版 `v0.4.0`**）

- **目标**：验证防碰撞排版算法（T05）与多面板引擎（T16）在极端几何轮廓及大尺度长时序演变下的稳定性，发布 `v0.4.0`。
- **已完成交付**：
  1. 狭长斜向省域（**甘肃省**）零本地数据免梯子端到端 300 DPI 浮雕实机压测验收通过（`docs/images/showcase_gansu_landcover.jpg`）；
  2. 大尺度水文流域长时序复杂分析（**黄河流域 1975—2025 年 20 年节点四联居民点演变 + 重心迁移 + 1σ 标准差椭圆**）300 DPI 实机验收通过（`docs/images/showcase_yellow_river_evolution.jpg`）；
  3. 落地两项 C# Add-In 实机微改进（`clear_existing` 清旧元素防残影 + `/project/ensure` 显式 `switch_project`）、默认浮雕 `Multiply` 融合、`esa_worldcover_academic` 配色、作者署名与轻量一次性 Star 提醒，并正式发布 GitHub Release **`v0.4.0`**。

---

## v0.5.0 Sprint（T20 / T21 / 23 套顶刊色卡 · **已验收发版 `v0.5.0`**）

- **T20（`code-buddy` · 已合入）**：第 14 个 HTTP 端点 `POST /layout/tweak_element`（含 `_background` 联动）+ 多面板底部图例避让经纬网刻度 + WPF 控制台「一键复制 MCP 配置」按钮（零 Token 泄露）。
- **T21（`dsh` · 已合入）**：纯 NumPy 零扩展依赖时空演变分析引擎 `spatial_evolution.py`（加权重心迁移 / 72 顶点 1σ 标准差椭圆 / 2D 可分离高斯 KDE / 可选 Shapefile 与 GeoTIFF 导出）+ 第 17 个 MCP 工具 `analyze_spatiotemporal_evolution` + `pro_live_export(return_preview=True)` 标准 MCP 多模态图像块回传。
- **中枢集成（Antigravity · 已合入）**：注册第 18 个 MCP 工具 `pro_tweak_layout_element` 打通多模态看图自检微调闭环；新增 9 套顶刊感知均匀（`batlow` / `lajolla` / `bamako` / `roma` / `vik`）与国风低饱和色卡（`qinglv_dem` / `arid_brbg` / `hydro_indigo` / `morandi_12`）并生成 `docs/images/palette_gallery.jpg` 总览图。

---

## v0.6.0 Sprint（T22 / T23 / T25 / T26 顶刊美学与智能默认内核 · **已验收发版 `v0.6.0`**）

- **T22（`code-buddy` · 已合入）**：新增 `raster_stretch`（`CIMStretchColorizer` 连续渐变色带）、`polygon_hatch`（`CIMHatchFill` 斜线填充）、9 种科研点记号库、`line_symbol` 沿河弯曲注记（0.9 pt 白光晕 + 清除残留标注）与第 15 个 HTTP 端点 `POST /layout/add_picture`。
- **T23（`dsh` · 已合入）**：纯 NumPy 零 matplotlib `A–A'` 地形剖面引擎 `terrain_profile.py`（GDAL 延迟双线性采样 + SVG / 300 DPI PNG 导出 + `hypsometric` 配色 + 水平正立中文地标防碰撞）与第 19 个 MCP 工具 `generate_terrain_profile`。
- **T25 + T26（`code-buddy` + `dsh` + 中枢 · 已合入）**：将顶刊审美固化进插件默认能力——一键学术山影底图 `basemap="world_hillshade_light"`、图例 `legend_heading` 去 `"值"` 与辅助层自动过滤、`legend_columns` 多列紧凑与 15 mm 经纬网防压、淡蓝海洋满幅中国区位小图、多面板双线图廓避让主标题 / 行距自保 / 自动外圈经纬网 / 原生 `Service Layer Credits` 水印隐藏、第 20 个 MCP 工具 `pro_add_layout_picture`、`top_journal_composite` 复合预设与 `AGENT_SKILL.md` 一句话直出顶刊 SOP。
- **300 DPI 实机成图验收**：**陕西省地形区位与地貌剖面图**（双剖面 `A–A'` / `B–B'` + SRTM 1" 全幅浮雕 + DataV 边界，`docs/images/showcase_shaanxi_profile.jpg`）实机验收通过并发布 `v0.6.0`。

---

## v0.7.0 Sprint（T27 / T28 已有布局透视、指哪打哪原地热修与单事务批量编辑 · **已验收发版 `v0.7.0`**）

- **T27（`code-buddy` + 中枢实机精修 · 已合入）**：新增 `geocarto_addin/LayoutEditEngine.cs` 与第 **16/17 个 HTTP 端点**（`POST /layout/inspect`、`POST /layout/batch_tweak`），深度升级 `POST /layout/tweak_element` 支持文本字体/字号/粗斜体/颜色、比例尺/指北针原地等位热替换（原生 `LinearUnit` 单位与 `UnitLabel` 保持）、图例列数/标题/字号/色块/剔除项与经纬网字号/间隔原地热修；实机在 ArcGIS Pro 3.7 六面板旧工程上 **449.8 ms 单事务改完 11 个元素**。
- **T28（`dsh` · 已合入）**：注册第 **21 号 `pro_inspect_layout`**、第 **22 号 `pro_batch_tweak_layout`**，升级第 18 号 `pro_tweak_layout_element`，并在 `AGENT_SKILL.md` 固化「已有布局小改绝不重头重出」与旧 `.aprx` 接管规范。

---

## v0.8.0 Sprint（T29 / T30 / T31 原生 QGIS 活 UI 插件与双端统一架构 · **已验收发版 `v0.8.0`**）

- **T29（`code-buddy` + 中枢精修 · 已合入）**：新增纯 Python QGIS 插件 `geocarto_qgis/`（32 KB `.zip`，Win/Mac/Linux 通吃），采用社区最佳实践 `QTcpServer` 主线程事件循环、`supportsQt6=True` + `qt_compat.py` Qt5/Qt6 双兼容、零 `exec()` 安全白名单，完整对齐全部 17 端点 `:18765` 协议（含 Pro↔QGIS Y 轴换算、图层分组模拟多 Map、全动态图层驱动图例卡、双线图廓、外圈度分经纬网、`inspect`/`batch_tweak` 与 Qt 监控小控制台）。
- **T30（`dsh` · 已合入）**：`setup_mcp.py` 新增 `--host auto|pro|qgis` 跨平台（Windows / macOS / Linux）自动探测 ArcGIS Pro 与 QGIS Python，同步升级 `pro_http_bridge.py`、`mcp_server.py` 与 `AGENT_SKILL.md` 双宿主指引。
- **T31（`code-buddy` + 中枢验收 · 已合入）**：在真实 **QGIS 3.44.9 活 UI** 上零本地数据跑通 **四川省地形格局与川西高原过渡带 300 DPI 复合图**（`docs/images/showcase_qgis_sichuan.jpg`，含 Copernicus DEM + Multiply 山影 + DataV 边界 + 斜线核心区 + `A–A'` 剖面卡），并将图例卡重构为 100% 动态图层驱动，正式发布双端统一版 **`v0.8.0`**。

---

## v0.8.1 Hotfix（T32 / T33 QGIS 4.4 / PyQt6 崩溃根治与 Windows 中文 MCP 加固 · **已验收发版 `v0.8.1`**）

- **T32（`seanettle` + 中枢审阅热修 · 已合入）**：针对社区反馈的 **QGIS 4.4.0 / Qt 6.11 / PyQt6** 生产崩溃日志，一次性根治 5 项高危问题：全量 Qt5/Qt6 作用域枚举兼容（含 PyQt6 `QImage.Format.Format_ARGB32` 与 `QPainter.CompositionMode.CompositionMode_Multiply`）、修复全版本通用 `QgsRendererCategory` 与 `QgsPalettedRasterRenderer.Class(val, color, label)` 唯一值渲染器 Bug、彻底移除触发 `0xc0000005` 的 `layout.items()` 与 `in item.grids()`（改用元素 ID 登记表 + `itemById()` 与索引访问）、内置高清透明 PNG 指北针绕开 Qt 6.11 SVG 卡死、投影 CRS 保护与米制范围告警，并将 `admin_boundary_engine.py` 离线地名表扩充至 **34 省级 + 全部 333 地级行政区**。
- **T33（`dsh` + 中枢加固 · 已合入）**：`mcp_server.py` 与 `scripts/mcp_server.py` 启动即强制 `stdin/stdout/stderr` 走 UTF-8（含 `TextIOWrapper` 回退与写字节兜底），`setup_mcp.py` 默认注入 `PYTHONUTF8=1` 与 `PYTHONIOENCODING=utf-8`，彻底根治简体中文 Windows `cp936` 下 MCP 参数乱码问题，并补全离线确定性 `gbk` 子进程回归测试。

---

## 下一阶段规划（v0.9.0 候选方向）

1. **上架 QGIS 官方插件仓库（plugins.qgis.org）**，开启全球开源 GIS 自然流量；
2. **按图层热改地图内部标注与专题符号**（支持对已有旧 `.aprx` / `.qgz` 地图里的单个图层一句换色带/改标注字号）；
3. **多源专题数据智能适配器**（气象站点插值、NDVI/夜间灯光时间序列、土地利用转移矩阵）。
