# GeoCarto-Pro — Universal AI Agent Guide (`AGENT_SKILL.md`)

Use this guide whenever an AI Agent (Claude Code, Cursor, Codex, Antigravity, Trae, Windsurf,
Cline, Cherry Studio, or any custom MCP/HTTP agent) drives **ArcGIS Pro 3.x** through the
**GeoCarto-Pro** loopback HTTP Add-In (`GeoCartoBridge v0.3.0`) and MCP server.

---

## 1. Quick Setup on Any Windows Machine with ArcGIS Pro 3.3 – 3.7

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

### Step 2: Connect Your AI Agent via MCP (Recommended)
Add this server entry to your client's MCP configuration (replace `<REPO_PATH>` with your cloned
`GeoCarto-Pro` folder and adjust the ArcGIS Pro Python path if installed elsewhere):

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

If you protect the bridge with a shared secret, set `GEOCARTO_BRIDGE_TOKEN` in both the Windows
environment (before starting ArcGIS Pro) and the MCP `env` block above.

### Step 3: Cross-Machine Connection (Agent on Machine A, ArcGIS Pro on Machine B)
For security, `GeoCartoBridge` listens **only** on loopback (`127.0.0.1`). To drive Pro on another
machine safely, set `GEOCARTO_BRIDGE_TOKEN` on Machine B and open an SSH local port forward from
Machine A:

```powershell
ssh -L 18765:127.0.0.1:18765 <user>@<machine-b-ip>
```

---

## 2. The 15 Built-in MCP Tools

| Tool | Purpose |
|---|---|
| `pro_bridge_status` | Verify ArcGIS Pro is open, inspect maps/layouts/telemetry |
| `discover_local_data` | Scan `GEOCARTO_DATA_ROOT` (offline local DEM/CLCD/WorldPop/admin) & `GEOCARTO_COG_CATALOG` (domestic OSS/COS COG) for VPN-free workflows |
| `analyze_water_context` | Detect coastal ocean / large inland lakes from WGS84 bbox and recommend basemap stack (supports `offline_hillshade_path` for air-gapped machines) |
| `classify_values` | Skew-aware adaptive breaks (`log_ladder_capped`, `jenks`, `zero_centered`, `nice`) |
| `get_thematic_preset` | Academic topic presets (DEM, population, NDVI, nightlight, LST, precipitation, etc.) |
| `get_landcover_table` | Official color tables for ESA WorldCover, Esri LULC, CLCD, CNLUCC |
| `sample_palette` | Interpolate publication color ramps (`ylorrd`, `terrain_dem`, `rdylbu`, `viridis`, etc.) |
| `optimize_layout` | Collision-free placement of locator, legend, scale bar, and north arrow |
| `list_academic_templates` | List original declarative templates (`acta_geographica`, `sci_journal`, etc.) |
| `plan_multipanel_layout` | Plan `study_triple`, `study_pair` (with connectors), `study_inset`, or `small_multiples` grids |
| `get_spatial_stats_symbology` | Ready-to-apply CIM payloads for `Gi_Bin`, `COType` (LISA), GWR diverging, rivers, seats, ten-dash line |
| `run_map_qa` | Run 12 publication & cartographic compliance QA rules before export |
| `cloud_cache_stats` | Inspect local STAC/COG raster hot cache |
| `render_academic_map` | End-to-end plan or live 8-step academic map assembly (supports `auto_basemap=true`) |
| `pro_live_export` | QA-gated 300 DPI PNG/PDF export from live ArcGIS Pro |

---

## 3. Direct Localhost HTTP API (13 Endpoints)

Agents without MCP support can call `http://127.0.0.1:18765` directly (or via
`scripts/pro_http_bridge.py` `ProHttpBridgeClient`):

- `GET /health`, `GET /status`
- `POST /project/ensure`, `POST /project/save`
- `POST /map/create`, `POST /map/add_layer` (supports `position: "top" | "bottom"`, `transparency`, `blend_mode`)
- `POST /layer/style` (7 native CIM renderers: `raster_classify`, `raster_unique`, `polygon_outline`, `polygon_unique`, `polygon_graduated`, `point_symbol`, `line_symbol`)
- `POST /layout/create` (supports `.pagx` import via `template_pagx`)
- `POST /layout/assemble_academic` (single-panel journal layout + `north_arrow_style`, `south_sea_map_name`, `connector_lines`)
- `POST /layout/assemble_multipanel` (multi-panel triple/pair/small-multiples with outer-edge graticules & multi-column legends)
- `POST /layout/save_template` (`.pagx` export), `POST /layout/export` (300 DPI PNG/PDF), `POST /arcpy/run`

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
4. **Resampling Discipline**: Use `bilinear` for continuous rasters (DEM, population, NDVI) and
   `nearest` for categorical land cover (CLCD, ESA WorldCover, CNLUCC).
5. **Visual Inspection Before Completion**: Always export at 300 DPI and inspect the resulting PNG
   for label collisions, legend wrapping, clipped extents, or missing color swatches before
   reporting completion.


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
