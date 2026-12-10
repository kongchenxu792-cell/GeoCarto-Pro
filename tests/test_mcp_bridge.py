"""Offline tests for the localhost Pro HTTP bridge and the MCP JSON-RPC server (T06)."""

import base64
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

from mcp_server import (  # noqa: E402
    GeoCartoMCPServer, MCP_PROTOCOL_VERSION, SERVER_NAME, SERVER_VERSION,
)
from pro_http_bridge import (  # noqa: E402
    BRIDGE_API_VERSION, DEFAULT_HOST, DEFAULT_PORT, BridgeAuthError, BridgeCommandError,
    BridgeNotRunningError, BridgeTimeoutError, MockProBridgeServer, NoOpenProjectError,
    ProBridgeError, ProHttpBridgeClient,
)

try:  # Pillow ships with ArcGIS Pro but is optional on minimal CI images
    from PIL import Image as PILImage
    HAS_PIL = True
except ImportError:  # pragma: no cover - depends on the CI image
    PILImage = None
    HAS_PIL = False

# A valid 1x1 PNG, used to exercise the no-Pillow raw-bytes fallback anywhere.
TINY_PNG_BYTES = base64.b64decode(
    'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==')


def block_pil_import(real_import):
    def blocked(name, *args, **kwargs):
        if name == 'PIL' or name.startswith('PIL.'):
            raise ImportError('No module named PIL')
        return real_import(name, *args, **kwargs)
    return blocked


class ImageWritingBridge:
    """Minimal bridge double whose export writes caller-supplied bytes."""

    def __init__(self, payload, write=True):
        self.payload = payload
        self.write = write
        self.calls = []

    def export_layout(self, layout_name, output_path, dpi=300, step_desc=None):
        self.calls.append((layout_name, output_path, dpi))
        if self.write:
            Path(output_path).write_bytes(self.payload)
        return {'exported': True, 'layout': layout_name,
                'output_path': output_path, 'dpi': int(dpi)}


class LayoutEditBridge:
    """T27-contract bridge double for inspect / single tweak / batch tweak tests."""

    def __init__(self):
        self.calls = []

    def inspect_layout(self, layout_name=None):
        self.calls.append(('inspect', layout_name))
        return {
            'layout': layout_name or 'ActiveLayout',
            'element_count': 3,
            'elements': [
                {'name': 'title_1', 'kind': 'text', 'x_mm': 10.0, 'y_mm': 12.0,
                 'width_mm': 120.0, 'height_mm': 14.0, 'font_name': 'Arial',
                 'font_size_pt': 18.0},
                {'name': 'scalebar_1', 'kind': 'scalebar', 'style': 'alternating',
                 'unit': 'kilometers', 'divisions': 4, 'subdivisions': 2},
                {'name': 'legend', 'kind': 'legend', 'columns': 1,
                 'title': '图例', 'item_pt': 9.0},
            ],
        }

    def tweak_layout_element(self, layout_name, element_name, **kwargs):
        self.calls.append(('tweak', layout_name, element_name, dict(kwargs)))
        return {'tweaked': True, 'layout': layout_name, 'element': element_name,
                'applied': dict(kwargs)}

    def batch_tweak_layout(self, layout_name, edits):
        self.calls.append(('batch', layout_name, [dict(edit) for edit in edits]))
        return {
            'tweaked': True,
            'layout': layout_name,
            'count': len(edits),
            'results': [{'index': index, 'matched': 1, 'applied': dict(edit)}
                        for index, edit in enumerate(edits)],
        }


class LegacyTweakBridge:
    """Pre-T27 bridge signature: only basic move/text kwargs, no style kwargs."""

    def __init__(self):
        self.calls = []

    def tweak_layout_element(self, layout_name, element_name, dx_mm=None, dy_mm=None,
                             x_mm=None, y_mm=None, width_mm=None, height_mm=None,
                             text=None, visible=None, include_background=True):
        self.calls.append({
            'layout_name': layout_name, 'element_name': element_name,
            'dx_mm': dx_mm, 'text': text, 'include_background': include_background,
        })
        return {'tweaked': True, 'layout': layout_name, 'element': element_name}



def free_port():
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]
    finally:
        sock.close()


def rpc(server, method, params=None, request_id=1):
    message = {'jsonrpc': '2.0', 'id': request_id, 'method': method}
    if params is not None:
        message['params'] = params
    return server.handle_json(json.dumps(message, ensure_ascii=False))


def tool_call(server, name, arguments=None, request_id='tool'):
    params = {'name': name}
    if arguments is not None:
        params['arguments'] = arguments
    return rpc(server, 'tools/call', params, request_id)


def tool_payload(testcase, response):
    result = response['result']
    testcase.assertFalse(result['isError'], result)
    return json.loads(result['content'][0]['text'])


def tool_error(testcase, response):
    result = response['result']
    testcase.assertTrue(result['isError'], result)
    return result['content'][0]['text']


class BridgeClientValidationTests(unittest.TestCase):
    def test_rejects_lan_host(self):
        with self.assertRaises(ValueError):
            ProHttpBridgeClient(host='192.168.1.1')

    def test_rejects_public_host(self):
        with self.assertRaises(ValueError):
            ProHttpBridgeClient(host='example.com')

    def test_rejects_fake_loopback_and_wildcard(self):
        for host in ('127.0.0.2', '0.0.0.0', '::', 'localhost.example.com'):
            with self.assertRaises(ValueError):
                ProHttpBridgeClient(host=host)

    def test_rejects_non_loopback_base_url(self):
        with self.assertRaises(ValueError):
            ProHttpBridgeClient(base_url='http://192.168.1.1:18765')
        with self.assertRaises(ValueError):
            ProHttpBridgeClient(base_url='https://example.com/pro')

    def test_accepts_all_loopback_hosts(self):
        for host in ('127.0.0.1', 'localhost', '::1'):
            client = ProHttpBridgeClient(host=host, port=12345)
            self.assertEqual(client.host, host)
            self.assertEqual(client.port, 12345)

    def test_url_can_be_passed_as_host_or_base_url(self):
        client = ProHttpBridgeClient(host='http://127.0.0.1:12345')
        self.assertEqual(client.base_url, 'http://127.0.0.1:12345')
        client = ProHttpBridgeClient(base_url='http://localhost:12345/api/')
        self.assertEqual(client.base_url, 'http://localhost:12345/api')

    def test_rejects_credentials_query_and_fragment(self):
        for url in ('http://user:pass@127.0.0.1:12345',
                    'http://127.0.0.1:12345?x=1',
                    'http://127.0.0.1:12345/#frag'):
            with self.assertRaises(ValueError):
                ProHttpBridgeClient(base_url=url)

    def test_rejects_invalid_port_timeout_token_and_opener(self):
        with self.assertRaises(ValueError):
            ProHttpBridgeClient(port=0)
        with self.assertRaises(ValueError):
            ProHttpBridgeClient(port=70000)
        with self.assertRaises(ValueError):
            ProHttpBridgeClient(port='18765')
        with self.assertRaises(ValueError):
            ProHttpBridgeClient(timeout=0)
        with self.assertRaises(ValueError):
            ProHttpBridgeClient(token=123)
        with self.assertRaises(ValueError):
            ProHttpBridgeClient(opener='not callable')

    def test_url_alias(self):
        client = ProHttpBridgeClient(url='http://127.0.0.1:12345')
        self.assertEqual(client.base_url, 'http://127.0.0.1:12345')

    def test_defaults_and_constants(self):
        client = ProHttpBridgeClient()
        self.assertEqual(client.base_url, 'http://127.0.0.1:18765')
        self.assertEqual(DEFAULT_HOST, '127.0.0.1')
        self.assertEqual(DEFAULT_PORT, 18765)
        self.assertEqual(BRIDGE_API_VERSION, '1.0')
        self.assertEqual(client.agent_name, 'GeoCarto-Pro Python')
        self.assertIsNone(client.agent_version)

    def test_agent_name_environment_and_validation(self):
        with mock.patch.dict(os.environ, {'GEOCARTO_AGENT_NAME': '环境 Agent',
                                          'GEOCARTO_AGENT_VERSION': '9.9'}, clear=False):
            client = ProHttpBridgeClient()
        self.assertEqual(client.agent_name, '环境 Agent')
        self.assertEqual(client.agent_version, '9.9')
        client = ProHttpBridgeClient(agent_name='  Antigravity  ', agent_version=' 1.0 ')
        self.assertEqual(client.agent_name, 'Antigravity')
        self.assertEqual(client.agent_version, '1.0')
        for kwargs in ({'agent_name': ''}, {'agent_name': 1}, {'agent_version': 3},
                       {'agent_version': '   '}):
            with self.assertRaises(ValueError):
                ProHttpBridgeClient(**kwargs)

    def test_method_argument_validation(self):
        client = ProHttpBridgeClient()
        with self.assertRaises(ValueError):
            client.create_map('')
        with self.assertRaises(ValueError):
            client.add_layer('', 'x')
        with self.assertRaises(ValueError):
            client.create_layout('L', width_mm=0)
        with self.assertRaises(ValueError):
            client.export_layout('L', 'x', dpi=0)
        with self.assertRaises(ValueError):
            client.run_arcpy_step('', {})


class BridgeMockEndpointTests(unittest.TestCase):
    def setUp(self):
        self.mock = MockProBridgeServer().start()
        self.client = ProHttpBridgeClient(base_url=self.mock.base_url, timeout=2.0)
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)

    def tearDown(self):
        self.mock.stop()

    def test_health(self):
        data = self.client.health()
        self.assertEqual(data['status'], 'ok')
        self.assertEqual(data['api_version'], BRIDGE_API_VERSION)
        self.assertEqual(data['pro_version'], '3.4.0')

    def test_status_initial(self):
        data = self.client.status()
        self.assertTrue(data['project_open'])
        self.assertEqual(data['maps'], [])
        self.assertEqual(data['layouts'], [])

    def test_ensure_project_when_already_open(self):
        data = self.client.ensure_project()
        self.assertTrue(data['project_open'])
        self.assertFalse(data['opened'])
        self.assertFalse(data['created'])

    def test_ensure_project_switch_project_replaces_current(self):
        self.client.create_map('OldMap')
        self.client.create_layout('OldLayout')
        self.mock.aprx_path = 'C:/old.aprx'
        data = self.client.ensure_project(aprx_path='C:/new.aprx', switch_project=True)
        self.assertTrue(data['switched'])
        self.assertEqual(data['project_path'], 'C:/new.aprx')
        self.assertEqual(self.client.status()['maps'], [])
        self.assertEqual(self.client.status()['layouts'], [])
        follow_up = self.client.ensure_project()
        self.assertFalse(follow_up.get('switched', False))
        self.assertEqual(follow_up['project_path'], 'C:/new.aprx')

    def test_ensure_project_switch_project_requires_a_target_and_boolean(self):
        with self.assertRaises(BridgeCommandError) as context:
            self.client.ensure_project(switch_project=True)
        self.assertEqual(context.exception.code, 'INVALID_REQUEST')
        with self.assertRaises(ValueError):
            self.client.ensure_project(switch_project='yes')

    def test_create_map_and_status(self):
        data = self.client.create_map('Main')
        self.assertEqual(data['map'], 'Main')
        self.assertTrue(data['created'])
        self.assertEqual(self.client.status()['maps'], ['Main'])

    def test_add_layer_and_map_contents(self):
        self.client.create_map('Main')
        data = self.client.add_layer('Main', r'C:\data\dem.tif', layer_name='DEM', visible=False)
        self.assertEqual(data['layer'], 'DEM')
        self.assertFalse(data['visible'])
        self.assertEqual(data['layers'][0]['data_path'], r'C:\data\dem.tif')

    def test_style_layer_classify_unique_and_outline(self):
        self.client.create_map('M')
        self.client.add_layer('M', 'C:/data/dem.tif', layer_name='DEM')
        classified = self.client.style_layer(
            'M', 'DEM', 'raster_classify', breaks=[0, 10, 20],
            labels=['low', 'high'], colors=[[0, 0, 0], [255, 255, 255]],
            resampling='bilinear')
        self.assertEqual(classified, {'map': 'M', 'layer': 'DEM',
                                      'style_kind': 'raster_classify', 'classes': 2,
                                      'styled': True})
        self.assertEqual(self.mock.layer_styles[('M', 'DEM')]['breaks'], [0.0, 10.0, 20.0])
        unique = self.client.style_layer(
            'M', 'DEM', 'raster_unique',
            unique_values=[[1, 'Water', [0, 0, 255]], [2, 'Land', [0, 128, 0]]],
            resampling='nearest')
        self.assertEqual(unique['classes'], 2)
        outline = self.client.style_layer(
            'M', 'DEM', 'polygon_outline', outline_rgb=[10, 20, 30], outline_width_pt=2.5)
        self.assertEqual(outline['classes'], 1)

    def test_style_layer_invalid_arguments_and_missing_targets(self):
        self.client.create_map('M')
        self.client.add_layer('M', 'C:/data/dem.tif', layer_name='DEM')
        with self.assertRaises(ValueError):
            self.client.style_layer('M', 'DEM', 'bogus')
        with self.assertRaises(ValueError):
            self.client.style_layer('M', 'DEM', 'raster_classify',
                                    breaks=[0, 10], colors=[])
        with self.assertRaises(ValueError):
            self.client.style_layer('M', 'DEM', 'raster_unique', unique_values=[])
        with self.assertRaises(ValueError):
            self.client.style_layer('M', 'DEM', 'polygon_outline', transparency=101)
        with self.assertRaises(ValueError):
            self.client.style_layer('M', 'DEM', 'raster_classify',
                                    breaks=[0, 10, 20], labels=['', '10-20'],
                                    colors=[[10, 20, 30], [40, 50, 60]])
        with self.assertRaises(ValueError):
            self.client.style_layer('M', 'DEM', 'raster_unique',
                                    unique_values=[[10, '   ', [0, 128, 0]]])
        with self.assertRaises(ValueError):
            self.client.assemble_academic_layout('L', 'M', 'Title', data_extent=[100, 100, 50, 50])
        with self.assertRaises(BridgeCommandError) as context:
            self.client.style_layer('Missing', 'DEM', 'polygon_outline')
        self.assertEqual(context.exception.code, 'MAP_NOT_FOUND')
        with self.assertRaises(BridgeCommandError) as context:
            self.client.style_layer('M', 'Missing', 'polygon_outline')
        self.assertEqual(context.exception.code, 'LAYER_NOT_FOUND')

    def test_assemble_academic_layout(self):
        self.client.create_map('M')
        self.client.create_layout('L')
        data = self.client.assemble_academic_layout(
            'L', 'M', 'Academic title', english=False, legend_title='Legend',
            source_note='Source', crs_note='CRS', frame_rect=[25.8, 22.8, 368.4, 242.4],
            data_extent=[0, 0, 100, 100], placements={'legend': {'rect': [1, 2, 3, 4]}},
            locator_map_name=None, double_neatline=True, graticule=True, open_view=False)
        self.assertTrue(data['assembled'])
        self.assertEqual(data['map_frame'], 'M Map Frame')
        self.assertIn('Double Neatline', data['elements_created'])
        self.assertIn('Graticule', data['elements_created'])
        saved = self.mock.academic_layouts['L']['request']
        self.assertEqual(saved['title'], 'Academic title')
        self.assertEqual(saved['frame_rect'], [25.8, 22.8, 368.4, 242.4])
        self.assertFalse(saved['open_view'])

    def test_assemble_academic_layout_records_clear_existing(self):
        self.client.create_map('M')
        self.client.create_layout('L')
        data = self.client.assemble_academic_layout('L', 'M', 'Title', clear_existing=False)
        self.assertFalse(data['cleared_existing'])
        self.assertFalse(self.mock.academic_layouts['L']['request']['clear_existing'])
        data = self.client.assemble_academic_layout('L', 'M', 'Title')
        self.assertTrue(data['cleared_existing'])
        self.assertTrue(self.mock.academic_layouts['L']['request']['clear_existing'])
        with self.assertRaises(ValueError):
            self.client.assemble_academic_layout('L', 'M', 'Title', clear_existing='yes')

    def test_assemble_multipanel_layout_records_clear_existing(self):
        self.client.create_map('M')
        self.client.create_layout('L')
        panels = [{'map_name': 'M', 'name': 'panel_1'}]
        data = self.client.assemble_multipanel_layout('L', panels, clear_existing=False)
        self.assertTrue(data['assembled'])
        self.assertFalse(data['cleared_existing'])
        self.assertFalse(self.mock.multipanel_layouts['L']['request']['clear_existing'])
        data = self.client.assemble_multipanel_layout('L', panels)
        self.assertTrue(data['cleared_existing'])
        self.assertTrue(self.mock.multipanel_layouts['L']['request']['clear_existing'])
        with self.assertRaises(ValueError):
            self.client.assemble_multipanel_layout('L', panels, clear_existing='yes')

    def test_assemble_academic_layout_missing_layout_and_map(self):
        with self.assertRaises(BridgeCommandError) as context:
            self.client.assemble_academic_layout('Missing', 'M', 'T')
        self.assertEqual(context.exception.code, 'LAYOUT_NOT_FOUND')
        self.client.create_layout('L')
        with self.assertRaises(BridgeCommandError) as context:
            self.client.assemble_academic_layout('L', 'Missing', 'T')
        self.assertEqual(context.exception.code, 'MAP_NOT_FOUND')
        self.client.create_map('M')
        with self.assertRaises(ValueError):
            self.client.assemble_academic_layout('L', 'M', '')

    def test_style_and_assemble_require_open_project(self):
        with MockProBridgeServer(project_open=False) as srv:
            client = ProHttpBridgeClient(base_url=srv.base_url)
            with self.assertRaises(NoOpenProjectError):
                client.style_layer('M', 'L', 'polygon_outline')
            with self.assertRaises(NoOpenProjectError):
                client.assemble_academic_layout('L', 'M', 'T')

    def test_agent_headers_unicode_and_status_fields(self):
        client = ProHttpBridgeClient(base_url=self.mock.base_url, agent_name='Claude 桌面',
                                     agent_version='2.0.1')
        client.create_map('M', step_desc='[2/8] 创建研究区地图')
        status = client.status()
        self.assertTrue(status['agent_connected'])
        self.assertEqual(status['agent_name'], 'Claude 桌面')
        self.assertIsNotNone(status['last_agent_seen'])
        self.assertIsNone(status['current_activity'])
        entry = status['recent_logs'][-1]
        self.assertEqual(entry['step_desc'], '[2/8] 创建研究区地图')
        self.assertEqual(entry['agent_name'], 'Claude 桌面')
        self.assertIn('summary', entry)
        self.assertIsNone(entry['diagnostic'])
        self.assertNotIn('2.0.1', json.dumps(status))

    def test_current_activity_is_visible_while_request_runs(self):
        mock = MockProBridgeServer(delays={'/health': 0.5}).start()
        try:
            client = ProHttpBridgeClient(base_url=mock.base_url, timeout=2.0,
                                         agent_name='进度测试')
            result = {}

            def slow_call():
                result['health'] = client.health(step_desc='[1/8] 正在检查连接')

            thread = threading.Thread(target=slow_call)
            thread.start()
            deadline = time.time() + 1.0
            while time.time() < deadline and mock.current_activity is None:
                time.sleep(0.02)
            self.assertIsNotNone(mock.current_activity)
            activity = client.status()['current_activity']
            self.assertEqual(activity['path'], '/health')
            self.assertEqual(activity['step_desc'], '[1/8] 正在检查连接')
            self.assertEqual(activity['agent_name'], '进度测试')
            thread.join(timeout=3.0)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result['health']['status'], 'ok')
            deadline = time.time() + 1.0
            while time.time() < deadline and mock.current_activity is not None:
                time.sleep(0.01)
            self.assertIsNone(mock.current_activity)
        finally:
            mock.stop()

    def test_error_log_carries_chinese_diagnostic(self):
        mock = MockProBridgeServer(fail_endpoint='/map/create', fail_status=404,
                                   fail_code='MAP_NOT_FOUND').start()
        try:
            client = ProHttpBridgeClient(base_url=mock.base_url,
                                         agent_name='诊断测试')
            with self.assertRaises(BridgeCommandError) as context:
                client.create_map('MissingMap', step_desc='[2/8] 创建地图')
            self.assertEqual(context.exception.code, 'MAP_NOT_FOUND')
            status = client.status()
            entry = [item for item in status['recent_logs']
                     if item['path'] == '/map/create'][-1]
            self.assertFalse(entry['ok'])
            self.assertEqual(entry['error_code'], 'MAP_NOT_FOUND')
            self.assertIn('地图', entry['diagnostic'])
            self.assertEqual(entry['step_desc'], '[2/8] 创建地图')
        finally:
            mock.stop()

    def test_save_layout_template_endpoint(self):
        self.client.create_layout('L')
        output = Path(self.tempdir.name) / 'saved.pagx'
        data = self.client.save_layout_template('L', str(output))
        self.assertTrue(data['saved'])
        self.assertEqual(data['layout'], 'L')
        self.assertEqual(data['output_path'], str(output))
        self.assertTrue(output.exists())
        self.assertEqual(data['bytes'], output.stat().st_size)
        with self.assertRaises(BridgeCommandError) as context:
            self.client.save_layout_template('Missing', str(output))
        self.assertEqual(context.exception.code, 'LAYOUT_NOT_FOUND')

    def test_create_layout_with_existing_template_pagx(self):
        template = Path(self.tempdir.name) / 'journal.pagx'
        template.write_bytes(b'original pagx')
        data = self.client.create_layout('FromTemplate', template_pagx=str(template),
                                         step_desc='[5/8] 使用模板创建版面')
        self.assertEqual(data['template_pagx'], str(template))
        self.assertEqual(self.mock.layouts['FromTemplate']['template_pagx'], str(template))
        with self.assertRaises(ValueError):
            self.client.create_layout('Bad', template_pagx='   ')

    def test_create_layout_missing_template_pagx_is_invalid(self):
        missing = str(Path(self.tempdir.name) / 'missing.pagx')
        with self.assertRaises(BridgeCommandError) as context:
            self.client.create_layout('Bad', template_pagx=missing)
        self.assertEqual(context.exception.code, 'INVALID_REQUEST')

    def test_assemble_academic_layout_applies_template_style(self):
        self.client.create_map('M')
        self.client.create_layout('L')
        data = self.client.assemble_academic_layout(
            'L', 'M', 'T', template_style={'graticule_style': 'ticks_only',
                                           'title_pt': 18, 'legend_show_heading': True})
        self.assertTrue(data['assembled'])
        saved = self.mock.academic_layouts['L']['request']['template_style']
        self.assertEqual(len(saved), 14)
        self.assertEqual(saved['graticule_style'], 'ticks_only')
        self.assertEqual(saved['title_pt'], 18.0)
        self.assertTrue(saved['legend_show_heading'])
        self.assertEqual(saved['scalebar_unit'], 'kilometers')
        with self.assertRaises(ValueError):
            self.client.assemble_academic_layout('L', 'M', 'T',
                                                 template_style={'unknown': 1})
        with self.assertRaises(ValueError):
            self.client.assemble_academic_layout('L', 'M', 'T',
                                                 template_style={'scalebar_divisions': 0})

    def test_status_telemetry_fields_and_recent_limit(self):
        for _ in range(25):
            self.client.health()
        status = self.client.status()
        self.assertGreaterEqual(status['requests_total'], 25)
        self.assertEqual(status['requests_failed'], 0)
        self.assertEqual(len(status['recent_logs']), 20)
        for entry in status['recent_logs']:
            for key in ('timestamp', 'method', 'path', 'status', 'elapsed_ms', 'ok', 'error_code',
                        'summary', 'step_desc', 'agent_name', 'diagnostic'):
                self.assertIn(key, entry)
        self.assertEqual(status['recent_logs'][-1]['path'], '/health')
        self.assertTrue(status['agent_connected'])
        self.assertIsNotNone(status['last_agent_seen'])
        self.assertIsNone(status['current_activity'])

    def test_telemetry_never_logs_token_and_counts_auth_failures(self):
        with MockProBridgeServer(token='top-secret-token') as srv:
            with self.assertRaises(BridgeAuthError):
                ProHttpBridgeClient(base_url=srv.base_url, token='wrong').health()
            status = ProHttpBridgeClient(base_url=srv.base_url,
                                         token='top-secret-token').status()
        self.assertGreaterEqual(status['requests_total'], 1)
        self.assertGreaterEqual(status['requests_failed'], 1)
        self.assertNotIn('top-secret-token', json.dumps(status))
        self.assertTrue(any(item['status'] == 401 for item in status['recent_logs']))

    def test_create_layout(self):
        data = self.client.create_layout('Sheet', width_mm=420, height_mm=297, open_view=False)
        self.assertEqual(data['layout'], 'Sheet')
        self.assertEqual(data['width_mm'], 420.0)
        self.assertFalse(data['open_view'])
        self.assertEqual(self.client.status()['layouts'], ['Sheet'])

    def test_export_layout_writes_mock_file(self):
        self.client.create_layout('Sheet')
        output = str(Path(self.tempdir.name) / 'out.png')
        data = self.client.export_layout('Sheet', output, dpi=600)
        self.assertTrue(data['exported'])
        self.assertEqual(data['dpi'], 600)
        self.assertTrue(Path(output).exists())
        self.assertGreater(Path(output).stat().st_size, 0)

    def test_export_without_layout_is_command_error(self):
        with self.assertRaises(BridgeCommandError) as context:
            self.client.export_layout('Missing', str(Path(self.tempdir.name) / 'x.png'))
        self.assertEqual(context.exception.code, 'LAYOUT_NOT_FOUND')

    def test_add_layer_without_map_is_command_error(self):
        with self.assertRaises(BridgeCommandError) as context:
            self.client.add_layer('Missing', 'data.tif')
        self.assertEqual(context.exception.code, 'MAP_NOT_FOUND')

    def test_save_project(self):
        data = self.client.save_project()
        self.assertTrue(data['saved'])

    def test_run_arcpy_step(self):
        data = self.client.run_arcpy_step('style_layer', {'field': 'value'})
        self.assertEqual(data['action'], 'style_layer')
        self.assertEqual(data['params'], {'field': 'value'})
        self.assertTrue(data['result']['mock'])

    def test_status_reflects_maps_and_layouts(self):
        self.client.create_map('A')
        self.client.create_layout('B')
        status = self.client.status()
        self.assertEqual(status['maps'], ['A'])
        self.assertEqual(status['layouts'], ['B'])

    def test_initial_maps_and_layouts(self):
        mock = MockProBridgeServer(maps=['m1'], layouts=['l1']).start()
        try:
            client = ProHttpBridgeClient(base_url=mock.base_url)
            status = client.status()
            self.assertEqual(status['maps'], ['m1'])
            self.assertEqual(status['layouts'], ['l1'])
        finally:
            mock.stop()

    def test_context_manager_stops_thread_and_releases_port(self):
        port = self.mock.port
        self.mock.stop()
        self.assertFalse(self.mock.running)
        self.assertIsNone(self.mock.thread)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind(('127.0.0.1', port))
            sock.close()
        finally:
            sock.close()

    def test_write_output_false(self):
        mock = MockProBridgeServer(write_output=False).start()
        try:
            client = ProHttpBridgeClient(base_url=mock.base_url)
            client.create_layout('L')
            output = Path(self.tempdir.name) / 'none.png'
            data = client.export_layout('L', str(output))
            self.assertEqual(data['bytes'], 0)
            self.assertFalse(output.exists())
        finally:
            mock.stop()


class BridgeErrorMappingTests(unittest.TestCase):
    def test_not_running(self):
        client = ProHttpBridgeClient(port=free_port(), timeout=0.2)
        with self.assertRaises(BridgeNotRunningError):
            client.health()

    def test_timeout(self):
        with MockProBridgeServer(delay=0.3) as srv:
            client = ProHttpBridgeClient(base_url=srv.base_url, timeout=0.05)
            with self.assertRaises(BridgeTimeoutError):
                client.health()

    def test_auth_success_and_failure(self):
        with MockProBridgeServer(token='sesame') as srv:
            ProHttpBridgeClient(base_url=srv.base_url, token='sesame').health()
            with self.assertRaises(BridgeAuthError):
                ProHttpBridgeClient(base_url=srv.base_url, token='wrong').health()
            with self.assertRaises(BridgeAuthError):
                ProHttpBridgeClient(base_url=srv.base_url).health()

    def test_http_403_is_auth_error(self):
        with MockProBridgeServer(fail_endpoint='/status', fail_status=403,
                                 fail_code='FORBIDDEN') as srv:
            with self.assertRaises(BridgeAuthError) as context:
                ProHttpBridgeClient(base_url=srv.base_url).status()
            self.assertEqual(context.exception.http_status, 403)

    def test_no_open_project(self):
        with MockProBridgeServer(project_open=False) as srv:
            client = ProHttpBridgeClient(base_url=srv.base_url)
            self.assertFalse(client.status()['project_open'])
            with self.assertRaises(NoOpenProjectError):
                client.ensure_project()
            with self.assertRaises(NoOpenProjectError):
                client.create_map('X')
            data = client.ensure_project(aprx_path='mock.aprx')
            self.assertTrue(data['opened'])
            self.assertTrue(client.status()['project_open'])

    def test_no_open_project_created(self):
        with MockProBridgeServer(project_open=False) as srv:
            client = ProHttpBridgeClient(base_url=srv.base_url)
            data = client.ensure_project(create_if_missing=True)
            self.assertTrue(data['created'])
            self.assertTrue(data['project_open'])

    def test_business_500(self):
        with MockProBridgeServer(fail_endpoint='/status', fail_status=500,
                                 fail_code='BOOM') as srv:
            with self.assertRaises(BridgeCommandError) as context:
                ProHttpBridgeClient(base_url=srv.base_url).status()
            self.assertEqual(context.exception.code, 'BOOM')
            self.assertEqual(context.exception.http_status, 500)

    def test_non_json_response(self):
        mock = MockProBridgeServer(failures={
            '/health': {'status': 500, 'raw_body': 'not-json'},
        }).start()
        try:
            with self.assertRaises(BridgeCommandError) as context:
                ProHttpBridgeClient(base_url=mock.base_url).health()
            self.assertEqual(context.exception.code, 'INVALID_JSON_RESPONSE')
        finally:
            mock.stop()

    def test_unknown_endpoint_and_method(self):
        with MockProBridgeServer() as srv:
            client = ProHttpBridgeClient(base_url=srv.base_url)
            with self.assertRaises(BridgeCommandError) as context:
                client._request('GET', '/missing')
            self.assertEqual(context.exception.code, 'NOT_FOUND')
            with self.assertRaises(BridgeCommandError) as context:
                client._request('POST', '/health')
            self.assertEqual(context.exception.code, 'METHOD_NOT_ALLOWED')

    def test_custom_opener_timeout_skips_real_tcp_probe(self):
        class TimeoutOpener:
            def __init__(self, error):
                self.error = error

            def __call__(self, request, timeout=None):
                raise self.error

        for error in (TimeoutError('fake timeout'), socket.timeout('fake timeout')):
            client = ProHttpBridgeClient(port=free_port(), timeout=0.1,
                                         opener=TimeoutOpener(error))
            with self.assertRaises(BridgeTimeoutError):
                client.health()

    def test_auth_error_uses_clean_json_code_message_and_envelope(self):
        with MockProBridgeServer(fail_endpoint='/status', fail_status=401,
                                 fail_code='AUTH_FAILED',
                                 fail_message='Bad token') as srv:
            with self.assertRaises(BridgeAuthError) as context:
                ProHttpBridgeClient(base_url=srv.base_url).status()
            error = context.exception
            self.assertEqual(error.message, 'Bad token')
            self.assertNotIn('{', error.message)
            self.assertEqual(error.code, 'AUTH_FAILED')
            self.assertTrue(error.envelope)
            self.assertEqual(error.envelope['error']['code'], 'AUTH_FAILED')

    def test_stop_after_timeout_leaves_no_listener(self):
        srv = MockProBridgeServer(delay=0.2).start()
        port = srv.port
        client = ProHttpBridgeClient(base_url=srv.base_url, timeout=0.03)
        with self.assertRaises(BridgeTimeoutError):
            client.health()
        srv.stop()
        self.assertIsNone(srv.thread)
        with self.assertRaises(OSError):
            socket.create_connection(('127.0.0.1', port), timeout=0.15).close()

    def test_all_exceptions_share_base(self):
        for cls in (BridgeNotRunningError, NoOpenProjectError, BridgeTimeoutError,
                    BridgeCommandError, BridgeAuthError):
            self.assertTrue(issubclass(cls, ProBridgeError))


class MCPPackageImportTests(unittest.TestCase):
    def test_from_repository_root_package_import_calls_tools(self):
        code = r'''
import json
import tempfile
from scripts import mcp_server

server = mcp_server.GeoCartoMCPServer()

def call(name, arguments):
    response = server.handle_json(json.dumps({
        "jsonrpc": "2.0", "id": 1, "method": "tools/call",
        "params": {"name": name, "arguments": arguments},
    }))
    return response["result"]["isError"]

with tempfile.TemporaryDirectory() as folder:
    print(json.dumps({
        "classify": call("classify_values", {"values": [1, 2, 3, 100]}),
        "preset": call("get_thematic_preset", {"topic": "population"}),
        "qa": call("run_map_qa", {"spec": {"export_dpi": 300, "title": "T", "font": "SimSun"}}),
        "cloud": call("cloud_cache_stats", {"cache_dir": folder}),
        "float_n": call("sample_palette", {"palette_name": "ylorrd", "n_classes": 5.0}),
        "int_n": call("sample_palette", {"palette_name": "ylorrd", "n_classes": 5}),
        "layout": call("optimize_layout", {"sample_kind": "diagonal"}),
        "render": call("render_academic_map", {"mode": "plan", "title": "Demo",
                                                "topic": "dem_elevation",
                                                "data_path": "C:/data/dem.tif",
                                                "values": [500, 700, 900, 1500, 2100],
                                                "sample_kind": "wide"}),
        "templates": call("list_academic_templates", {}),
    }))
'''
        env = os.environ.copy()
        env.pop('PYTHONPATH', None)
        completed = subprocess.run(
            [sys.executable, '-c', code], cwd=str(ROOT), env=env,
            capture_output=True, text=True, encoding='utf-8', timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        lines = [line for line in completed.stdout.splitlines() if line.strip()]
        results = json.loads(lines[-1])
        self.assertEqual(results, {
            'classify': False, 'preset': False, 'qa': False, 'cloud': False,
            'float_n': False, 'int_n': False, 'layout': False, 'render': False,
            'templates': False,
        })


class MCPProtocolTests(unittest.TestCase):
    def setUp(self):
        self.server = GeoCartoMCPServer()

    def test_initialize_contract(self):
        response = rpc(self.server, 'initialize', {'protocolVersion': '2024-11-05'})
        result = response['result']
        self.assertEqual(result['protocolVersion'], MCP_PROTOCOL_VERSION)
        self.assertEqual(result['capabilities'], {'tools': {}})
        self.assertEqual(result['serverInfo'], {'name': SERVER_NAME, 'version': SERVER_VERSION})
        self.assertEqual(SERVER_NAME, 'geocarto-pro')
        self.assertEqual(SERVER_VERSION, '0.8.1')

    def test_initialize_captures_client_agent_identity(self):
        bridge = ProHttpBridgeClient()
        server = GeoCartoMCPServer(bridge=bridge)
        response = rpc(server, 'initialize', {
            'protocolVersion': '2024-11-05',
            'clientInfo': {'name': 'Antigravity', 'version': '1.2.3'},
        })
        self.assertEqual(response['result']['serverInfo']['name'], SERVER_NAME)
        self.assertEqual(bridge.agent_name, 'Antigravity')
        self.assertEqual(bridge.agent_version, '1.2.3')
        # malformed clientInfo never breaks the handshake
        rpc(server, 'initialize', {'clientInfo': {'name': '', 'version': 3}})
        self.assertEqual(bridge.agent_name, 'Antigravity')

    def test_initialized_notification_has_no_response(self):
        message = {'jsonrpc': '2.0', 'method': 'notifications/initialized'}
        self.assertIsNone(self.server.handle_json(json.dumps(message)))

    def test_ping(self):
        self.assertEqual(rpc(self.server, 'ping')['result'], {})

    def test_tools_list_contains_twenty_two_tools(self):
        tools = rpc(self.server, 'tools/list')['result']['tools']
        self.assertEqual(len(tools), 22)
        self.assertEqual([tool['name'] for tool in tools], [
            'classify_values', 'get_thematic_preset', 'get_landcover_table', 'sample_palette',
            'run_map_qa', 'cloud_cache_stats', 'pro_bridge_status', 'pro_live_export',
            'optimize_layout', 'render_academic_map', 'list_academic_templates',
            'analyze_water_context', 'plan_multipanel_layout', 'get_spatial_stats_symbology',
            'discover_local_data', 'fetch_admin_boundary',
            'analyze_spatiotemporal_evolution', 'pro_tweak_layout_element',
            'generate_terrain_profile', 'pro_add_layout_picture',
            'pro_inspect_layout', 'pro_batch_tweak_layout',
        ])

    def test_tools_list_schemas(self):
        tools = {tool['name']: tool for tool in rpc(self.server, 'tools/list')['result']['tools']}
        for tool in tools.values():
            self.assertEqual(tool['inputSchema']['type'], 'object')
            self.assertIsInstance(tool['inputSchema']['properties'], dict)
            self.assertIsInstance(tool['inputSchema']['required'], list)
        self.assertIn('values', tools['classify_values']['inputSchema']['properties'])
        self.assertIn('topic', tools['get_thematic_preset']['inputSchema']['properties'])
        self.assertIn('system_name', tools['get_landcover_table']['inputSchema']['properties'])
        self.assertIn('n_classes', tools['sample_palette']['inputSchema']['properties'])
        self.assertIn('spec', tools['run_map_qa']['inputSchema']['properties'])
        self.assertIn('cache_dir', tools['cloud_cache_stats']['inputSchema']['properties'])
        self.assertEqual(tools['pro_bridge_status']['inputSchema']['required'], [])
        self.assertEqual(tools['pro_live_export']['inputSchema']['required'],
                         ['layout_name', 'output_path'])
        self.assertIn('return_preview',
                      tools['pro_live_export']['inputSchema']['properties'])
        self.assertIn('preview_max_px',
                      tools['pro_live_export']['inputSchema']['properties'])
        self.assertEqual(
            tools['pro_live_export']['inputSchema']['properties']['return_preview']['default'],
            False)
        self.assertEqual(
            tools['pro_live_export']['inputSchema']['properties']['preview_max_px']['default'],
            1200)
        self.assertEqual(
            tools['analyze_spatiotemporal_evolution']['inputSchema']['required'],
            ['snapshots'])
        self.assertIn(
            'snapshots',
            tools['analyze_spatiotemporal_evolution']['inputSchema']['properties'])
        terrain = tools['generate_terrain_profile']['inputSchema']
        self.assertEqual(terrain['required'], [])
        for key in ('dem_path', 'line_coords', 'coords_wgs84', 'n_samples',
                    'distances_km', 'elevations_m', 'output_svg', 'output_png',
                    'markers', 'palette', 'fill_rgb', 'line_rgb'):
            self.assertIn(key, terrain['properties'])
        self.assertEqual(terrain['properties']['n_samples']['default'], 200)
        self.assertEqual(terrain['properties']['width_px']['default'], 1400)
        self.assertEqual(terrain['properties']['height_px']['default'], 460)
        self.assertEqual(terrain['properties']['compact']['default'], True)
        self.assertEqual(terrain['properties']['font_scale']['default'], 1.0)
        self.assertIn('hypsometric', terrain['properties']['palette']['enum'])
        self.assertIn('nature_hypsometric', terrain['properties']['palette']['enum'])
        self.assertIn('oneOf', terrain)
        live_export_description = tools['pro_live_export']['description']
        self.assertIn('world_hillshade_light', live_export_description)
        self.assertIn('legend_exclude_layers', live_export_description)
        self.assertIn('return_preview', live_export_description)
        picture_description = tools['pro_add_layout_picture']['description']
        self.assertIn('compact=true', picture_description)
        self.assertIn('return_preview', picture_description)
        terrain_description = tools['generate_terrain_profile']['description']
        self.assertIn('compact=True', terrain_description)
        self.assertIn('hypsometric', terrain_description)
        self.assertIn('return_preview', terrain_description)
        self.assertIn('sample_kind',
                      tools['optimize_layout']['inputSchema']['properties'])
        self.assertIn('polygons', tools['optimize_layout']['inputSchema']['properties'])
        self.assertIn('oneOf', tools['optimize_layout']['inputSchema'])
        for key in ('mode', 'title', 'strict_qa', 'create_project_if_missing',
                    'template', 'template_pagx', 'auto_basemap'):
            self.assertIn(key, tools['render_academic_map']['inputSchema']['properties'])
        self.assertIn('template_style',
                      tools['render_academic_map']['inputSchema']['properties'])
        self.assertEqual(tools['list_academic_templates']['inputSchema']['required'], [])
        self.assertEqual(tools['analyze_water_context']['inputSchema']['required'], ['bbox_wgs84'])

        inspect_schema = tools['pro_inspect_layout']['inputSchema']
        self.assertEqual(inspect_schema['required'], [])
        self.assertIn('layout_name', inspect_schema['properties'])
        self.assertIn('before editing', tools['pro_inspect_layout']['description'].lower())

        tweak_schema = tools['pro_tweak_layout_element']['inputSchema']
        self.assertEqual(tweak_schema['required'], ['layout_name', 'element_name'])
        for key in ('font_name', 'font_size_pt', 'bold', 'italic', 'color_rgb',
                    'scalebar_style', 'scalebar_unit', 'scalebar_divisions',
                    'scalebar_subdivisions', 'north_arrow_style', 'legend_title',
                    'legend_title_pt', 'legend_item_pt', 'legend_columns',
                    'legend_show_layer_name', 'legend_show_heading',
                    'legend_exclude_layers', 'patch_width_pt', 'patch_height_pt',
                    'graticule_size_pt', 'graticule_font', 'graticule_interval',
                    'graticule_visible'):
            self.assertIn(key, tweak_schema['properties'])

        batch_schema = tools['pro_batch_tweak_layout']['inputSchema']
        self.assertEqual(batch_schema['required'], ['layout_name', 'edits'])
        self.assertEqual(batch_schema['properties']['edits']['minItems'], 1)
        edit_schema = batch_schema['properties']['edits']['items']
        self.assertIn('oneOf', edit_schema)
        for key in ('element_name', 'element_names', 'match_kind', 'match_prefix',
                    'match_suffix', 'dx_mm', 'text', 'visible', 'font_name',
                    'font_size_pt', 'scalebar_style', 'legend_columns',
                    'graticule_visible'):
            self.assertIn(key, edit_schema['properties'])
        self.assertIn('never', tools['pro_batch_tweak_layout']['description'].lower())
        self.assertIn('pro_inspect_layout',
                      tools['pro_batch_tweak_layout']['description'])
        self.assertIn('old .aprx', tools['pro_inspect_layout']['description'])
        tweak_description = tools['pro_tweak_layout_element']['description']
        self.assertIn('deep-style', tweak_description)
        self.assertIn('pro_batch_tweak_layout', tweak_description)
        self.assertIn('return_preview', tweak_description)
        for tool_name in ('pro_bridge_status', 'pro_live_export', 'pro_inspect_layout',
                          'pro_tweak_layout_element', 'pro_batch_tweak_layout'):
            description = tools[tool_name]['description']
            self.assertIn('QGIS', description, tool_name)
            self.assertIn('ArcGIS Pro', description, tool_name)
        self.assertIn('qgz', tools['pro_inspect_layout']['description'])

    def test_unknown_method(self):
        response = rpc(self.server, 'not/a/method')
        self.assertEqual(response['error']['code'], -32601)

    def test_parse_error(self):
        response = self.server.handle_json('{not json')
        self.assertEqual(response['error']['code'], -32700)
        self.assertIsNone(response['id'])

    def test_invalid_request(self):
        for message in ([], {'jsonrpc': '1.0', 'id': 1, 'method': 'ping'},
                        {'jsonrpc': '2.0', 'id': 1}):
            response = self.server.handle_json(json.dumps(message))
            self.assertEqual(response['error']['code'], -32600)

    def test_invalid_params(self):
        response = rpc(self.server, 'tools/list', [])
        self.assertEqual(response['error']['code'], -32602)

    def test_unknown_tool_is_invalid_params(self):
        response = tool_call(self.server, 'missing_tool', {})
        self.assertEqual(response['error']['code'], -32602)

    def test_tools_call_requires_name_and_object_arguments(self):
        response = rpc(self.server, 'tools/call', {'arguments': {}})
        self.assertEqual(response['error']['code'], -32602)
        response = rpc(self.server, 'tools/call', {'name': 'classify_values',
                                                   'arguments': [1, 2]})
        self.assertEqual(response['error']['code'], -32602)

    def test_tool_execution_error_is_iserror(self):
        response = tool_call(self.server, 'classify_values', {})
        text = tool_error(self, response)
        self.assertIn('missing required', text.lower())

    def test_id_is_preserved(self):
        for request_id in (7, 'abc'):
            response = rpc(self.server, 'ping', request_id=request_id)
            self.assertEqual(response['id'], request_id)

    def test_missing_jsonrpc_is_invalid_request(self):
        response = self.server.handle_json(json.dumps({'id': 1, 'method': 'ping'}))
        self.assertEqual(response['error']['code'], -32600)


class MCPToolTests(unittest.TestCase):
    def setUp(self):
        self.mock = MockProBridgeServer().start()
        self.bridge = ProHttpBridgeClient(base_url=self.mock.base_url, timeout=2.0)
        self.bridge.create_layout('L')
        self.server = GeoCartoMCPServer(bridge=self.bridge)
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)

    def tearDown(self):
        self.mock.stop()

    def test_classify_values(self):
        response = tool_call(self.server, 'classify_values', {
            'values': [1, 2, 3, 100, 20000], 'classes': 5, 'method': 'auto',
        })
        payload = tool_payload(self, response)
        self.assertIn('breaks', payload)
        self.assertIn('method_used', payload)
        self.assertGreaterEqual(len(payload['labels']), 1)

    def test_get_thematic_preset(self):
        payload = tool_payload(self, tool_call(self.server, 'get_thematic_preset',
                                               {'topic': '人口'}))
        self.assertEqual(payload['id'], 'population_density')
        self.assertEqual(payload['language'], 'zh')

    def test_get_landcover_table(self):
        payload = tool_payload(self, tool_call(self.server, 'get_landcover_table', {
            'system_name': 'cnlucc', 'level': 'primary',
        }))
        self.assertEqual(len(payload), 6)
        self.assertEqual(payload[0][0], 1)

    def test_sample_palette(self):
        payload = tool_payload(self, tool_call(self.server, 'sample_palette', {
            'palette_name': 'ylorrd', 'n_classes': 7,
        }))
        self.assertEqual(len(payload), 7)
        self.assertTrue(all(len(color) == 3 for color in payload))

    def test_run_map_qa_pass(self):
        spec = {'export_dpi': 300, 'title': 'T', 'font': 'SimSun'}
        payload = tool_payload(self, tool_call(self.server, 'run_map_qa', {'spec': spec}))
        self.assertTrue(payload['passed'])
        self.assertEqual(payload['pass_count'], 12)

    def test_run_map_qa_markdown(self):
        spec = {'export_dpi': 300, 'title': 'T', 'font': 'SimSun'}
        payload = tool_payload(self, tool_call(self.server, 'run_map_qa', {
            'spec': spec, 'as_markdown': True,
        }))
        self.assertIn('markdown', payload)
        self.assertIn('QA01_EXPORT_DPI', payload['markdown'])

    def test_cloud_cache_stats(self):
        payload = tool_payload(self, tool_call(self.server, 'cloud_cache_stats',
                                               {'cache_dir': self.tempdir.name}))
        self.assertEqual(payload['file_count'], 0)
        self.assertEqual(payload['total_bytes'], 0)

    def test_pro_bridge_status(self):
        payload = tool_payload(self, tool_call(self.server, 'pro_bridge_status', {}))
        self.assertTrue(payload['project_open'])
        self.assertIn('maps', payload)

    def test_mock_bridge_qgis_health_and_status(self):
        with MockProBridgeServer(host='qgis') as qgis:
            client = ProHttpBridgeClient(base_url=qgis.base_url, timeout=2.0)
            health = client.health()
            status = client.status()
        self.assertEqual(health['host'], 'qgis')
        self.assertEqual(health['qgis_version'], '3.44.9')
        self.assertEqual(status['host'], 'qgis')
        self.assertEqual(status['qgis_version'], '3.44.9')

    def test_mock_bridge_default_health_is_unchanged(self):
        with MockProBridgeServer() as pro:
            health = ProHttpBridgeClient(base_url=pro.base_url, timeout=2.0).health()
        self.assertNotIn('host', health)
        self.assertNotIn('qgis_version', health)
        self.assertEqual(health['pro_version'], '3.4.0')

    def test_mock_bridge_rejects_unknown_host(self):
        with self.assertRaises(ValueError):
            MockProBridgeServer(host='qgis2')

    def test_pro_bridge_status_qgis_end_to_end(self):
        with MockProBridgeServer(host='qgis') as qgis:
            bridge = ProHttpBridgeClient(base_url=qgis.base_url, timeout=2.0)
            server = GeoCartoMCPServer(bridge=bridge)
            payload = tool_payload(self, tool_call(server, 'pro_bridge_status', {}))
        self.assertEqual(payload['host'], 'qgis')
        self.assertEqual(payload['qgis_version'], '3.44.9')
        self.assertTrue(payload['project_open'])
        self.assertIn('layouts', payload)

    def test_initialize_agent_identity_reaches_pro_status(self):
        rpc(self.server, 'initialize', {
            'clientInfo': {'name': 'Claude Desktop', 'version': '0.9.0'},
        })
        payload = tool_payload(self, tool_call(self.server, 'pro_bridge_status', {}))
        self.assertEqual(payload['agent_name'], 'Claude Desktop')
        self.assertTrue(payload['agent_connected'])
        self.assertIsNotNone(payload['last_agent_seen'])

    def test_pro_live_export(self):
        output = str(Path(self.tempdir.name) / 'live.png')
        payload = tool_payload(self, tool_call(self.server, 'pro_live_export', {
            'layout_name': 'L', 'output_path': output, 'dpi': 300,
        }))
        self.assertTrue(payload['exported'])
        self.assertTrue(Path(output).exists())

    def test_pro_live_export_default_keeps_one_text_block(self):
        output = str(Path(self.tempdir.name) / 'plain.png')
        response = tool_call(self.server, 'pro_live_export', {
            'layout_name': 'L', 'output_path': output,
        })
        result = response['result']
        self.assertFalse(result['isError'], result)
        self.assertEqual(len(result['content']), 1)
        self.assertEqual(result['content'][0]['type'], 'text')
        payload = json.loads(result['content'][0]['text'])
        self.assertNotIn('preview', payload)
        self.assertNotIn('preview_warning', payload)

    @unittest.skipUnless(HAS_PIL, 'Pillow is required to build and decode the preview fixture')
    def test_pro_live_export_preview_returns_mcp_image_block(self):
        buffer = io.BytesIO()
        PILImage.new('RGB', (600, 300), (30, 120, 200)).save(buffer, format='PNG')
        bridge = ImageWritingBridge(buffer.getvalue())
        server = GeoCartoMCPServer(bridge=bridge)
        output = str(Path(self.tempdir.name) / 'preview.png')
        response = tool_call(server, 'pro_live_export', {
            'layout_name': 'L', 'output_path': output,
            'return_preview': True, 'preview_max_px': 256,
        })
        result = response['result']
        self.assertFalse(result['isError'], result)
        self.assertEqual([block['type'] for block in result['content']],
                         ['text', 'image'])
        image_block = result['content'][1]
        self.assertEqual(image_block['mimeType'], 'image/jpeg')
        payload = json.loads(result['content'][0]['text'])
        self.assertTrue(payload['preview']['returned'])
        self.assertEqual(payload['preview']['mime_type'], 'image/jpeg')
        self.assertLessEqual(max(payload['preview']['width'],
                                 payload['preview']['height']), 256)
        self.assertNotIn('preview_warning', payload)
        decoded = base64.b64decode(image_block['data'])
        with PILImage.open(io.BytesIO(decoded)) as image:
            self.assertEqual(image.format, 'JPEG')
            self.assertLessEqual(max(image.size), 256)
            self.assertAlmostEqual(image.size[0] / image.size[1], 2.0, places=1)

    def test_pro_live_export_preview_without_pillow_inlines_small_image(self):
        bridge = ImageWritingBridge(TINY_PNG_BYTES)
        server = GeoCartoMCPServer(bridge=bridge)
        output = str(Path(self.tempdir.name) / 'tiny.png')
        real_import = __import__
        with mock.patch('builtins.__import__',
                        side_effect=block_pil_import(real_import)):
            response = tool_call(server, 'pro_live_export', {
                'layout_name': 'L', 'output_path': output, 'return_preview': True,
            })
        result = response['result']
        self.assertFalse(result['isError'], result)
        self.assertEqual([block['type'] for block in result['content']],
                         ['text', 'image'])
        image_block = result['content'][1]
        self.assertEqual(image_block['mimeType'], 'image/png')
        self.assertEqual(base64.b64decode(image_block['data']), TINY_PNG_BYTES)
        payload = json.loads(result['content'][0]['text'])
        self.assertEqual(payload['preview']['encoder'], 'raw_bytes')
        self.assertFalse(payload['preview']['pillow_available'])
        self.assertNotIn('preview_warning', payload)

    def test_pro_live_export_preview_without_pillow_warns_for_large_image(self):
        bridge = ImageWritingBridge(TINY_PNG_BYTES)
        server = GeoCartoMCPServer(bridge=bridge)
        output = str(Path(self.tempdir.name) / 'large.png')
        real_import = __import__
        with mock.patch('mcp_server.PREVIEW_FALLBACK_MAX_BYTES', 16), \
                mock.patch('builtins.__import__',
                           side_effect=block_pil_import(real_import)):
            response = tool_call(server, 'pro_live_export', {
                'layout_name': 'L', 'output_path': output, 'return_preview': True,
            })
        result = response['result']
        self.assertFalse(result['isError'], result)
        self.assertEqual(len(result['content']), 1)
        payload = json.loads(result['content'][0]['text'])
        self.assertFalse(payload['preview']['returned'])
        self.assertIn('preview_unavailable', payload['preview_warning'])
        self.assertIn('Pillow', payload['preview_warning'])

    def test_pro_live_export_preview_missing_file_warns_without_failing(self):
        bridge = ImageWritingBridge(b'', write=False)
        server = GeoCartoMCPServer(bridge=bridge)
        output = str(Path(self.tempdir.name) / 'missing.png')
        response = tool_call(server, 'pro_live_export', {
            'layout_name': 'L', 'output_path': output, 'return_preview': True,
        })
        result = response['result']
        self.assertFalse(result['isError'], result)
        self.assertEqual(len(result['content']), 1)
        payload = json.loads(result['content'][0]['text'])
        self.assertFalse(payload['preview']['returned'])
        self.assertIn('does not exist', payload['preview_warning'])

    def test_pro_live_export_preview_max_px_minimum(self):
        bridge = ImageWritingBridge(TINY_PNG_BYTES)
        server = GeoCartoMCPServer(bridge=bridge)
        response = tool_call(server, 'pro_live_export', {
            'layout_name': 'L', 'output_path': str(Path(self.tempdir.name) / 'x.png'),
            'return_preview': True, 'preview_max_px': 200,
        })
        text = tool_error(self, response)
        self.assertIn('preview_max_px', text)

    def test_analyze_spatiotemporal_evolution_tool(self):
        payload = tool_payload(self, tool_call(
            self.server, 'analyze_spatiotemporal_evolution', {
                'snapshots': [
                    {'year': 1975, 'points': [[0, 0, 1], [10, 0, 3]]},
                    {'year': 2025, 'points': [[0, 0, 1], [30, 0, 3]]},
                ],
                'kde_bandwidth_m': 5.0,
                'kde_grid_size': 16,
            }))
        self.assertEqual([period['year'] for period in payload['periods']],
                         [1975, 2025])
        self.assertAlmostEqual(payload['periods'][0]['centroid']['x'], 7.5)
        self.assertAlmostEqual(payload['periods'][1]['centroid']['x'], 22.5)
        segment = payload['migration']['segments'][0]
        self.assertAlmostEqual(segment['distance_m'], 15.0)
        self.assertAlmostEqual(segment['azimuth_deg'], 90.0)
        self.assertEqual(len(payload['sde']['periods'][0]['ring']), 73)
        self.assertAlmostEqual(payload['kde']['periods'][0]['density_sum'], 4.0)
        self.assertFalse(payload['warnings'])

    def test_analyze_spatiotemporal_evolution_rejects_bad_snapshots(self):
        text = tool_error(self, tool_call(
            self.server, 'analyze_spatiotemporal_evolution',
            {'snapshots': [{'points': [[0, 0]]}]}))
        self.assertIn('missing required', text.lower())
        text = tool_error(self, tool_call(
            self.server, 'analyze_spatiotemporal_evolution',
            {'snapshots': [{'year': 2000, 'points': [[0, 0]]},
                           {'year': 2000, 'points': [[1, 1]]}]}))
        self.assertIn('duplicate snapshot year', text)

    def test_pro_live_export_qa_block(self):
        output = Path(self.tempdir.name) / 'blocked.png'
        response = tool_call(self.server, 'pro_live_export', {
            'layout_name': 'L', 'output_path': str(output),
            'qa_spec': {'export_dpi': 100, 'title': 'T', 'font': 'SimSun'},
        })
        text = tool_error(self, response)
        self.assertIn('QA preflight failed', text)
        self.assertFalse(output.exists())

    def test_pro_live_export_with_qa_report(self):
        output = str(Path(self.tempdir.name) / 'checked.png')
        payload = tool_payload(self, tool_call(self.server, 'pro_live_export', {
            'layout_name': 'L', 'output_path': output,
            'qa_spec': {'export_dpi': 300, 'title': 'T', 'font': 'SimSun'},
        }))
        self.assertIn('qa_report', payload)
        self.assertTrue(payload['qa_report']['passed'])

    def test_no_bridge_tools_are_iserror(self):
        server = GeoCartoMCPServer()
        self.assertIn('No ProHttpBridgeClient',
                      tool_error(self, tool_call(server, 'pro_bridge_status', {})))
        self.assertIn('No ProHttpBridgeClient',
                      tool_error(self, tool_call(server, 'pro_live_export', {
                          'layout_name': 'L', 'output_path': 'x.png',
                      })))
        self.assertIn('No ProHttpBridgeClient',
                      tool_error(self, tool_call(server, 'pro_inspect_layout', {})))
        self.assertIn('No ProHttpBridgeClient',
                      tool_error(self, tool_call(server, 'pro_batch_tweak_layout', {
                          'layout_name': 'L',
                          'edits': [{'element_name': 'title', 'text': 'x'}],
                      })))

    def test_integral_float_integer_arguments_are_normalised(self):
        float_result = tool_payload(self, tool_call(self.server, 'sample_palette', {
            'palette_name': 'ylorrd', 'n_classes': 5.0,
        }))
        int_result = tool_payload(self, tool_call(self.server, 'sample_palette', {
            'palette_name': 'ylorrd', 'n_classes': 5,
        }))
        self.assertEqual(float_result, int_result)
        self.assertEqual(len(float_result), 5)
        classify_float = tool_payload(self, tool_call(self.server, 'classify_values', {
            'values': [1, 2, 3, 100], 'classes': 5.0,
        }))
        classify_int = tool_payload(self, tool_call(self.server, 'classify_values', {
            'values': [1, 2, 3, 100], 'classes': 5,
        }))
        self.assertEqual(classify_float, classify_int)
        output = str(Path(self.tempdir.name) / 'float_dpi.png')
        export = tool_payload(self, tool_call(self.server, 'pro_live_export', {
            'layout_name': 'L', 'output_path': output, 'dpi': 300.0,
        }))
        self.assertEqual(export['dpi'], 300)

    def test_optimize_layout_sample_kind(self):
        payload = tool_payload(self, tool_call(self.server, 'optimize_layout', {
            'sample_kind': 'diagonal',
        }))
        self.assertIn('placements', payload)
        self.assertIn('metrics', payload)
        self.assertIn('qa_layout_meta', payload)
        json.dumps(payload, ensure_ascii=False)

    def test_optimize_layout_custom_polygons(self):
        payload = tool_payload(self, tool_call(self.server, 'optimize_layout', {
            'polygons': [[[0, 0], [10, 0], [10, 10], [0, 10]]],
            'grid_size': 40,
        }))
        self.assertEqual(payload['geometry_type'], 'compact')
        self.assertIn('placements', payload)

    def test_optimize_layout_requires_exactly_one_input(self):
        text = tool_error(self, tool_call(self.server, 'optimize_layout', {}))
        self.assertIn('exactly one', text)
        text = tool_error(self, tool_call(self.server, 'optimize_layout', {
            'sample_kind': 'compact',
            'polygons': [[[0, 0], [10, 0], [10, 10]]],
        }))
        self.assertIn('exactly one', text)

    @staticmethod
    def render_request(**overrides):
        request = {'title': 'Demo elevation', 'topic': 'dem_elevation',
                   'data_path': 'C:/data/dem.tif',
                   'values': [500, 620, 700, 900, 1100, 1300, 1500, 1600, 1800, 2100],
                   'sample_kind': 'wide'}
        request.update(overrides)
        return request

    def test_render_academic_map_plan(self):
        payload = tool_payload(self, tool_call(
            self.server, 'render_academic_map', self.render_request(mode='plan')))
        self.assertEqual(payload['title'], 'Demo elevation')
        self.assertEqual(len(payload['live_steps']), 8)
        self.assertIn('classification', payload)
        self.assertIn('qa_report', payload)

    def test_analyze_water_context_tool(self):
        coastal = tool_payload(self, tool_call(self.server, 'analyze_water_context', {
            'bbox_wgs84': [119.5, 35.58, 121.0, 37.15],
        }))
        self.assertEqual(coastal['scene_type'], 'coastal_ocean')
        self.assertTrue(coastal['is_coastal'])
        inland = tool_payload(self, tool_call(self.server, 'analyze_water_context', {
            'bbox_wgs84': [106.34, 35.24, 108.76, 37.17],
        }))
        self.assertEqual(inland['scene_type'], 'inland_terrestrial')
        self.assertFalse(inland['is_coastal'])

    def test_plan_multipanel_and_spatial_stats_tools(self):
        triple = tool_payload(self, tool_call(self.server, 'plan_multipanel_layout', {
            'family': 'triple', 'include_south_sea': True,
        }))
        self.assertEqual(triple['family'], 'study_triple')
        self.assertEqual(len(triple['panels']), 4)

        sm = tool_payload(self, tool_call(self.server, 'plan_multipanel_layout', {
            'family': 'small_multiples', 'n_panels': 3, 'region_aspect': 1.2,
            'titles': ['2000', '2010', '2020'],
        }))
        self.assertEqual(sm['family'], 'small_multiples')
        self.assertEqual(sm['legend_mode'], 'cell')

        gi = tool_payload(self, tool_call(self.server, 'get_spatial_stats_symbology', {
            'kind': 'gi_bin',
        }))
        self.assertEqual(gi['style_kind'], 'polygon_unique')
        self.assertEqual(len(gi['unique_values']), 7)

        lisa = tool_payload(self, tool_call(self.server, 'get_spatial_stats_symbology', {
            'kind': 'lisa_cotype', 'english': True,
        }))
        self.assertEqual(len(lisa['unique_values']), 5)

    def test_mcp_server_cli_stdio_subprocess(self):
        script = str(ROOT / 'scripts' / 'mcp_server.py')
        requests_text = '\n'.join([
            json.dumps({
                'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
                'params': {'clientInfo': {'name': 'ExternalAgent', 'version': '1.0'}},
            }),
            json.dumps({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list', 'params': {}}),
            json.dumps({
                'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                'params': {'name': 'analyze_water_context',
                           'arguments': {'bbox_wgs84': [119.5, 35.58, 121.0, 37.15]}},
            }),
        ]) + '\n'
        completed = subprocess.run(
            [sys.executable, script, '--no-bridge'],
            input=requests_text, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        lines = [json.loads(line) for line in completed.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[0]['result']['serverInfo']['name'], SERVER_NAME)
        self.assertEqual(len(lines[1]['result']['tools']), 22)
        payload = json.loads(lines[2]['result']['content'][0]['text'])
        self.assertEqual(payload['scene_type'], 'coastal_ocean')

    def test_pro_add_layout_picture_tool(self):
        img_path = Path(self.tempdir.name) / 'profile_inset.png'
        img_path.write_bytes(b'\x89PNG\r\n\x1a\nfake')
        payload = tool_payload(self, tool_call(self.server, 'pro_add_layout_picture', {
            'layout_name': 'L',
            'image_path': str(img_path),
            'rect': [280.0, 210.0, 100.0, 36.0],
            'name': 'profile_aa',
            'border_rgb': [120, 120, 120],
            'border_width_pt': 0.8,
            'background_rgb': [255, 255, 255],
        }))
        self.assertTrue(payload['created'])
        self.assertEqual(payload['layout'], 'L')
        self.assertEqual(payload['element'], 'profile_aa')
        self.assertTrue(payload['card'])
        self.assertEqual(payload['rect'], [280.0, 210.0, 100.0, 36.0])

    def test_inplace_edit_workflow_against_real_mock_bridge(self):
        """End-to-end MCP -> ProHttpBridgeClient -> MockProBridgeServer in-place layout editing."""
        self.bridge.create_map('M_batch')
        self.bridge.create_layout('L_six', 420.0, 297.0)
        panels = [
            {
                'name': 'panel_%d' % idx,
                'map_name': 'M_batch',
                'heading': '(%s) Panel %d' % (chr(96 + idx), idx),
                'rect': [20.0 + ((idx - 1) % 3) * 125.0,
                         155.0 if idx <= 3 else 50.0, 115.0, 90.0],
            }
            for idx in range(1, 7)
        ]
        self.bridge.assemble_multipanel_layout(
            'L_six', panels, title='Six-Panel Test',
            legends=[{'name': 'legend', 'map_frame_name': 'panel_1',
                      'rect': [20.0, 12.0, 180.0, 28.0], 'columns': 2}],
            scalebars=[{'name': 'scalebar', 'map_frame_name': 'panel_1',
                        'rect': [220.0, 14.0, 90.0, 14.0]}],
        )
        inspected = tool_payload(self, tool_call(self.server, 'pro_inspect_layout', {
            'layout_name': 'L_six',
        }))
        self.assertEqual(inspected['layout'], 'L_six')
        names = {el['name'] for el in inspected['elements']}
        for idx in range(1, 7):
            self.assertIn('panel_%d_heading' % idx, names)
        self.assertIn('scalebar', names)
        self.assertIn('legend', names)

        batched = tool_payload(self, tool_call(self.server, 'pro_batch_tweak_layout', {
            'layout_name': 'L_six',
            'edits': [
                {'match_kind': 'text', 'match_suffix': '_heading',
                 'font_name': 'Times New Roman', 'font_size_pt': 12.0, 'bold': True},
                {'element_name': 'scalebar', 'scalebar_style': 'double_line',
                 'scalebar_divisions': 5},
                {'element_name': 'legend', 'legend_columns': 3, 'legend_item_pt': 8.5},
            ],
        }))
        self.assertEqual(batched['layout'], 'L_six')
        self.assertEqual(batched['tweaked_count'], 8)

        after = tool_payload(self, tool_call(self.server, 'pro_inspect_layout', {
            'layout_name': 'L_six',
        }))
        by_name = {el['name']: el for el in after['elements']}
        for idx in range(1, 7):
            heading = by_name['panel_%d_heading' % idx]
            self.assertEqual(heading['font_name'], 'Times New Roman')
            self.assertAlmostEqual(heading['font_size_pt'], 12.0, places=3)
            self.assertTrue(heading['bold'])
        self.assertEqual(by_name['scalebar']['divisions'], 5)
        self.assertEqual(by_name['legend']['columns'], 3)

    def test_pro_tweak_layout_element_tool(self):
        self.bridge.create_map('M_tweak')
        self.bridge.assemble_academic_layout(
            'L', 'M_tweak', 'Old Title',
            placements={'legend': {'rect': [30.0, 30.0, 60.0, 80.0], 'corner': 'BL'}},
        )
        moved = tool_payload(self, tool_call(self.server, 'pro_tweak_layout_element', {
            'layout_name': 'L',
            'element_name': 'legend',
            'dy_mm': -4.0,
            'visible': True,
        }))
        self.assertTrue(moved['tweaked'])
        self.assertEqual(moved['layout'], 'L')
        self.assertEqual(moved['element'], 'legend')
        self.assertAlmostEqual(moved['y_mm'], 26.0, places=3)

        renamed = tool_payload(self, tool_call(self.server, 'pro_tweak_layout_element', {
            'layout_name': 'L',
            'element_name': 'title',
            'text': 'Updated Academic Title',
        }))
        self.assertTrue(renamed['tweaked'])
        self.assertEqual(renamed['text'], 'Updated Academic Title')

    def test_pro_inspect_layout_tool(self):
        bridge = LayoutEditBridge()
        server = GeoCartoMCPServer(bridge=bridge)
        active = tool_payload(self, tool_call(server, 'pro_inspect_layout', {}))
        self.assertEqual(active['layout'], 'ActiveLayout')
        self.assertEqual(active['element_count'], 3)
        self.assertEqual(active['elements'][0]['name'], 'title_1')
        self.assertEqual(active['elements'][0]['font_name'], 'Arial')
        self.assertEqual(active['elements'][1]['kind'], 'scalebar')
        self.assertEqual(bridge.calls[-1], ('inspect', None))

        old_layout = tool_payload(self, tool_call(
            server, 'pro_inspect_layout', {'layout_name': 'OldUserLayout'}))
        self.assertEqual(old_layout['layout'], 'OldUserLayout')
        self.assertEqual(bridge.calls[-1], ('inspect', 'OldUserLayout'))
        self.assertEqual(old_layout['elements'][2]['title'], '图例')

    def test_pro_tweak_layout_element_style_fields(self):
        bridge = LayoutEditBridge()
        server = GeoCartoMCPServer(bridge=bridge)
        style = {
            'font_name': 'Times New Roman', 'font_size_pt': 16.0,
            'bold': True, 'italic': False, 'color_rgb': [30, 40, 50],
            'scalebar_style': 'double_line', 'scalebar_unit': 'kilometers',
            'scalebar_divisions': 5, 'scalebar_subdivisions': 2,
            'north_arrow_style': 'esri_north_arrow_1',
            'legend_title': '图例', 'legend_title_pt': 12.0, 'legend_item_pt': 9.0,
            'legend_columns': 3, 'legend_show_layer_name': False,
            'legend_show_heading': True,
            'legend_exclude_layers': ['hillshade', 'graticule'],
            'patch_width_pt': 22.0, 'patch_height_pt': 18.0,
            'graticule_size_pt': 8.0, 'graticule_font': 'Times New Roman',
            'graticule_interval': 2.0, 'graticule_visible': False,
        }
        payload = tool_payload(self, tool_call(
            server, 'pro_tweak_layout_element',
            {'layout_name': 'L', 'element_name': 'title_1', **style}))
        self.assertTrue(payload['tweaked'])
        applied = bridge.calls[-1][3]
        for key, value in style.items():
            self.assertEqual(applied[key], value, key)

        basic = tool_payload(self, tool_call(server, 'pro_tweak_layout_element', {
            'layout_name': 'L', 'element_name': 'title_1',
            'dx_mm': 2.0, 'text': 'New heading',
        }))
        self.assertTrue(basic['tweaked'])
        basic_applied = bridge.calls[-1][3]
        self.assertEqual(basic_applied['dx_mm'], 2.0)
        self.assertEqual(basic_applied['text'], 'New heading')
        for key in ('font_name', 'scalebar_style', 'north_arrow_style',
                    'legend_columns', 'graticule_visible'):
            self.assertNotIn(key, basic_applied)

        # A pre-T27 bridge with the old fixed signature must still accept basic edits.
        legacy = LegacyTweakBridge()
        legacy_server = GeoCartoMCPServer(bridge=legacy)
        legacy_payload = tool_payload(self, tool_call(
            legacy_server, 'pro_tweak_layout_element', {
                'layout_name': 'L', 'element_name': 'title',
                'dx_mm': 3.0, 'text': 'Legacy heading',
            }))
        self.assertTrue(legacy_payload['tweaked'])
        self.assertEqual(legacy.calls[-1]['dx_mm'], 3.0)
        self.assertEqual(legacy.calls[-1]['text'], 'Legacy heading')

    def test_pro_batch_tweak_layout_tool(self):
        bridge = LayoutEditBridge()
        server = GeoCartoMCPServer(bridge=bridge)
        edits = [
            {'match_kind': 'text', 'match_suffix': '_heading',
             'font_name': 'Times New Roman', 'font_size_pt': 15.0, 'bold': True},
            {'element_name': 'scalebar_1', 'scalebar_style': 'double_line',
             'scalebar_divisions': 5},
            {'element_names': ['legend_title', 'legend_items'],
             'legend_columns': 3, 'legend_item_pt': 9.0},
        ]
        payload = tool_payload(self, tool_call(
            server, 'pro_batch_tweak_layout',
            {'layout_name': 'L', 'edits': edits}))
        self.assertTrue(payload['tweaked'])
        self.assertEqual(payload['count'], 3)
        self.assertEqual(len(payload['results']), 3)
        self.assertEqual(bridge.calls[-1], ('batch', 'L', edits))

        empty = tool_error(self, tool_call(
            server, 'pro_batch_tweak_layout', {'layout_name': 'L', 'edits': []}))
        self.assertIn('at least 1', empty.lower())
        missing = tool_error(self, tool_call(
            server, 'pro_batch_tweak_layout', {'layout_name': 'L'}))
        self.assertIn('missing required', missing.lower())

    def test_generate_terrain_profile_tool(self):
        svg_path = Path(self.tempdir.name) / 'profile.svg'
        payload = tool_payload(self, tool_call(
            self.server, 'generate_terrain_profile', {
                'distances_km': [0, 1, 2, 3, 4],
                'elevations_m': [100, 150, 120, 180, 140],
                'output_svg': str(svg_path),
                'start_label': 'A',
                'end_label': "A'",
                'markers': [{'distance_km': 1.5, 'label': 'Yellow River'}],
            }))
        self.assertEqual(payload['mode'], 'arrays')
        self.assertAlmostEqual(payload['total_length_km'], 4.0)
        self.assertAlmostEqual(payload['relief_m'], 80.0)
        self.assertAlmostEqual(payload['cumulative_ascent_m'], 110.0)
        self.assertAlmostEqual(payload['cumulative_descent_m'], 70.0)
        self.assertEqual(payload['valid_sample_count'], 5)
        self.assertEqual(len(payload['samples']), 5)
        self.assertTrue(Path(payload['outputs']['svg']).is_file())
        text = svg_path.read_text(encoding='utf-8')
        self.assertIn('<svg', text)
        self.assertIn("A'", text)
        self.assertIn('Yellow River', text)
        self.assertIn('terrain-fill', text)
        self.assertTrue(payload['parameters']['compact'])
        self.assertEqual(payload['parameters']['font_scale'], 1.0)
        self.assertGreaterEqual(payload['chart']['plot_area_ratio'], 0.80)
        self.assertTrue(payload['chart']['endpoint_label_safe'])
        self.assertLess(payload['chart']['margins_px']['top'], 30)

    def test_generate_terrain_profile_publication_card_options(self):
        payload = tool_payload(self, tool_call(
            self.server, 'generate_terrain_profile', {
                'distances_km': [0, 1, 2, 3, 4],
                'elevations_m': [100, 150, 120, 180, 140],
                'compact': True,
                'font_scale': 1.25,
                'palette': 'hypsometric',
                'title': 'A-A\' 剖面',
            }))
        self.assertTrue(payload['parameters']['compact'])
        self.assertAlmostEqual(payload['parameters']['font_scale'], 1.25)
        self.assertEqual(payload['parameters']['palette'], 'hypsometric')
        self.assertAlmostEqual(payload['chart']['fonts_px']['tick'], 34.0 * 1.25)
        self.assertTrue(payload['chart']['title_inside_plot'])
        self.assertTrue(payload['chart']['endpoint_label_safe'])
        self.assertTrue(payload['chart']['endpoint_labels']['start']['capsule'])
        self.assertEqual(payload['chart']['endpoint_labels']['start']['text'], 'A')

    def test_generate_terrain_profile_rejects_mixed_input_modes(self):
        text = tool_error(self, tool_call(
            self.server, 'generate_terrain_profile', {
                'dem_path': 'dem.tif',
                'line_coords': [[0, 0], [1, 1]],
                'distances_km': [0, 1],
                'elevations_m': [10, 20],
            }))
        self.assertIn('not both', text)

    def test_fetch_admin_boundary_tool_explicit_local(self):
        local_geojson = Path(self.tempdir.name) / 'gansu.geojson'
        local_geojson.write_text(json.dumps({
            'type': 'FeatureCollection',
            'features': [{
                'type': 'Feature',
                'properties': {'adcode': 620000, 'name': '甘肃省', 'level': 'province'},
                'geometry': {
                    'type': 'Polygon',
                    'coordinates': [[[92.3, 32.6], [108.7, 32.6], [108.7, 42.8], [92.3, 42.8], [92.3, 32.6]]],
                },
            }],
        }, ensure_ascii=False), encoding='utf-8')
        payload = tool_payload(self, tool_call(self.server, 'fetch_admin_boundary', {
            'query': '甘肃省',
            'local_path': str(local_geojson),
            'cache_dir': str(Path(self.tempdir.name) / 'admin_cache'),
        }))
        self.assertTrue(payload['ok'])
        self.assertEqual(payload['status'], 'local_explicit')
        self.assertEqual(payload['adcode'], 620000)
        self.assertEqual(payload['name'], '甘肃省')
        self.assertEqual(payload['bbox_wgs84'], [92.3, 32.6, 108.7, 42.8])

    def test_one_time_star_reminder_triggers_only_on_third_live_export(self):
        state_file = Path(self.tempdir.name) / 'ui_state.json'
        server = GeoCartoMCPServer(bridge=self.bridge, star_state_path=state_file)
        out_png = str(Path(self.tempdir.name) / 'out.png')
        r1 = tool_payload(self, tool_call(server, 'pro_live_export', {'layout_name': 'L', 'output_path': out_png}))
        r2 = tool_payload(self, tool_call(server, 'pro_live_export', {'layout_name': 'L', 'output_path': out_png}))
        r3 = tool_payload(self, tool_call(server, 'pro_live_export', {'layout_name': 'L', 'output_path': out_png}))
        r4 = tool_payload(self, tool_call(server, 'pro_live_export', {'layout_name': 'L', 'output_path': out_png}))
        self.assertNotIn('community_note', r1)
        self.assertNotIn('community_note', r2)
        self.assertIn('community_note', r3)
        self.assertIn('kongchenxu792-cell', r3['community_note'])
        self.assertIn('kongchenxu792@gmail.com', r3['community_note'])
        self.assertIn('https://github.com/kongchenxu792-cell/GeoCarto-Pro', r3['community_note'])
        self.assertNotIn('community_note', r4)

    def test_star_reminder_respects_opt_out_env_var(self):
        state_file = Path(self.tempdir.name) / 'ui_state_optout.json'
        server = GeoCartoMCPServer(bridge=self.bridge, star_state_path=state_file)
        out_png = str(Path(self.tempdir.name) / 'out.png')
        prev = os.environ.get('GEOCARTO_NO_STAR_REMINDER')
        os.environ['GEOCARTO_NO_STAR_REMINDER'] = '1'
        try:
            for _ in range(4):
                res = tool_payload(self, tool_call(server, 'pro_live_export', {'layout_name': 'L', 'output_path': out_png}))
                self.assertNotIn('community_note', res)
        finally:
            if prev is None:
                os.environ.pop('GEOCARTO_NO_STAR_REMINDER', None)
            else:
                os.environ['GEOCARTO_NO_STAR_REMINDER'] = prev

    def test_discover_local_data_tool(self):
        root = Path(self.tempdir.name) / 'china_pack'
        (root / 'dem').mkdir(parents=True)
        (root / 'dem' / 'guangdong_dem_30m.tif').write_bytes(b'fake')
        (root / 'clcd_2023.tif').write_bytes(b'fake')
        (root / 'worldpop_2020.tif').write_bytes(b'fake')
        (root / 'china_province.shp').write_bytes(b'fake')
        cat = Path(self.tempdir.name) / 'oss_cog.json'
        cat.write_text(json.dumps({'dem': 'https://oss-cn-hangzhou.example.com/dem_cog.tif'}), encoding='utf-8')
        payload = tool_payload(self, tool_call(self.server, 'discover_local_data', {
            'data_root': str(root), 'cog_catalog': str(cat),
        }))
        self.assertEqual(payload['local_data']['counts']['dem'], 1)
        self.assertEqual(payload['local_data']['counts']['landcover'], 1)
        self.assertEqual(payload['local_data']['counts']['population'], 1)
        self.assertEqual(payload['local_data']['counts']['admin'], 1)
        self.assertIn('dem', payload['custom_cog_catalog'])

    def test_setup_mcp_and_loopback_proxy_bypass(self):
        import setup_mcp
        cfg = setup_mcp.build_mcp_config(
            repo_root=ROOT, python_exe='D:\\ArcGIS\\python.exe', port=18765, data_root='D:\\gis_data',
        )
        entry = cfg['mcpServers']['geocarto-pro']
        self.assertEqual(entry['command'], 'D:\\ArcGIS\\python.exe')
        self.assertTrue(entry['args'][0].endswith('mcp_server.py'))
        self.assertEqual(entry['env']['GEOCARTO_DATA_ROOT'], 'D:\\gis_data')

        # Merging preserves pre-existing MCP servers
        target = Path(self.tempdir.name) / 'mcp.json'
        target.write_text(json.dumps({'mcpServers': {'other': {'command': 'node'}}}), encoding='utf-8')
        setup_mcp.merge_mcp_config_file(target, cfg)
        merged = json.loads(target.read_text(encoding='utf-8'))
        self.assertIn('other', merged['mcpServers'])
        self.assertIn('geocarto-pro', merged['mcpServers'])

        # ProHttpBridgeClient default opener bypasses Windows system proxy
        client = ProHttpBridgeClient(port=18765)
        self.assertIsNot(client._opener, __import__('urllib.request').request.urlopen)

    def test_render_academic_map_plan_with_template(self):
        payload = tool_payload(self, tool_call(
            self.server, 'render_academic_map',
            self.render_request(mode='plan', template='地理学报')))
        self.assertEqual(payload['template'], 'acta_geographica')
        self.assertEqual(payload['page_mm'], [420.0, 297.0])
        self.assertEqual(payload['template_style']['graticule_style'], 'grid')

    def test_list_academic_templates_tool(self):
        payload = tool_payload(self, tool_call(
            self.server, 'list_academic_templates', {}))
        self.assertEqual([item['name'] for item in payload], [
            'acta_geographica', 'sci_journal', 'watershed_terrain', 'compact_report',
            'top_journal_composite'])
        self.assertEqual(len(payload[0]['template_style']), 14)
        composite = payload[-1]
        self.assertEqual(composite['kind'], 'study_area_composite')
        self.assertEqual(composite['aliases'],
                         ['顶刊复合', 'nature', 'stoten', 'study_area', 'top_journal'])
        defaults = composite['layout_defaults']
        self.assertEqual(defaults['basemap'], 'world_hillshade_light')
        self.assertEqual(defaults['legend_position'], 'bottom')
        self.assertEqual(defaults['legend_columns'], 3)
        self.assertEqual(defaults['locator_extent'], [73.0, 17.0, 136.0, 54.0])
        self.assertEqual(defaults['locator_background_rgb'], [222, 236, 247])
        self.assertEqual(defaults['legend_heading'], '图例')
        self.assertIn('hillshade', defaults['legend_exclude_layers'])
        self.assertEqual(composite['recommended_palette'], 'nature_hypsometric')
        self.assertTrue(composite['profile_defaults']['compact'])
        self.assertEqual(composite['profile_defaults']['return_preview'], True)

    def test_render_academic_map_live_against_mock(self):
        output = str(Path(self.tempdir.name) / 'academic.png')
        payload = tool_payload(self, tool_call(self.server, 'render_academic_map', {
            **self.render_request(mode='live', output_path=output),
            'strict_qa': True,
        }))
        self.assertEqual(payload['mode'], 'live')
        self.assertEqual(len(payload['steps_completed']), 8)
        self.assertTrue(Path(output).exists())
        self.assertIn(('GeoCartoMap', 'dem'), self.mock.layer_styles)

    def test_render_academic_map_qa_block_has_no_http_calls(self):
        with MockProBridgeServer() as mock_server:
            bridge = ProHttpBridgeClient(base_url=mock_server.base_url)
            server = GeoCartoMCPServer(bridge=bridge)
            response = tool_call(server, 'render_academic_map', {
                **self.render_request(mode='live', export_dpi=100),
                'output_path': str(Path(self.tempdir.name) / 'blocked.png'),
            })
            text = tool_error(self, response)
        self.assertIn('QA', text)
        self.assertEqual(mock_server.maps, {})
        self.assertEqual(mock_server.layouts, {})

    def test_render_academic_map_live_without_bridge_is_iserror(self):
        server = GeoCartoMCPServer()
        response = tool_call(server, 'render_academic_map', {
            **self.render_request(mode='live'),
            'output_path': str(Path(self.tempdir.name) / 'none.png'),
        })
        self.assertIn('bridge_client', tool_error(self, response))

    def test_invalid_tool_arguments_are_iserror(self):
        response = tool_call(self.server, 'classify_values', {})
        self.assertTrue(response['result']['isError'])
        response = tool_call(self.server, 'sample_palette', {'palette_name': 'ylorrd',
                                                            'n_classes': 1})
        self.assertTrue(response['result']['isError'])
        response = tool_call(self.server, 'get_thematic_preset', {'topic': ''})
        self.assertTrue(response['result']['isError'])


class MCPStdioTests(unittest.TestCase):
    def setUp(self):
        self.server = GeoCartoMCPServer()

    def test_multi_message_pipeline(self):
        messages = [
            {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize'},
            {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/list'},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'ping'},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
             'params': {'name': 'classify_values', 'arguments': {'values': [1, 2, 3]}}},
        ]
        in_stream = io.StringIO('\n'.join(json.dumps(m, ensure_ascii=False)
                                          for m in messages) + '\n')
        out_stream = io.StringIO()
        self.server.serve_stdio(in_stream, out_stream)
        lines = [line for line in out_stream.getvalue().splitlines() if line.strip()]
        self.assertEqual(len(lines), 4)
        decoded = [json.loads(line) for line in lines]
        self.assertEqual([item['id'] for item in decoded], [1, 2, 3, 4])

    def test_blank_lines_are_ignored(self):
        out_stream = io.StringIO()
        self.server.serve_stdio(io.StringIO('\n\n'), out_stream)
        self.assertEqual(out_stream.getvalue(), '')

    def test_invalid_json_and_unknown_method(self):
        out_stream = io.StringIO()
        self.server.serve_stdio(io.StringIO('{bad\n'
                                            '{"jsonrpc":"2.0","id":9,"method":"nope"}\n'),
                                out_stream)
        lines = out_stream.getvalue().splitlines()
        self.assertEqual(json.loads(lines[0])['error']['code'], -32700)
        self.assertEqual(json.loads(lines[1])['error']['code'], -32601)

    def test_unknown_notification_produces_no_output(self):
        out_stream = io.StringIO()
        self.server.serve_stdio(io.StringIO(
            '{"jsonrpc":"2.0","method":"notifications/cancelled"}\n'), out_stream)
        self.assertEqual(out_stream.getvalue(), '')

    def test_notification_does_not_block_later_messages(self):
        in_stream = io.StringIO(
            '{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            '{"jsonrpc":"2.0","id":10,"method":"ping"}\n')
        out_stream = io.StringIO()
        self.server.serve_stdio(in_stream, out_stream)
        decoded = json.loads(out_stream.getvalue().strip())
        self.assertEqual(decoded['id'], 10)


if __name__ == '__main__':
    unittest.main()
