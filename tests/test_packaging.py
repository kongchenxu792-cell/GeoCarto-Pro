"""Packaging, CLI and backward-compatibility tests for the T18 src layout."""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import geocarto_pro  # noqa: E402
from geocarto_pro import _paths, mcp_server, repo_hygiene_check, setup_mcp  # noqa: E402

PYPROJECT = ROOT / "pyproject.toml"
ASSET_NAMES = ("academic-templates.json", "cartography-rules.json",
               "china-water-context.json", "journal-presets.json")
SCRIPT_MODULES = (
    "admin_boundary_engine", "benchmark_experiments", "cartography_presets",
    "cartography_rules", "classify_engine", "cloud_data_engine", "layout_optimizer",
    "map_qa_checker", "mcp_server", "pro_http_bridge", "repo_hygiene_check", "setup_mcp",
    "smoke_cloud_cog", "spatial_evolution", "standalone_renderer", "template_presets",
    "terrain_profile", "water_context",
)


def child_env(pythonpath=None):
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    env["PYTHONIOENCODING"] = "utf-8"
    if pythonpath is not None:
        env["PYTHONPATH"] = str(pythonpath)
    return env


def run_python(code, timeout=60, cwd=ROOT, pythonpath=None):
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=str(cwd), env=child_env(pythonpath), capture_output=True, text=True,
        encoding="utf-8", timeout=timeout,
    )
    return completed


def run_script(*args, timeout=60, pythonpath=None):
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(ROOT), env=child_env(pythonpath), capture_output=True, text=True,
        encoding="utf-8", timeout=timeout,
    )


def project_version():
    text = PYPROJECT.read_text(encoding="utf-8")
    match = re.search(r'(?m)^version\s*=\s*"([^"]+)"\s*$', text)
    if match is None:
        raise AssertionError("pyproject.toml has no project version")
    return match.group(1)


def project_scripts():
    text = PYPROJECT.read_text(encoding="utf-8")
    section = text.split("[project.scripts]", 1)[1]
    section = re.split(r"\n\[", section, maxsplit=1)[0]
    entries = {}
    for line in section.splitlines():
        match = re.match(r'^\s*([A-Za-z0-9_-]+)\s*=\s*"([^"]+)"\s*$', line)
        if match:
            entries[match.group(1)] = match.group(2)
    return entries


class PackagingContractTests(unittest.TestCase):
    def test_version_is_consistent(self):
        self.assertEqual(geocarto_pro.__version__, project_version())
        self.assertEqual(mcp_server.SERVER_VERSION, project_version())

    def test_console_scripts_are_declared(self):
        self.assertEqual(project_scripts(), {
            "geocarto-mcp": "geocarto_pro.mcp_server:main",
            "geocarto-setup": "geocarto_pro.setup_mcp:main",
            "geocarto-hygiene": "geocarto_pro.repo_hygiene_check:main",
        })
        for target in project_scripts().values():
            module_name, function_name = target.split(":", 1)
            module = __import__(module_name, fromlist=[function_name])
            self.assertTrue(callable(getattr(module, function_name)), target)

    def test_runtime_dependencies_are_numpy_only(self):
        text = PYPROJECT.read_text(encoding="utf-8")
        match = re.search(r"(?m)^dependencies\s*=\s*\[(.*?)\]\s*$", text)
        self.assertIsNotNone(match)
        dependencies = re.findall(r'"([^"]+)"', match.group(1))
        self.assertEqual(dependencies, ["numpy"])

    def test_package_data_declares_all_json_assets(self):
        text = PYPROJECT.read_text(encoding="utf-8")
        self.assertIn("[tool.setuptools.package-data]", text)
        self.assertIn('geocarto_pro = ["assets/*.json"]', text)


class AssetResolutionTests(unittest.TestCase):
    def test_packaged_assets_exist_and_match_canonical_copies(self):
        for name in ASSET_NAMES:
            canonical = ROOT / "assets" / name
            packaged = SRC / "geocarto_pro" / "assets" / name
            self.assertTrue(canonical.is_file(), canonical)
            self.assertTrue(packaged.is_file(), packaged)
            self.assertEqual(
                packaged.read_text(encoding="utf-8"),
                canonical.read_text(encoding="utf-8"),
                name,
            )
            self.assertIsInstance(json.loads(packaged.read_text(encoding="utf-8")), dict)

    def test_composite_template_declares_the_top_journal_defaults(self):
        canonical = json.loads((ROOT / "assets" / "academic-templates.json")
                               .read_text(encoding="utf-8"))
        packaged = json.loads((SRC / "geocarto_pro" / "assets" / "academic-templates.json")
                              .read_text(encoding="utf-8"))
        self.assertEqual(canonical, packaged)
        self.assertEqual(len(canonical["templates"]), 4)
        entries = canonical.get("composite_templates")
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry["name"], "top_journal_composite")
        self.assertEqual(entry["aliases"],
                         ["顶刊复合", "nature", "stoten", "study_area", "top_journal"])
        self.assertEqual(entry["recommended_palette"], "nature_hypsometric")
        from geocarto_pro import terrain_profile
        self.assertIn(entry["recommended_palette"], terrain_profile.PALETTES)
        defaults = entry["layout_defaults"]
        self.assertEqual(defaults["basemap"], "world_hillshade_light")
        self.assertEqual(defaults["legend_position"], "bottom")
        self.assertEqual(defaults["legend_columns"], 3)
        self.assertIn("legend_heading", defaults)
        self.assertIn("legend_exclude_layers", defaults)
        self.assertEqual(defaults["locator_extent"], [73.0, 17.0, 136.0, 54.0])
        self.assertEqual(defaults["locator_background_rgb"], [222, 236, 247])
        self.assertGreater(defaults["graticule_safe_margin_mm"], 0)
        self.assertTrue(entry["profile_defaults"]["compact"])
        self.assertTrue(entry["profile_defaults"]["return_preview"])
        self.assertEqual(entry["profile_defaults"]["palette"], "hypsometric")

    def test_asset_path_uses_repository_copy_in_source_checkout(self):
        for name in ASSET_NAMES:
            self.assertEqual(_paths.asset_path(name), ROOT / "assets" / name)

    def test_asset_path_falls_back_to_bundled_copy_without_repo(self):
        with mock.patch.object(_paths, "find_repo_root", return_value=None):
            for name in ASSET_NAMES:
                resolved = _paths.asset_path(name)
                self.assertEqual(resolved, _paths.PACKAGE_ASSETS_DIR / name)
                self.assertTrue(resolved.is_file(), resolved)

    def test_asset_libraries_import_without_arcpy(self):
        from geocarto_pro import cartography_presets, cartography_rules
        from geocarto_pro import template_presets, water_context

        self.assertTrue(cartography_presets.load_presets()["landcover_systems"])
        self.assertIn("spatial_statistics_palettes", cartography_rules.load_rules())
        self.assertEqual(len(template_presets.list_templates()), 4)
        self.assertEqual(water_context.load_water_index()["schema_version"], 1)


class RepositoryRootTests(unittest.TestCase):
    def test_hygiene_root_is_detected_upward_from_package(self):
        self.assertEqual(repo_hygiene_check.REPO_ROOT, ROOT)
        self.assertIn("src/geocarto_pro/repo_hygiene_check.py",
                      repo_hygiene_check.SELF_TEST_EXEMPT)
        self.assertIn("scripts/repo_hygiene_check.py",
                      repo_hygiene_check.SELF_TEST_EXEMPT)

    def test_root_detection_walks_up_to_pyproject(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
            nested = root / "src" / "pkg"
            nested.mkdir(parents=True)
            self.assertEqual(_paths.find_repo_root(nested), root)

    def test_root_detection_prefers_checkout_marker(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            (root / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")
            (root / "AGENT_SKILL.md").write_text("# demo\n", encoding="utf-8")
            nested = root / "src" / "pkg"
            nested.mkdir(parents=True)
            self.assertEqual(_paths.find_repo_root(nested / "module.py"), root)


class CompatibilityTests(unittest.TestCase):
    def test_all_legacy_import_modes_share_the_package_modules(self):
        code = (
            "import sys\n"
            "sys.path.insert(0, 'scripts')\n"
            "import classify_engine\n"
            "import cartography_rules\n"
            "from scripts import mcp_server\n"
            "import geocarto_pro.classify_engine as pc\n"
            "import geocarto_pro.cartography_rules as pr\n"
            "import geocarto_pro.mcp_server as pm\n"
            "assert classify_engine is pc\n"
            "assert cartography_rules is pr\n"
            "assert mcp_server is pm\n"
            "print('legacy-imports-ok')\n"
        )
        completed = run_python(code)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "legacy-imports-ok")

    def test_package_sibling_imports_cannot_be_shadowed_by_cwd(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "classify_engine.py").write_text(
                "raise RuntimeError('cwd shadow module must not be imported')\n",
                encoding="utf-8")
            completed = run_python(
                "from geocarto_pro import mcp_server\n"
                "print(mcp_server._import_sibling('classify_engine').__name__)\n",
                cwd=folder, pythonpath=SRC)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "geocarto_pro.classify_engine")

    def test_script_wrappers_are_lightweight_forwarders(self):
        for module_name in SCRIPT_MODULES:
            path = ROOT / "scripts" / (module_name + ".py")
            text = path.read_text(encoding="utf-8")
            self.assertLess(len(text), 1800, path)
            self.assertIn("Compatibility launcher", text, path)
            self.assertIn("from geocarto_pro import %s as _impl" % module_name, text)
            self.assertNotIn("def auto_breaks(", text, path)
            self.assertNotIn("def optimize_journal_layout(", text, path)

    def test_legacy_entry_points_still_run(self):
        for relative in ("scripts/mcp_server.py", "scripts/setup_mcp.py",
                         "scripts/repo_hygiene_check.py"):
            completed = run_script(relative, "--help")
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("usage:", completed.stdout.lower(), relative)

    def test_module_entry_points_still_run(self):
        for module_name in ("geocarto_pro.mcp_server", "geocarto_pro.setup_mcp",
                            "geocarto_pro.repo_hygiene_check"):
            completed = run_script("-m", module_name, "--help", pythonpath=SRC)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertIn("usage:", completed.stdout.lower(), module_name)

    def test_mcp_legacy_script_serves_json_rpc(self):
        requests = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}),
        ]) + "\n"
        completed = subprocess.run(
            [sys.executable, "scripts/mcp_server.py", "--no-bridge"],
            cwd=str(ROOT), env=child_env(), input=requests, capture_output=True,
            text=True, encoding="utf-8", timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        responses = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
        self.assertEqual(len(responses), 2)
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], project_version())
        self.assertEqual(len(responses[1]["result"]["tools"]), 20)


class SetupHelperTests(unittest.TestCase):
    def test_source_checkout_config_uses_script_launcher(self):
        config = setup_mcp.build_mcp_config(
            repo_root=ROOT, python_exe="python.exe", port=18765, token="token-123")
        entry = config["mcpServers"]["geocarto-pro"]
        self.assertEqual(entry["command"], "python.exe")
        self.assertTrue(entry["args"][0].endswith("mcp_server.py"))
        self.assertEqual(entry["env"]["GEOCARTO_BRIDGE_TOKEN"], "token-123")

    def test_installed_config_uses_module_launcher(self):
        config = setup_mcp.build_mcp_config(
            repo_root=ROOT / "does-not-exist", python_exe="python.exe")
        entry = config["mcpServers"]["geocarto-pro"]
        self.assertEqual(entry["args"], ["-m", "geocarto_pro.mcp_server"])
        self.assertNotIn("GEOCARTO_BRIDGE_TOKEN", entry["env"])

    def test_installed_config_defaults_to_the_current_interpreter(self):
        with mock.patch.object(setup_mcp, "detect_arcgis_python",
                               side_effect=AssertionError("Pro Python must not be probed")):
            config = setup_mcp.build_mcp_config(repo_root=ROOT / "does-not-exist")
        entry = config["mcpServers"]["geocarto-pro"]
        self.assertEqual(entry["command"], str(Path(sys.executable).resolve()))
        self.assertEqual(entry["args"], ["-m", "geocarto_pro.mcp_server"])

    def test_generate_bridge_token_is_high_entropy(self):
        first = setup_mcp.generate_bridge_token()
        second = setup_mcp.generate_bridge_token()
        self.assertGreaterEqual(len(first), 32)
        self.assertNotEqual(first, second)
        with self.assertRaises(ValueError):
            setup_mcp.generate_bridge_token(8)


if __name__ == "__main__":
    unittest.main()
