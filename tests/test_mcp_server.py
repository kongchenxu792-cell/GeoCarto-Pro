"""UTF-8 stdio hardening tests for the MCP JSON-RPC server (T33)."""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / 'src'
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from geocarto_pro import mcp_server as mcp  # noqa: E402


class _FakeStream:
    """Stream that only exposes ``reconfigure`` and records the call."""

    def __init__(self):
        self.calls = []

    def reconfigure(self, **kwargs):
        self.calls.append(kwargs)


class _BufferedFakeStream:
    """Stream without ``reconfigure`` but with a real binary ``buffer``."""

    def __init__(self):
        self.buffer = io.BytesIO()
        self.line_buffering = False


class StdioUtf8Tests(unittest.TestCase):
    def test_memory_streams_are_left_untouched(self):
        streams = [io.StringIO(), io.StringIO(), io.StringIO()]
        with mock.patch.object(sys, 'stdin', streams[0]), \
                mock.patch.object(sys, 'stdout', streams[1]), \
                mock.patch.object(sys, 'stderr', streams[2]):
            changed = mcp._ensure_stdio_utf8()
        self.assertEqual(changed, [])
        for stream in streams:
            self.assertFalse(hasattr(stream, 'reconfigure'))
            self.assertFalse(hasattr(stream, 'buffer'))

    def test_real_streams_are_reconfigured_in_place(self):
        streams = [_FakeStream() for _ in range(3)]
        with mock.patch.object(sys, 'stdin', streams[0]), \
                mock.patch.object(sys, 'stdout', streams[1]), \
                mock.patch.object(sys, 'stderr', streams[2]):
            changed = mcp._ensure_stdio_utf8()
        self.assertEqual(changed, ['stdin', 'stdout', 'stderr'])
        for stream in streams:
            self.assertEqual(stream.calls, [{'encoding': 'utf-8', 'errors': 'replace'}])

    def test_buffer_fallback_wraps_stream_as_utf8(self):
        streams = [_BufferedFakeStream() for _ in range(3)]
        with mock.patch.object(sys, 'stdin', streams[0]), \
                mock.patch.object(sys, 'stdout', streams[1]), \
                mock.patch.object(sys, 'stderr', streams[2]):
            mcp._ensure_stdio_utf8()
            self.assertEqual(sys.stdin.encoding, 'utf-8')
            self.assertEqual(sys.stdout.encoding, 'utf-8')
            self.assertEqual(sys.stderr.encoding, 'utf-8')
            sys.stdout.write('中文管道\n')
            sys.stdout.flush()
            self.assertEqual(streams[1].buffer.getvalue(), '中文管道\n'.encode('utf-8'))

    def test_serve_stdio_with_memory_streams_keeps_chinese_intact(self):
        with tempfile.TemporaryDirectory() as folder:
            server = mcp.GeoCartoMCPServer(star_state_path=str(Path(folder) / 'stars.json'))
            messages = [
                {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize', 'params': {}},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                 'params': {'name': 'get_thematic_preset', 'arguments': {'topic': '人口'}}},
            ]
            in_stream = io.StringIO(''.join(
                json.dumps(message, ensure_ascii=False) + '\n' for message in messages))
            out_stream = io.StringIO()
            server.serve_stdio(in_stream, out_stream)
            lines = [json.loads(line) for line in out_stream.getvalue().splitlines()]
            self.assertEqual([line['id'] for line in lines], [1, 2])
            self.assertIn('人口密度', json.dumps(lines[1], ensure_ascii=False))
            self.assertNotIn('\ufffd', out_stream.getvalue())
            self.assertIn('_ensure_stdio_utf8', dir(mcp))


class SubprocessEncodingTests(unittest.TestCase):
    def test_gbk_codepage_child_roundtrips_chinese_json_rpc(self):
        env = os.environ.copy()
        env.update({'PYTHONIOENCODING': 'gbk', 'PYTHONUTF8': '0'})
        with tempfile.TemporaryDirectory() as folder:
            sample_geojson = Path(folder) / 'maoming.geojson'
            sample_geojson.write_text(json.dumps({
                'type': 'FeatureCollection',
                'features': [{
                    'type': 'Feature',
                    'properties': {'adcode': 440900, 'name': '茂名市'},
                    'geometry': {
                        'type': 'Polygon',
                        'coordinates': [[[110.5, 21.4], [111.5, 21.4], [111.5, 22.3], [110.5, 22.3], [110.5, 21.4]]],
                    },
                }],
            }, ensure_ascii=False), encoding='utf-8')
            messages = [
                {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                 'params': {'protocolVersion': '2024-11-05',
                            'clientInfo': {'name': '中文回归测试', 'version': '1.0'}}},
                {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}},
                {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                 'params': {'name': 'get_thematic_preset', 'arguments': {'topic': '人口'}}},
                {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                 'params': {'name': 'fetch_admin_boundary',
                            'arguments': {'query': '茂名市', 'local_path': str(sample_geojson),
                                          'output_format': 'geojson'}}},
            ]
            payload = ''.join(json.dumps(message, ensure_ascii=False) + '\n'
                              for message in messages).encode('utf-8')
            result = subprocess.run(
                [sys.executable, str(ROOT / 'scripts' / 'mcp_server.py'), '--no-bridge'],
                input=payload, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                env=env, cwd=str(ROOT), timeout=60,
            )
        self.assertEqual(result.returncode, 0, result.stderr.decode('utf-8', 'replace')[-2000:])
        stderr_text = result.stderr.decode('utf-8', 'replace')
        for forbidden in ('UnicodeEncodeError', 'UnicodeDecodeError', "codec can't encode",
                          "codec can't decode"):
            self.assertNotIn(forbidden, stderr_text)
        stdout_text = result.stdout.decode('utf-8', errors='strict')
        self.assertNotIn('\udc82', stdout_text)
        self.assertNotIn('\ufffd', stdout_text)
        responses = [json.loads(line) for line in stdout_text.splitlines()]
        by_id = {item['id']: item for item in responses if 'id' in item}
        self.assertEqual(set(by_id), {1, 2, 3, 4})
        listed = {tool['name'] for tool in by_id[2]['result']['tools']}
        self.assertIn('get_thematic_preset', listed)
        self.assertIn('fetch_admin_boundary', listed)
        preset_text = json.dumps(by_id[3], ensure_ascii=False)
        self.assertIn('人口密度', preset_text)
        self.assertIn('人/km²', preset_text)
        # The Chinese query must reach the tool as a clean string (no surrogateescape
        # byte 0x82 from a cp936-decoded UTF-8 stream) and resolve offline to 440900.
        boundary_text = json.dumps(by_id[4], ensure_ascii=False)
        self.assertIn('茂名', boundary_text)
        self.assertNotIn('\\udc82', boundary_text)


if __name__ == '__main__':
    unittest.main()
