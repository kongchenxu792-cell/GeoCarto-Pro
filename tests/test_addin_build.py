"""Tests for the GeoCarto HTTP Bridge ArcGIS Pro Add-In (T07 / T11 / T13).

Two layers:
- source/contract tests (always run): project file, DAML, the fifteen endpoints, error codes, request
  and response fields, agent telemetry, security rules, absence of any trace of the previous plug-in;
- build tests (run when dotnet, PowerShell and ArcGIS Pro are installed): build_addin.ps1 must compile
  with 0 warnings / 0 errors, the .esriAddinX must have the documented structure, and the real C#
  HttpBridgeServer (hosted by the self-check host with an in-memory executor) must answer the real
  Python client ``scripts/pro_http_bridge.py`` exactly like the Python mock does.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADDIN = ROOT / 'geocarto_addin'
sys.path.insert(0, str(ROOT / 'scripts'))

import pro_http_bridge as pb  # noqa: E402

SOURCE_SUFFIXES = ('.cs', '.csproj', '.daml', '.ps1', '.md')
DAML_NAMESPACE = '{http://schemas.esri.com/DADF/Registry}'
METHOD_TO_ENDPOINT = {
    'HealthAsync': 'health', 'StatusAsync': 'status', 'EnsureProjectAsync': 'ensure_project',
    'CreateMapAsync': 'create_map', 'AddLayerAsync': 'add_layer', 'CreateLayoutAsync': 'create_layout',
    'ExportLayoutAsync': 'export_layout', 'SaveProjectAsync': 'save_project', 'RunArcpyAsync': 'run_arcpy',
    'StyleLayerAsync': 'style_layer', 'AssembleAcademicLayoutAsync': 'assemble_academic',
    'SaveLayoutTemplateAsync': 'save_layout_template',
    'AssembleMultipanelLayoutAsync': 'assemble_multipanel',
    'TweakLayoutElementAsync': 'tweak_element',
    'AddLayoutPictureAsync': 'add_picture',
    'InspectLayoutAsync': 'inspect',
    'BatchTweakLayoutAsync': 'batch_tweak',
}
POST_PATHS = ['/arcpy/run', '/layer/style', '/layout/add_picture', '/layout/assemble_academic',
              '/layout/assemble_multipanel', '/layout/batch_tweak', '/layout/create',
              '/layout/export', '/layout/inspect', '/layout/save_template',
              '/layout/tweak_element', '/map/add_layer', '/map/create',
              '/project/ensure', '/project/save']
MARKER_STYLES = ('circle', 'double_circle', 'square', 'triangle', 'diamond', 'star',
                 'cross', 'plus', 'city_seat')
BASEMAP_KINDS = ('none', 'world_hillshade_light', 'light_gray', 'world_topo')
LEGACY_ENDPOINTS = ('health', 'status', 'ensure_project', 'create_map', 'add_layer', 'create_layout',
                    'export_layout', 'save_project', 'run_arcpy')
SDK_REFERENCES = {
    'ArcGIS.Core': r'bin\ArcGIS.Core.dll',
    'ArcGIS.Desktop.Framework': r'bin\ArcGIS.Desktop.Framework.dll',
    'ArcGIS.Desktop.Core': r'bin\Extensions\Core\ArcGIS.Desktop.Core.dll',
    'ArcGIS.Desktop.Mapping': r'bin\Extensions\Mapping\ArcGIS.Desktop.Mapping.dll',
    'ArcGIS.Desktop.Layouts': r'bin\Extensions\Layout\ArcGIS.Desktop.Layouts.dll',
    'ArcGIS.Desktop.GeoProcessing': r'bin\Extensions\Geoprocessing\ArcGIS.Desktop.GeoProcessing.dll',
}
DOTNET = shutil.which('dotnet')
POWERSHELL = shutil.which('powershell.exe') or shutil.which('powershell')
BUILD_AVAILABLE = bool(DOTNET and POWERSHELL and ADDIN.joinpath('build_addin.ps1').exists())


def read(*parts):
    return ADDIN.joinpath(*parts).read_text(encoding='utf-8')


def source_files():
    for path in sorted(ADDIN.rglob('*')):
        if path.is_file() and path.suffix in SOURCE_SUFFIXES and not {'bin', 'obj', 'dist'} & set(path.parts):
            yield path


def mock_data_keys():
    """Response "data" keys of every endpoint as the Python mock defines them."""
    with pb.MockProBridgeServer(maps=['Demo'], layouts=['Layout'], aprx_path='mock.aprx',
                                write_output=False) as mock:
        client = pb.ProHttpBridgeClient(port=mock.port)
        created_layout = client.create_layout('Layout')
        client.assemble_academic_layout('Layout', 'Demo', 'Mock title', open_view=False)
        tweaked = client.tweak_layout_element('Layout', 'title', dx_mm=1.0)
        inspected = client.inspect_layout('Layout')
        batched = client.batch_tweak_layout('Layout', [
            {'match_kind': 'text', 'match_suffix': 'note', 'font_size_pt': 10.5}])
        picture = client.add_layout_picture('Layout', str(ROOT / 'docs' / 'images' / 'ui_ribbon_addin.png'),
                                            [20.0, 20.0, 120.0, 50.0], name='mock_picture')
        return {
            'health': client.health(),
            'status': client.status(),
            'ensure_project': client.ensure_project('C:/projects/mock.aprx'),
            'create_map': client.create_map('Demo'),
            'add_layer': client.add_layer('Demo', 'C:/data/a.shp', 'A'),
            'create_layout': created_layout,
            'tweak_element': tweaked,
            'inspect': inspected,
            'batch_tweak': batched,
            'add_picture': picture,
            'export_layout': client.export_layout('Layout', 'C:/temp/x.png'),
            'save_project': client.save_project(),
            'run_arcpy': client.run_arcpy_step('clip', {}),
        }


def csharp_method_source(method):
    """Source text of one ProOperations method, up to the next one."""
    text = read('ProOperations.cs')
    start = text.index('public Task<object> %s(' % method)
    following = [text.find('public Task<object> %s(' % name, start + 1) for name in METHOD_TO_ENDPOINT]
    ends = [position for position in following if position != -1]
    private_start = text.find('\n        private static ', start + 1)
    if private_start != -1:
        ends.append(private_start + 1)                       # stop before the helpers of the method
    return text[start:min(ends) if ends else len(text)]


def csharp_method_keys(method):
    """Dictionary keys ("[\"key\"] =") inside one ProOperations method."""
    return set(re.findall(r'\["([a-z_]+)"\]\s*=', csharp_method_source(method)))


def run_powershell(switches, timeout):
    """Run build_addin.ps1 with UTF-8 console output; ``switches`` is a list of (name, value | None).

    Returns (returncode, combined output).
    """
    script = ADDIN / 'build_addin.ps1'
    quoted = ' '.join(name if value is None else "%s '%s'" % (name, str(value).replace("'", "''"))
                      for name, value in switches)
    command = "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    command += "& '%s' %s; exit $LASTEXITCODE" % (str(script).replace("'", "''"), quoted)
    completed = subprocess.run([POWERSHELL, '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', command],
                               capture_output=True, timeout=timeout)
    output = completed.stdout.decode('utf-8', errors='replace') + completed.stderr.decode('utf-8', errors='replace')
    return completed.returncode, output


def parse_summary(output):
    summary = {}
    for line in output.splitlines():
        if '=' in line and re.match(r'^[a-z_]+=', line):
            key, value = line.split('=', 1)
            summary[key] = value
    return summary


def wait_for_line(process, prefix, timeout):
    """First stdout line starting with prefix (read on a thread so the wait can time out)."""
    found = []

    def reader():
        found.append(process.stdout.readline())

    thread = threading.Thread(target=reader, daemon=True)
    thread.start()
    thread.join(timeout)
    return found[0] if found else ''


class SelfCheckHost:
    """Context manager running the C# bridge host with an in-memory executor."""

    def __init__(self, dll, state_dir, token=None):
        self.dll, self.state_dir, self.token = dll, Path(state_dir), token
        self.process = None
        self.port = None

    def __enter__(self):
        self.process = subprocess.Popen(
            [DOTNET, str(self.dll), '0', self.token or '', str(self.state_dir)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        line = wait_for_line(self.process, 'LISTENING ', 60)
        if not line.startswith('LISTENING '):
            self.process.kill()
            raise AssertionError('self-check host did not start: %r / %r' % (line, self.process.stderr.read()))
        self.port = int(line.split()[1])
        return self

    def __exit__(self, *exc_info):
        self.process.stdin.close()
        try:
            self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.process.kill()
        return False


def raw_request(port, method, path, body=None, headers=None, raw_body=None):
    data = raw_body if raw_body is not None else (json.dumps(body).encode('utf-8') if body is not None else None)
    request = urllib.request.Request('http://127.0.0.1:%d%s' % (port, path), data=data, method=method,
                                     headers=dict({'Content-Type': 'application/json'}, **(headers or {})))
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            return response.status, json.loads(response.read().decode('utf-8'))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode('utf-8'))


def assert_envelope(case, envelope, ok, status=None):
    case.assertEqual(sorted(envelope), ['api_version', 'data', 'elapsed_ms', 'error', 'ok'])
    case.assertEqual(envelope['ok'], ok)
    case.assertEqual(envelope['api_version'], '1.0')
    case.assertIsInstance(envelope['elapsed_ms'], (int, float))
    if ok:
        case.assertIsNotNone(envelope['data'])
        case.assertIsNone(envelope['error'])
    else:
        case.assertIsNone(envelope['data'])
        case.assertEqual(sorted(envelope['error']), ['code', 'message'])
        case.assertTrue(envelope['error']['message'])


# ==============================================================================================
# Source and contract
# ==============================================================================================
class AddinSourceContractTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mock_keys = mock_data_keys()

    def test_source_files_exist(self):
        for name in ('GeoCartoBridge.csproj', 'Config.daml', 'BridgeContract.cs', 'IProOperationExecutor.cs',
                     'BridgeEnvironment.cs', 'HttpBridgeServer.cs', 'ProOperations.cs', 'GeoCartoModule.cs',
                     'StatusButton.cs', 'build_addin.ps1', 'README.md', 'selfcheck/SelfCheck.csproj',
                     'selfcheck/Host.cs', 'BridgeTelemetry.cs', 'BridgeConsoleWindow.cs',
                     'AcademicLayoutBuilder.cs'):
            self.assertTrue(ADDIN.joinpath(name).is_file(), name)
        self.assertEqual(read('StatusButton.cs').count('namespace GeoCartoBridge'), 1)
        for name in ('BridgeContract.cs', 'IProOperationExecutor.cs', 'BridgeEnvironment.cs', 'HttpBridgeServer.cs',
                     'ProOperations.cs', 'GeoCartoModule.cs', 'StatusButton.cs', 'BridgeTelemetry.cs',
                     'BridgeConsoleWindow.cs', 'AcademicLayoutBuilder.cs'):
            self.assertIn('namespace GeoCartoBridge', read(name), name)

    def test_csproj_references_only_the_official_sdk(self):
        project = ET.parse(ADDIN / 'GeoCartoBridge.csproj').getroot()
        references = {item.get('Include'): item for item in project.iter('Reference')}
        for name, hint in SDK_REFERENCES.items():
            self.assertIn(name, references, name)
            self.assertEqual(references[name].find('HintPath').text, '$(ProRoot)' + hint)
            self.assertEqual(references[name].find('Private').text, 'false', name)
        for name, item in references.items():
            self.assertTrue(name.startswith('ArcGIS.'), 'unexpected reference %s' % name)
            self.assertEqual(item.find('Private').text, 'false', name)
        self.assertIsNone(project.find('.//PackageReference'), 'the Add-In must not use NuGet packages')

    def test_csproj_framework_and_pro_discovery(self):
        project = read('GeoCartoBridge.csproj')
        self.assertIn('<UseWPF>true</UseWPF>', project)
        self.assertIn('<PlatformTarget>x64</PlatformTarget>', project)
        self.assertIn("<TargetFramework Condition=\"'$(TargetFramework)' == ''\">net8.0-windows</TargetFramework>", project)
        self.assertIn('GetRegistryValueFromView(\'HKEY_LOCAL_MACHINE\\SOFTWARE\\ESRI\\ArcGISPro\', \'InstallDir\', null, '
                      'RegistryView.Registry64)', project)
        self.assertIn("<ProDir Condition=\"'$(ProDir)' == ''\">C:\\Program Files\\ArcGIS\\Pro\\</ProDir>", project)
        self.assertIn("<TargetFramework Condition=\"'$(ProTargetFramework)' != ''\">$(ProTargetFramework)</TargetFramework>", project)
        self.assertEqual(project.count('C:\\Program Files'), 1, 'only the standard Pro folder may be written literally')
        self.assertIn('CheckProFramework', project)
        self.assertIn('AssemblyName>GeoCartoBridge</AssemblyName>', project)
        self.assertIn('<Version>0.8.0</Version>', project)

    def test_daml_uses_the_official_esri_hierarchy(self):
        """ArcGIS Pro is case sensitive about DAML: <Modules>, <Module>, <Groups>, <Group> and a top
        level <Button> are unknown elements and the Add-In silently fails to load.  Only the AddInInfo
        children are Pascal case; everything under it is lowercase."""
        root = ET.parse(ADDIN / 'Config.daml').getroot()
        ns = DAML_NAMESPACE
        self.assertEqual(root.tag, ns + 'ArcGIS')
        self.assertEqual(root.get('defaultAssembly'), 'GeoCartoBridge.dll')
        self.assertEqual(root.get('defaultNamespace'), 'GeoCartoBridge')
        self.assertEqual([child.tag for child in root], [ns + 'AddInInfo', ns + 'modules'])
        self.assertEqual(root.get('{http://www.w3.org/2001/XMLSchema-instance}noNamespaceSchemaLocation'),
                         'http://schemas.esri.com/DADF/Registry/Daml.xsd')
        info = root.find(ns + 'AddInInfo')
        uuid.UUID(info.get('id').strip('{}'))                           # a real GUID
        self.assertEqual(info.get('version'), '0.8.0')
        self.assertEqual(info.get('desktopVersion'), '3.3')
        for tag in ('Name', 'Description', 'Author', 'Company', 'Date'):
            self.assertTrue(info.find(ns + tag).text.strip(), tag)
        capitalized = {element.tag[len(ns):] for element in root.iter()
                       if element.tag.startswith(ns) and element.tag[len(ns):][0].isupper()}
        self.assertEqual(capitalized,
                         {'ArcGIS', 'AddInInfo', 'Name', 'Description', 'Author', 'Company', 'Date', 'Source'})

        # <modules><insertModule autoLoad="true"><groups><group><button refID=...>
        modules = root.find(ns + 'modules')
        self.assertEqual([module.tag for module in modules], [ns + 'insertModule'])
        module = modules[0]
        self.assertEqual(module.get('id'), 'GeoCartoBridge_Module')
        self.assertEqual(module.get('className'), 'GeoCartoModule')  # resolved against defaultNamespace
        self.assertEqual(module.get('autoLoad'), 'true')
        self.assertEqual(module.get('caption'), 'GeoCarto HTTP Bridge')
        self.assertEqual([child.tag for child in module], [ns + 'groups', ns + 'controls'])
        group = module.find(ns + 'groups/' + ns + 'group')
        self.assertIsNotNone(group)
        self.assertEqual(group.get('id'), 'GeoCartoBridge_Group')
        self.assertEqual(group.get('caption'), 'GeoCarto Bridge')
        self.assertEqual(group.get('appearsOnAddInTab'), 'true')
        reference = group.find(ns + 'button')
        self.assertEqual(reference.get('refID'), 'GeoCartoBridge_StatusButton')
        self.assertEqual(reference.get('size'), 'large')

        # <controls><button id=... className=...><tooltip heading=...>...<disabledText/></tooltip>
        button = module.find(ns + 'controls/' + ns + 'button')
        self.assertIsNotNone(button)
        self.assertEqual(button.get('id'), 'GeoCartoBridge_StatusButton')
        self.assertEqual(button.get('className'), 'StatusButton')
        self.assertEqual(button.get('caption'), 'GeoCarto HTTP Bridge')
        self.assertEqual(button.get('loadOnClick'), 'true')
        self.assertEqual(button.get('keytip'), 'GB')
        self.assertEqual(button.get('id'), reference.get('refID'), 'the group must reference the declared button')
        tooltip = button.find(ns + 'tooltip')
        self.assertEqual(tooltip.get('heading'), 'GeoCarto HTTP Bridge')
        self.assertIn('loopback', ''.join(tooltip.itertext()))
        self.assertIsNotNone(tooltip.find(ns + 'disabledText'))
        # the DAML ids resolve to the classes in the assembly
        self.assertIn('internal sealed class GeoCartoModule : Module', read('GeoCartoModule.cs'))
        self.assertIn('internal sealed class StatusButton : Button', read('StatusButton.cs'))

    def test_seventeen_endpoints_and_the_original_nine_stay_verbatim(self):
        contract = read('BridgeContract.cs')
        self.assertIn('public const string ApiVersion = "1.0";', contract)
        self.assertIn('public const string AddInVersion = "0.8.0";', contract)
        gets = set(re.findall(r'"(/[a-z_/]+)"', contract[contract.index('GetEndpoints ='):contract.index('PostEndpoints =')]))
        posts = set(re.findall(r'"(/[a-z_/]+)"', contract[contract.index('PostEndpoints ='):contract.index('public static class Codes')]))
        self.assertEqual(gets, {'/health', '/status'})
        self.assertEqual(sorted(posts), POST_PATHS)
        self.assertEqual(len(posts | gets), 17)
        # Both C# and Python now expose all seventeen endpoints identically.
        python = (ROOT / 'src' / 'geocarto_pro' / 'pro_http_bridge.py').read_text(encoding='utf-8')
        python_paths = set(re.findall(r"'(/[a-z_/]+)'", python[python.index('def _route'):python.index('# --- endpoint state')]))
        self.assertEqual(python_paths, posts | gets)
        server = read('HttpBridgeServer.cs')
        for method, endpoint in METHOD_TO_ENDPOINT.items():
            self.assertIn('_executor.%s(' % method, server, '%s is routed' % method)
        self.assertIn('_executor.SaveLayoutTemplateAsync(body)', server)
        self.assertIn('_executor.AssembleMultipanelLayoutAsync(body)', server)
        self.assertIn('_executor.TweakLayoutElementAsync(body)', server)
        self.assertIn('_executor.AddLayoutPictureAsync(body)', server)
        self.assertIn('_executor.InspectLayoutAsync(body)', server)
        self.assertIn('_executor.BatchTweakLayoutAsync(body)', server)
        interface = read('IProOperationExecutor.cs')
        self.assertEqual(len(re.findall(r'Task<object> \w+Async\(', interface)), 17)
        self.assertEqual(len(METHOD_TO_ENDPOINT), 17)

    def test_error_codes_match_the_python_mock(self):
        contract = read('BridgeContract.cs')
        codes = set(re.findall(r'public const string \w+ = "([A-Z_]+)";', contract))
        python = (ROOT / 'src' / 'geocarto_pro' / 'pro_http_bridge.py').read_text(encoding='utf-8')
        mock_codes = set(re.findall(r"_MockError\(\d+, '([A-Z_]+)'", python)) | {'AUTH_FAILED'}
        self.assertTrue(mock_codes <= codes, mock_codes - codes)
        for code in ('NO_OPEN_PROJECT', 'MAP_NOT_FOUND', 'LAYOUT_NOT_FOUND', 'ELEMENT_NOT_FOUND',
                     'PICTURE_FAILED', 'UNSUPPORTED_ACTION'):
            self.assertIn(code, codes)
        operations = read('ProOperations.cs')
        server = read('HttpBridgeServer.cs')
        self.assertRegex(operations, r'409,\s*BridgeContract\.Codes\.NoOpenProject')
        self.assertRegex(operations, r'404,\s*BridgeContract\.Codes\.MapNotFound')
        self.assertRegex(operations, r'404,\s*BridgeContract\.Codes\.LayoutNotFound')
        self.assertRegex(operations, r'404,\s*BridgeContract\.Codes\.ElementNotFound')
        self.assertRegex(operations, r'400,\s*BridgeContract\.Codes\.UnsupportedAction')
        self.assertRegex(server, r'401,\s*BridgeContract\.Codes\.AuthFailed')
        self.assertRegex(server, r'404,\s*BridgeContract\.Codes\.NotFound')
        self.assertRegex(server, r'405,\s*BridgeContract\.Codes\.MethodNotAllowed')
        self.assertRegex(server, r'400,\s*BridgeContract\.Codes\.InvalidJson')
        for code in ('LAYER_NOT_FOUND', 'STYLE_FAILED', 'LAYOUT_ASSEMBLE_FAILED'):
            self.assertIn('public const string %s = "%s";' % (''.join(part.title() for part in code.split('_')), code),
                          contract, code)
        self.assertRegex(operations, r'404,\s*BridgeContract\.Codes\.LayerNotFound')
        self.assertRegex(operations, r'500,\s*BridgeContract\.Codes\.StyleFailed')
        self.assertRegex(operations, r'404,\s*BridgeContract\.Codes\.LayoutNotFound')
        self.assertRegex(operations, r'404,\s*BridgeContract\.Codes\.MapNotFound')

    def test_request_and_response_fields_match_the_python_mock(self):
        for method, endpoint in METHOD_TO_ENDPOINT.items():
            if endpoint not in self.mock_keys:
                continue                                   # the two new endpoints have no Python mock yet
            with self.subTest(endpoint=endpoint):
                keys = csharp_method_keys(method)
                expected = set(self.mock_keys[endpoint])
                if endpoint == 'run_arcpy':
                    self.assertTrue(expected <= keys, expected - keys)   # "result" has more detail in Pro
                elif endpoint == 'ensure_project':
                    # v0.5.0-p1 adds "switched"; the Python mock of the moment predates it.
                    self.assertTrue(expected <= keys, expected - keys)
                    self.assertEqual(keys - expected, {'switched'})
                elif endpoint in ('inspect', 'batch_tweak'):
                    # the batch result dictionaries intentionally also contain per-element keys
                    self.assertTrue(expected <= keys, expected - keys)
                elif endpoint == 'status':
                    # HttpBridgeServer.WithTelemetry() merges the telemetry keys on top of StatusAsync();
                    # the Python mock of the moment only knows the first three of them.
                    merged = keys | {'requests_total', 'requests_failed', 'recent_logs', 'agent_connected',
                                     'agent_name', 'last_agent_seen', 'current_activity'}
                    self.assertTrue(expected <= merged)
                    self.assertEqual(len(merged), 12)
                else:
                    self.assertEqual(keys, expected)
        # request field names
        operations = read('ProOperations.cs') + read('LayoutEditEngine.cs') + read('AcademicLayoutBuilder.cs') + read('MultipanelLayoutBuilder.cs')
        for key in ('aprx_path', 'create_if_missing', 'switch_project', 'name', 'clear_default_basemaps',
                    'map_name', 'data_path', 'clear_existing', 'layer_name', 'visible', 'width_mm',
                    'height_mm', 'open_view', 'layout_name', 'element_name', 'dx_mm', 'text',
                    'include_background', 'min_value', 'max_value', 'label_low', 'label_high',
                    'hatch_rgb', 'hatch_angle_deg', 'hatch_separation_pt', 'hatch_width_pt',
                    'label_color_rgb', 'marker_style', 'image_path', 'output_path', 'dpi',
                    'basemap', 'legend_heading', 'legend_exclude_layers', 'legend_columns',
                    'locator_extent', 'locator_background_rgb', 'dx_mm', 'dy_mm', 'font_name',
                    'font_size_pt', 'bold', 'italic', 'color_rgb', 'scalebar_style',
                    'scalebar_unit', 'scalebar_divisions', 'scalebar_subdivisions',
                    'north_arrow_style', 'legend_title', 'legend_title_pt', 'legend_item_pt',
                    'legend_show_layer_name', 'legend_show_heading', 'patch_width_pt',
                    'patch_height_pt', 'graticule_size_pt', 'graticule_font',
                    'graticule_interval', 'graticule_visible', 'element_names', 'match_kind',
                    'match_prefix', 'match_suffix', 'action', 'params'):
            self.assertIn('"%s"' % key, operations, key)

    def test_security_rules_are_implemented(self):
        server = read('HttpBridgeServer.cs')
        contract = read('BridgeContract.cs')
        environment = read('BridgeEnvironment.cs')
        self.assertIn('CryptographicOperations.FixedTimeEquals(provided, _options.Token)', server)
        self.assertIn('request.Headers[BridgeContract.TokenHeader]', server)
        self.assertEqual(contract.count('"X-Bridge-Token"'), 1)
        self.assertIn('public const string PortVariable = "GEOCARTO_BRIDGE_PORT";', contract)
        self.assertIn('public const string TokenVariable = "GEOCARTO_BRIDGE_TOKEN";', contract)
        self.assertIn('public const int DefaultPort = 18765;', contract)
        self.assertIn('"http://" + BridgeContract.LoopbackHost + ":" + port + "/"', environment)
        self.assertEqual(contract.count('LoopbackHost = "127.0.0.1"'), 1)
        for forbidden in ('http://+:', 'http://*:', '0.0.0.0', 'http://{0}'):
            self.assertNotIn(forbidden, server + environment, forbidden)
        operations = read('ProOperations.cs')
        # Every Pro access runs on the QueuedTask, except opening / creating / saving a project
        # (Pro 3.7 requires project lifecycle calls on the UI thread).
        for method in METHOD_TO_ENDPOINT:
            if method in ('EnsureProjectAsync', 'SaveProjectAsync'):
                self.assertIn('OnUiThreadAsync(', csharp_method_source(method), method)
            else:
                self.assertIn('QueuedTask.Run<object>(', csharp_method_source(method), method)
        for dangerous in ('Process.Start', 'ProcessStartInfo', 'PythonEngine', 'ExecuteToolAsync(action',
                          'ExecuteToolAsync(tool', 'File.WriteAllText', 'Assembly.LoadFrom', 'WindowsIdentity'):
            self.assertNotIn(dangerous, operations, dangerous)
        self.assertRegex(operations, r'ExecuteToolAsync\(gp\.Tool, captured\)')   # tool name comes from the whitelist
        # an unexpected failure (anything thrown by the Pro SDK) becomes a 500 INTERNAL_ERROR envelope
        self.assertRegex(server.replace('\r\n', '\n'),
                         r'(?s)catch \(Exception( ex)?\)\s*\{.*?status = 500;.*?BridgeContract\.Codes\.InternalError')
        self.assertIn('_ = Task.Run(() => HandleAsync(context), CancellationToken.None);', server)
        self.assertNotIn('_ = Task.Run(() => HandleAsync(context));', server)

    def test_ensure_project_checks_the_open_project_before_failing(self):
        """409 NO_OPEN_PROJECT is only correct while Pro really is on the start page.  With a project
        open, ensure_project() must report that project instead of failing."""
        block = csharp_method_source('EnsureProjectAsync')
        current = block.index('var project = Project.Current;')
        closed = block.index('if (project == null)')
        conflict = block.index('BridgeContract.Codes.NoOpenProject')
        self.assertLess(current, closed, 'the open project is read first')
        self.assertLess(closed, conflict, '409 is decided only for a Pro without a project')
        self.assertIn('if (string.IsNullOrWhiteSpace(aprxPath) && !createIfMissing)', block)
        # the "already open" branch is the fall-through of the same if: no 409 can be raised
        # before the project check, and the response reports the four flags
        self.assertNotIn('Codes.NoOpenProject', block[:closed])
        self.assertNotIn('409,', block[:closed])
        self.assertEqual(csharp_method_keys('EnsureProjectAsync'),
                         set(self.mock_keys['ensure_project']) | {'switched'})
        # the error message of the 409 case still matches what the client sees on an empty Pro
        self.assertIn('"No project is open; pass aprx_path or create_if_missing=true"', block)

    def test_project_is_opened_and_created_on_the_ui_thread(self):
        """Project.OpenAsync / CreateAsync must not run inside QueuedTask.Run (deadlock or
        CalledOnWrongThreadException); they are dispatched to the Pro UI thread."""
        block = csharp_method_source('EnsureProjectAsync')
        self.assertNotIn('QueuedTask', block)
        dispatch = block.index('OnUiThreadAsync(async () =>')
        for call in ('OpenProjectAtAsync(', 'CreateProjectAtAsync('):
            self.assertGreater(block.index(call), dispatch, call)
            self.assertNotIn(call, block[:dispatch], call)
        operations = read('ProOperations.cs')
        self.assertIn('return application.Dispatcher.InvokeAsync(action).Task.Unwrap();', operations)
        self.assertRegex(operations, r'var application = ProApp\.Current;')
        for call in ('Project.CreateAsync(', 'Project.OpenAsync('):
            self.assertEqual(operations.count(call), 1, call)       # only in the UI-thread helpers
        open_helper = operations[operations.index('private static async Task<Project> OpenProjectAtAsync'):]
        open_helper = open_helper[:open_helper.index('\n        }')]
        self.assertIn('await Project.OpenAsync(aprxPath)', open_helper)
        create_helper = operations[operations.index('private static async Task<Project> CreateProjectAtAsync'):]
        create_helper = create_helper[:create_helper.index('\n        }')]
        self.assertIn('await Project.CreateAsync(settings)', create_helper)
        self.assertIn('CreateNewProjectFolder = false', create_helper)

    def test_add_layer_accepts_relative_data_paths(self):
        """new Uri("data/a.shp") raises UriFormatException: local paths are made absolute first and
        http(s) / file URIs are passed through unchanged."""
        operations = read('ProOperations.cs')
        block = csharp_method_source('AddLayerAsync')
        self.assertIn('LayerFactory.Instance.CreateLayer(DataUri(dataPath), map, layerIndex, finalName)', block)
        self.assertNotIn('new Uri(dataPath)', operations)
        start = operations.index('internal static Uri DataUri(string dataPath)')
        helper = operations[start:operations.index('Caption of the active pane', start)]
        self.assertIn('Uri.TryCreate(dataPath, UriKind.Absolute, out var absolute)', helper)
        for scheme in ('Uri.UriSchemeHttp', 'Uri.UriSchemeHttps', 'Uri.UriSchemeFile'):
            self.assertIn(scheme, helper, scheme)
        self.assertRegex(helper, r'return new Uri\(Path\.GetFullPath\(dataPath\)\);')
        # the full path is resolved inside the guarded CreateLayer call, so a bad path is a 500 envelope
        self.assertLess(block.index('try'), block.index('DataUri(dataPath)'))
        operations = read('ProOperations.cs')
        block = operations[operations.index('AllowedActions ='):operations.index('private static readonly TimeSpan')]
        actions = dict(re.findall(r'\["([a-z_]+)"\] = new GpAction\("([A-Za-z_]+)"', block))
        self.assertEqual(set(actions), {'clip', 'project', 'build_pyramids', 'calculate_statistics'})
        self.assertEqual(actions['clip'], 'Clip_analysis')
        self.assertEqual(actions['project'], 'Project_management')
        self.assertEqual(actions['build_pyramids'], 'BuildPyramids_management')
        self.assertEqual(actions['calculate_statistics'], 'CalculateStatistics_management')
        self.assertIn('if (!AllowedActions.TryGetValue(action, out var gp))', operations)

    def test_layer_style_endpoint_contract(self):
        contract = read('BridgeContract.cs')
        kinds = ('raster_classify', 'raster_unique', 'raster_stretch', 'polygon_outline',
                 'polygon_unique', 'polygon_graduated', 'polygon_hatch', 'point_symbol', 'line_symbol')
        for kind in kinds:
            self.assertIn('"%s"' % kind, contract)
        self.assertEqual(len(re.findall(r'"(?:raster|polygon|point|line)_\w+"', contract[
            contract.index('StyleKinds ='):contract.index('MarkerStyles =')])), 9)
        self.assertIn('public static readonly string[] MarkerStyles', contract)
        for marker in ('circle', 'double_circle', 'square', 'triangle', 'diamond', 'star',
                       'cross', 'plus'):
            self.assertIn('"%s"' % marker, contract[contract.index('MarkerStyles ='):], marker)
        self.assertIn('public static readonly string[] ResamplingModes = { "bilinear", "nearest", "cubic" };', contract)
        operations = read('ProOperations.cs')
        block = csharp_method_source('StyleLayerAsync')
        for key in ('map_name', 'layer_name', 'style_kind', 'breaks', 'labels', 'colors', 'unique_values',
                    'outline_rgb', 'outline_width_pt', 'transparency', 'resampling',
                    'min_value', 'max_value', 'label_low', 'label_high', 'hatch_rgb',
                    'hatch_angle_deg', 'hatch_separation_pt', 'hatch_width_pt',
                    'label_color_rgb', 'marker_style'):
            self.assertIn('"%s"' % key, block, key)
        self.assertEqual(re.findall(r'\["([a-z_]+)"\] =', block),
                         ['map', 'layer', 'style_kind', 'classes', 'styled'])
        # native CIM path, no NuGet renderer package
        for token in ('CIMRasterClassifyColorizer', 'CIMRasterClassBreak',
                      'CIMRasterUniqueValueColorizer', 'CIMRasterUniqueValueGroup',
                      'CIMRasterStretchColorizer', 'CIMMultipartColorRamp',
                      'CIMLinearContinuousColorRamp', 'CIMHatchFill', 'CIMSolidStroke',
                      'CIMSimpleRenderer', 'CIMRGBColor', 'ClassificationMethod.Manual',
                      'MinimumBreak', 'UpperBound', 'RasterResamplingType.',
                      'RasterStretchType.MinimumMaximum', 'RasterStretchType.Custom',
                      'UseCustomStretchMinMax', 'CustomStretchMin', 'CustomStretchMax',
                      'CIMRasterStretchClass', 'UseAdvancedLabeling',
                      'layer.GetDefinition()', 'layer.SetDefinition(',
                      'map.GetLayersAsFlattenedList()',
                      'Array.IndexOf(BridgeContract.StyleKinds, styleKind)'):
            self.assertIn(token, operations, token)
        self.assertNotIn('PackageReference', read('GeoCartoBridge.csproj'))

    def test_raster_stretch_colorizer_contract(self):
        operations = read('ProOperations.cs')
        block = csharp_method_source('StyleLayerAsync')
        self.assertIn('BridgeBody.RgbArrayAtLeast(body, "colors", 2)', block)
        self.assertIn('BridgeBody.OptionalNumber(body, "min_value")', block)
        self.assertIn('BridgeBody.OptionalNumber(body, "max_value")', block)
        self.assertIn('BridgeBody.OptionalText(body, "label_low")', block)
        self.assertIn('BridgeBody.OptionalText(body, "label_high")', block)
        self.assertIn('resampling ??= "bilinear"', block)
        for token in ('new CIMMultipartColorRamp', 'new CIMLinearContinuousColorRamp',
                      'FromColor = RgbColor(colors[index])',
                      'ToColor = RgbColor(colors[index + 1])',
                      'Weights = Enumerable.Repeat(1.0, segments.Length).ToArray()',
                      'RasterStretchType.Custom', 'RasterStretchType.MinimumMaximum',
                      'UseCustomStretchMinMax', 'CustomStretchMin = stretchMin ?? 0.0',
                      'CustomStretchMax = stretchMax ?? 0.0',
                      'new CIMRasterStretchClass', 'UseAdvancedLabeling =',
                      'Label = stretchLabelLow', 'Label = stretchLabelHigh'):
            self.assertIn(token, operations, token)

    def test_polygon_hatch_contract(self):
        operations = read('ProOperations.cs')
        block = csharp_method_source('StyleLayerAsync')
        for key in ('hatch_rgb', 'hatch_angle_deg', 'hatch_separation_pt', 'hatch_width_pt'):
            self.assertIn('"%s"' % key, block, key)
        self.assertIn('BridgeBody.Number(body, "fill_alpha", 0.0)', block)
        self.assertIn('BridgeBody.PositiveNumber(body, "outline_width_pt", 1.0)', block)
        self.assertIn('BuildHatchPolygonSymbol(hatchFillColor, hatchRgb, outline, outlineWidth',
                      operations)
        for token in ('new CIMHatchFill', 'Rotation = angleDeg', 'Separation = separationPt',
                      'Width = hatchWidthPt', 'new CIMSolidFill { Color = fillColor',
                      'new CIMSolidStroke { Color = RgbColor(outline)'):
            self.assertIn(token, operations, token)

    def test_point_marker_styles_and_line_labels(self):
        contract = read('BridgeContract.cs')
        markers = contract[contract.index('MarkerStyles ='):contract.index('public static readonly string[] GraticuleStyles')]
        self.assertEqual(len(MARKER_STYLES), 9)
        for marker in MARKER_STYLES:
            self.assertIn('"%s"' % marker, markers, marker)
        operations = read('ProOperations.cs')
        block = csharp_method_source('StyleLayerAsync')
        self.assertIn('Array.IndexOf(BridgeContract.MarkerStyles, markerStyle)', block)
        for enum in ('SimpleMarkerStyle.X', 'SimpleMarkerStyle.Cross', 'SimpleMarkerStyle.Square',
                     'SimpleMarkerStyle.Triangle', 'SimpleMarkerStyle.Diamond',
                     'SimpleMarkerStyle.Star'):
            self.assertIn(enum, operations, enum)
        self.assertIn('markerStyle is "city_seat" or "double_circle"', operations)
        self.assertIn('LabelFeatureType.Line', operations)
        self.assertIn('MaplexLinePlacementMethod.CenteredCurvedOnLine', operations)
        self.assertIn('AlignLabelToLineDirection = true', operations)
        self.assertIn('textSymbol.HaloSize = 0.9', operations)
        self.assertIn('BridgeBody.Rgb(body, "label_color_rgb", new[] { 18, 18, 18 })', block)

    def test_add_picture_endpoint_contract(self):
        contract = read('BridgeContract.cs')
        self.assertIn('"/layout/add_picture"', contract)
        self.assertIn('public const string PictureFailed = "PICTURE_FAILED";', contract)
        operations = csharp_method_source('AddLayoutPictureAsync')
        self.assertIn('QueuedTask.Run<object>(', operations)
        self.assertIn('CreatePictureGraphicElement(layout, envelope, imagePath', operations)
        self.assertIn('new CIMPolygonSymbol', operations)
        self.assertIn('rect must be [x_mm, y_mm, width_mm, height_mm]', operations)
        self.assertIn('image_path must be a PNG, JPG, BMP or TIFF file', operations)
        self.assertIn('image_path does not exist: ', operations)
        self.assertIn('BridgeContract.Codes.PictureFailed', operations)
        self.assertEqual(re.findall(r'\["([a-z_]+)"\] =', operations),
                         ['layout', 'element', 'image_path', 'rect', 'card', 'created'])
        python = (ROOT / 'src' / 'geocarto_pro' / 'pro_http_bridge.py').read_text(encoding='utf-8')
        self.assertIn('def add_layout_picture(', python)
        self.assertIn("'/layout/add_picture'", python)
        self.assertIn("'PICTURE_FAILED'", python)
        self.assertIn('def _add_layout_picture(', python)

    def test_python_client_style_and_picture_extensions(self):
        with pb.MockProBridgeServer(maps=['Demo'], layouts=['Layout'], aprx_path='mock.aprx',
                                    write_output=False) as mock:
            client = pb.ProHttpBridgeClient(port=mock.port)
            client.create_map('Demo')
            client.add_layer('Demo', 'C:/data/dem.tif', 'DEM')
            client.add_layer('Demo', 'C:/data/prot.shp', 'Prot')
            stretch = client.style_layer('Demo', 'DEM', 'raster_stretch',
                                         colors=[[0, 0, 0], [128, 128, 128], [255, 255, 255]],
                                         min_value=0, max_value=6129, label_low='Low',
                                         label_high='High', blend_mode='multiply')
            self.assertEqual((stretch['style_kind'], stretch['classes']), ('raster_stretch', 1))
            hatch = client.style_layer('Demo', 'Prot', 'polygon_hatch', hatch_rgb=[90, 90, 90],
                                       hatch_angle_deg=30, fill_rgb=[255, 0, 0], fill_alpha=25,
                                       label_field='NAME')
            self.assertEqual((hatch['style_kind'], hatch['classes']), ('polygon_hatch', 1))
            self.assertEqual(mock.layer_styles[('Demo', 'Prot')]['hatch_angle_deg'], 30.0)
            marker = client.style_layer('Demo', 'Prot', 'point_symbol', marker_style='double_circle',
                                        size_pt=8)
            self.assertEqual(marker['styled'], True)
            line = client.style_layer('Demo', 'Prot', 'line_symbol', outline_rgb=[30, 80, 160],
                                      label_field='NAME', label_color_rgb=[20, 40, 90])
            self.assertEqual(line['styled'], True)
            with self.assertRaises(ValueError):
                client.style_layer('Demo', 'Prot', 'point_symbol', marker_style='hexagram')
            with tempfile.TemporaryDirectory() as tmp:
                image = Path(tmp) / 'profile.png'
                image.write_bytes(b'png')
                picture = client.add_layout_picture('Layout', str(image), [20, 20, 160, 60],
                                                    name='profile_AA', border_rgb=[80, 80, 80])
                self.assertEqual(sorted(picture), ['card', 'created', 'element', 'image_path',
                                                   'layout', 'rect'])
                self.assertEqual((picture['element'], picture['card']), ('profile_AA', True))
                with self.assertRaises(ValueError):
                    client.add_layout_picture('Layout', str(image), [0, 0, 0, 10])
                with self.assertRaises(pb.BridgeCommandError) as caught:
                    client.add_layout_picture('Layout', str(Path(tmp) / 'missing.png'),
                                              [0, 0, 10, 10])
                self.assertEqual((caught.exception.code, caught.exception.http_status),
                                 ('INVALID_REQUEST', 400))

    def test_basemap_smart_default_contract(self):
        contract = read('BridgeContract.cs')
        block = contract[contract.index('BasemapKinds ='):contract.index('NorthArrowStyles =')]
        for kind in BASEMAP_KINDS:
            self.assertIn('"%s"' % kind, block, kind)
        block = csharp_method_source('CreateMapAsync')
        self.assertIn('BridgeContract.BasemapKinds', block)
        operations = read('ProOperations.cs')
        for token in ('LayerFactory.Instance.CreateLayer(', 'new Uri(BasemapUrl(basemap))',
                      'layer.SetTransparency(50.0)',
                      'warnings.Add("basemap \'" + basemap + "\' could not be loaded: "',
                      '["basemap"] = basemap', '["basemap_layer"] = basemapLayer',
                      '["warnings"] = warnings'):
            self.assertIn(token, block, token)
        for url in ('Elevation/World_Hillshade/MapServer',
                    'Canvas/World_Light_Gray_Base/MapServer', 'World_Topo_Map/MapServer'):
            self.assertIn(url, operations, url)
        python = (ROOT / 'src' / 'geocarto_pro' / 'pro_http_bridge.py').read_text(encoding='utf-8')
        self.assertIn('BASEMAP_KINDS = ', python)
        self.assertIn('def create_map(self, name, clear_default_basemaps=True, basemap=None', python)
        self.assertIn("basemap = body.get('basemap', 'none')", python)

    def test_legend_heading_and_automatic_exclusion_contract(self):
        operations = csharp_method_source('StyleLayerAsync')
        self.assertIn('legend_heading', operations)
        self.assertIn('Heading = legendHeading ?? layer.Name', read('ProOperations.cs'))
        academic = read('AcademicLayoutBuilder.cs')
        multipanel = read('MultipanelLayoutBuilder.cs')
        for token in ('legend_exclude_layers', 'definition.ExcludedLayers = excluded.ToArray()',
                      'IsBasemapLegendItem(item?.Name)', '"light gray"', '"world hillshade"'):
            self.assertIn(token, academic, token)
        self.assertIn('options.LegendExcludeLayers.AddRange(excludes)', multipanel)
        self.assertIn('def.ExcludedLayers = excluded.ToArray()', multipanel)
        python = (ROOT / 'src' / 'geocarto_pro' / 'pro_http_bridge.py').read_text(encoding='utf-8')
        self.assertIn("('legend_heading', legend_heading)", python)
        self.assertIn("'legend_exclude_layers': legend_exclude_layers", python)

    def test_multipanel_guardrails_and_credits_suppression_contract(self):
        multipanel = read('MultipanelLayoutBuilder.cs')
        academic = read('AcademicLayoutBuilder.cs')
        for token in ('ResolveNeatlineAgainstTitle', 'EnsurePanelRowGaps',
                      'ResolveGraticuleEdges', 'RowHeadingClearanceMm',
                      'if (aff != null && aff.Length == 0) continue;',
                      'AcademicLayoutBuilder.SuppressServiceLayerCredits(layout, pageW, result)'):
            self.assertIn(token, multipanel, token)
        for token in ('SuppressServiceLayerCredits', 'serviceLayerCredits',
                      '"service_layer_credits"'):
            self.assertIn(token, academic, token)

    def test_legend_columns_and_graticule_clearance_contract(self):
        academic = read('AcademicLayoutBuilder.cs')
        for token in ('legend_columns', 'LegendColumns', 'legendRect[2] / legendRect[3] >= 1.8',
                      'LegendFittingStrategy.AdjustColumns',
                      'LegendFittingStrategy.AdjustColumnsAndSize',
                      'FitLegendBackground(layout, surround, result)',
                      'background.SetWidth(bounds.Width + 4.0)',
                      'private static double[] SafeOuterPlacement',
                      'const double clearance = 15.0'):
            self.assertIn(token, academic, token)
        # a tight outside placement is pushed out; an inset one is left alone
        from pathlib import Path as _Path
        text = academic
        self.assertIn('result[0] = frameRight + clearance', text)
        self.assertIn('result[1] = frameTop + clearance', text)

    def test_locator_extent_and_ocean_background_contract(self):
        academic = read('AcademicLayoutBuilder.cs')
        for token in ('locator_extent', 'locator_background_rgb', 'new[] { 222, 236, 247 }',
                      'AddColoredBox(', 'options.LocatorExtent != null',
                      'FullExtentWithPadding(locatorMap, 0.03)'):
            self.assertIn(token, academic, token)
        python = (ROOT / 'src' / 'geocarto_pro' / 'pro_http_bridge.py').read_text(encoding='utf-8')
        self.assertIn("'locator_extent': locator_extent", python)
        self.assertIn("'locator_background_rgb': locator_background_rgb", python)

    def test_python_client_smart_defaults_roundtrip(self):
        with pb.MockProBridgeServer(maps=[], layouts=['Layout'], aprx_path='mock.aprx',
                                    write_output=False) as mock:
            client = pb.ProHttpBridgeClient(port=mock.port)
            made = client.create_map('BasemapDemo', basemap='world_hillshade_light')
            self.assertEqual((made['basemap'], made['basemap_layer'], made['warnings']),
                             ('world_hillshade_light', 'World Hillshade', []))
            self.assertEqual(mock.maps['BasemapDemo'][0]['name'], 'World Hillshade')
            with self.assertRaises(ValueError):
                client.create_map('Bad', basemap='openstreetmap')
            client.add_layer('BasemapDemo', 'C:/data/DEM.tif', 'DEM')
            styled = client.style_layer('BasemapDemo', 'DEM', 'raster_stretch',
                                        colors=[[0, 0, 0], [255, 255, 255]],
                                        legend_heading='高程 (m)')
            self.assertEqual(styled['styled'], True)
            self.assertEqual(mock.layer_styles[('BasemapDemo', 'DEM')]['legend_heading'], '高程 (m)')
            assembled = client.assemble_academic_layout(
                'Layout', 'BasemapDemo', 'Title', locator_map_name='BasemapDemo',
                legend_exclude_layers=['A端点注记', 'World Hillshade'], legend_columns=2,
                locator_extent=[73, 17, 136, 54], locator_background_rgb=[222, 236, 247])
            self.assertEqual(assembled['assembled'], True)
            request = mock.academic_layouts['Layout']['request']
            self.assertEqual(request['legend_columns'], 2)
            self.assertEqual(request['legend_exclude_layers'], ['A端点注记', 'World Hillshade'])
            self.assertEqual(request['locator_extent'], [73, 17, 136, 54])
            self.assertEqual(request['locator_background_rgb'], [222, 236, 247])
            with self.assertRaises(ValueError):
                client.assemble_academic_layout('Layout', 'BasemapDemo', 'Title', legend_columns=0)
            with self.assertRaises(ValueError):
                client.assemble_academic_layout('Layout', 'BasemapDemo', 'Title',
                                                locator_extent=[10, 20])

    def test_inspect_layout_contract(self):
        contract = read('BridgeContract.cs')
        self.assertIn('"/layout/inspect"', contract)
        operations = csharp_method_source('InspectLayoutAsync')
        for token in ('LayoutView.Active?.Layout', 'layout.GetPage()',
                      'layout.GetElementsAsFlattenedList()', 'LayoutEditEngine.Describe',
                      '["page_width_mm"] = page.Width', '["element_count"] = elements.Count',
                      '["elements"] = elements'):
            self.assertIn(token, operations, token)
        engine = read('LayoutEditEngine.cs')
        for kind in ('"text"', '"legend"', '"scalebar"', '"north_arrow"',
                     '"map_frame"', '"picture"', '"graphic"', '"other"'):
            self.assertIn(kind, engine, kind)
        for field in ('font_name', 'font_size_pt', 'color_rgb', 'map_frame', 'divisions',
                      'subdivisions', 'title_size_pt', 'item_size_pt', 'has_graticule'):
            self.assertIn('["%s"]' % field, engine, field)
        python = (ROOT / 'src' / 'geocarto_pro' / 'pro_http_bridge.py').read_text(encoding='utf-8')
        self.assertIn('def inspect_layout(self, layout_name=None, step_desc=None)', python)
        self.assertIn('def _inspect_layout(self, body)', python)

    def test_batch_tweak_contract(self):
        contract = read('BridgeContract.cs')
        self.assertIn('"/layout/batch_tweak"', contract)
        operations = csharp_method_source('BatchTweakLayoutAsync')
        for token in ('edits must be a non-empty array', 'LayoutEdit.Parse(editElement, true)',
                      'ResolveBatchTargets', 'LayoutEditEngine.Apply(layout, target, edit, warnings)',
                      '["tweaked_count"] = touched.Count', '["results"] = results',
                      '["warnings"] = warnings'):
            self.assertIn(token, operations, token)
        for selector in ('"element_name"', '"element_names"', '"match_kind"',
                         '"match_prefix"', '"match_suffix"'):
            self.assertIn(selector, read('LayoutEditEngine.cs'), selector)
        python = (ROOT / 'src' / 'geocarto_pro' / 'pro_http_bridge.py').read_text(encoding='utf-8')
        self.assertIn('def batch_tweak_layout(self, layout_name, edits, step_desc=None)', python)
        self.assertIn('def _batch_tweak_layout(self, body)', python)

    def test_inplace_style_engine_contract(self):
        engine = read('LayoutEditEngine.cs')
        for key in ('font_name', 'font_size_pt', 'bold', 'italic', 'color_rgb',
                    'scalebar_style', 'scalebar_unit', 'scalebar_divisions', 'scalebar_subdivisions',
                    'north_arrow_style', 'legend_title', 'legend_title_pt', 'legend_item_pt',
                    'legend_columns', 'legend_show_layer_name', 'legend_show_heading',
                    'legend_exclude_layers', 'patch_width_pt', 'patch_height_pt',
                    'graticule_size_pt', 'graticule_font', 'graticule_interval',
                    'graticule_visible'):
            self.assertIn('"%s"' % key, engine, key)
        for token in ('ReplaceScaleBar(', 'ReplaceNorthArrow(', 'CreateMapSurroundElement(',
                      'layout.DeleteElement(old)',
                      'definition.Units = meters ? LinearUnit.Meters : LinearUnit.Kilometers;',
                      'SetGrids(grids)', 'line.Pattern.Interval = edit.GraticuleInterval',
                      'CIMTextGraphic', 'CIMTextSymbol', 'CIMLegend', 'CIMScaleBar'):
            self.assertIn(token, engine, token)

    def test_inspect_tweak_batch_python_roundtrip(self):
        with pb.MockProBridgeServer(maps=['Demo'], layouts=['Layout'], aprx_path='mock.aprx',
                                    write_output=False) as mock:
            client = pb.ProHttpBridgeClient(port=mock.port)
            client.create_layout('Layout', width_mm=420, height_mm=297)
            client.assemble_academic_layout(
                'Layout', 'Demo', 'Title', source_note='Source', crs_note='CRS',
                placements={'legend': {'rect': [300, 100, 80, 100]},
                            'scalebar': {'rect': [30, 20, 70, 16]},
                            'north_arrow': {'rect': [30, 250, 12, 22]}})
            inspected = client.inspect_layout('Layout')
            self.assertEqual((inspected['layout'], inspected['element_count']),
                             ('Layout', len(inspected['elements'])))
            self.assertTrue(any(e['kind'] == 'text' and e.get('font_size_pt') for e in inspected['elements']))
            self.assertTrue(any(e['kind'] == 'legend' for e in inspected['elements']))
            tweaked = client.tweak_layout_element(
                'Layout', 'title', font_name='SimHei', font_size_pt=18.5,
                bold=True, italic=True, color_rgb=[10, 20, 30])
            self.assertEqual(tweaked['tweaked'], True)
            self.assertEqual(mock.layout_elements['Layout']['title']['font_size_pt'], 18.5)
            client.tweak_layout_element('Layout', 'scalebar', scalebar_style='stepped',
                                        scalebar_unit='meters', scalebar_divisions=3,
                                        scalebar_subdivisions=1)
            self.assertEqual(mock.layout_elements['Layout']['scalebar']['scalebar_style'], 'stepped')
            batched = client.batch_tweak_layout('Layout', [
                {'match_kind': 'text', 'match_suffix': '_note', 'font_size_pt': 8.0},
                {'element_name': 'legend', 'legend_columns': 2, 'legend_item_pt': 7.5},
            ])
            self.assertEqual(batched['tweaked_count'], 3)
            self.assertEqual(mock.layout_elements['Layout']['legend']['legend_columns'], 2)
            with self.assertRaises(ValueError):
                client.batch_tweak_layout('Layout', [])
            with self.assertRaises(ValueError):
                client.batch_tweak_layout('Layout', [{'match_kind': 'text', 'font_size_pt': -1}])

    def test_assemble_academic_endpoint_contract(self):
        contract = read('BridgeContract.cs')
        self.assertIn('"/layout/assemble_academic"', contract)
        options = read('AcademicLayoutBuilder.cs')
        for key in ('layout_name', 'map_name', 'locator_map_name', 'english', 'font', 'latin_font', 'title',
                    'legend_title', 'source_note', 'crs_note', 'frame_rect', 'data_extent', 'placements',
                    'double_neatline', 'graticule', 'open_view', 'clear_existing'):
            self.assertIn('"%s"' % key, options, key)
        operations = csharp_method_source('AssembleAcademicLayoutAsync')
        self.assertEqual(re.findall(r'\["([a-z_]+)"\] =', operations),
                         ['layout', 'map', 'map_frame', 'elements_created', 'cleared_elements',
                          'warnings', 'assembled'])
        # every requirement of the task is present in the builder
        for token in ('ElementFactory.Instance.CreateMapFrameElement', 'ElementFactory.Instance.CreateMapSurroundElement',
                      'ElementFactory.Instance.CreateTextGraphicElement', 'ElementFactory.Instance.CreateGraphicElement',
                      'LegendInfo', 'ScaleBarInfo', 'NorthArrowInfo', 'mapFrame.SetCamera(',
                      '.AddGrid(', '9.5', 'CalculateFullExtent()', '0.04'):
            self.assertIn(token, options, token)
        # T13 template_style is parsed and applied to the native CIM classes
        for token in ('template_style', 'CIMScaleBar', 'CIMLegend', 'CIMLegendItem', 'CIMGraticule',
                      'GridElementType.Line', 'LinearUnit.Kilometers', 'LinearUnit.Meters',
                      'options.TitlePt', 'options.TitleOffsetMm', 'options.NoteOffsetMm',
                      'options.NeatlineOuterPt', 'options.NeatlineInnerPt', 'options.NeatlineGapMm',
                      'options.LegendShowLayerName', 'options.LegendShowHeading',
                      'options.ScalebarDivisions', 'options.ScalebarSubdivisions',
                      'ApplyGraticuleStyle', 'ApplyLegendDefinition', 'ApplyScaleBarDefinition',
                      'mapFrame.GetGrids()', 'mapFrame.SetGrids(grids)'):
            self.assertIn(token, options, token)
        # Chinese and English style search keywords, each decoration guarded on its own
        for keyword in ('"North Arrow 3"', '"指北针 3"', '"Scale Bar"', '"比例尺"', '"Graticule"', '"经纬网"',
                        '"Legend"', '"图例"', '"ArcGIS 2D"'):
            self.assertIn(keyword, options, keyword)
        self.assertGreaterEqual(options.count('Guarded(result,'), 10)
        self.assertIn('Warnings.Add(', options)
        self.assertIn('CreateLayoutPaneAsync', csharp_method_source('AssembleAcademicLayoutAsync'))
        # no explicit 420 x 297 assumption: the frame and placements come from the request
        self.assertIn('"frame_rect", options.FrameRect', options)

    def test_clear_existing_removes_old_elements_before_reassembly(self):
        """v0.5.0-p1: the Gansu ghost-legend fix.  Both assembly endpoints default
        clear_existing=true, delete the previous elements on the MCT before building, and report
        how many were removed."""
        academic = read('AcademicLayoutBuilder.cs')
        multipanel = read('MultipanelLayoutBuilder.cs')
        for source in (academic, multipanel):
            self.assertIn('public bool ClearExisting { get; private set; } = true;', source)
            self.assertIn('BridgeBody.Boolean(body, "clear_existing", true)', source)

        operations = read('ProOperations.cs')
        for method in ('AssembleAcademicLayoutAsync', 'AssembleMultipanelLayoutAsync'):
            with self.subTest(method=method):
                block = csharp_method_source(method)
                self.assertIn('QueuedTask.Run<object>(', block)
                clear_at = block.index('ClearLayoutElements(layout, options.ClearExisting)')
                build_at = block.index('LayoutBuilder.Assemble(')
                self.assertLess(clear_at, build_at, 'elements are cleared before the new assembly')
                self.assertIn('["cleared_elements"] = cleared', block)

        helper_start = operations.index('private static int ClearLayoutElements')
        helper = operations[helper_start:operations.index('\n        }', helper_start)]
        self.assertIn('if (!clearExisting)', helper)
        self.assertIn('var existing = layout.Elements.ToList();', helper)
        self.assertIn('if (existing.Count == 0)', helper)
        self.assertIn('layout.DeleteElements(existing);', helper)
        self.assertIn('return existing.Count;', helper)
        self.assertIn('BridgeContract.Codes.LayoutAssembleFailed', helper)
        # the helper is only reached from the two QueuedTask.Run methods
        self.assertEqual(operations.count('ClearLayoutElements(layout, options.ClearExisting)'), 2)

    def test_switch_project_is_explicit_and_compares_the_current_uri(self):
        """v0.5.0-p1: switching projects is opt-in.  Without switch_project=true the open project
        is never closed; an authorised switch compares Project.Current.URI, opens an existing .aprx
        or creates it when allowed, and reports switched=true."""
        block = csharp_method_source('EnsureProjectAsync')
        self.assertIn('var switchProject = BridgeBody.Boolean(body, "switch_project", false);', block)
        self.assertIn('if (switchProject && string.IsNullOrWhiteSpace(aprxPath))', block)
        self.assertIn('switch_project=true requires aprx_path', block)
        self.assertIn('var switched = false;', block)
        self.assertIn('if (switchProject && targetPath != null && !IsCurrentProject(project, targetPath))', block)
        self.assertIn('if (File.Exists(targetPath))', block)
        self.assertIn('await OpenProjectAtAsync(targetPath)', block)
        self.assertIn('await CreateProjectAtAsync(targetPath)', block)
        self.assertIn('aprx_path does not exist: ', block)
        self.assertIn('["switched"] = switched', block)
        # the safety default: nothing switches without the explicit flag and a project check
        self.assertNotIn('if (File.Exists(aprxPath', block)
        self.assertNotIn('QueuedTask', block)
        self.assertIn('OnUiThreadAsync(async () =>', block)

        operations = read('ProOperations.cs')
        helper_start = operations.index('private static bool IsCurrentProject')
        helper = operations[helper_start:operations.index('\n        }', helper_start)]
        self.assertIn('project.URI', helper)
        self.assertIn('StringComparison.OrdinalIgnoreCase', helper)
        normalize_start = operations.index('private static string NormalizeProjectPath')
        normalize = operations[normalize_start:operations.index('\n        }', normalize_start)]
        self.assertIn('uri.IsFile', normalize)
        self.assertIn('Path.GetFullPath(text)', normalize)

    def test_tweak_element_endpoint_contract(self):
        """T20: /layout/tweak_element nudges one existing element without re-assembling the page."""
        contract = read('BridgeContract.cs')
        self.assertIn('"/layout/tweak_element"', contract)
        self.assertIn('public const string ElementNotFound = "ELEMENT_NOT_FOUND";', contract)
        operations = csharp_method_source('TweakLayoutElementAsync')
        self.assertIn('QueuedTask.Run<object>(', operations)
        self.assertNotIn('OnUiThreadAsync', operations)
        self.assertIn('layout.FindElement(elementName)', operations)
        self.assertIn('BridgeContract.Codes.ElementNotFound', operations)
        self.assertIn('LayoutEdit.Parse(body, true)', operations)
        self.assertIn('LayoutEditEngine.Apply(layout, element, edit, warnings)', operations)
        engine = read('LayoutEditEngine.cs')
        for call in ('current.SetWidth(', 'current.SetHeight(', 'current.SetX(', 'current.SetY(',
                     'current.SetVisible(', 'background.SetX(', 'background.SetY(',
                     'background.SetVisible('):
            self.assertIn(call, engine, call)
        self.assertIn('current.Name + "_background"', engine)
        self.assertIn('current.Name + "_bg"', engine)
        self.assertIn('include_background', engine)
        self.assertIn('width_mm must be positive', engine)
        self.assertEqual(re.findall(r'\["([a-z_]+)"\] =', operations),
                         ['layout', 'element', 'x_mm', 'y_mm', 'width_mm', 'height_mm',
                          'visible', 'text', 'tweaked'])
        # the contract is mirrored by the Python client and the mock
        python = (ROOT / 'src' / 'geocarto_pro' / 'pro_http_bridge.py').read_text(encoding='utf-8')
        self.assertIn('def tweak_layout_element(', python)
        self.assertIn("'/layout/tweak_element'", python)
        self.assertIn("'ELEMENT_NOT_FOUND'", python)

    def test_multipanel_legend_clears_bottom_graticule(self):
        """T20: a bottom shared legend keeps >= 6 mm from the frame's longitude labels."""
        builder = read('MultipanelLayoutBuilder.cs')
        self.assertIn('LegendFrameClearanceMm = 6.0', builder)
        self.assertIn('ClearOfFrameGraticule(mf, leg.Rect', builder)
        self.assertIn('frame.GetBounds(true)', builder)
        self.assertIn('bounds.YMin - LegendFrameClearanceMm', builder)
        self.assertIn('newY = 0.0', builder)
        self.assertIn('graticule clearance is only', builder)
        # the adjusted rect feeds both the white card and the inner legend frame
        self.assertIn('CreateGraphicElement(layout, Rect(legendRect)', builder)
        self.assertIn('legendRect[0] + 3.5', builder)
        self.assertLess(builder.index('var legendRect = ClearOfFrameGraticule'),
                        builder.index('CreateGraphicElement(layout, Rect(legendRect)'))

    def test_console_copies_mcp_config_without_leaking_token(self):
        """T20: the console button derives the Pro Python path and never copies the real token."""
        window = read('BridgeConsoleWindow.cs')
        self.assertIn('Button("复制 MCP 配置"', window)
        self.assertIn('BuildMcpConfigJson(', window)
        self.assertIn('Clipboard.SetText(BuildMcpConfigJson', window)
        self.assertIn('<YOUR_GEOCARTO_BRIDGE_TOKEN>', window)
        self.assertIn('BridgeContract.PortVariable', window)
        self.assertIn('arcgispro-py3', window)
        self.assertIn('"mcpServers"', window)
        for client in ('Cursor', 'Claude Code', 'Codex', 'Trae', 'Cherry Studio'):
            self.assertIn(client, window)
        self.assertIn('_server.TokenRequired', window)
        self.assertNotIn('Encoding.UTF8.GetString', window)
        self.assertNotIn('_server.Token', window.replace('_server.TokenRequired', ''))

    def test_python_client_and_mock_implement_tweak_element(self):
        with pb.MockProBridgeServer(maps=['Demo'], layouts=['Layout'], aprx_path='mock.aprx',
                                    write_output=False) as mock:
            client = pb.ProHttpBridgeClient(port=mock.port)
            client.assemble_academic_layout('Layout', 'Demo', 'Mock title', open_view=False,
                                            placements={'legend': {'rect': [300.0, 20.0, 68.0, 72.0]}})
            result = client.tweak_layout_element('Layout', 'legend', dx_mm=2.5, dy_mm=-1.0)
            self.assertEqual((result['x_mm'], result['y_mm']), (302.5, 19.0))
            self.assertTrue(result['tweaked'])
            self.assertEqual(mock.layout_elements['Layout']['legend_background']['x'], 302.5)
            texted = client.tweak_layout_element('Layout', 'title', text='新标题', visible=False)
            self.assertEqual((texted['text'], texted['visible']), ('新标题', False))
            client.assemble_multipanel_layout(
                'Layout',
                [{'name': 'panel_1', 'map_name': 'Demo', 'rect': [10.0, 150.0, 180.0, 120.0]}],
                legends=[{'name': 'shared_legend', 'map_frame_name': 'panel_1',
                          'rect': [10.0, 20.0, 180.0, 40.0]}],
                open_view=False)
            moved = client.tweak_layout_element('Layout', 'shared_legend', dx_mm=1.5)
            self.assertEqual(moved['x_mm'], 11.5)
            self.assertEqual(mock.layout_elements['Layout']['shared_legend_bg']['x'], 11.5)
            with self.assertRaises(ValueError):
                client.tweak_layout_element('Layout', 'legend')
            with self.assertRaises(pb.BridgeCommandError) as caught:
                client.tweak_layout_element('Layout', 'missing', dx_mm=1.0)
            self.assertEqual((caught.exception.code, caught.exception.http_status),
                             ('ELEMENT_NOT_FOUND', 404))

    def test_telemetry_contract_and_token_redaction(self):
        telemetry = read('BridgeTelemetry.cs')
        self.assertIn('public const int Capacity = 200;', telemetry)
        self.assertIn('public const int RecentLogCount = 20;', telemetry)
        self.assertIn('private readonly Queue<RequestRecord> _records', telemetry)
        self.assertIn('lock (_gate)', telemetry)
        self.assertIn('public event EventHandler? Updated;', telemetry)
        self.assertIn('public static string Redact(string? text, byte[]? token)', telemetry)
        self.assertIn('Replace(secret, "***"', telemetry)
        for field in ('timestamp', 'method', 'path', 'status', 'elapsed_ms', 'ok', 'error_code', 'summary',
                      'step_desc', 'agent_name', 'diagnostic'):
            self.assertIn('["%s"]' % field, telemetry, field)
        # a record never carries the token value or the request headers (the help text may name the
        # header, but the telemetry layer never reads it)
        self.assertNotIn('Headers[', telemetry)
        self.assertNotIn('TokenHeader', telemetry)
        self.assertNotIn('request.Headers', telemetry)
        self.assertIn('BridgeLog.Write(_logFilePath', telemetry)
        server = read('HttpBridgeServer.cs')
        self.assertIn('public BridgeTelemetry Telemetry => _telemetry;', server)
        self.assertIn('_telemetry.BeginActivity(method, path, stepDesc, agentName)', server)
        self.assertIn('_telemetry.EndActivity(ownsActivity);', server)
        self.assertIn('_telemetry.Record(method, path, status', server)
        self.assertIn('WithTelemetry(await _executor.StatusAsync()', server)
        for field in ('requests_total', 'requests_failed', 'recent_logs', 'agent_connected', 'agent_name',
                      'last_agent_seen', 'current_activity'):
            self.assertIn('"%s"' % field, telemetry, field)

    def test_console_window_registration(self):
        window = read('BridgeConsoleWindow.cs')
        self.assertIn('public sealed class BridgeConsoleWindow : Window', window)
        self.assertNotIn('.xaml', read('GeoCartoBridge.csproj'))
        self.assertIn('private static BridgeConsoleWindow? _current;', window)
        self.assertIn('window.Show();', window)
        self.assertIn('ListView _logView', window)
        self.assertIn('new GridView()', window)
        self.assertIn('gridView.Columns.Add(Column(', window)
        self.assertIn('_logView.ItemsSource = _entries;', window)
        for header in ('时间', 'Agent', '步骤说明', '状态', '耗时(ms)', '诊断/详情'):
            self.assertIn('"%s"' % header, window, header)
        for label in ('刷新状态', '打开日志目录', '复制连接地址', '清空列表', '置顶窗口', '关闭'):
            self.assertIn('"%s"' % label, window, label)
        for token in ('_serviceLight', '_agentLight', '已连接 Agent：', '等待 Agent 接入…',
                      '⏳ 正在执行：', '故障诊断', '_banner', 'Topmost = true', '置顶窗口'):
            self.assertIn(token, window, token)
        self.assertIn('DispatcherTimer', window)
        self.assertIn('Clipboard.SetText', window)
        self.assertIn('Telemetry.Updated += OnTelemetryUpdated', window)
        self.assertIn('_server.Telemetry.Updated -= OnTelemetryUpdated', window)
        # the ribbon button opens the window; no MessageBox is left behind
        button = read('StatusButton.cs')
        self.assertIn('GeoCartoModule.ShowConsoleWindow();', button)
        self.assertNotIn('MessageBox', button)
        module = read('GeoCartoModule.cs')
        self.assertIn('internal static void ShowConsoleWindow()', module)
        self.assertIn('BridgeConsoleWindow.ShowFor(', module)

    def test_status_merge_preserves_the_original_fields(self):
        server = read('HttpBridgeServer.cs')
        block = server[server.index('private object WithTelemetry('):server.index('internal static bool IsPostEndpoint')]
        self.assertIn('if (statusData is not Dictionary<string, object?> data)', block)
        self.assertIn('var merged = new Dictionary<string, object?>(data);', block)
        self.assertIn('foreach (var item in _telemetry.Snapshot())', block)
        self.assertIn('merged[item.Key] = item.Value;', block)
        self.assertIn('return merged;', block)

    def test_selfcheck_host_covers_the_new_endpoints(self):
        host = read('selfcheck/Host.cs')
        for signature in ('public Task<object> StyleLayerAsync(JsonElement body)',
                          'public Task<object> AssembleAcademicLayoutAsync(JsonElement body)',
                          'public Task<object> SaveLayoutTemplateAsync(JsonElement body)',
                          'public Task<object> TweakLayoutElementAsync(JsonElement body)',
                          'public Task<object> AddLayoutPictureAsync(JsonElement body)'):
            self.assertIn(signature, host)
        self.assertIn('BridgeContract.Codes.LayerNotFound', host)
        self.assertIn('BridgeContract.Codes.ElementNotFound', host)
        self.assertIn('raster_stretch', host)
        self.assertIn('polygon_hatch', host)
        self.assertIn('BridgeBody.UniqueValues(body, "unique_values")', host)
        self.assertIn('AcademicLayoutOptions.Parse(body)', host)
        self.assertIn('locator_map: map', host)
        self.assertIn('"template_pagx"', host)
        self.assertIn('SELFCHECK pagx template of', host)

    def test_add_in_version_is_upgraded_everywhere(self):
        self.assertIn('public const string AddInVersion = "0.8.0";', read('BridgeContract.cs'))
        daml = ET.parse(ADDIN / 'Config.daml').getroot()
        self.assertEqual(daml.find(DAML_NAMESPACE + 'AddInInfo').get('version'), '0.8.0')
        project = ET.parse(ADDIN / 'GeoCartoBridge.csproj').getroot()
        version = project.find('.//Version')
        self.assertIsNotNone(version)
        self.assertEqual(version.text, '0.8.0')

    def test_agent_headers_are_decoded_safely(self):
        contract = read('BridgeContract.cs')
        for header in ('X-Agent-Name', 'X-Agent-Version', 'X-Step-Desc'):
            self.assertIn('"%s"' % header, contract, header)
        self.assertIn('AgentNameHeader = "X-Agent-Name"', contract)
        self.assertIn('AgentVersionHeader = "X-Agent-Version"', contract)
        self.assertIn('StepDescHeader = "X-Step-Desc"', contract)
        server = read('HttpBridgeServer.cs')
        self.assertIn('Uri.UnescapeDataString(raw.Trim())', server)
        self.assertIn('DecodeHeader(request, BridgeContract.AgentNameHeader)', server)
        self.assertIn('DecodeHeader(request, BridgeContract.AgentVersionHeader)', server)
        self.assertIn('DecodeHeader(request, BridgeContract.StepDescHeader)', server)
        # a malformed percent escape falls back to the raw value instead of throwing
        block = server[server.index('internal static string? DecodeHeader'):
                       server.index('private static IEnumerable<string>? WarningsOf')]
        self.assertIn('try', block)
        self.assertIn('catch (Exception)', block)
        self.assertIn('text = raw.Trim();', block)

    def test_seventeen_chinese_step_names_are_built_in(self):
        telemetry = read('BridgeTelemetry.cs')
        expected = {
            '/health': '检查桥接服务健康状态',
            '/status': '读取 Pro 工程与实时遥测状态',
            '/project/ensure': '准备或打开 ArcGIS Pro 工程',
            '/map/create': '创建地图并在 Pro 中打开视图',
            '/map/add_layer': '向地图添加数据图层',
            '/layout/create': '创建学术布局',
            '/layout/export': '导出出版级地图（PNG/PDF）',
            '/project/save': '保存 ArcGIS Pro 工程',
            '/arcpy/run': '执行白名单地理处理工具',
            '/layer/style': '渲染图层学术符号',
            '/layout/assemble_academic': '装配学术版面（图廓/经纬网/图例/比例尺）',
            '/layout/save_template': '保存 .pagx 学术布局模板',
            '/layout/assemble_multipanel': '装配多图框学术组合版面（三联/双联/多期网格）',
            '/layout/tweak_element': '微调布局元素（平移/尺寸/文本/显隐/原地样式）',
            '/layout/add_picture': '插入布局图片（剖面图/统计图嵌板）',
            '/layout/inspect': '透视已有布局元素与样式',
            '/layout/batch_tweak': '单事务批量微调布局元素',
        }
        self.assertEqual(len(expected), 17)
        for path, label in expected.items():
            self.assertIn('case "%s": return "%s";' % (path, label), telemetry, path)
        self.assertIn('DefaultStepDesc(string path)', telemetry)

    def test_error_codes_have_chinese_troubleshooting_hints(self):
        telemetry = read('BridgeTelemetry.cs')
        for code in ('NoOpenProject', 'MapNotFound', 'LayerNotFound', 'LayoutNotFound',
                     'ElementNotFound', 'AuthFailed', 'StyleFailed', 'ExportFailed',
                     'InvalidRequest', 'LayoutAssembleFailed', 'PictureFailed'):
            self.assertIn('case BridgeContract.Codes.%s:' % code, telemetry, code)
        self.assertIn('Diagnose(string? errorCode, string? message)', telemetry)
        self.assertIn('DiagnoseWarnings(IEnumerable<string>? warnings)', telemetry)
        self.assertIn('请', telemetry)          # every hint is written as actionable Chinese advice
        server = read('HttpBridgeServer.cs')
        self.assertIn('BridgeTelemetry.DiagnoseWarnings(WarningsOf(data))', server)
        self.assertIn('BridgeTelemetry.Diagnose(code, message)', server)

    def test_activity_tracking_is_wired_into_the_request_lifecycle(self):
        server = read('HttpBridgeServer.cs')
        block = server[server.index('private async Task HandleAsync'):
                       server.index('internal static string? DecodeHeader')]
        begin = block.index('_telemetry.BeginActivity(')
        route = block.index('await RouteAsync(request)')
        end = block.index('_telemetry.EndActivity(ownsActivity);')
        record = block.index('_telemetry.Record(')
        self.assertLess(begin, route, 'the activity starts before the request is routed')
        self.assertLess(route, end, 'the activity ends after routing')
        self.assertLess(end, record, 'the finished record is written after the activity is cleared')
        telemetry = read('BridgeTelemetry.cs')
        self.assertIn('public bool BeginActivity(', telemetry)
        self.assertIn('public void EndActivity(bool ownsActivity = true)', telemetry)
        self.assertIn('public ActivityRecord? CurrentActivity', telemetry)
        self.assertIn('["current_activity"] = activity?.ToDictionary()', telemetry)
        self.assertIn('["started_at"] = StartedAt', telemetry)
        self.assertIn('["step_desc"] = StepDesc', telemetry)

    def test_template_style_is_validated_with_scientific_defaults(self):
        builder = read('AcademicLayoutBuilder.cs')
        keys = ('scalebar_unit', 'scalebar_divisions', 'scalebar_subdivisions', 'legend_show_layer_name',
                'legend_show_heading', 'legend_title_pt', 'legend_item_pt', 'graticule_style',
                'note_offset_mm', 'title_pt', 'title_offset_mm', 'neatline_outer_pt', 'neatline_inner_pt',
                'neatline_gap_mm')
        for key in keys:
            self.assertIn('"%s"' % key, builder, key)
        for default in ('= "kilometers"', '= 4;', '= 2;', '= 11.0;', '= 9.0;', '= "grid"', '= 22.0;',
                        '= 12.0;', '= 1.2;', '= 0.35;', '= 1.8;'):
            self.assertIn(default, builder, default)
        contract = read('BridgeContract.cs')
        self.assertIn('public static readonly string[] GraticuleStyles = { "grid", "ticks_only", "none" };',
                      contract)
        self.assertIn('public static readonly string[] ScalebarUnits = { "kilometers", "meters" };', contract)
        self.assertIn('BridgeBody.OptionalObject(body, "template_style")', builder)

    def test_pagx_template_engine_is_implemented(self):
        operations = read('ProOperations.cs')
        self.assertIn('public Task<object> SaveLayoutTemplateAsync(JsonElement body)', operations)
        self.assertIn('layout.SaveAsFile(fullPath, true);', operations)
        self.assertIn('["saved"] = true', operations)
        self.assertIn('BridgeContract.Codes.ExportFailed', operations)
        self.assertIn('ItemFactory.Instance.Create(fullPath, ItemFactory.ItemType.PathItem)', operations)
        self.assertIn('IProjectMultiItem', operations)
        self.assertIn('project.ImportItem(', operations)
        create = csharp_method_source('CreateLayoutAsync')
        self.assertIn('template_pagx', create)
        self.assertIn('File.Exists(templatePath)', create)
        self.assertIn('BridgeContract.Codes.InvalidRequest', create)
        # the documented response keys of the twelfth endpoint
        save = csharp_method_source('SaveLayoutTemplateAsync')
        self.assertEqual(re.findall(r'\["([a-z_]+)"\] =', save), ['layout', 'output_path', 'saved', 'bytes'])

    def test_pane_creation_runs_on_the_ui_thread(self):
        operations = read('ProOperations.cs')
        for method in ('CreateMapAsync', 'CreateLayoutAsync', 'AssembleAcademicLayoutAsync'):
            block = csharp_method_source(method)
            self.assertIn('OnUiThreadAsync(() => ProApp.Panes.', block, method)
            self.assertNotRegex(block, r'await ProApp\.Panes\.Create(Map|Layout)PaneAsync\(',
                                '%s must not await a pane API on the MCT' % method)
        self.assertIn('private static async Task OnUiThreadAsync(Func<Task> action)', operations)
        self.assertIn('application.Dispatcher.InvokeAsync(action).Task.Unwrap()', operations)

    def test_console_window_has_two_cards_live_progress_banner_and_topmost(self):
        window = read('BridgeConsoleWindow.cs')
        for token in ('_serviceLight', '_agentLight', '桥接服务在线', '已连接 Agent：', '等待 Agent 接入…',
                      '最近通信', '⏳ 正在执行：', '制图实时进度', '_banner', '故障诊断', '排查建议',
                      '置顶窗口', 'Topmost = true', 'DispatcherTimer', 'ListView'):
            self.assertIn(token, window, token)
        for header in ('时间', 'Agent', '步骤说明', '状态', '耗时(ms)', '诊断/详情'):
            self.assertIn('"%s"' % header, window, header)
        self.assertIn('record.StepDesc', window)
        self.assertIn('record.AgentName', window)
        self.assertIn('record.Diagnostic', window)

    def test_uses_http_loopback_not_named_pipes(self):
        forbidden = re.compile(r'NamedPipe|PipeStream|PipeName', re.I)
        for path in source_files():
            self.assertIsNone(forbidden.search(path.read_text(encoding='utf-8')), path.name)

    def test_no_hardcoded_personal_paths(self):
        forbidden = re.compile(
            r'C:\\Users\\|C:/Users/|/Users/|D:\\|/home/|(?:Users|home)[\\/]kong\b|桌面|Documents\\ArcGIS',
            re.I,
        )
        for path in source_files():
            text = path.read_text(encoding='utf-8')
            self.assertIsNone(forbidden.search(text), path.name)

    def test_session_file_and_logs_never_contain_the_token(self):
        server = read('HttpBridgeServer.cs')
        start = server.index('private void WriteSessionFile()')
        block = server[start:server.index('private void DeleteSessionFile()')]
        keys = re.findall(r'\["([a-z_]+)"\]', block)
        self.assertEqual(keys, ['pid', 'port', 'api_version', 'started_at'])
        self.assertNotIn('Token', block)
        self.assertIn('session.json', read('BridgeEnvironment.cs'))
        self.assertIn('GeoCartoBridge', read('BridgeEnvironment.cs'))
        self.assertNotIn('_options.Token', block)
        self.assertNotIn('GEOCARTO_BRIDGE_TOKEN', block)

    def test_build_script_contract(self):
        script = read('build_addin.ps1')
        self.assertIn(r"OpenSubKey('SOFTWARE\ESRI\ArcGISPro')", script)
        self.assertIn("'InstallDir'", script)
        self.assertIn(r"'C:\Program Files\ArcGIS\Pro\bin\ArcGIS.Core.dll'", script)
        self.assertIn("'build', $project", script)
        self.assertIn("'-c'", script)
        self.assertIn("'GeoCartoBridge.esriAddinX'", script)
        self.assertIn("'Config.daml'", script)
        self.assertIn("'Install/GeoCartoBridge.dll'", script)
        self.assertIn("-like 'ArcGIS.*'", script)
        self.assertIn('ArcGISPro.runtimeconfig.json', script)
        self.assertIn('desktopVersion', script)

    def test_readme_documents_the_contract(self):
        readme = read('README.md')
        for path in ['/health', '/status', '/project/ensure', '/map/create', '/map/add_layer', '/layout/create',
                     '/layout/export', '/project/save', '/arcpy/run', '/layer/style',
                     '/layout/assemble_academic', '/layout/assemble_multipanel', '/layout/tweak_element',
                     '/layout/add_picture']:
            self.assertIn(path, readme)
        for code in ('AUTH_FAILED', 'NO_OPEN_PROJECT', 'MAP_NOT_FOUND', 'LAYER_NOT_FOUND', 'LAYOUT_NOT_FOUND',
                     'UNSUPPORTED_ACTION'):
            self.assertIn(code, readme)
        self.assertIn('GEOCARTO_BRIDGE_PORT', readme)
        self.assertIn('GEOCARTO_BRIDGE_TOKEN', readme)
        self.assertIn('X-Bridge-Token', readme)
        for token in ('requests_total', 'recent_logs', 'BridgeConsoleWindow', '实时'):
            self.assertIn(token, readme, token)


# ==============================================================================================
# Build, package and live protocol
# ==============================================================================================
@unittest.skipUnless(BUILD_AVAILABLE, 'needs dotnet, PowerShell and ArcGIS Pro on this machine')
class AddinBuildTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix='geocarto_addin_test_'))
        cls.before = {name: ADDIN.joinpath(name).exists() for name in ('bin', 'obj', 'dist')}
        cls.code, cls.output = run_powershell(
            [('-ArtifactsPath', cls.tmp / 'artifacts'), ('-OutDir', cls.tmp / 'dist')], timeout=900)
        cls.summary = parse_summary(cls.output)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_build_compiles_with_zero_warnings_and_zero_errors(self):
        self.assertEqual(self.code, 0, self.output[-3000:])
        self.assertEqual(self.output.count('Build succeeded.'), 2, self.output)   # Add-In and self-check host
        self.assertEqual(self.output.count('0 Warning(s)'), 2, self.output)
        self.assertEqual(self.output.count('0 Error(s)'), 2, self.output)
        self.assertNotIn('error CS', self.output)
        self.assertNotIn('error MSB', self.output)
        self.assertNotIn('error NETSDK', self.output)
        self.assertRegex(self.summary.get('target_framework', ''), r'^net\d+\.0-windows$')

    def test_build_summary_reports_the_detected_environment(self):
        self.assertEqual(self.code, 0, self.output[-3000:])
        for key in ('addinx', 'target', 'selfcheck', 'pro_dir', 'pro_version', 'target_framework', 'desktop_version'):
            self.assertIn(key, self.summary)
        self.assertTrue(Path(self.summary['addinx']).is_file())
        self.assertTrue(Path(self.summary['target']).is_file())
        self.assertTrue(Path(self.summary['selfcheck']).is_file())
        self.assertEqual(Path(self.summary['pro_dir']).joinpath('bin', 'ArcGIS.Core.dll').is_file(), True)
        self.assertRegex(self.summary['pro_version'], r'^\d+\.\d+\.\d+')
        # the package is built against the installed Pro: that Pro is the oldest one it loads into
        self.assertEqual(self.summary['desktop_version'], '.'.join(self.summary['pro_version'].split('.')[:2]))

    def test_package_has_the_documented_structure(self):
        package = Path(self.summary['addinx'])
        self.assertEqual(package.name, 'GeoCartoBridge.esriAddinX')
        self.assertTrue(zipfile.is_zipfile(package))
        with zipfile.ZipFile(package) as archive:
            self.assertIsNone(archive.testzip())
            names = [entry.filename.replace('\\', '/') for entry in archive.infolist()]
        self.assertEqual(sorted(names), ['Config.daml', 'Install/GeoCartoBridge.dll'])
        self.assertFalse([name for name in names if name.startswith('ArcGIS.') or '/ArcGIS.' in name])

    def test_packaged_assembly_contains_the_new_types(self):
        with zipfile.ZipFile(self.summary['addinx']) as archive:
            assembly = archive.read('Install/GeoCartoBridge.dll')
        for type_name in (b'BridgeTelemetry', b'BridgeConsoleWindow', b'AcademicLayoutBuilder'):
            self.assertIn(type_name, assembly, type_name.decode())

    def test_packaged_daml_and_assembly(self):
        with zipfile.ZipFile(self.summary['addinx']) as archive:
            daml = ET.fromstring(archive.read('Config.daml'))
            assembly = archive.read('Install/GeoCartoBridge.dll')
        self.assertEqual(daml.get('defaultAssembly'), 'GeoCartoBridge.dll')
        self.assertEqual(daml.find(DAML_NAMESPACE + 'AddInInfo').get('desktopVersion'), self.summary['desktop_version'])
        self.assertEqual(daml.find(DAML_NAMESPACE + 'AddInInfo').get('version'), '0.8.0')
        # only desktopVersion is rewritten when packaging: the registration hierarchy is preserved
        module = daml.find(DAML_NAMESPACE + 'modules/' + DAML_NAMESPACE + 'insertModule')
        self.assertEqual(module.get('autoLoad'), 'true')
        self.assertEqual(module.get('className'), 'GeoCartoModule')
        self.assertEqual(module.find(DAML_NAMESPACE + 'controls/' + DAML_NAMESPACE + 'button').get('id'),
                         'GeoCartoBridge_StatusButton')
        self.assertEqual(assembly[:2], b'MZ')                                 # a PE file
        self.assertGreater(len(assembly), 10_000)
        self.assertIn(b'GeoCartoBridge', assembly)                             # assembly / namespace name
        self.assertTrue(Path(self.summary['target']).read_bytes() == assembly)

    def test_build_outputs_stay_outside_the_source_tree(self):
        after = {name: ADDIN.joinpath(name).exists() for name in ('bin', 'obj', 'dist')}
        self.assertEqual(after, self.before)
        self.assertFalse([path for path in ADDIN.rglob('*') if path.suffix in ('.dll', '.pdb', '.esriAddinX')
                          and not {'bin', 'obj', 'dist'} & set(path.parts)])

    def test_real_server_answers_the_python_client(self):
        state = self.tmp / 'state'
        with SelfCheckHost(self.summary['selfcheck'], state) as host:
            client = pb.ProHttpBridgeClient(port=host.port, timeout=20)
            health = client.health()
            self.assertEqual(health, {'status': 'ok', 'api_version': '1.0', 'pro_version': 'selfcheck-host',
                                      'addin_version': '0.8.0', 'project_open': False})
            status_data = client.status()
            self.assertEqual({key: status_data[key] for key in ('project_open', 'project_path', 'maps',
                                                                'layouts', 'active_view')},
                             {'project_open': False, 'project_path': None, 'maps': [], 'layouts': [],
                              'active_view': None})
            self.assertEqual(sorted(status_data), ['active_view', 'agent_connected', 'agent_name',
                                                   'current_activity', 'last_agent_seen', 'layouts', 'maps',
                                                   'project_open', 'project_path', 'recent_logs',
                                                   'requests_failed', 'requests_total'])
            self.assertGreaterEqual(status_data['requests_total'], 1)      # /health was counted
            self.assertIsInstance(status_data['recent_logs'], list)
            self.assertTrue(status_data['agent_connected'])                # a client just talked to it
            self.assertEqual(status_data['agent_name'], client.agent_name) # T14 sends X-Agent-Name by default
            self.assertIsNotNone(status_data['last_agent_seen'])
            self.assertIsNone(status_data['current_activity'])
            with self.assertRaises(pb.NoOpenProjectError):
                client.save_project()
            with self.assertRaises(pb.NoOpenProjectError):
                client.ensure_project()
            self.assertEqual(client.ensure_project(create_if_missing=True),
                             {'project_open': True, 'project_path': 'selfcheck_untitled.aprx',
                              'opened': True, 'created': True, 'switched': False})
            self.assertEqual(client.create_map('Demo'),
                             {'map': 'Demo', 'created': True, 'clear_default_basemaps': True,
                              'basemap': 'none', 'basemap_layer': None, 'warnings': [],
                              'maps': ['Demo']})
            # T25: an optional academic basemap is echoed without breaking the map envelope
            status, envelope = raw_request(host.port, 'POST', '/map/create',
                                           {'name': 'BasemapDemo', 'basemap': 'world_hillshade_light'})
            assert_envelope(self, envelope, True)
            self.assertEqual((envelope['data']['basemap'], envelope['data']['basemap_layer'],
                              envelope['data']['warnings']),
                             ('world_hillshade_light', 'World Hillshade', []))
            status, envelope = raw_request(host.port, 'POST', '/map/create',
                                           {'name': 'BadBasemap', 'basemap': 'openstreetmap'})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            with self.assertRaises(pb.BridgeCommandError) as caught:
                client.add_layer('Missing', 'C:/data/a.shp')
            self.assertEqual((caught.exception.code, caught.exception.http_status), ('MAP_NOT_FOUND', 404))
            added = client.add_layer('Demo', 'C:/data/a.shp', 'X', False)
            self.assertEqual(sorted(added), ['data_path', 'layer', 'layers', 'map', 'visible'])
            self.assertEqual((added['layer'], added['visible']), ('X', False))
            self.assertEqual(client.create_layout('Layout'), {'layout': 'Layout', 'width_mm': 420.0, 'height_mm': 297.0,
                                                              'open_view': True, 'template_pagx': None, 'created': True,
                                                              'layouts': ['Layout']})
            with self.assertRaises(pb.BridgeCommandError) as caught:
                client.export_layout('Missing', str(self.tmp / 'x.png'))
            self.assertEqual((caught.exception.code, caught.exception.http_status), ('LAYOUT_NOT_FOUND', 404))
            exported = client.export_layout('Layout', str(self.tmp / 'x.png'), 300)
            self.assertEqual(sorted(exported), ['bytes', 'dpi', 'exported', 'layout', 'output_path'])
            self.assertTrue(exported['exported'] and exported['bytes'] > 0)
            with self.assertRaises(pb.BridgeCommandError) as caught:
                client.run_arcpy_step('format_drive', {})
            self.assertEqual((caught.exception.code, caught.exception.http_status), ('UNSUPPORTED_ACTION', 400))
            result = client.run_arcpy_step('clip', {'in_features': 'a'})
            self.assertEqual(sorted(result), ['action', 'params', 'result'])
            self.assertEqual(client.save_project(), {'saved': True, 'project_path': 'selfcheck_untitled.aprx'})
            status, envelope = raw_request(host.port, 'GET', '/nope')
            assert_envelope(self, envelope, False)
            self.assertEqual((status, envelope['error']['code']), (404, 'NOT_FOUND'))
            status, envelope = raw_request(host.port, 'GET', '/project/save')
            self.assertEqual((status, envelope['error']['code']), (405, 'METHOD_NOT_ALLOWED'))
            status, envelope = raw_request(host.port, 'POST', '/status', {})
            self.assertEqual((status, envelope['error']['code']), (405, 'METHOD_NOT_ALLOWED'))
            status, envelope = raw_request(host.port, 'POST', '/arcpy/run', raw_body=b'{not json')
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_JSON'))
            status, envelope = raw_request(host.port, 'POST', '/map/create', {'name': '   '})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layout/export',
                                           {'layout_name': 'Layout', 'output_path': 'x.png', 'dpi': 0})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/arcpy/run', {'action': 'clip', 'params': []})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            # ---- endpoint 10: /layer/style -------------------------------------------------
            style_request = {'map_name': 'Demo', 'layer_name': 'X', 'style_kind': 'raster_classify',
                             'breaks': [0, 10, 100, 1000], 'colors': [[0, 0, 0], [90, 120, 150], [255, 255, 255]],
                             'labels': ['< 10', '10-100', '>= 1000'], 'transparency': 15, 'resampling': 'bilinear'}
            status, envelope = raw_request(host.port, 'POST', '/layer/style', style_request)
            assert_envelope(self, envelope, True)
            self.assertEqual(envelope['data'], {'map': 'Demo', 'layer': 'X', 'style_kind': 'raster_classify',
                                                'classes': 3, 'styled': True})
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           dict(style_request, style_kind='raster_stretch',
                                                colors=[[0, 0, 0], [255, 255, 255]],
                                                legend_heading='高程 (m)'))
            self.assertEqual((status, envelope['data']['style_kind'], envelope['data']['classes']),
                             (200, 'raster_stretch', 1))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           dict(style_request, map_name='Missing'))
            self.assertEqual((status, envelope['error']['code']), (404, 'MAP_NOT_FOUND'))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           dict(style_request, layer_name='Missing'))
            self.assertEqual((status, envelope['error']['code']), (404, 'LAYER_NOT_FOUND'))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           dict(style_request, style_kind='raster_unknown'))
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           dict(style_request, breaks=[10, 5]))
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           dict(style_request, colors=[[1, 2, 3]]))
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           {'map_name': 'Demo', 'layer_name': 'X', 'style_kind': 'raster_unique',
                                            'unique_values': [[10, 'Tree cover', [0, 100, 0]],
                                                              [20, 'Shrubland', [255, 187, 34]]]})
            self.assertEqual((status, envelope['data']['classes'], envelope['data']['styled']), (200, 2, True))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           {'map_name': 'Demo', 'layer_name': 'X',
                                            'style_kind': 'polygon_outline'})
            self.assertEqual((status, envelope['data']['classes'], envelope['data']['style_kind']),
                             (200, 1, 'polygon_outline'))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           {'layer_name': 'X', 'style_kind': 'polygon_outline'})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))

            # ---- endpoint 11: /layout/assemble_academic -------------------------------------
            assemble = {'layout_name': 'Layout', 'map_name': 'Demo', 'title': '庆阳盆地高程图',
                        'source_note': '数据来源：Copernicus DEM', 'crs_note': '坐标系：WKID 102012',
                        'placements': {'legend': {'rect': [320.2, 28.8, 68.0, 72.0]},
                                       'scalebar': {'rect': [31.8, 28.8, 72.0, 16.0]},
                                       'north_arrow': {'rect': [31.8, 237.2, 12.0, 22.0]}},
                        'locator_map_name': 'Locator', 'double_neatline': True, 'graticule': True,
                        'open_view': True,
                        'legend_exclude_layers': ['辅助层'], 'legend_columns': 2,
                        'locator_extent': [73, 17, 136, 54],
                        'locator_background_rgb': [222, 236, 247]}
            status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic', assemble)
            assert_envelope(self, envelope, True)
            data = envelope['data']
            self.assertEqual(sorted(data), ['assembled', 'cleared_elements', 'elements_created', 'layout',
                                            'map', 'map_frame', 'warnings'])
            self.assertEqual((data['layout'], data['map'], data['assembled']), ('Layout', 'Demo', True))
            self.assertEqual(data['cleared_elements'], 0, 'a fresh layout has nothing to clear')
            self.assertIn('map_frame', data['elements_created'])
            self.assertIn('title', data['elements_created'])
            self.assertIn('legend', data['elements_created'])
            self.assertTrue(any('locator_map' in warning for warning in data['warnings']))
            # re-assembling replaces the previous run instead of stacking a ghost legend on top
            status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic', assemble)
            self.assertEqual(envelope['data']['cleared_elements'], len(data['elements_created']))
            status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic',
                                           dict(assemble, clear_existing=False))
            self.assertEqual(envelope['data']['cleared_elements'], 0, 'clear_existing=false keeps elements')
            self.assertEqual(envelope['data']['elements_created'], data['elements_created'])

            status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic',
                                           dict(assemble, layout_name='Missing'))
            self.assertEqual((status, envelope['error']['code']), (404, 'LAYOUT_NOT_FOUND'))
            status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic',
                                           dict(assemble, map_name='Missing'))
            self.assertEqual((status, envelope['error']['code']), (404, 'MAP_NOT_FOUND'))
            status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic',
                                           dict(assemble, title='   '))
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic',
                                           dict(assemble, frame_rect=[0, 0, 0, 10]))
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            for bad in ({'legend_columns': 0}, {'legend_exclude_layers': [7]},
                        {'locator_extent': [10, 20]}, {'locator_background_rgb': [300, 0, 0]}):
                status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic',
                                               dict(assemble, **bad))
                self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))

            # ---- endpoint 12: /layout/tweak_element -------------------------------------------
            status, envelope = raw_request(host.port, 'POST', '/layout/tweak_element',
                                           {'layout_name': 'Layout', 'element_name': 'title',
                                            'dx_mm': 4.0, 'dy_mm': -2.0, 'text': '热修标题',
                                            'visible': False})
            assert_envelope(self, envelope, True)
            tweaked = envelope['data']
            self.assertEqual(sorted(tweaked), ['element', 'height_mm', 'layout', 'text', 'tweaked',
                                               'visible', 'width_mm', 'x_mm', 'y_mm'])
            self.assertEqual((tweaked['layout'], tweaked['element'], tweaked['text'], tweaked['visible']),
                             ('Layout', 'title', '热修标题', False))
            status, envelope = raw_request(host.port, 'POST', '/layout/tweak_element',
                                           {'layout_name': 'Layout', 'element_name': 'legend', 'dx_mm': 3.0})
            assert_envelope(self, envelope, True)
            self.assertAlmostEqual(envelope['data']['x_mm'], 323.2)     # 320.2 placement + 3 mm
            status, envelope = raw_request(host.port, 'POST', '/layout/tweak_element',
                                           {'layout_name': 'Layout', 'element_name': 'missing', 'dx_mm': 1.0})
            self.assertEqual((status, envelope['error']['code']), (404, 'ELEMENT_NOT_FOUND'))
            status, envelope = raw_request(host.port, 'POST', '/layout/tweak_element',
                                           {'layout_name': 'Layout', 'element_name': 'title'})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layout/tweak_element',
                                           {'layout_name': 'Missing', 'element_name': 'title', 'dx_mm': 1.0})
            self.assertEqual((status, envelope['error']['code']), (404, 'LAYOUT_NOT_FOUND'))

            # ---- T27: inspect / deep in-place style / batch tweak -----------------------------
            status, envelope = raw_request(host.port, 'POST', '/layout/inspect', {'layout_name': 'Layout'})
            assert_envelope(self, envelope, True)
            inspected = envelope['data']
            self.assertEqual(sorted(inspected), ['element_count', 'elements', 'layout',
                                                 'page_height_mm', 'page_width_mm'])
            self.assertEqual((inspected['layout'], inspected['page_width_mm'], inspected['page_height_mm']),
                             ('Layout', 420.0, 297.0))
            kinds = {element['kind'] for element in inspected['elements']}
            self.assertTrue({'text', 'legend', 'scalebar', 'north_arrow', 'map_frame'} <= kinds)
            for element in inspected['elements']:
                self.assertTrue({'kind', 'name', 'rect', 'visible'} <= set(element))
            status, envelope = raw_request(host.port, 'POST', '/layout/tweak_element',
                                           {'layout_name': 'Layout', 'element_name': 'title',
                                            'font_name': 'SimHei', 'font_size_pt': 18.5,
                                            'bold': True, 'italic': True, 'color_rgb': [10, 20, 30]})
            assert_envelope(self, envelope, True)
            status, envelope = raw_request(host.port, 'POST', '/layout/inspect', {'layout_name': 'Layout'})
            title = next(element for element in envelope['data']['elements'] if element['name'] == 'title')
            self.assertEqual((title['font_size_pt'], title['bold'], title['italic']), (18.5, True, True))
            status, envelope = raw_request(host.port, 'POST', '/layout/batch_tweak',
                                           {'layout_name': 'Layout', 'edits': [
                                               {'match_kind': 'text', 'match_suffix': '_note',
                                                'font_size_pt': 8.0},
                                               {'element_name': 'legend', 'legend_columns': 2,
                                                'legend_item_pt': 7.5}]})
            assert_envelope(self, envelope, True)
            batch = envelope['data']
            self.assertEqual((batch['layout'], batch['tweaked_count']), ('Layout', 3))
            self.assertEqual(len(batch['results']), 3)
            self.assertEqual(batch['warnings'], [])
            self.assertIn('legend', {item['element'] for item in batch['results']})
            for bad in ({'edits': []},
                        {'edits': [{'font_size_pt': 9}]},
                        {'edits': [{'match_kind': 'text', 'element_name': 'title', 'font_size_pt': 9}]},
                        {'edits': [{'match_kind': 'cloud', 'font_size_pt': 9}]}):
                status, envelope = raw_request(host.port, 'POST', '/layout/batch_tweak',
                                               dict({'layout_name': 'Layout'}, **bad))
                self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))

            # ---- T22 style kinds: raster_stretch / polygon_hatch / markers / line labels -------
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           {'map_name': 'Demo', 'layer_name': 'X',
                                            'style_kind': 'raster_stretch',
                                            'colors': [[0, 0, 0], [128, 128, 128], [255, 255, 255]],
                                            'min_value': 0, 'max_value': 6129,
                                            'label_low': 'Low', 'label_high': 'High',
                                            'blend_mode': 'multiply'})
            self.assertEqual((status, envelope['data']['style_kind'], envelope['data']['classes']),
                             (200, 'raster_stretch', 1))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           {'map_name': 'Demo', 'layer_name': 'X',
                                            'style_kind': 'raster_stretch', 'colors': [[0, 0, 0]]})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           {'map_name': 'Demo', 'layer_name': 'X',
                                            'style_kind': 'polygon_hatch',
                                            'hatch_rgb': [90, 90, 90], 'hatch_angle_deg': 30,
                                            'fill_rgb': [255, 0, 0], 'fill_alpha': 25})
            self.assertEqual((status, envelope['data']['style_kind']), (200, 'polygon_hatch'))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           {'map_name': 'Demo', 'layer_name': 'X',
                                            'style_kind': 'point_symbol',
                                            'marker_style': 'double_circle', 'size_pt': 8})
            self.assertEqual((status, envelope['data']['styled']), (200, True))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           {'map_name': 'Demo', 'layer_name': 'X',
                                            'style_kind': 'line_symbol', 'outline_rgb': [30, 80, 160],
                                            'label_field': 'NAME', 'label_color_rgb': [20, 40, 90]})
            self.assertEqual((status, envelope['data']['styled']), (200, True))
            status, envelope = raw_request(host.port, 'POST', '/layer/style',
                                           {'map_name': 'Demo', 'layer_name': 'X',
                                            'style_kind': 'point_symbol', 'marker_style': 'hexagram'})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))

            # ---- endpoint 13: /layout/add_picture ----------------------------------------------
            image = self.tmp / 'profile.png'
            image.write_bytes(b'\x89PNG\r\n\x1a\nmock')
            status, envelope = raw_request(host.port, 'POST', '/layout/add_picture',
                                           {'layout_name': 'Layout', 'image_path': str(image),
                                            'rect': [10.0, 10.0, 100.0, 40.0],
                                            'name': 'profile_AA', 'border_rgb': [80, 80, 80]})
            assert_envelope(self, envelope, True)
            picture = envelope['data']
            self.assertEqual(sorted(picture), ['card', 'created', 'element', 'image_path',
                                               'layout', 'rect'])
            self.assertEqual((picture['element'], picture['card']), ('profile_AA', True))
            status, envelope = raw_request(host.port, 'POST', '/layout/add_picture',
                                           {'layout_name': 'Layout', 'image_path': str(image),
                                            'rect': [0, 0, 0, 10]})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layout/add_picture',
                                           {'layout_name': 'Layout', 'image_path': 'missing.png',
                                            'rect': [0, 0, 10, 10]})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layout/add_picture',
                                           {'layout_name': 'Missing', 'image_path': str(image),
                                            'rect': [0, 0, 10, 10]})
            self.assertEqual((status, envelope['error']['code']), (404, 'LAYOUT_NOT_FOUND'))

            # ---- telemetry seen through GET /status -----------------------------------------
            final = client.status()
            self.assertGreaterEqual(final['requests_total'], 20)
            self.assertGreaterEqual(final['requests_failed'], 3)
            self.assertLessEqual(len(final['recent_logs']), 20)
            newest = final['recent_logs'][0]
            self.assertEqual(sorted(newest), ['agent_name', 'diagnostic', 'elapsed_ms', 'error_code', 'method',
                                              'ok', 'path', 'status', 'step_desc', 'summary', 'timestamp'])
            # the record of this very /status call is written after the envelope is built
            self.assertEqual((newest['method'], newest['path']), ('POST', '/layout/add_picture'))
            self.assertGreaterEqual(len(final['recent_logs']), 1)
            self.assertTrue(all(item['path'].startswith('/') for item in final['recent_logs']))
            log_text = (state / 'bridge.log').read_text(encoding='utf-8')
            self.assertIn('REQUEST GET /status', log_text)
            self.assertIn('REQUEST POST /layer/style', log_text)
            self.assertIn('LAYER_NOT_FOUND', log_text)

            session = json.loads((state / 'session.json').read_text(encoding='utf-8'))
            self.assertEqual(sorted(session), ['api_version', 'pid', 'port', 'started_at'])
            self.assertEqual(session['port'], host.port)
            self.assertEqual(session['pid'], host.process.pid)

            # ---- explicit project switching (v0.5.0-p1) --------------------------------------
            status, envelope = raw_request(host.port, 'POST', '/project/ensure',
                                           {'aprx_path': 'selfcheck_switched.aprx',
                                            'switch_project': True})
            assert_envelope(self, envelope, True)
            self.assertEqual((envelope['data']['switched'], envelope['data']['project_path']),
                             (True, 'selfcheck_switched.aprx'))
            status, envelope = raw_request(host.port, 'POST', '/project/ensure',
                                           {'aprx_path': 'selfcheck_switched.aprx',
                                            'switch_project': True})
            self.assertFalse(envelope['data']['switched'], 'the same project is never reopened')
            status, envelope = raw_request(host.port, 'POST', '/project/ensure',
                                           {'switch_project': True})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
        self.assertFalse((state / 'session.json').exists(), 'the session file is removed when the bridge stops')

    def test_agent_identity_step_telemetry_and_diagnostics(self):
        state = self.tmp / 'state-agent'
        with SelfCheckHost(self.summary['selfcheck'], state) as host:
            agent = urllib.parse.quote('Antigravity 中枢', safe='')
            step = urllib.parse.quote('[1/8] 正在打开工程', safe='')
            headers = {'X-Agent-Name': agent, 'X-Agent-Version': '1.2.3', 'X-Step-Desc': step}
            status, envelope = raw_request(host.port, 'POST', '/project/ensure',
                                           {'create_if_missing': True}, headers)
            assert_envelope(self, envelope, True)
            status_data = raw_request(host.port, 'GET', '/status')[1]['data']
            self.assertTrue(status_data['agent_connected'])
            self.assertEqual(status_data['agent_name'], 'Antigravity 中枢')
            self.assertIsNotNone(status_data['last_agent_seen'])
            self.assertIsNone(status_data['current_activity'])            # idle once the request finished
            newest = status_data['recent_logs'][0]
            self.assertEqual((newest['path'], newest['agent_name'], newest['step_desc']),
                             ('/project/ensure', 'Antigravity 中枢', '[1/8] 正在打开工程'))
            self.assertIsNone(newest['diagnostic'])

            status, envelope = raw_request(host.port, 'POST', '/map/add_layer',
                                           {'map_name': 'Nope', 'data_path': 'C:/data/a.shp'},
                                           {'X-Agent-Name': agent})
            self.assertEqual((status, envelope['error']['code']), (404, 'MAP_NOT_FOUND'))
            status_data = raw_request(host.port, 'GET', '/status')[1]['data']
            failed = [record for record in status_data['recent_logs']
                      if record['path'] == '/map/add_layer'][0]
            self.assertEqual(failed['step_desc'], '向地图添加数据图层')   # built-in Chinese default
            self.assertEqual(failed['agent_name'], 'Antigravity 中枢')
            self.assertIn('地图', failed['diagnostic'])
            self.assertIn('排查', failed['diagnostic'])

            # a malformed percent escape must never crash the request
            status, envelope = raw_request(host.port, 'GET', '/health',
                                           headers={'X-Agent-Name': 'bad%zz', 'X-Step-Desc': '%%%'})
            self.assertEqual(status, 200)
            self.assertTrue(envelope['ok'])

    def test_layout_template_engine_and_template_style(self):
        state = self.tmp / 'state-template'
        template = self.tmp / 'academic.pagx'
        with SelfCheckHost(self.summary['selfcheck'], state) as host:
            raw_request(host.port, 'POST', '/project/ensure', {'create_if_missing': True})
            raw_request(host.port, 'POST', '/map/create', {'name': 'Demo'})
            status, envelope = raw_request(host.port, 'POST', '/layout/create', {'name': 'Tpl', 'open_view': False})
            self.assertEqual(status, 200)
            status, envelope = raw_request(host.port, 'POST', '/layout/save_template',
                                           {'layout_name': 'Tpl', 'output_path': str(template)})
            assert_envelope(self, envelope, True)
            data = envelope['data']
            self.assertEqual(sorted(data), ['bytes', 'layout', 'output_path', 'saved'])
            self.assertEqual((data['layout'], data['saved']), ('Tpl', True))
            self.assertGreater(data['bytes'], 0)
            self.assertTrue(template.is_file())
            self.assertEqual(data['bytes'], template.stat().st_size)

            status, envelope = raw_request(host.port, 'POST', '/layout/save_template',
                                           {'layout_name': 'Missing', 'output_path': str(self.tmp / 'x.pagx')})
            self.assertEqual((status, envelope['error']['code']), (404, 'LAYOUT_NOT_FOUND'))

            status, envelope = raw_request(host.port, 'POST', '/layout/save_template',
                                           {'layout_name': 'Tpl', 'output_path': '   '})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))

            # template_pagx: a missing file is a 400, an existing one imports the layout
            status, envelope = raw_request(host.port, 'POST', '/layout/create',
                                           {'name': 'FromMissing', 'template_pagx': str(self.tmp / 'nope.pagx')})
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layout/create',
                                           {'name': 'FromTpl', 'template_pagx': str(template),
                                            'open_view': False})
            assert_envelope(self, envelope, True)
            self.assertEqual(envelope['data']['layout'], 'FromTpl')

            # template_style reaches the assembly path; a bad value is rejected before Pro is touched
            assemble = {'layout_name': 'FromTpl', 'map_name': 'Demo', 'title': '庆阳盆地高程图',
                        'source_note': '数据来源：Copernicus DEM', 'crs_note': '坐标系：WKID 102012',
                        'placements': {'legend': {'rect': [320.2, 28.8, 68.0, 72.0]},
                                       'scalebar': {'rect': [31.8, 28.8, 72.0, 16.0]},
                                       'north_arrow': {'rect': [31.8, 237.2, 12.0, 22.0]}},
                        'template_style': {'scalebar_unit': 'meters', 'scalebar_divisions': 5,
                                           'scalebar_subdivisions': 1, 'legend_show_layer_name': True,
                                           'legend_show_heading': False, 'legend_title_pt': 12.0,
                                           'legend_item_pt': 8.5, 'graticule_style': 'ticks_only',
                                           'note_offset_mm': 10.0, 'title_pt': 20.0,
                                           'title_offset_mm': 13.0, 'neatline_outer_pt': 1.4,
                                           'neatline_inner_pt': 0.4, 'neatline_gap_mm': 2.0}}
            status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic', assemble)
            assert_envelope(self, envelope, True)
            self.assertTrue(envelope['data']['assembled'])
            status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic',
                                           dict(assemble, template_style={'graticule_style': 'curvy'}))
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status, envelope = raw_request(host.port, 'POST', '/layout/assemble_academic',
                                           dict(assemble, template_style={'scalebar_divisions': 0}))
            self.assertEqual((status, envelope['error']['code']), (400, 'INVALID_REQUEST'))
            status_data = raw_request(host.port, 'GET', '/status')[1]['data']
            assembled = [record for record in status_data['recent_logs']
                         if record['path'] == '/layout/assemble_academic'][-1]
            self.assertEqual(assembled['step_desc'], '装配学术版面（图廓/经纬网/图例/比例尺）')

        # without a project the new endpoint answers 409 like the others
        with SelfCheckHost(self.summary['selfcheck'], self.tmp / 'state-template-closed') as host:
            status, envelope = raw_request(host.port, 'POST', '/layout/save_template',
                                           {'layout_name': 'Tpl', 'output_path': str(self.tmp / 'y.pagx')})
            self.assertEqual((status, envelope['error']['code']), (409, 'NO_OPEN_PROJECT'))

    def test_token_is_enforced_with_a_constant_time_compare(self):
        state = self.tmp / 'state-token'
        with SelfCheckHost(self.summary['selfcheck'], state, token='s3cret-token') as host:
            without = pb.ProHttpBridgeClient(port=host.port, timeout=20)
            with self.assertRaises(pb.BridgeAuthError) as caught:
                without.health()
            self.assertEqual((caught.exception.code, caught.exception.http_status), ('AUTH_FAILED', 401))
            status, envelope = raw_request(host.port, 'GET', '/health', headers={'X-Bridge-Token': 's3cret-tokenx'})
            assert_envelope(self, envelope, False)
            self.assertEqual((status, envelope['error']['code']), (401, 'AUTH_FAILED'))
            status, envelope = raw_request(host.port, 'POST', '/map/create', {'name': 'x'}, {'X-Bridge-Token': 'nope'})
            self.assertEqual(status, 401)
            with_token = pb.ProHttpBridgeClient(port=host.port, token='s3cret-token', timeout=20)
            self.assertEqual(with_token.health()['status'], 'ok')
            self.assertEqual(with_token.ensure_project('C:/projects/token.aprx')['opened'], True)
            self.assertEqual(with_token.create_map('Demo')['map'], 'Demo')
            for name in ('session.json', 'bridge.log'):
                self.assertNotIn('s3cret-token', (state / name).read_text(encoding='utf-8'), name)
            # a request carrying the token still logs no secret, only the redacted summary
            status, envelope = raw_request(host.port, 'GET', '/status',
                                           headers={'X-Bridge-Token': 's3cret-token'})
            self.assertEqual(status, 200)
            self.assertEqual(envelope['data']['requests_failed'], 3)     # the three 401s above
            self.assertNotIn('s3cret-token', (state / 'bridge.log').read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
