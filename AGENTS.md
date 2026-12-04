# GeoCarto-Pro Multi-Agent Engineering Charter (`AGENTS.md`)

**GeoCarto-Pro** 是一个独立开源（MIT License）的 **AI Agent × ArcGIS Pro 3.x 学术制图引擎与原生活 UI 桥接项目**。
本仓库采用 **Git Worktree 并行隔离 + 中枢严格审阅合并** 的多 Agent 协同研发流程。

> **新会话交接必读**：开启新会话时，建议先阅读 [docs/DEV_CONTEXT.md](docs/DEV_CONTEXT.md)（架构快照与核心踩坑实录）、[docs/ROADMAP.md](docs/ROADMAP.md)（下一阶段任务单）；若本机存在未入库的 `LOCAL_CONTEXT.md`，一并读取以恢复本机调试环境上下文。

---

## 1. 团队角色与文件边界

| 角色 | 担当 Agent | 工作分支 | 职责重心 | 允许修改的文件范围 |
| :--- | :--- | :--- | :--- | :--- |
| **中枢架构师 & 验收官** | Antigravity | `main` | 全局架构设计、跨模块接口契约、Code Review、合并 `main`、ArcGIS Pro 300 DPI 实机验收与 GitHub Release 发布 | 全局架构、`AGENTS.md`、`docs/ROADMAP.md`、`README.md`、跨模块集成与发布 |
| **核心引擎与算法工程师** | `code-buddy` | `feat/cb-*` | C# ArcGIS Pro Add-In（`geocarto_addin/*`）、云原生 STAC/COG 与开放行政区划引擎、防碰撞构图与多面板排版算法、独立渲染器 | `geocarto_addin/*`、`scripts/cloud_data_engine.py`、`scripts/admin_boundary_engine.py`、`scripts/layout_optimizer.py`、`scripts/water_context.py`、`scripts/standalone_renderer.py`、`scripts/template_presets.py`、`tests/` |
| **工程底座与规范质检工程师** | `dsh` | `feat/dsh-*` | Python 打包重构（`src/geocarto_pro/`）、分级配色与审图规则库、MCP/HTTP 契约底座、仓库合规巡检、CI/CD 与高覆盖度单元测试 | `pyproject.toml`、`.github/workflows/*`、`scripts/classify_engine.py`、`scripts/cartography_presets.py`、`scripts/cartography_rules.py`、`scripts/map_qa_checker.py`、`scripts/pro_http_bridge.py`、`scripts/mcp_server.py`、`scripts/setup_mcp.py`、`scripts/repo_hygiene_check.py`、`assets/*.json`、`tests/` |

---

## 2. 工程铁律

1. **严格隔离分支开发**：所有执行端必须在独立 Git Worktree 分支上提交清晰规范的 commit，禁止直接操作 `main`。
2. **文件边界清晰**：严格只修改任务书指定的文件范围，避免跨界冲突；涉及公共接口契约变更时先与中枢确认。
3. **零缺失依赖约束**：
   - Python 模块仅允许依赖 **Python 标准库、`numpy`、`requests`** 及延迟导入的 **`osgeo.gdal/ogr/osr`、`arcpy`**；
   - 禁止引入 `rasterio`、`shapely`、`pyproj`、`pystac_client`、`scipy`、`sklearn` 等 ArcGIS Pro 默认环境未预装依赖；
   - 切勿要求用户在 ArcGIS Pro 默认只读的 `arcgispro-py3` 环境中执行 `pip install`。
4. **C# Add-In 零第三方 NuGet 约束**：`geocarto_addin` 仅依赖 .NET 内置库与编译期引用的本机 ArcGIS Pro SDK（`Private=false`），编译必须保持 **0 Warning / 0 Error**。
5. **交差验收标准**：
   - 通过 `python -m compileall -q scripts tests` 语法检查；
   - 通过全量离线 `unittest`（零报错、零跳过核心用例）；
   - 通过 `python scripts/repo_hygiene_check.py`（零密钥泄露、零硬编码本机个人路径、零超大二进制）。

---

## 3. 常用验证命令

```powershell
# 1. 全量 Python 语法与离线单测（建议使用 ArcGIS Pro 内置 Python）
python -m compileall -q scripts tests
python -m unittest discover -s tests

# 2. 仓库安全与合规巡检
python scripts/repo_hygiene_check.py

# 3. 本地编译并打包 ArcGIS Pro Add-In（自动探测 Pro 3.3 - 3.7）
powershell -NoProfile -ExecutionPolicy Bypass -File geocarto_addin\build_addin.ps1
```
