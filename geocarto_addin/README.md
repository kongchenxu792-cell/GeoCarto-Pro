# GeoCarto HTTP Bridge（ArcGIS Pro Add-In）

一个 100% 自研、零第三方 NuGet 依赖的 ArcGIS Pro Add-In。它在 Pro 进程内启动一个**仅监听环回地址**的
HTTP 服务，把"在当前打开的 Pro 界面里实时建模、随时用鼠标精修"的能力开放给本机的 Python 客户端
（`scripts/pro_http_bridge.py` 的 `ProHttpBridgeClient`）与 MCP Server。

- 命名空间：`GeoCartoBridge`，独立自研架构，基于标准 Localhost HTTP + JSON 信封通信。
- 协议：与 `pro_http_bridge.py` 的端点、统一 JSON 信封和错误码逐条对齐；v0.7.0 提供 **17 个端点**（新增 `POST /layout/inspect` 与 `POST /layout/batch_tweak`）
  与 9 类原生 CIM 图层符号化（含空间统计冷热点/LISA、GWR 分级面、分级水系、驻地点符号与多图框学术版面）。
- 依赖：只有 .NET 内置库（`HttpListener`、`System.Text.Json`、`CryptographicOperations`）和本机 ArcGIS Pro
  自带的官方 SDK 程序集（编译期引用，`Private=false`，不随包分发）。

## 源码结构

| 文件 | 职责 |
| --- | --- |
| `GeoCartoBridge.csproj` | 工程文件：注册表读取 Pro 安装目录、6+1 个官方 SDK 引用、框架版本检查 |
| `Config.daml` | Add-In 元数据与 Ribbon 注册：`<modules><insertModule autoLoad="true">` → `<groups><group>` / `<controls><button>`（Esri DAML 区分大小写） |
| `BridgeContract.cs` | 协议常量（15 个端点、错误码、环境变量名、Agent 请求头）、JSON 信封、请求体校验、`BridgeException` |
| `IProOperationExecutor.cs` | HTTP 层与 Pro 操作层之间的接口（15 个方法） |
| `BridgeEnvironment.cs` | 环境变量（端口、Token）、会话文件路径、日志 |
| `HttpBridgeServer.cs` | 纯 HTTP 层：`HttpListener`、常量时间鉴权、Agent 请求头解码、路由、信封、会话文件、请求遥测；不含任何 Pro 类型 |
| `BridgeTelemetry.cs` | 线程安全环形队列（最近 200 条）、请求计数、执行中活动、Agent 身份、15 端点中文步骤名、错误码中文诊断、`bridge.log` 追加、`Updated` 事件、Token 脱敏 |
| `ProOperations.cs` | `IProOperationExecutor` 的 Pro SDK 实现（15 个端点）；Pro 访问在 `QueuedTask.Run` 内，工程生命周期与窗格创建走 WPF UI 线程 |
| `AcademicLayoutBuilder.cs` | `/layout/assemble_academic` 的原生学术要素装配（图廓、图框、标题、注记、图例、比例尺、指北针、区位图），并套用 `template_style`（比例尺单位/分格、图例条目、经纬网样式、注记与图廓参数） |
| `BridgeConsoleWindow.cs` | 纯 C# WPF 非模态控制台：服务/Agent 双状态卡片、实时步骤进度、故障诊断横幅、中文日志表、置顶开关 |
| `GeoCartoModule.cs` | Pro 启动时启服务、退出时停服务；异常只记日志，不影响 Pro |
| `StatusButton.cs` | Ribbon 按钮：弹出监听地址、Token 是否启用、请求数、工程状态 |
| `build_addin.ps1` | 一键编译并打包为 `dist\GeoCartoBridge.esriAddinX` |
| `selfcheck/` | 自检宿主：在 Pro 之外用内存执行器跑真实的 `HttpBridgeServer`，供 Python 客户端联调（不打包） |

## 端点

| 方法 | 路径 | 说明 | 主要错误码 |
| --- | --- | --- | --- |
| GET | `/health` | 存活、Pro 版本、Add-In 版本、是否已打开工程 | `AUTH_FAILED` |
| GET | `/status` | 工程路径、地图、布局、活动视图；停在启动页时 `project_open=false` | `AUTH_FAILED` |
| POST | `/project/ensure` | 已有工程则直接返回；停在启动页时打开 `aprx_path` 或 `create_if_missing` 新建工程；显式传入 `switch_project=true` 且 `aprx_path` 与当前工程不同时，在 Pro UI 线程切换工程 | `NO_OPEN_PROJECT` (409) |
| POST | `/map/create` | `MapFactory.CreateMap`，可清默认底图，并在 UI 打开地图窗格 | `NO_OPEN_PROJECT` |
| POST | `/map/add_layer` | `LayerFactory.CreateLayer`，`data_path` 支持相对路径、本机路径与 http(s) URL；支持 `layer_name`、`visible` | `MAP_NOT_FOUND` (404) |
| POST | `/layout/create` | `LayoutFactory.CreateLayout`（毫米），`open_view` 时打开布局窗格 | `NO_OPEN_PROJECT` |
| POST | `/layout/export` | `PNGFormat` / `PDFFormat` 导出，校验 `dpi > 0` | `LAYOUT_NOT_FOUND` (404) |
| POST | `/project/save` | `Project.Current.SaveAsync()` | `NO_OPEN_PROJECT` (409) |
| POST | `/arcpy/run` | 白名单动作映射到固定 GP 工具 | `UNSUPPORTED_ACTION` (400) |
| POST | `/layer/style` | 9 类原生 CIM 渲染：分级 / 唯一值 / 连续拉伸 / 空心边界 / 斜线阴影 / 多形状点位 / 分级水系与沿线标注 | `LAYER_NOT_FOUND` (404)、`INVALID_REQUEST` (400) |
| POST | `/layout/assemble_academic` | 在指定布局上装配原生可拖改的学术要素，可带 `template_style` | `LAYOUT_NOT_FOUND` (404)、`MAP_NOT_FOUND` (404) |
| POST | `/layout/save_template` | 用 `Layout.SaveAsFile` 把布局保存为 `.pagx`，返回真实字节数 | `LAYOUT_NOT_FOUND` (404)、`EXPORT_FAILED` (500) |
| POST | `/layout/assemble_multipanel` | 装配多图框学术组合版面（三联研究区/双联引线/南海插图/多期网格，含外缘经纬网与多列图例）；`clear_existing` 默认装配前清空旧元素 | `LAYOUT_NOT_FOUND` (404)、`INVALID_REQUEST` (400) |
| POST | `/layout/tweak_element` | 按元素名热修平移/尺寸/文本/显隐（可同步 `<name>_background`），无需整版重拼 | `LAYOUT_NOT_FOUND` (404)、`ELEMENT_NOT_FOUND` (404)、`INVALID_REQUEST` (400) |
| POST | `/layout/add_picture` | 把本地 PNG/JPG/BMP/TIFF（高程剖面 A-A'、统计嵌板）按 `rect` 插入布局，可带白底细边框卡片 | `LAYOUT_NOT_FOUND` (404)、`INVALID_REQUEST` (400)、`PICTURE_FAILED` (500) |

统一信封：`{"ok": bool, "api_version": "1.0", "data": ..., "error": {"code", "message"} | null, "elapsed_ms": number}`。
通用错误码：`AUTH_FAILED` (401)、`INVALID_JSON` (400)、`INVALID_REQUEST` (400)、`NOT_FOUND` (404)、
`METHOD_NOT_ALLOWED` (405)、`INTERNAL_ERROR` (500)、`LAYER_NOT_FOUND` (404)、`STYLE_FAILED` (500)、
`LAYOUT_ASSEMBLE_FAILED` (500)。

`GET /status` 保持原有五个字段（`project_open`、`project_path`、`maps`、`layouts`、`active_view`）不变，
新增 `requests_total`、`requests_failed`、`recent_logs`（最近 20 条脱敏记录，含 `timestamp`/`method`/`path`/
`status`/`elapsed_ms`/`ok`/`error_code`/`summary`/`step_desc`/`agent_name`/`diagnostic`）、`agent_connected`
（最近 300 秒内有请求）、`agent_name`、`last_agent_seen` 与 `current_activity`（执行中的请求，空闲为 `null`；
`/status`、`/health` 这类监控请求不会把自己当作当前活动）。

**Agent 身份与进度头**（可选、全端点通用，UTF-8 URL 百分号编码）：`X-Agent-Name`、`X-Agent-Version`、
`X-Step-Desc`。Add-In 用 `Uri.UnescapeDataString` 解码，畸形转义回退为原始值，绝不因此报错。

### `/layer/style` 请求体

| 字段 | 说明 |
| --- | --- |
| `map_name` / `layer_name` / `style_kind` | 必填；`style_kind` 为 `raster_classify`、`raster_unique`、`raster_stretch`、`polygon_outline`、`polygon_unique`、`polygon_graduated`、`polygon_hatch`、`point_symbol`、`line_symbol` |
| `breaks` / `labels` / `colors` | `raster_classify`：严格递增断点、可选逐级标签、逐级 RGB |
| `unique_values` | `raster_unique`：`[[code, label, [r, g, b]], ...]` |
| `outline_rgb` / `outline_width_pt` | `polygon_outline`：空心填充 + 指定边线颜色与线宽（默认 `[25,25,25]` / `1.2`） |
| `min_value` / `max_value` / `label_low` / `label_high` | `raster_stretch`：自定义拉伸上下限与连续色条两端标签（默认 `MinimumMaximum` + `bilinear`） |
| `marker_style` | `point_symbol`：`circle` / `double_circle` / `square` / `triangle` / `diamond` / `star` / `cross` / `plus`（`city_seat` 兼容保留） |
| `label_field` / `label_font` / `label_size_pt` / `label_color_rgb` | 点/线/面标注；线要素使用白晕圈 + 沿线弯曲放置 |
| `hatch_rgb` / `hatch_angle_deg` / `hatch_separation_pt` / `hatch_width_pt` | `polygon_hatch`：斜线颜色（默认同 `outline_rgb`）、角度（45°）、间距（4.5 pt）、线宽（0.8 pt） |
| `fill_rgb` / `fill_alpha` | 面状底层填充；`polygon_hatch` 默认透明（`fill_alpha=0`） |
| `transparency` / `resampling` / `blend_mode` | 可选：透明度 0..100、`bilinear`/`nearest`/`cubic` 重采样、`multiply` 等融合模式 |

返回：`{"map","layer","style_kind","classes","styled":true}`。

### `/layout/assemble_academic` 请求体

`layout_name`、`map_name`、`title` 必填；`locator_map_name`、`english`、`font`、`latin_font`、
`legend_title`、`source_note`、`crs_note`、`frame_rect`（默认 `[25.8, 22.8, 368.4, 242.4]` 毫米）、
`data_extent`、`placements`（`locator`/`legend`/`scalebar`/`north_arrow` 的 `{"rect":[x,y,w,h]}`）、
`double_neatline`、`graticule`、`open_view`、`clear_existing`（默认 `true`，装配前先删除布局中已有元素，
避免上一次的旧图例透出残影）可选；`template_style`（可选对象）支持 `scalebar_unit`
（`kilometers`/`meters`）、`scalebar_divisions`、`scalebar_subdivisions`、`legend_show_layer_name`、
`legend_show_heading`、`legend_title_pt`、`legend_item_pt`、`graticule_style`（`grid`/`ticks_only`/`none`）、
`note_offset_mm`（默认 11.0）、`title_pt`、`title_offset_mm`、`neatline_outer_pt`、`neatline_inner_pt`、
`neatline_gap_mm`。返回
`{"layout","map","map_frame","elements_created","cleared_elements","warnings","assembled":true}`；单个装饰件失败
（例如中文版 Pro 没有对应的 `ArcGIS 2D` Style 项）只写入 `warnings`，不影响主图框与其余要素。

### `/layout/tweak_element` 请求体

`layout_name`、`element_name` 必填（如 `title` / `legend` / `scalebar` / `north_arrow` / `locator_frame`）；
以下微调字段至少传一个：`dx_mm`/`dy_mm`（相对平移）、`x_mm`/`y_mm`/`width_mm`/`height_mm`（绝对定位与尺寸）、
`text`（只支持 TextElement）、`visible`（布尔显隐）。`include_background` 默认 `true`，若存在同名
`<element_name>_background` 背景框，会同步平移与显隐。返回
`{"layout","element","x_mm","y_mm","width_mm","height_mm","visible","text","tweaked":true}`；
元素不存在返回 `404 ELEMENT_NOT_FOUND`（错误消息含可用元素名）。

### `/layout/add_picture` 请求体

`layout_name`、`image_path`（本地 PNG/JPG/BMP/TIFF）、`rect`（`[x_mm, y_mm, width_mm, height_mm]`）必填；
`name` 默认 `picture`。可选 `border_rgb` / `border_width_pt` / `background_rgb` 生成白底细边框卡片，
用于高程剖面 A-A' 或外部统计图嵌板。返回
`{"layout","element","image_path","rect","card","created":true}`；缺失图片或非法 rect 为 400。

## 实时状态与日志窗口

Ribbon 的 **GeoCarto HTTP Bridge** 按钮打开（或置顶）非模态 WPF 控制台：

- **顶部双卡片**：左侧插件服务（在线/离线灯、监听地址、Token、Pro 版本、工程路径、请求总计/成功/失败）；
  右侧 Agent 卡片（绿灯"已连接 Agent：<名称>"或灰灯"等待 Agent 接入…"，附最近通信时间）。
- **中部实时进度**：有请求执行时显示"⏳ 正在执行：<中文步骤说明>"并播放进度动画；空闲时显示最近一步结果。
- **故障诊断横幅**：最近一次请求失败或带 `warnings` 时变红/橙，写明出错步骤、具体原因与排查建议。
- **中文步骤日志**：时间 / Agent / 步骤说明 / 状态 / 耗时(ms) / 诊断(详情)，新请求自动滚动；底部提供
  刷新状态、打开日志目录、复制连接地址、复制 MCP 配置、清空列表、置顶窗口与关闭。

窗口订阅 `BridgeTelemetry.Updated` 实时刷新，不阻塞在 Pro 里继续操作地图；所有记录与 `bridge.log`
均不含明文 Token。

`/arcpy/run` 的白名单（请求里只能出现动作名和参数值，工具名由 Add-In 决定）：

| action | GP 工具 | 参数键（按顺序） |
| --- | --- | --- |
| `clip` | `Clip_analysis` | `in_features`, `clip_features`, `out_feature_class` |
| `project` | `Project_management` | `in_dataset`, `out_dataset`, `out_coordinate_system` |
| `build_pyramids` | `BuildPyramids_management` | `in_raster_dataset` |
| `calculate_statistics` | `CalculateStatistics_management` | `in_raster_dataset`, `xdim`, `ydim` |

## 安全设计

- **仅环回**：只绑定 `http://127.0.0.1:<port>/`（个别 Windows 策略只允许非提权进程绑定 `localhost` 名称时，
  退回到 `http://localhost:<port>/`，仍是环回接口）。
- **可选鉴权**：设置环境变量 `GEOCARTO_BRIDGE_TOKEN` 后，每个请求都必须带相同的 `X-Bridge-Token` 头，
  用 `CryptographicOperations.FixedTimeEquals` 常量时间比较，失败返回 `401 AUTH_FAILED`。
- **不落盘 Token**：会话发现文件只含 `pid`、`port`、`api_version`、`started_at`。
- **无任意执行**：`/arcpy/run` 只能触发上表 4 个固定工具；没有脚本、命令行或任意工具名入口。
- **不拖垮 Pro**：每个请求在独立任务上处理，任何异常都变成 `500 INTERNAL_ERROR` 信封；监听器出错只记日志。

## 配置

| 环境变量 | 含义 | 默认 |
| --- | --- | --- |
| `GEOCARTO_BRIDGE_PORT` | 监听端口（1–65535，非法值回退默认并记日志） | `18765` |
| `GEOCARTO_BRIDGE_TOKEN` | 共享密钥；不设置则不鉴权 | 未设置 |

环境变量对 ArcGISPro.exe 生效才算数（系统/用户级环境变量，或从设好的终端启动 Pro）。
运行时文件在 `%LOCALAPPDATA%\GeoCartoBridge\`：`session.json`（启动时写、停止时删）与 `bridge.log`。

## 构建与安装

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File geocarto_addin\build_addin.ps1
# 可选：-ArtifactsPath <dir>（bin/obj 输出目录）  -OutDir <dir>（包输出目录）  -SkipSelfCheck
```

脚本流程：注册表 `HKLM\SOFTWARE\ESRI\ArcGISPro@InstallDir` 定位 Pro（缺失时用标准目录
`C:\Program Files\ArcGIS\Pro\`）→ 读取 Pro 实际运行的 .NET 版本 → `dotnet build -c Release` →
把 `Config.daml`（`desktopVersion` 改写为本机 Pro 的主次版本号，可用 `-DesktopVersion` 覆盖）与
`Install/GeoCartoBridge.dll` 打成标准 ZIP（`.esriAddinX`）。包内**绝不包含**
`ArcGIS.*.dll`。编译中间产物默认全部落在已被 git 忽略的 `geocarto_addin\obj\`（`-ArtifactsPath` 可改），
包输出到 `geocarto_addin\dist\`；脚本最后输出 `addinx=`、`target=`、`selfcheck=` 等 `key=value` 行供自动化使用。

安装：在 ArcGIS Pro 的 **Add-In Manager** 里选择 *Project > Add Folder / Add From File*，
指向 `geocarto_addin\dist\GeoCartoBridge.esriAddinX`，或在启动页 *Configure* 中添加。安装后 Ribbon 的
Add-In 选项卡出现 **GeoCarto Bridge → GeoCarto HTTP Bridge** 按钮；模块随 Pro 自动加载。

Python 侧：

```python
from scripts.pro_http_bridge import ProHttpBridgeClient
client = ProHttpBridgeClient(port=18765)            # 设了 Token 时再加 token="..."
print(client.health())
print(client.create_map("研究区", clear_default_basemaps=True))
```

## 目标框架说明

`GeoCartoBridge.csproj` 的默认目标框架是 `net8.0-windows`（ArcGIS Pro 3.3 – 3.5 运行在 .NET 8）。
ArcGIS Pro 3.7 运行在 **.NET 10**，其 SDK 程序集引用 `System.Runtime 10.0`，C# 编译器拒绝从更旧的框架
引用它们（CS1705）。因此构建脚本读取 Pro 自带的 `bin\ArcGISPro.runtimeconfig.json`，把目标框架设为
Pro 实际使用的版本（本机为 `net10.0-windows`）；框架不匹配时工程会给出一条明确的错误而不是上千行
MSB3277/CS1705 噪音。

## 自检（无需打开 Pro）

```powershell
dotnet <artifacts>\bin\SelfCheck\release\GeoCartoBridge.SelfCheck.dll 0
```

自检宿主用内存执行器运行真实的 `HttpBridgeServer`，打印 `LISTENING <port>` 后等待标准输入关闭。
`tests/test_addin_build.py` 会启动它，验证 15 个端点、Agent 遥测、`.pagx` 模板与错误码（Python 客户端部分覆盖其 13 个 POST 端点）。

## 已知限制 / 待实机确认

- Pro SDK 调用（建图、加图层、建布局、导出、GP）与窗格打开只能在真实 ArcGIS Pro 进程内验证；本仓库的
  自动化测试覆盖到 HTTP 层与请求校验为止（执行器为内存实现）。
- `ProApp.Panes.CreateMapPaneAsync / CreateLayoutPaneAsync` 经 `OnUiThreadAsync` 派发到 WPF UI 线程，
  避免 Pro 记录 "Needs to run on the GUI thread"；失败只记日志、不影响接口返回，请在 Pro 实机上确认窗格确有打开。
- `/layout/export` 的 `output_path` 与 `/map/add_layer` 的 `data_path` 是本机路径，由调用方负责；服务只监听环回，
  如需限制其他本机进程访问请设置 `GEOCARTO_BRIDGE_TOKEN`。
- 地图/布局重名时由 Pro 自动改名，接口返回的是 Pro 最终采用的名称。
