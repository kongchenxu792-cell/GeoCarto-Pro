# GeoCarto-Pro — Universal AI Agent Guide (`AGENT_SKILL.md`)

Use this guide whenever an AI Agent (Claude Code, Cursor, Codex, Antigravity, Trae, Windsurf,
Cline, Cherry Studio, or any custom MCP/HTTP agent) drives **ArcGIS Pro 3.x** (Windows) or
**QGIS 3.28–3.44+** (Windows / macOS / Linux) through the **GeoCarto-Pro** loopback bridge and
MCP server. Both hosts expose the **same 22 MCP tools** on the same `127.0.0.1:18765` port with
identical arguments and return structures — no tool switching is needed.

---

## 1. Quick Setup: ArcGIS Pro 3.3–3.7 (Windows) or QGIS 3.28–3.44+ (Win / macOS / Linux)

| Host | Install | Bridge |
|---|---|---|
| **ArcGIS Pro 3.3–3.7** | `GeoCartoBridge.esriAddinX` from Releases (or `geocarto_addin/build_addin.ps1`) | `127.0.0.1:18765` |
| **QGIS 3.28–3.44+** | `geocarto_qgis.zip` from Releases → QGIS **Plugins → Manage and Install Plugins → Install from ZIP** | `127.0.0.1:18765` |

### Step 1: Install the ArcGIS Pro Add-In (`GeoCartoBridge.esriAddinX`)
- **ArcGIS Pro 3.7**: Download `GeoCartoBridge.esriAddinX` from the repository's GitHub Releases
  and double-click it to install, then restart ArcGIS Pro.
- **ArcGIS Pro 3.3 – 3.6** (or building from source):
  ```powershell
  powershell -ExecutionPolicy Bypass -File geocarto_addin/build_addin.ps1
  ```
  The script reads the installed Pro version from the Windows registry, matches the required .NET
  target (`net8.0-windows` or `net10.0-windows`), builds with 0 warnings/errors, and outputs
  `geocarto_addin/dist/GeoCartoBridge.esriAddinX`. Double-click to install and restart Pro.
- Open any ArcGIS Pro project and click **Add-In -> GeoCarto HTTP Bridge** to open the live WPF
  monitor console (green indicator at `http://127.0.0.1:18765/`).

### Step 1b: Install the QGIS Plugin (`geocarto_qgis.zip`)
- Download `geocarto_qgis.zip` from the repository's GitHub Releases.
- In QGIS 3.28–3.44+: **Plugins → Manage and Install Plugins → Install from ZIP**, choose the
  downloaded zip, enable **GeoCarto QGIS Bridge**, then open its panel (the bridge listens on the
  same `127.0.0.1:18765` port as the Pro Add-In). No ArcGIS Pro, ArcPy, or private Esri license is
  required.
- macOS/Linux QGIS builds use the same zip; the plugin is pure Python and reuses the identical
  17-endpoint HTTP protocol.

### Step 2: Connect Your AI Agent via MCP (Recommended)
Generate the client config with automatic host detection (ArcGIS Pro → QGIS → current Python):

```powershell
python scripts/setup_mcp.py --host auto
# Force one host:
python scripts/setup_mcp.py --host pro
python scripts/setup_mcp.py --host qgis --write <MCP_JSON_PATH>
```

The generator prints `Detected Host: arcgis_pro | qgis | generic` and the exact interpreter it
selected. It writes a ready-to-paste `mcpServers` block, e.g.:

```json
{
  "mcpServers": {
    "geocarto-pro": {
      "command": "<DETECTED_PYTHON>",
      "args": ["<REPO_PATH>/scripts/mcp_server.py"],
      "env": {
        "GEOCARTO_BRIDGE_PORT": "18765"
      }
    }
  }
}
```

If you protect the bridge with a shared secret, set `GEOCARTO_BRIDGE_TOKEN` in both the host
environment (before starting ArcGIS Pro / QGIS) and the MCP `env` block above.

### Step 3: Cross-Machine Connection (Agent on Machine A, Pro/QGIS on Machine B)
For security, the bridge listens **only** on loopback (`127.0.0.1`). To drive the host on another
machine safely, set `GEOCARTO_BRIDGE_TOKEN` on Machine B and open an SSH local port forward from
Machine A:

```powershell
ssh -L 18765:127.0.0.1:18765 <user>@<machine-b-ip>
```

---

## 2. The Built-in MCP Tools (22 in v0.8.1)

| Tool | Purpose |
|---|---|
| `pro_bridge_status` | Verify ArcGIS Pro 3.x or QGIS 3.28–3.44+ is open; inspect maps/layouts/telemetry (QGIS adds `host`/`qgis_version`) |
| `discover_local_data` | Scan `GEOCARTO_DATA_ROOT` (offline local DEM/CLCD/WorldPop/admin) & `GEOCARTO_COG_CATALOG` (domestic OSS/COS COG) for VPN-free workflows |
| `fetch_admin_boundary` | Resolve Chinese province/city/county study-area boundaries without a VPN: explicit `local_path` -> deterministic local cache -> Aliyun DataV GeoAtlas; export GeoJSON/Shapefile/GeoPackage in WGS84, CGCS2000, China Albers or Asia LCC |
| `analyze_spatiotemporal_evolution` | Pure-NumPy multi-period spatial evolution analysis (multi-year rasters or weighted points): expansion ratios, weighted centroid migration tracks, 72-vertex 1σ Standard Deviational Ellipses (SDE), and separable 2D Gaussian KDE |
| `analyze_water_context` | Detect coastal ocean / large inland lakes from WGS84 bbox and recommend basemap stack (supports `offline_hillshade_path` for air-gapped machines) |
| `classify_values` | Skew-aware adaptive breaks (`log_ladder_capped`, `jenks`, `zero_centered`, `nice`) |
| `get_thematic_preset` | Academic topic presets (DEM, population, NDVI, nightlight, LST, precipitation, etc.) |
| `get_landcover_table` | Official & academic color tables (`esa_worldcover`, `esa_worldcover_academic`, `esri_lulc`, `clcd`, `cnlucc`) |
| `sample_palette` | Interpolate 23 publication palettes (`batlow`, `lajolla`, `bamako`, `roma`, `vik`, `arid_brbg`, `qinglv_dem`, `hydro_indigo`, `morandi_12`, `ylorrd`, `terrain_dem`, `viridis`, etc.) |
| `optimize_layout` | Collision-free placement of locator, legend, scale bar, and north arrow |
| `list_academic_templates` | List original declarative render templates (`acta_geographica`, `sci_journal`, etc.) plus the one-shot composite study-area presets such as `top_journal_composite` with T25 layout defaults |
| `plan_multipanel_layout` | Plan `study_triple`, `study_pair` (with connectors), `study_inset`, or `small_multiples` grids |
| `get_spatial_stats_symbology` | Ready-to-apply CIM payloads for `Gi_Bin`, `COType` (LISA), GWR diverging, rivers, seats, ten-dash line |
| `run_map_qa` | Run 12 publication & cartographic compliance QA rules before export |
| `cloud_cache_stats` | Inspect local STAC/COG raster hot cache |
| `render_academic_map` | End-to-end plan or live 8-step academic map assembly (supports `auto_basemap=true` + auto Multiply hillshade blending) |
| `pro_live_export` | QA-gated 300 DPI PNG/PDF export from ArcGIS Pro 3.x or QGIS 3.28–3.44+ (same tool/arguments; set `return_preview=true` for an MCP multimodal `image` block) |
| `pro_tweak_layout_element` | Edit one existing element in place on ArcGIS Pro 3.x or QGIS 3.28–3.44+ without re-assembling: move/resize/retext/visibility plus T27 deep style (`font_name`, `font_size_pt`, `bold`, `italic`, `color_rgb`, `scalebar_style`, `north_arrow_style`, legend and graticule fields) |
| `pro_inspect_layout` | Inspect one existing layout (or the active layout) before editing — including user-created old `.aprx` / `.qgz` projects — on ArcGIS Pro or QGIS; returns every element's name/type/coordinates/font/size plus scalebar, north-arrow, legend and graticule parameters |
| `pro_batch_tweak_layout` | Single-transaction in-place batch edit on ArcGIS Pro or QGIS; selectors `element_name` / `element_names` / `match_kind`+`match_prefix`+`match_suffix`, all position/visibility/style fields, never rebuild |
| `generate_terrain_profile` | Publication-grade A-A' terrain profile from a DEM GeoTIFF or offline arrays: relief/ascent statistics, `compact=True` 80%+ plot area, 8–10 pt print typography, `hypsometric`/`nature_hypsometric` colours, circular white `A`/`A'` capsules, SVG (no dependencies) and 300-DPI PNG |
| `pro_add_layout_picture` | Insert a local PNG/JPG profile or chart into a live layout at exact `[x, y, w, h]` mm coordinates, with an optional white card frame |

> **Host-agnostic:** the same 22 MCP tools, arguments and return payloads drive both hosts. Only
> the installed bridge differs (`GeoCartoBridge.esriAddinX` for ArcGIS Pro, `geocarto_qgis.zip` for
> QGIS); switch hosts without changing the MCP config tool list.

---

## 3. Direct Localhost HTTP API (17 Endpoints, Same for Pro and QGIS)

Agents without MCP support can call `http://127.0.0.1:18765` directly (or via
`scripts/pro_http_bridge.py` `ProHttpBridgeClient`). Both the ArcGIS Pro Add-In and the QGIS
plugin serve this identical protocol and envelope shape:

- `GET /health`, `GET /status`
- `POST /project/ensure`, `POST /project/save`
- `POST /map/create`, `POST /map/add_layer` (supports `position: "top" | "bottom"`, `transparency`, `blend_mode`)
- `POST /layer/style` (7 native CIM renderers: `raster_classify`, `raster_unique`, `polygon_outline`, `polygon_unique`, `polygon_graduated`, `point_symbol`, `line_symbol`)
- `POST /layout/create` (supports `.pagx` import via `template_pagx`)
- `POST /layout/assemble_academic`, `POST /layout/assemble_multipanel`
- `POST /layout/inspect`, `POST /layout/tweak_element`, `POST /layout/batch_tweak`, `POST /layout/add_picture`
- `POST /layout/save_template`, `POST /layout/export` (300 DPI PNG/PDF), `POST /arcpy/run`

---

## 4. Essential Cartographic Guardrails for Agents

1. **Preserve Projected CRS**: Always add the projected local thematic layer (e.g. China Albers or
   Asia LCC) *first*, then add online `MapServer` basemaps (`World Ocean Base`, `World Hillshade`)
   with `position: "bottom"` so Web Mercator services never hijack the map's projection.
2. **Automatic Coastal & Lake Context**: Call `analyze_water_context(bbox_wgs84)` first. Coastal
   and estuary regions automatically receive `World Ocean Base` + `World Hillshade (Multiply)`
   instead of blank white margins; inland regions receive clean `World Hillshade`.
3. **Layout Family Selection**:
   - Single thematic figure -> `assemble_academic` + `optimize_layout`.
   - Study-area overview with DEM + Land Cover -> `plan_multipanel_layout(family="triple")` +
     `assemble_multipanel` (with national locator & South China Sea ten-dash inset).
   - Multi-period or multi-factor comparison -> `plan_multipanel_layout(family="small_multiples")`
     with shared extent, shared legend, and outer-edge-only graticules.
4. **Resampling & 3D Relief Discipline**: Use `bilinear` for continuous rasters (DEM, population, NDVI) and
   `nearest` for categorical land cover (CLCD, ESA WorldCover, CNLUCC). Always add `World Hillshade`
   with `position: "bottom"` and apply `blend_mode: "Multiply"` (with subtle transparency ~6–10%) to
   the thematic raster so mountainous relief shines through instead of looking flat and sticker-like.
5. **Visual Inspection & No GUI Clicking**: Always export at 300 DPI and inspect the resulting PNG
   for label collisions, legend wrapping, clipped extents, or missing color swatches before
   reporting completion. Never attempt mouse/keyboard GUI automation (`Alt+F`, clicking ribbons) on
   ArcGIS Pro; if `/project/ensure` reports an already-open project, ask the user whether to reuse
   the open project or close it first. Always create a fresh layout name when re-assembling a layout
   from scratch so old elements do not linger underneath.


---

## 5. Mainland China Zero-VPN & Air-Gapped Workflow

GeoCarto-Pro routes raster data across three tiers automatically (no VPN required):

1. **L1 Offline Local Data Folder (`GEOCARTO_DATA_ROOT`)**: Point `GEOCARTO_DATA_ROOT` to any local
   folder containing Chinese DEM, CLCD/CNLUCC land cover, WorldPop, or administrative shapefiles.
   Call `discover_local_data` and `CloudDataEngine` will clip & cache locally with zero internet.
2. **L2 Domestic Cloud COG (`GEOCARTO_COG_CATALOG`)**: Convert local GeoTIFFs via
   `cloud_data_engine.convert_to_cog(src, dst)` and host them on Aliyun OSS, Tencent COS, Huawei
   OBS, or an internal HTTP server; configure `GEOCARTO_COG_CATALOG` to a JSON map of
   `{dataset_kind: "https://.../file_cog.tif"}` for full-speed domestic `/vsicurl/` clipping.
3. **Offline Relief Basemap Fallback**: On air-gapped / intranet machines where Esri MapServer
   basemaps cannot be reached, generate a crisp local hillshade in 1 second via
   `cloud_data_engine.build_local_hillshade(dem_tif, out_tif)` (pure GDAL, no 3D Analyst license)
   and pass `offline_hillshade_path=out_tif` to `water_context.analyze_water_context(...)`.

---

## 6. Study-Area Boundary Onboarding (`fetch_admin_boundary`)

Never stall a cartography request because the user has no study-area boundary. When a user asks for
a map but supplies no data, open with this sentence (verbatim, in Chinese):

> “如果您手头已有本地研究区边界或专题数据（如带审图号的标准底图、本地 DEM/栅格），直接告诉我路径即可；如果没有现成数据也完全没关系，我可以直接免梯子为您自动拉取开放行政区划边界和开放地理数据立即开始制图。”

### 6.1 Decision flow

1. **The user already has a boundary file** -> pass it as `local_path` and continue. Accepted:
   `.geojson`, `.json`, `.shp`, `.gpkg`. `local_path` always wins over the local cache and the
   network, and no directory is ever scanned.
2. **The user has no data or asks you to fetch it** -> call `fetch_admin_boundary` with a Chinese
   name (province / city / district) or a 6-digit adcode, then continue the layout. Never ask the
   user to install GDAL, download a boundary package, or run `pip install`: the Aliyun DataV
   GeoAtlas path works from mainland China without a VPN.
3. **Do not substitute an online basemap for a missing study-area layer.** Fetch the boundary
   first, then add the basemap with `position: "bottom"` so Web Mercator never hijacks the CRS.

### 6.2 Arguments and typical calls

| Argument | Meaning |
|---|---|
| `query` | Chinese name (`"甘肃省"`, `"杭州"`, `"杭州市西湖区"`) or a 6-digit adcode (`"620100"`) |
| `include_sub_districts` | `true` fetches `<adcode>_full.json` and returns child `sub_districts` |
| `output_format` | `geojson` (default, works without GDAL), `shapefile`, `gpkg` |
| `target_crs` | `EPSG:4326`, `CGCS2000`, `Albers`, `LCC`, an EPSG code or a PROJ4 string |
| `output_path` | Optional destination file or directory |
| `local_path` | Explicit user boundary file; bypasses cache and network |
| `cache_dir` | Optional override of `~/.geocarto_pro/cache/admin_boundaries` |

```json
{"query": "甘肃省", "include_sub_districts": true, "target_crs": "Albers"}
{"query": "杭州市", "local_path": "<USER_BOUNDARY>.geojson"}
{"query": "330106", "output_format": "gpkg", "target_crs": "CGCS2000", "output_path": "<OUTPUT_DIR>"}
```

### 6.3 Return contract for the next step

- `status`: `local_explicit`, `cache_hit` or `remote_fetched` — tell the user which path was used
  (especially when their own file was honoured).
- `geojson_path`: always WGS84, hand it to `analyze_water_context`, `run_map_qa` or the live bridge.
- `output_path`: the file actually written in the requested format and CRS.
- `bbox_wgs84`: feed it to `analyze_water_context` and `optimize_layout`.
- `sub_districts`: use the names/adcodes for district labels, symbol classes or a locator inset.

### 6.4 Publication guardrail

Open boundaries are analysis/preview grade. When the user mentions journal submission, always
remind them that the final camera-ready map must be redrawn on a standard map with a valid
审图号 (map approval number), keep the South China Sea ten-dash line inset where required, and
verify the boundary against the official 自然资源部标准地图服务 — `fetch_admin_boundary` does not
replace that review.

---

## 7. 一句话直出顶刊研究区概况图默认规范

当用户只说“帮我画 XX 省研究区概况图”时，不要要求用户再写长提示词。直接采用
`top_journal_composite` 预设（`list_academic_templates` 返回的复合预设，别名
`顶刊复合` / `nature` / `stoten` / `study_area` / `top_journal`），并在回复中说明已按顶刊默认执行。
以下 6 条是硬规则：

1. **永不白底孤岛**：铺淡灰山体阴影 `basemap="world_hillshade_light"`（`position=bottom`、
   `blend_mode=multiply`、低透明度），并叠加邻省界/海岸线上下文，绝不做白底孤岛。
2. **连续拉伸配语义标题**：DEM / 人口 / NDVI 等连续拉伸图例标题写 `"高程 (m)"`、
   `"人口密度 (人/km²)"`、`"NDVI"`，绝不写“值 / Value”。
3. **底部横向紧凑图例**：`legend_position="bottom"`、`legend_heading="图例"`、
   `legend_columns=3`（复杂图可 4），`legend_compact=true`；用 `legend_exclude_layers`
   排除 `hillshade`、`graticule`、`locator_frame`、`study_area_extent`、`terrain_profile`
   等辅助图层，图例与经纬网保持 `legend_safe_margin_mm` 安全距离，零空洞。
4. **中国区位满幅淡蓝海洋**：`locator_extent=[73.0, 17.0, 136.0, 54.0]`、
   `locator_background_rgb=[222, 236, 247]`、`locator_full_china=true`，中国陆地与南海诸岛
   完整显示，禁止局部裁剪。
5. **辅助端点不进图例**：经纬网、图廓、指北针、比例尺、剖面端点 `A` / `A'`、辅助连接线
   一律不进图例，只保留真实专题图层。
6. **剖面嵌卡后必做视觉自检**：A-A' 剖面默认
   `generate_terrain_profile(compact=True, font_scale=1.0, palette="hypsometric",
   width_px=1400, height_px=460)`，用 `pro_add_layout_picture` 嵌入 120–150 mm 宽卡片，
   最后必须 `pro_live_export(return_preview=True)` 看图检查字号、端点胶囊、图例、经纬网和
   区位框；发现字号偏小或端点压线时，先调 `font_scale`（1.0–1.3）或重渲染，再导出。

### 7.1 `top_journal_composite` 的 T25 契约名（必须逐字使用）

```json
{
  "basemap": "world_hillshade_light",
  "legend_position": "bottom",
  "legend_heading": "图例",
  "legend_columns": 3,
  "legend_compact": true,
  "legend_exclude_layers": ["hillshade", "graticule", "locator_frame", "study_area_extent", "terrain_profile"],
  "legend_safe_margin_mm": 3.0,
  "locator_extent": [73.0, 17.0, 136.0, 54.0],
  "locator_background_rgb": [222, 236, 247],
  "locator_full_china": true,
  "graticule_style": "ticks_only",
  "graticule_safe_margin_mm": 3.0,
  "recommended_palette": "nature_hypsometric"
}
```

与剖面图联动时使用：`compact=True`、`font_scale=1.0`、`palette="hypsometric"`、
`width_px=1400`、`height_px=460`，并在 `pro_add_layout_picture` 之后立刻
`pro_live_export(return_preview=True)`。这套默认值已固化在
`assets/academic-templates.json` 的 `composite_templates` 中，可直接通过
`list_academic_templates` 读取，无需用户重复描述。

---

## 8. 已有布局原地精修与旧 `.aprx` / `.qgz` 接管规范

当用户对**已有出图**提出局部微调需求——“把 6 个标题字号都调大”“比例尺换 double_line”
“图例改 3 列、字号大一点”“全图字体换成 Times New Roman”“标题往下挪 2 mm”——
**严禁从头重跑 `render_academic_map` / `plan_multipanel_layout` / `assemble_*`
建图或重装配流程**，也不要在现有布局上再叠一层重复元素。直接原地热修。

### 8.1 标准三步闭环

1. **`pro_inspect_layout(layout_name=...)`** — 先透视所有元素名、类型、坐标、字体字号，
   以及比例尺 / 图例 / 指北针 / 经纬网的当前参数。用户自己手工创建的旧 `.aprx`（Pro）或
   `.qgz`（QGIS）布局同样先 inspect，不重建；省略 `layout_name` 时检查当前活动布局。
2. **`pro_batch_tweak_layout(layout_name, edits=[...])`** — 单事务批量改完；只改一个元素时
   也可用 `pro_tweak_layout_element`。选择器三选一：
   - `element_name`：精确命中单个元素；
   - `element_names`：精确命中多个元素；
   - `match_kind` + `match_prefix` / `match_suffix`：按文本/名称模式匹配，例如
     `match_kind: "text"`, `match_suffix: "_heading"` 一次命中 6 个子图标题。
3. **`pro_live_export(return_preview=True)`** — 快速 300 DPI 导出并看图复核字号、对齐、
   图例、比例尺、经纬网与端点胶囊；确认无误后再向用户汇报完成。

### 8.2 一次改 6 个标题 + 换比例尺样式（示例）

```json
{
  "layout_name": "StudyArea_Figure3",
  "edits": [
    {
      "match_kind": "text",
      "match_suffix": "_heading",
      "font_name": "Times New Roman",
      "font_size_pt": 15,
      "bold": true
    },
    {
      "element_name": "scalebar",
      "scalebar_style": "double_line",
      "scalebar_divisions": 5
    },
    {
      "element_name": "legend",
      "legend_columns": 3,
      "legend_title_pt": 11,
      "legend_item_pt": 8.5
    }
  ]
}
```

调用 `pro_batch_tweak_layout` 后立即 `pro_live_export(return_preview=True)`。
若只是单点微调（例如标题下移 2 mm），用 `pro_tweak_layout_element` 即可，同样不需要重装配。

### 8.3 兼容与边界

- 新样式字段只有在调用方传入非 `null` 值时才透传；旧版 bridge 的基本移动 / 改字调用
  保持 100% 兼容，不会因未合入 T27 而报错。
- 不要修改 `.aprx` / `.qgz` 中已有的元素名；`pro_inspect_layout` 返回的名称就是批量选择器
  的依据。ArcGIS Pro 与 QGIS 使用同一套工具名、参数和返回结构，无需切换 MCP 配置。
- 若 inspect 发现目标元素名与预期不符，先修正选择器或改用 `element_names`，不要重建布局。
- 只有用户明确要求“重画 / 换版式 / 换模板 / 从零开始”时，才回到 render / assemble 流程。
