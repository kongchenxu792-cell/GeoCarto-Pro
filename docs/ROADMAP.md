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

## T19｜极端几何场景 300 DPI 压测与动态演示发布（负责：Antigravity · **狭长省域压测已完成，待录 GIF 发版**）

- **目标**：验证防碰撞排版算法（T05）与多面板引擎（T16）在极端几何轮廓下的稳定性，发布 `v0.4.0`。
- **进度与剩余交付**：
  1. **已完成**：狭长斜向省域（**甘肃省**）零本地数据免梯子端到端 300 DPI 实机压测验收通过，浮雕成品图已收入 `docs/images/showcase_gansu_landcover.jpg`；
  2. **待完成**：录制 15–30 秒活 UI 实时驱动演示 GIF 嵌入 `README.md`，并在 C# Add-In 补齐两项实机微改进（`/layout/assemble_academic` 重跑清旧元素 + `/project/ensure` 可选切工程）后发布 GitHub Release `v0.4.0`。
