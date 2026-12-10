"""Offline tests for ArcGIS Pro / QGIS host detection in ``setup_mcp`` (T30)."""

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from geocarto_pro import setup_mcp as sm  # noqa: E402


def touch(path, data=b"x"):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


class ArcGisPythonTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.folder = Path(self.tempdir.name)

    def test_finds_a_real_arcgis_pro_python(self):
        pro = self.folder / "Pro"
        python = touch(pro / "bin" / "Python" / "envs" / "arcgispro-py3" / "python.exe")
        found = sm.detect_arcgis_python(pro_dir=pro, fallback=False)
        self.assertEqual(Path(found).resolve(), python.resolve())

    def test_fallback_false_returns_none_without_pro(self):
        self.assertIsNone(sm.detect_arcgis_python(
            pro_dir=self.folder / "missing", fallback=False))

    def test_default_fallback_still_returns_a_real_interpreter(self):
        found = sm.detect_arcgis_python(pro_dir=self.folder / "missing")
        self.assertIsNotNone(found)
        self.assertTrue(Path(found).is_file())


class QgisPythonTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.folder = Path(self.tempdir.name)

    def test_windows_qgis_bundle_is_detected(self):
        program_files = self.folder / "Program Files"
        python = touch(program_files / "QGIS 3.44" / "apps" / "Python312" / "python.exe")
        environ = {"ProgramFiles": str(program_files)}
        candidates = sm.qgis_python_candidates(system="Windows", environ=environ)
        self.assertTrue(any(Path(value).resolve() == python.resolve()
                            for value in candidates), candidates)
        found = sm.detect_qgis_python(
            system="Windows", environ=environ, candidates=[str(python)])
        self.assertEqual(Path(found).resolve(), python.resolve())

    def test_windows_osgeo4w_root_is_detected(self):
        root = self.folder / "OSGeo4W64"
        python = touch(root / "apps" / "Python312" / "python.exe")
        environ = {"OSGEO4W_ROOT": str(root)}
        candidates = sm.qgis_python_candidates(system="Windows", environ=environ)
        self.assertIn(str(python), candidates)
        found = sm.detect_qgis_python(
            system="Windows", environ=environ, candidates=[str(python)])
        self.assertEqual(Path(found).resolve(), python.resolve())

    def test_macos_qgis_app_bundle_is_detected(self):
        home = self.folder / "home"
        python = touch(home / "Applications" / "QGIS 3.44.app" / "Contents"
                       / "MacOS" / "bin" / "python3")
        environ = {"HOME": str(home)}
        candidates = sm.qgis_python_candidates(system="Darwin", environ=environ)
        self.assertTrue(any(Path(value).resolve() == python.resolve()
                            for value in candidates), candidates)
        found = sm.detect_qgis_python(
            system="Darwin", environ=environ, candidates=[str(python)])
        self.assertEqual(Path(found).resolve(), python.resolve())

    def test_linux_generic_probe_accepts_or_rejects(self):
        python = touch(self.folder / "python3")
        accepted = sm.detect_qgis_python(
            system="Linux", candidates=[], generic_candidates=[str(python)],
            probe=lambda executable: True)
        self.assertEqual(Path(accepted).resolve(), python.resolve())
        rejected = sm.detect_qgis_python(
            system="Linux", candidates=[], generic_candidates=[str(python)],
            probe=lambda executable: False)
        self.assertIsNone(rejected)

    def test_qgis_launcher_hints(self):
        bat = touch(self.folder / "Program Files" / "QGIS 3.44" / "bin"
                    / "python-qgis.bat")
        environ = {"ProgramFiles": str(self.folder / "Program Files")}
        hints = sm.qgis_launcher_hints(system="Windows", environ=environ)
        self.assertIn(str(bat.resolve()), hints)
        override = sm.qgis_launcher_hints(candidates=[str(bat)])
        self.assertEqual(override, [str(bat.resolve())])

    def test_qgis_python_candidates_honours_explicit_env(self):
        python = touch(self.folder / "custom-qgis-python.exe")
        candidates = sm.qgis_python_candidates(
            system="Linux", environ={"QGIS_PYTHON_EXECUTABLE": str(python)})
        self.assertEqual(candidates[0], str(python))


class DetectMcpHostTests(unittest.TestCase):
    def test_auto_prefers_arcgis_pro(self):
        result = sm.detect_mcp_host(
            "auto", arcgis_probe=lambda: "/pro/python",
            qgis_probe=lambda: "/qgis/python")
        self.assertEqual(result["detected_host"], "arcgis_pro")
        self.assertEqual(result["python_exe"], "/pro/python")
        self.assertEqual(result["pro_python"], "/pro/python")
        self.assertEqual(result["qgis_python"], "/qgis/python")
        self.assertEqual(result["requested_host"], "auto")

    def test_auto_falls_back_to_qgis(self):
        result = sm.detect_mcp_host(
            "auto", arcgis_probe=lambda: None,
            qgis_probe=lambda: "/qgis/python")
        self.assertEqual(result["detected_host"], "qgis")
        self.assertEqual(result["python_exe"], "/qgis/python")
        self.assertEqual(result["pro_python"], None)

    def test_auto_falls_back_to_generic_with_both_hosts_in_hint(self):
        result = sm.detect_mcp_host(
            "auto", arcgis_probe=lambda: None, qgis_probe=lambda: None)
        self.assertEqual(result["detected_host"], "generic")
        self.assertTrue(Path(result["python_exe"]).is_file())
        joined = " ".join(result["warnings"])
        self.assertIn("GeoCartoBridge.esriAddinX", joined)
        self.assertIn("geocarto_qgis.zip", joined)
        self.assertIn("127.0.0.1:18765", joined)

    def test_forced_pro_does_not_probe_qgis(self):
        qgis_called = []
        result = sm.detect_mcp_host(
            "pro", arcgis_probe=lambda: None,
            qgis_probe=lambda: qgis_called.append(True) or "/qgis/python")
        self.assertEqual(result["detected_host"], "generic")
        self.assertIsNone(result["qgis_python"])
        self.assertEqual(qgis_called, [])
        self.assertTrue(any("ArcGIS Pro Python was not detected" in warning
                            for warning in result["warnings"]))

    def test_forced_qgis_does_not_probe_pro(self):
        pro_called = []
        result = sm.detect_mcp_host(
            "qgis", arcgis_probe=lambda: pro_called.append(True) or "/pro/python",
            qgis_probe=lambda: None)
        self.assertEqual(result["detected_host"], "generic")
        self.assertIsNone(result["pro_python"])
        self.assertEqual(pro_called, [])
        self.assertTrue(any("QGIS Python was not detected" in warning
                            for warning in result["warnings"]))

    def test_invalid_host_raises(self):
        with self.assertRaises(ValueError):
            sm.detect_mcp_host("arcgis")


class BuildConfigTests(unittest.TestCase):
    def test_explicit_python_wins_and_host_is_validated(self):
        config = sm.build_mcp_config(
            repo_root=ROOT, python_exe="/custom/python", host="qgis")
        entry = config["mcpServers"]["geocarto-pro"]
        self.assertEqual(entry["command"], "/custom/python")
        self.assertEqual(Path(entry["args"][0]).parts[-2:],
                         ("scripts", "mcp_server.py"))
        with self.assertRaises(ValueError):
            sm.build_mcp_config(repo_root=ROOT, python_exe="python", host="bad")

    def test_source_checkout_uses_the_detected_host_python(self):
        detected = {"detected_host": "qgis", "python_exe": "/qgis/python",
                    "pro_python": None, "qgis_python": "/qgis/python",
                    "hints": [], "warnings": []}
        with mock.patch.object(sm, "detect_mcp_host", return_value=detected) as detect:
            config = sm.build_mcp_config(repo_root=ROOT, host="qgis")
        entry = config["mcpServers"]["geocarto-pro"]
        self.assertEqual(entry["command"], "/qgis/python")
        self.assertEqual(Path(entry["args"][0]).parts[-2:],
                         ("scripts", "mcp_server.py"))
        detect.assert_called_once_with("qgis")

    def test_installed_wheel_mode_never_probes_hosts(self):
        with mock.patch.object(sm, "detect_mcp_host",
                               side_effect=AssertionError("must not probe")):
            config = sm.build_mcp_config(repo_root=ROOT / "does-not-exist")
        entry = config["mcpServers"]["geocarto-pro"]
        self.assertEqual(Path(entry["command"]).resolve(),
                         Path(sys.executable).resolve())
        self.assertEqual(entry["args"], ["-m", "geocarto_pro.mcp_server"])

    def test_config_shape_and_utf8_environment_defaults(self):
        config = sm.build_mcp_config(
            repo_root=ROOT, python_exe="python.exe", port=19000,
            token="token-123", data_root="/data", host="auto")
        entry = config["mcpServers"]["geocarto-pro"]
        self.assertEqual(entry["env"], {
            "GEOCARTO_BRIDGE_PORT": "19000",
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            "GEOCARTO_BRIDGE_TOKEN": "token-123",
            "GEOCARTO_DATA_ROOT": "/data",
        })

    def test_utf8_environment_defaults_without_optional_fields(self):
        config = sm.build_mcp_config(repo_root=ROOT, python_exe="python.exe")
        env = config["mcpServers"]["geocarto-pro"]["env"]
        self.assertEqual(env["PYTHONUTF8"], "1")
        self.assertEqual(env["PYTHONIOENCODING"], "utf-8")
        self.assertEqual(env["GEOCARTO_BRIDGE_PORT"], "18765")


class MainCliTests(unittest.TestCase):
    @staticmethod
    def _config():
        return {
            "mcpServers": {
                "geocarto-pro": {
                    "command": "/qgis/python",
                    "args": ["/repo/scripts/mcp_server.py"],
                    "env": {"GEOCARTO_BRIDGE_PORT": "18765"},
                }
            }
        }

    def test_qgis_diagnostics_and_online_health(self):
        detected = {
            "requested_host": "qgis", "detected_host": "qgis",
            "python_exe": "/qgis/python", "pro_python": None,
            "qgis_python": "/qgis/python",
            "hints": ["/qgis/bin/python-qgis.bat"], "warnings": [],
        }
        health = {"host": "qgis", "qgis_version": "3.44.9", "project_open": True}
        with mock.patch.object(sm, "detect_mcp_host", return_value=detected), \
                mock.patch.object(sm, "build_mcp_config", return_value=self._config()), \
                mock.patch.object(sm, "probe_bridge_health", return_value=health):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                exit_code = sm.main(["--host", "qgis", "--port", "18765"])
        output = stream.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertIn("Detected Host     : qgis", output)
        self.assertIn("QGIS Python       : /qgis/python", output)
        self.assertIn("python-qgis.bat", output)
        self.assertIn("QGIS Bridge       : [ONLINE] QGIS 3.44.9", output)

    def test_offline_message_mentions_both_hosts(self):
        detected = {
            "requested_host": "auto", "detected_host": "generic",
            "python_exe": sys.executable, "pro_python": None,
            "qgis_python": None, "hints": [], "warnings": [],
        }
        config = {
            "mcpServers": {
                "geocarto-pro": {
                    "command": sys.executable,
                    "args": ["-m", "geocarto_pro.mcp_server"],
                    "env": {},
                }
            }
        }
        with mock.patch.object(sm, "detect_mcp_host", return_value=detected), \
                mock.patch.object(sm, "build_mcp_config", return_value=config), \
                mock.patch.object(sm, "probe_bridge_health", return_value=None):
            stream = io.StringIO()
            with contextlib.redirect_stdout(stream):
                exit_code = sm.main(["--host", "auto"])
        output = stream.getvalue()
        self.assertEqual(exit_code, 0)
        self.assertIn("GeoCartoBridge.esriAddinX", output)
        self.assertIn("geocarto_qgis.zip", output)
        self.assertIn("127.0.0.1:18765", output)

    def test_host_choices_are_in_help(self):
        stream = io.StringIO()
        with contextlib.redirect_stdout(stream):
            with self.assertRaises(SystemExit) as caught:
                sm.main(["--help"])
        self.assertEqual(caught.exception.code, 0)
        output = stream.getvalue()
        self.assertIn("--host", output)
        self.assertIn("qgis", output)


if __name__ == "__main__":
    unittest.main()
