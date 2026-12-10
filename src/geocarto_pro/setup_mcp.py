"""Zero-friction MCP configuration generator for ArcGIS Pro or QGIS on any OS.

``--host auto`` (default) probes an ArcGIS Pro ``arcgispro-py3`` Python first,
then a QGIS-bundled Python (Windows / macOS), then a generic interpreter that
already imports ``qgis``/``osgeo`` (Linux), and finally falls back to the current
``sys.executable``.  ``--host pro`` and ``--host qgis`` force one probe order.
The MCP server itself only needs the standard library + NumPy, so either host can
drive the same 22 tools over the shared ``127.0.0.1:18765`` bridge protocol.

Pure Python standard library; zero third-party dependencies.
"""

import argparse
import glob
import json
import os
import platform
import secrets
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

from ._paths import find_repo_root

__all__ = [
    'HOST_CHOICES',
    'detect_arcgis_pro_dir',
    'detect_arcgis_python',
    'detect_qgis_python',
    'qgis_python_candidates',
    'qgis_launcher_hints',
    'detect_mcp_host',
    'build_mcp_config',
    'merge_mcp_config_file',
    'probe_bridge_health',
    'generate_bridge_token',
    'main',
]

HOST_CHOICES = ('auto', 'pro', 'qgis')
QGIS_PLUGIN_NAME = 'geocarto_qgis.zip'
BRIDGE_PORT_HINT = '127.0.0.1:18765'

_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({})).open


def detect_arcgis_pro_dir():
    """Return the ArcGIS Pro installation directory from Windows registry or common drives."""
    try:
        import winreg
        for root in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
            for subkey in (r'SOFTWARE\ESRI\ArcGISPro', r'SOFTWARE\WOW6432Node\ESRI\ArcGISPro'):
                try:
                    with winreg.OpenKey(root, subkey) as key:
                        value, _ = winreg.QueryValueEx(key, 'InstallDir')
                        if value and Path(value).is_dir():
                            return Path(value)
                except OSError:
                    continue
    except ImportError:
        pass

    for drive in ('C', 'D', 'E', 'F'):
        candidate = Path('%s:\\Program Files\\ArcGIS\\Pro' % drive)
        if candidate.is_dir():
            return candidate
    return None


def detect_arcgis_python(pro_dir=None, fallback=True):
    """Return the path to ArcGIS Pro's ``arcgispro-py3\\python.exe``.

    ``fallback=True`` preserves the historical behaviour of returning the current
    interpreter (or ``python`` from PATH) when Pro is not installed.  Host
    detection uses ``fallback=False`` to distinguish a real Pro install from a
    generic interpreter.
    """
    base = Path(pro_dir) if pro_dir is not None else detect_arcgis_pro_dir()
    if base is not None:
        py = base / 'bin' / 'Python' / 'envs' / 'arcgispro-py3' / 'python.exe'
        if py.is_file():
            return str(py)
    if not fallback:
        return None
    if Path(sys.executable).is_file():
        return str(Path(sys.executable).resolve())
    found = shutil.which('python')
    return found or 'python'


def _is_windows(system):
    return str(system).lower().startswith('win')


def _is_macos(system):
    return str(system).lower() in ('darwin', 'macos', 'mac')


def _program_files(environ):
    return (environ.get('ProgramW6432') or environ.get('ProgramFiles')
            or environ.get('ProgramFiles(x86)') or r'C:\Program Files')


def _dedupe_paths(values):
    result = []
    seen = set()
    for value in values:
        if not value:
            continue
        text = str(value)
        key = os.path.normcase(os.path.normpath(text))
        if key in seen:
            continue
        seen.add(key)
        result.append(text)
    return result


def qgis_python_candidates(system=None, environ=None):
    """Return likely QGIS-bundled Python executables for the current platform.

    The list is ordered newest-first where filenames expose versions; callers
    still verify ``is_file()``.  Linux returns no fixed layout because QGIS is
    usually installed into the system Python; use :func:`detect_qgis_python`'s
    generic ``qgis``/``osgeo`` probe there.
    """
    system = system or platform.system()
    environ = environ if environ is not None else os.environ
    candidates = []
    explicit = environ.get('QGIS_PYTHON_EXECUTABLE')
    if explicit:
        candidates.append(explicit)
    if _is_windows(system):
        program_files = _program_files(environ)
        candidates.extend(glob.glob(os.path.join(
            program_files, 'QGIS *', 'apps', 'Python*', 'python.exe')))
        candidates.extend(glob.glob(r'C:\OSGeo4W*\apps\Python*\python.exe'))
        for env_name in ('OSGEO4W_ROOT', 'OSGEO4W_ROOT_MSYS'):
            root = environ.get(env_name)
            if root:
                candidates.extend(glob.glob(os.path.join(
                    root, 'apps', 'Python*', 'python.exe')))
        prefix = environ.get('QGIS_PREFIX_PATH')
        if prefix:
            prefix_path = Path(prefix)
            candidates.extend(glob.glob(str(prefix_path.parent / 'Python*' / 'python.exe')))
            candidates.extend(glob.glob(str(prefix_path / 'bin' / 'python*.exe')))
    elif _is_macos(system):
        candidates.extend(glob.glob('/Applications/QGIS*.app/Contents/MacOS/bin/python3'))
        candidates.extend(glob.glob('/Applications/QGIS*.app/Contents/MacOS/bin/python'))
        home = environ.get('HOME') or str(Path.home())
        candidates.extend(glob.glob(os.path.join(
            home, 'Applications', 'QGIS*.app', 'Contents', 'MacOS', 'bin', 'python3')))
    return sorted(_dedupe_paths(candidates), reverse=True)


def qgis_launcher_hints(system=None, environ=None, candidates=None):
    """Return existing ``python-qgis*`` launcher paths for operator diagnostics."""
    if candidates is not None:
        return sorted({str(Path(path).resolve()) for path in candidates
                       if path and Path(path).is_file()})
    system = system or platform.system()
    environ = environ if environ is not None else os.environ
    patterns = []
    if _is_windows(system):
        program_files = _program_files(environ)
        patterns.extend([
            os.path.join(program_files, 'QGIS *', 'bin', 'python-qgis*.bat'),
            os.path.join(program_files, 'QGIS *', 'python-qgis*.bat'),
            r'C:\OSGeo4W*\bin\python-qgis*.bat',
            r'C:\OSGeo4W*\python-qgis*.bat',
        ])
        for env_name in ('OSGEO4W_ROOT', 'OSGEO4W_ROOT_MSYS'):
            root = environ.get(env_name)
            if root:
                patterns.extend([
                    os.path.join(root, 'bin', 'python-qgis*.bat'),
                    os.path.join(root, 'python-qgis*.bat'),
                ])
        for python_exe in qgis_python_candidates(system, environ):
            try:
                qgis_root = Path(python_exe).parents[2]
            except IndexError:
                continue
            patterns.extend([
                str(qgis_root / 'bin' / 'python-qgis*.bat'),
                str(qgis_root / 'python-qgis*.bat'),
            ])
    elif _is_macos(system):
        home = environ.get('HOME') or str(Path.home())
        patterns.extend([
            '/Applications/QGIS*.app/Contents/MacOS/bin/python-qgis*',
            os.path.join(home, 'Applications', 'QGIS*.app', 'Contents',
                         'MacOS', 'bin', 'python-qgis*'),
        ])
    else:
        patterns.extend([
            shutil.which('python-qgis') or '',
            '/usr/bin/python-qgis',
            '/usr/local/bin/python-qgis',
        ])
    found = []
    for pattern in patterns:
        if pattern:
            found.extend(glob.glob(pattern))
    return sorted({str(Path(path).resolve()) for path in found if Path(path).is_file()})


def _python_has_qgis(python_exe, probe=None, timeout=4.0):
    """Return True when ``python_exe`` can import QGIS or GDAL bindings."""
    if probe is not None:
        return bool(probe(python_exe))
    for statement in ('import qgis.core', 'import osgeo'):
        try:
            completed = subprocess.run(
                [str(python_exe), '-c', statement],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=timeout)
        except Exception:
            continue
        if completed.returncode == 0:
            return True
    return False


def detect_qgis_python(system=None, environ=None, candidates=None,
                       generic_candidates=None, probe=None):
    """Return a QGIS-bundled or QGIS-enabled Python path, or ``None``.

    Windows/macOS use well-known install layouts.  Linux (and other Unixes)
    probe the current interpreter, ``python3`` from PATH and ``/usr/bin/python3``
    for ``qgis``/``osgeo`` so a system QGIS installation is detected without a
    fixed bundle path.
    """
    system = system or platform.system()
    environ = environ if environ is not None else os.environ
    known = (candidates if candidates is not None
             else qgis_python_candidates(system, environ))
    for candidate in known:
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    if not (_is_windows(system) or _is_macos(system)):
        if generic_candidates is None:
            generic_candidates = [
                sys.executable,
                shutil.which('python3'),
                '/usr/bin/python3',
                '/usr/local/bin/python3',
            ]
        for candidate in _dedupe_paths(generic_candidates):
            if candidate and Path(candidate).is_file() \
                    and _python_has_qgis(candidate, probe=probe):
                return str(Path(candidate).resolve())
    return None


def _current_python():
    if Path(sys.executable).is_file():
        return str(Path(sys.executable).resolve())
    return shutil.which('python') or 'python'


def detect_mcp_host(host='auto', system=None, environ=None,
                    arcgis_probe=None, qgis_probe=None):
    """Resolve the MCP interpreter and report ``arcgis_pro``/``qgis``/``generic``.

    Probe order is explicit: ``auto`` = ArcGIS Pro -> QGIS -> current Python;
    ``pro`` and ``qgis`` force a single probe and fall back to the current
    interpreter with a warning when that host is absent.
    """
    if host not in HOST_CHOICES:
        raise ValueError('host must be one of %s' % ', '.join(HOST_CHOICES))
    system = system or platform.system()
    environ = environ if environ is not None else os.environ
    pro_python = None
    qgis_python = None
    hints = []
    warnings = []

    if host in ('auto', 'pro'):
        pro_python = (arcgis_probe() if arcgis_probe is not None
                      else detect_arcgis_python(fallback=False))
    if host in ('auto', 'qgis'):
        qgis_python = (qgis_probe() if qgis_probe is not None
                       else detect_qgis_python(system=system, environ=environ))

    if pro_python:
        detected_host = 'arcgis_pro'
        python_exe = str(pro_python)
    elif qgis_python:
        detected_host = 'qgis'
        python_exe = str(qgis_python)
        hints.extend(qgis_launcher_hints(system=system, environ=environ))
    else:
        detected_host = 'generic'
        python_exe = _current_python()
        if host == 'pro':
            warnings.append('ArcGIS Pro Python was not detected; falling back to the '
                            'current interpreter.')
        elif host == 'qgis':
            warnings.append('QGIS Python was not detected; falling back to the '
                            'current interpreter.')
        else:
            warnings.append('No ArcGIS Pro or QGIS Python was detected; falling back to '
                            'the current interpreter.')
        warnings.append('Install ArcGIS Pro 3.x with GeoCartoBridge.esriAddinX, or QGIS '
                        '3.28+ with %s; both expose the same bridge on %s.'
                        % (QGIS_PLUGIN_NAME, BRIDGE_PORT_HINT))
    return {
        'requested_host': host,
        'detected_host': detected_host,
        'platform': system,
        'python_exe': python_exe,
        'pro_python': pro_python,
        'qgis_python': qgis_python,
        'hints': _dedupe_paths(hints),
        'warnings': warnings,
    }


def generate_bridge_token(entropy_bytes=32):
    """Return a high-entropy URL-safe token for shared/local bridge deployments.

    Thirty-two bytes give roughly 256 bits of entropy before base64url encoding,
    which is comfortably beyond the 24-character threshold used by the hygiene
    checker for accidental token detection.
    """
    if not isinstance(entropy_bytes, int) or isinstance(entropy_bytes, bool) or entropy_bytes < 16:
        raise ValueError('entropy_bytes must be an integer >= 16')
    return secrets.token_urlsafe(entropy_bytes)


def _source_server_script(root):
    """Return the repository launcher when a checkout is available, else ``None``."""
    if root is None:
        return None
    script = (Path(root) / 'scripts' / 'mcp_server.py').resolve()
    return script if script.is_file() else None


def _mcp_server_args(root):
    """Use the source launcher in a checkout, otherwise the installed module."""
    script = _source_server_script(root)
    if script is not None:
        return [str(script)]
    return ['-m', 'geocarto_pro.mcp_server']


def build_mcp_config(repo_root=None, python_exe=None, port=18765, token=None,
                     data_root=None, host='auto'):
    """Build a ready-to-paste ``mcpServers`` dict with exact absolute paths.

    In a source checkout the server is launched through
    ``scripts/mcp_server.py`` to preserve the original setup.  When the package
    is installed without a checkout, ``python -m geocarto_pro.mcp_server`` is
    used instead so the configuration keeps working outside the repository.

    ``host`` controls only interpreter auto-detection in a source checkout:
    ``auto`` prefers ArcGIS Pro, then QGIS, then the current Python; ``pro`` and
    ``qgis`` prefer one host.  An explicit ``python_exe`` always wins.
    """
    if host not in HOST_CHOICES:
        raise ValueError('host must be one of %s' % ', '.join(HOST_CHOICES))
    root = Path(repo_root).resolve() if repo_root is not None else find_repo_root()
    args = _mcp_server_args(root)
    if python_exe is not None:
        py_path = str(python_exe)
    elif _source_server_script(root) is not None:
        # Source checkout: the wrapper adds src/ to sys.path, so any host Python
        # (ArcGIS Pro, QGIS, or generic) works without installing into it.
        py_path = detect_mcp_host(host)['python_exe']
    else:
        # Installed wheel: use the interpreter that owns geocarto_pro.  Pro/QGIS
        # Python may not have the package, and must not be modified with pip.
        py_path = str(Path(sys.executable).resolve())
    # Simplified-Chinese Windows defaults to cp936/gbk; force UTF-8 for both the
    # interpreter's filesystem/text layer and its stdio pipes so Chinese tool
    # arguments and Chinese JSON-RPC descriptions survive the round trip.
    env = {
        'GEOCARTO_BRIDGE_PORT': str(int(port)),
        'PYTHONUTF8': '1',
        'PYTHONIOENCODING': 'utf-8',
    }
    if token:
        env['GEOCARTO_BRIDGE_TOKEN'] = str(token)
    if data_root:
        env['GEOCARTO_DATA_ROOT'] = str(data_root)
    return {
        'mcpServers': {
            'geocarto-pro': {
                'command': py_path,
                'args': args,
                'env': env,
            }
        }
    }


def merge_mcp_config_file(target_path, config):
    """Merge ``config['mcpServers']['geocarto-pro']`` into an existing JSON file without clobbering others."""
    path = Path(target_path)
    existing = {}
    if path.is_file():
        raw = path.read_text(encoding='utf-8').strip()
        if raw:
            existing = json.loads(raw)
            if not isinstance(existing, dict):
                raise ValueError('Existing MCP config must be a JSON object: %s' % path)
    servers = existing.get('mcpServers')
    if not isinstance(servers, dict):
        servers = {}
        existing['mcpServers'] = servers
    servers.update(config['mcpServers'])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(existing, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    return str(path)


def probe_bridge_health(port=18765, timeout=1.5):
    """Proxy-bypass loopback probe for the ArcGIS Pro Add-In or QGIS plugin bridge."""
    url = 'http://127.0.0.1:%d/health' % int(port)
    try:
        resp = _LOOPBACK_OPENER(urllib.request.Request(url, method='GET'), timeout=timeout)
        try:
            body = json.loads(resp.read().decode('utf-8'))
            return body.get('data') if isinstance(body, dict) and body.get('ok') else None
        finally:
            resp.close()
    except Exception:
        return None


def _copy_to_clipboard(text):
    """Copy ``text`` to Windows clipboard via ``clip.exe``; returns True on success."""
    clip = shutil.which('clip')
    if not clip:
        return False
    try:
        proc = subprocess.run([clip], input=text.encode('utf-16le'), check=True, timeout=5)
        return proc.returncode == 0
    except Exception:
        return False


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Auto-detect ArcGIS Pro or QGIS Python and generate GeoCarto-Pro MCP JSON config.'
    )
    parser.add_argument('--port', type=int, default=int(os.environ.get('GEOCARTO_BRIDGE_PORT', '18765')))
    parser.add_argument('--host', choices=HOST_CHOICES, default='auto',
                        help='Host to prefer: auto (Pro -> QGIS -> generic), pro, or qgis')
    parser.add_argument('--token', default=os.environ.get('GEOCARTO_BRIDGE_TOKEN'),
                        help='Explicit bridge token (default: GEOCARTO_BRIDGE_TOKEN)')
    parser.add_argument('--generate-token', action='store_true',
                        help='Generate a high-entropy random GEOCARTO_BRIDGE_TOKEN for safer local auth')
    parser.add_argument('--data-root', default=os.environ.get('GEOCARTO_DATA_ROOT'))
    parser.add_argument('--write', help='Optional target MCP JSON file to merge into')
    parser.add_argument('--clipboard', action='store_true', help='Copy generated JSON to Windows clipboard')
    args = parser.parse_args(argv)
    if args.token and args.generate_token:
        parser.error('--token and --generate-token are mutually exclusive')

    token = args.token
    generated_token = False
    if args.generate_token:
        token = generate_bridge_token()
        generated_token = True

    detected = detect_mcp_host(args.host)
    config = build_mcp_config(port=args.port, token=token, data_root=args.data_root,
                              host=args.host)
    text = json.dumps(config, ensure_ascii=False, indent=2)

    print('=' * 68)
    print('GeoCarto-Pro MCP Config Generator (ArcGIS Pro / QGIS auto-detect)')
    print('=' * 68)
    entry = config['mcpServers']['geocarto-pro']
    print('Detected Host     :', detected['detected_host'])
    print('MCP Python        :', entry['command'])
    if detected.get('pro_python'):
        print('ArcGIS Pro Python :', detected['pro_python'])
    if detected.get('qgis_python'):
        print('QGIS Python       :', detected['qgis_python'])
    for hint in detected.get('hints') or []:
        print('Hint              :', hint)
    for warning in detected.get('warnings') or []:
        print('Warning           :', warning)
    try:
        same_interpreter = (Path(entry['command']).resolve()
                            == Path(detected['python_exe']).resolve())
    except Exception:
        same_interpreter = entry['command'] == detected['python_exe']
    if not same_interpreter and detected['detected_host'] != 'generic':
        print('Note              : installed-package mode keeps the current interpreter; '
              'install geocarto-pro into the detected host Python or use a source checkout.')
    if len(entry['args']) > 1 and entry['args'][0] == '-m':
        print('MCP Server Module :', entry['args'][1])
    else:
        print('MCP Server Script :', entry['args'][0])

    health = probe_bridge_health(port=args.port)
    if health:
        health_host = str(health.get('host')
                          or ('qgis' if health.get('qgis_version') else 'arcgis_pro'))
        if health_host == 'qgis':
            print('QGIS Bridge       : [ONLINE] QGIS %s (project_open=%s)' % (
                health.get('qgis_version', '?'), health.get('project_open')))
        else:
            print('ArcGIS Pro Bridge : [ONLINE] GeoCartoBridge v%s (Pro %s, project_open=%s)' % (
                health.get('addin_version', '?'), health.get('pro_version', '?'),
                health.get('project_open')))
    else:
        print('Host Bridge       : [OFFLINE] Start ArcGIS Pro with GeoCartoBridge.esriAddinX, '
              'or QGIS with %s (both listen on %s)'
              % (QGIS_PLUGIN_NAME, BRIDGE_PORT_HINT))

    if generated_token:
        print('\n[Security] Generated a random GEOCARTO_BRIDGE_TOKEN (256-bit).')
        print('  Persist it once for ArcGIS Pro or QGIS, then restart the host and the MCP client:')
        print('  setx GEOCARTO_BRIDGE_TOKEN "%s"' % token)
        print('  The JSON below already carries the same token for the MCP client.')
        print('  Do not commit this JSON or paste the token into issues/logs.')
    elif token:
        print('\n[Security] Token auth enabled; both the host (ArcGIS Pro / QGIS) and the '
              'MCP client must use the same token.')
    else:
        print('\n[Security] Token auth is currently DISABLED.')
        print('  The bridge binds to 127.0.0.1 only, but on shared/untrusted machines run:')
        print('  geocarto-setup --generate-token --clipboard')
        print('  then set the same GEOCARTO_BRIDGE_TOKEN for ArcGIS Pro or QGIS before restarting it.')

    print('\n--- 复制以下 JSON 粘贴到 Cursor / Claude Code / Trae / Cherry Studio 等 MCP 配置 ---\n')
    print(text)

    if args.write:
        written = merge_mcp_config_file(args.write, config)
        print('\n[已写入配置文件] -> %s' % written)
    if args.clipboard:
        if _copy_to_clipboard(text):
            print('\n[已自动复制到剪贴板！] 直接 Ctrl+V 粘贴到你的 Agent MCP 配置中即可。')
        else:
            print('\n[提示] 当前系统没有 clip.exe，请手动复制上方 JSON。')
    print('\nGeoCarto-Pro (MIT) · 作者：kongchenxu792-cell (kongchenxu792@gmail.com)')
    print('觉得好用欢迎给 GitHub 点个 Star：https://github.com/kongchenxu792-cell/GeoCarto-Pro')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
