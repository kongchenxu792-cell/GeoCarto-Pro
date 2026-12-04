# GeoCarto-Pro 独立演进路线图与任务分派（v0.4.0 Sprint）

GeoCarto-Pro 聚焦 **AI Agent × ArcGIS Pro 活 UI 学术出版级制图** 核心赛道。以下为 v0.4.0 阶段的独立研发任务清单与多 Agent 分派边界。

---

## T17｜免梯子开放行政区划与研究区边界引擎（分派：`code-buddy`）

- **目标**：彻底消除制图流程对外部本地底图包的依赖，让任意用户开箱即用即可获取中国省/市/县三级标准研究区边界。
- **工作分支**：`feat/cb-admin-boundary`
- **允许修改范围**：`scripts/admin_boundary_engine.py`（新建）、`scripts/cloud_data_engine.py`、`scripts/mcp_server.py`、`tests/test_admin_boundary.py`（新建）、`AGENT_SKILL.md`
- **核心交付**：
  1. 对接国内直连免梯子的开放地理接口（阿里云 DataV GeoAtlas）与用户本地 `GEOCARTO_DATA_ROOT` 优先级回退；
  2. 支持按中文名称（如 `"杭州市"`、`"甘肃省"`）或 6 位行政区划代码拉取边界并缓存为本地 GeoJSON，利用 `osgeo.ogr/osr` 自动转为 Shapefile/GeoPackage 并投影至研究区适用的 Albers / CGCS2000 坐标系；
  3. 注册第 16 个 MCP 工具 `fetch_admin_boundary`，支持离线 mock 单测全绿。

---

## T18｜标准 Python 包结构重构与 Pro 3.3–3.5 兼容性加固（分派：`dsh`）

- **目标**：补齐成熟开源项目的工程基建，支持 `pip install -e .` 标准安装与更低上手门槛。
- **工作分支**：`feat/dsh-packaging-and-ci`
- **允许修改范围**：`pyproject.toml`、`src/geocarto_pro/*`（新建）、`scripts/`（保留兼容转发层）、`.github/workflows/ci.yml`、`tests/`、`README.md`
- **核心交付**：
  1. 搭建标准 `src/geocarto_pro/` 包结构并暴露 CLI 入口（`geocarto-mcp`、`geocarto-setup`、`geocarto-hygiene`），同时保留 `scripts/*.py` 100% 向后兼容；
  2. 完善 GitHub Actions CI（Python 3.10 / 3.11 矩阵 + `pip install -e .` 冒烟 + `repo_hygiene_check.py`）；
  3. 在文档与 `setup_mcp.py` 中强化默认 Token 安全引导，并梳理 ArcGIS Pro 3.3–3.5（`net8.0-windows`）与 3.7（`net10.0-windows`）双目标构建发布清单。

---

## T19｜极端几何场景 300 DPI 压测与动态演示发布（负责：Antigravity）

- **目标**：验证防碰撞排版算法（T05）与多面板引擎（T16）在极端几何轮廓下的稳定性，发布 `v0.4.0`。
- **核心交付**：
  1. 选取 **狭长省域（甘肃省）** 与 **多岛屿/高密度区县** 场景，在纯单插件环境（仅启用 `GeoCartoBridge`）下完成端到端 300 DPI 实机出图验收；
  2. 录制 15–30 秒活 UI 实时驱动演示 GIF 嵌入 `README.md`；
  3. 合并 T17/T18 并发布 GitHub Release `v0.4.0`。
