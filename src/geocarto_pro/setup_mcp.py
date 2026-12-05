"""Zero-friction MCP configuration generator for GeoCarto-Pro on any Windows machine.

Automatically reads the ArcGIS Pro installation path from the Windows registry
(``HKLM\\SOFTWARE\\ESRI\\ArcGISPro`` -> ``InstallDir``), locates ``arcgispro-py3\\python.exe``
and this repository's ``scripts/mcp_server.py``, checks whether ``GeoCartoBridge`` is running,
and outputs / copies / merges the exact ``mcpServers`` JSON block.

Pure Python standard library; zero third-party dependencies.
"""

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import urllib.request
from pathlib import Path

from ._paths import find_repo_root

__all__ = [
    'detect_arcgis_pro_dir',
    'detect_arcgis_python',
    'build_mcp_config',
    'merge_mcp_config_file',
    'probe_bridge_health',
    'generate_bridge_token',
    'main',
]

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


def detect_arcgis_python(pro_dir=None):
    """Return the path to ArcGIS Pro's ``arcgispro-py3\\python.exe``, or fallback to current Python."""
    base = Path(pro_dir) if pro_dir is not None else detect_arcgis_pro_dir()
    if base is not None:
        py = base / 'bin' / 'Python' / 'envs' / 'arcgispro-py3' / 'python.exe'
        if py.is_file():
            return str(py)
    if Path(sys.executable).is_file():
        return str(Path(sys.executable).resolve())
    found = shutil.which('python')
    return found or 'python'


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


def build_mcp_config(repo_root=None, python_exe=None, port=18765, token=None, data_root=None):
    """Build a ready-to-paste ``mcpServers`` dict with exact absolute paths.

    In a source checkout the server is launched through
    ``scripts/mcp_server.py`` to preserve the original setup.  When the package
    is installed without a checkout, ``python -m geocarto_pro.mcp_server`` is
    used instead so the configuration keeps working outside the repository.
    """
    root = Path(repo_root).resolve() if repo_root is not None else find_repo_root()
    args = _mcp_server_args(root)
    if python_exe is not None:
        py_path = str(python_exe)
    elif _source_server_script(root) is not None:
        # Source checkout: the wrapper adds src/ to sys.path, so Pro Python works
        # without installing anything into the read-only arcgispro-py3 environment.
        py_path = detect_arcgis_python()
    else:
        # Installed wheel: use the interpreter that owns geocarto_pro.  Pro Python
        # may not have the package, and must not be modified with pip.
        py_path = str(Path(sys.executable).resolve())
    env = {'GEOCARTO_BRIDGE_PORT': str(int(port))}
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
    """Quick proxy-bypass loopback probe to check if GeoCartoBridge is already running in Pro."""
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
        description='Auto-detect ArcGIS Pro Python and generate GeoCarto-Pro MCP JSON config.'
    )
    parser.add_argument('--port', type=int, default=int(os.environ.get('GEOCARTO_BRIDGE_PORT', '18765')))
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

    config = build_mcp_config(port=args.port, token=token, data_root=args.data_root)
    text = json.dumps(config, ensure_ascii=False, indent=2)

    print('=' * 68)
    print('GeoCarto-Pro MCP Config Generator (Auto-detect ArcGIS Pro Python)')
    print('=' * 68)
    entry = config['mcpServers']['geocarto-pro']
    print('ArcGIS Pro Python :', entry['command'])
    if len(entry['args']) > 1 and entry['args'][0] == '-m':
        print('MCP Server Module :', entry['args'][1])
    else:
        print('MCP Server Script :', entry['args'][0])

    health = probe_bridge_health(port=args.port)
    if health:
        print('ArcGIS Pro Bridge : [ONLINE] GeoCartoBridge v%s (Pro %s, project_open=%s)' % (
            health.get('addin_version', '?'), health.get('pro_version', '?'), health.get('project_open')))
    else:
        print('ArcGIS Pro Bridge : [OFFLINE] Install GeoCartoBridge.esriAddinX and start ArcGIS Pro')

    if generated_token:
        print('\n[Security] Generated a random GEOCARTO_BRIDGE_TOKEN (256-bit).')
        print('  Persist it once for ArcGIS Pro, then restart Pro and the MCP client:')
        print('  setx GEOCARTO_BRIDGE_TOKEN "%s"' % token)
        print('  The JSON below already carries the same token for the MCP client.')
        print('  Do not commit this JSON or paste the token into issues/logs.')
    elif token:
        print('\n[Security] Token auth enabled; both ArcGIS Pro and the MCP client must use the same token.')
    else:
        print('\n[Security] Token auth is currently DISABLED.')
        print('  The bridge binds to 127.0.0.1 only, but on shared/untrusted machines run:')
        print('  geocarto-setup --generate-token --clipboard')
        print('  then set the same GEOCARTO_BRIDGE_TOKEN for ArcGIS Pro before restarting it.')

    print('\n--- 复制以下 JSON 粘贴到 Cursor / Claude Code / Trae / Cherry Studio 等 MCP 配置 ---\n')
    print(text)

    if args.write:
        written = merge_mcp_config_file(args.write, config)
        print('\n[已写入配置文件] -> %s' % written)
    if args.clipboard:
        if _copy_to_clipboard(text):
            print('\n[已自动复制到剪贴板！] 直接 Ctrl+V 粘贴到你的 Agent MCP 配置中即可。')
    print('\nGeoCarto-Pro (MIT) · 作者：kongchenxu792-cell (kongchenxu792@gmail.com)')
    print('觉得好用欢迎给 GitHub 点个 Star：https://github.com/kongchenxu792-cell/GeoCarto-Pro')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
