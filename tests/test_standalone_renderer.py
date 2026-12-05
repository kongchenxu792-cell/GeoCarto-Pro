"""Tests for the standalone academic renderer (T09).

Layers:
- static audit (AST): no import of the previous plug-in, only the standard library and NumPy at module
  top level, ``arcpy`` / ``osgeo`` imported lazily, sibling imports restricted to the T01-T06 modules;
- import modes: package import from the repository root and direct import from ``scripts/``;
- plans: Chinese continuous topic, all-English SCI topic, land-cover tables, cloud fetch injection,
  manual overrides, layout integration, determinism and JSON safety, every invalid request;
- live mode against the real T06 ``MockProBridgeServer`` over localhost HTTP, including the
  "zero requests when QA blocks" guarantee;
- headless mode with a fake ArcPy module (and a plain ``MagicMock``), including the CIM colorizer,
  the camera extent, the text elements and the failure paths.
"""

import ast
import builtins
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))

import cartography_presets as cp  # noqa: E402
import layout_optimizer as lo  # noqa: E402
import pro_http_bridge as pb  # noqa: E402
import standalone_renderer as sr  # noqa: E402
import template_presets as tp  # noqa: E402

try:
    from osgeo import gdal, osr

    HAS_GDAL = True
except ImportError:  # pragma: no cover - the ArcGIS Pro Python ships GDAL
    HAS_GDAL = False

FORBIDDEN_MODULES = ('builtin_layout', 'builtin_figure', 'visible_builtin', 'journal_figure', 'transport',
                     'chat_service', 'template_library', 'admin_catalog', 'cartography_style')
SIBLING_MODULES = ('classify_engine', 'cloud_data_engine', 'cartography_presets', 'map_qa_checker',
                   'layout_optimizer', 'pro_http_bridge', 'template_presets', 'water_context')
DISPLAY_KEYS = ('title', 'font', 'legend_title', 'source_note', 'crs_note')
CJK = re.compile('[\u4e00-\u9fff]')
POPULATION = [0, 1, 3, 5, 8, 12, 20, 35, 60, 90, 150, 300, 500, 900, 1500, 4000, 12000]
ELEVATION = [500, 620, 700, 900, 1100, 1300, 1500, 1500, 1600, 1800, 2100]
BBOX = [107.5, 35.6, 107.8, 35.9]


def dem_request(**overrides):
    """A Chinese continuous figure that passes every QA rule."""
    request = {'title': '庆阳盆地高程图', 'topic': 'dem_elevation', 'data_path': 'C:/data/dem.tif',
               'values': list(ELEVATION), 'sample_kind': 'wide'}
    request.update(overrides)
    return {key: value for key, value in request.items() if value is not None}


def display_text(plan):
    classification = plan['classification']
    texts = [str(plan[key]) for key in DISPLAY_KEYS] + [str(item) for item in classification['class_labels']]
    texts += [str(row[1]) for row in classification['unique_values'] or []]
    return '\n'.join(texts)


def all_names(tree):
    """Every module name imported anywhere in ``tree``."""
    names = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split('.')[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            names.add(node.module.split('.')[0])
    return names


def lazy_import_lines(tree, module_name):
    """Line numbers of every ``import module_name[.sub]`` / ``from module_name[.sub] import ...``."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(
                alias.name == module_name or alias.name.startswith(module_name + '.')
                for alias in node.names):
            found.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and (
                node.module == module_name or node.module.startswith(module_name + '.')):
            found.append(node.lineno)
    return found


def run_python(code, directory):
    """Run ``code`` with the interpreter of this test run from ``directory``."""
    environment = dict(os.environ, PYTHONDONTWRITEBYTECODE='1')
    completed = subprocess.run([sys.executable, '-c', code], cwd=directory, env=environment,
                               capture_output=True, text=True, timeout=180)
    return completed.returncode, completed.stdout, completed.stderr


# ==============================================================================================
# fakes
# ==============================================================================================
class FakeCimObject:
    def __init__(self, class_name):
        self.cim_class = class_name


class FakeExtent:
    def __init__(self, x_min, y_min, x_max, y_max, spatial_reference=None):
        self.bounds = (x_min, y_min, x_max, y_max)
        self.spatial_reference = spatial_reference


class FakeSpatialReference:
    def __init__(self, value):
        self.value = value


class FakeCamera:
    def __init__(self):
        self.extents = []

    def setExtent(self, extent):
        self.extents.append(extent)


class FakeElement:
    def __init__(self, name, text=''):
        self.element_type = 'TEXT_ELEMENT'
        self.name, self.text = name, text


class FakeMapFrame(FakeElement):
    def __init__(self, name, map_object=None):
        super().__init__(name)
        self.element_type = 'MAPFRAME_ELEMENT'
        self.map = map_object
        self.camera = FakeCamera()


class FakeLayout:
    def __init__(self, name, elements=None):
        self.name = name
        self.elements = list(elements or [])
        self.exports = []

    def listElements(self, element_type=None):
        return [element for element in self.elements
                if element_type is None or element.element_type == element_type]

    def exportToPNG(self, path, resolution=96):
        Path(path).write_bytes(b'PNG %d' % resolution)
        self.exports.append((path, resolution))


class FakeDefinition:
    def __init__(self):
        self.colorizer = None


class FakeLayer:
    def __init__(self, name, data_source='', raster=True, basemap=False):
        self.name, self.dataSource, self.isRasterLayer = name, data_source, raster
        self.isBasemapLayer = basemap
        self.definition = FakeDefinition()
        self.definitions = []

    def getDefinition(self, version):
        self.version = version
        return self.definition

    def setDefinition(self, definition):
        self.definition = definition
        self.definitions.append(definition)


class FakeMap:
    def __init__(self, name, layers=None):
        self.name = name
        self.layers = list(layers or [])

    def listLayers(self):
        return list(self.layers)

    def addLayer(self, layer):
        clone = copy.copy(layer)                # like ArcGIS Pro: the map owns its own instance,
        clone.definition = FakeDefinition()     # with its own layer definition
        self.layers.append(clone)

    def removeLayer(self, layer):
        self.layers.remove(layer)


class FakeProject:
    def __init__(self, path, maps=None, layouts=None):
        self.path = path
        self.maps, self.layouts = list(maps or []), list(layouts or [])
        self.saved = 0
        self.closed = 0
        self.fail_on_save = False

    def listMaps(self):
        return list(self.maps)

    def createMap(self, name, map_type='MAP'):
        map_object = FakeMap(name, [FakeLayer('Topographic', basemap=True)])   # Pro adds a default basemap
        self.maps.append(map_object)
        return map_object

    def listLayouts(self):
        return list(self.layouts)

    def createLayout(self, width, height, units='CENTIMETER', name=''):
        layout = FakeLayout(name)
        self.layouts.append(layout)
        return layout

    def save(self):
        if self.fail_on_save:
            raise RuntimeError('disk full')
        self.saved += 1

    def close(self):
        self.closed += 1


class FakeArcPy:
    """The pieces of ArcPy the headless mode uses, with a call log."""

    def __init__(self, project):
        self.project = project
        self.calls = []
        self.opened = []
        self.made = []
        self.mp = type('MP', (), {})()
        self.mp.ArcGISProject = self._arcgis_project
        self.cim = type('CIM', (), {})()
        self.cim.CreateCIMObjectFromClassName = self._cim
        self.management = type('Management', (), {})()
        self.management.MakeRasterLayer = lambda path, name: self._make('MakeRasterLayer', path, name, True)
        self.management.MakeFeatureLayer = lambda path, name: self._make('MakeFeatureLayer', path, name, False)
        self.Extent = FakeExtent
        self.SpatialReference = FakeSpatialReference

    def _arcgis_project(self, path):
        self.calls.append(('ArcGISProject', path))
        self.opened.append(path)
        return self.project

    def _cim(self, class_name, version):
        self.calls.append(('CreateCIMObjectFromClassName', class_name, version))
        return FakeCimObject(class_name)

    def _make(self, tool, path, name, raster):
        self.calls.append((tool, path, name))
        layer = FakeLayer(name, path, raster)
        self.made.append(layer)
        return type('Result', (), {'getOutput': lambda self, index: layer})()


def make_template(directory, name='template.aprx', content=b'template project'):
    """A fake template project file and the fake ArcPy that "opens" its copy."""
    path = Path(directory) / name
    path.write_bytes(content)
    return path


def rich_template(directory):
    """Template whose copy already holds the map (with the layer) and the layout with texts."""
    template = make_template(directory)
    layer = FakeLayer('dem', 'C:/data/dem.tif')
    map_object = FakeMap('GeoCartoMap', [layer])
    frame = FakeMapFrame('Map Frame', map_object)
    layout = FakeLayout('GeoCartoLayout', [FakeElement('Title', 'old title'), FakeElement('Source note', 'x'),
                                           FakeElement('CRS', 'y'), FakeElement('Legend title', 'z'),
                                           FakeElement('Subtitle', 'keep me'), frame])
    project = FakeProject('copy', [map_object], [layout])
    return template, FakeArcPy(project), project, layer, frame, layout


class RecordingClient:
    """Bridge client double: records every call, answers from ``responses`` (default: name echo)."""

    def __init__(self, **responses):
        self.calls = []
        self.responses = responses

    def _answer(self, name, *arguments, **keywords):
        self.calls.append((name, arguments, keywords))
        if name in self.responses:
            answer = self.responses[name]
            if isinstance(answer, BaseException):
                raise answer
            return answer(*arguments, **keywords) if callable(answer) else copy.deepcopy(answer)
        if name == 'ensure_project':
            return {'project_open': True, 'project_path': None, 'opened': False, 'created': False}
        if name == 'create_map':
            return {'map': arguments[0], 'created': True, 'clear_default_basemaps': arguments[1]}
        if name == 'add_layer':
            return {'map': arguments[0], 'layer': keywords.get('layer_name'), 'visible': True}
        if name == 'style_layer':
            return {'map': arguments[0], 'layer': arguments[1],
                    'style_kind': arguments[2], 'classes': 7, 'styled': True}
        if name == 'create_layout':
            return {'layout': arguments[0], 'width_mm': arguments[1], 'height_mm': arguments[2],
                    'open_view': arguments[3], 'created': True}
        if name == 'assemble_academic_layout':
            return {'layout': keywords.get('layout_name'), 'map': keywords.get('map_name'),
                    'map_frame': '%s Map Frame' % keywords.get('map_name'), 'elements_created': [],
                    'warnings': [], 'assembled': True}
        if name == 'export_layout':
            return {'layout': arguments[0], 'output_path': arguments[1], 'dpi': arguments[2], 'exported': True}
        return {'saved': True, 'project_path': None}

    def ensure_project(self, aprx_path=None, create_if_missing=False):
        return self._answer('ensure_project', aprx_path, create_if_missing)

    def create_map(self, name, clear_default_basemaps=True):
        return self._answer('create_map', name, clear_default_basemaps)

    def add_layer(self, map_name, data_path, layer_name=None, visible=True):
        return self._answer('add_layer', map_name, data_path, layer_name, visible)

    def style_layer(self, map_name, layer_name, style_kind, **keywords):
        return self._answer('style_layer', map_name, layer_name, style_kind, **keywords)

    def create_layout(self, name, width_mm=420.0, height_mm=297.0, open_view=True):
        return self._answer('create_layout', name, width_mm, height_mm, open_view)

    def assemble_academic_layout(self, layout_name, map_name, title, **keywords):
        return self._answer('assemble_academic_layout', layout_name, map_name, title, **keywords)

    def export_layout(self, layout_name, output_path, dpi=300):
        return self._answer('export_layout', layout_name, output_path, dpi)

    def save_project(self):
        return self._answer('save_project')


class RecordingProxy:
    """Forwards to a real client and counts the eight bridge calls made through it."""

    def __init__(self, target):
        self._target = target
        self.calls = []

    def __getattr__(self, name):
        attribute = getattr(self._target, name)
        if name in sr.LIVE_METHODS:
            def wrapper(*arguments, **keywords):
                self.calls.append(name)
                return attribute(*arguments, **keywords)
            return wrapper
        return attribute


class FakeCloudEngine:
    def __init__(self, result=None, error=None):
        self.calls = []
        self.error = error
        self.result = result or {
            'status': 'cloud_fetched', 'dataset_kind': 'dem', 'collection': 'cop-dem-glo-30',
            'path': 'C:/cache/dem_2021_30m_ab12.tif', 'cache_key': 'dem_2021_30m_ab12',
            'elapsed_ms': 12.5, 'size_bytes': 4096, 'tile_count': 1, 'source_urls': ['https://h/a.tif'],
            'warning': None, 'meta': {'bbox': list(BBOX), 'year': 2021},
        }

    def fetch(self, dataset_kind, bbox_wgs84, year=None, target_crs=None, resolution_m=None, **extra):
        self.calls.append((dataset_kind, bbox_wgs84, year, target_crs, resolution_m, extra))
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.result)


# ==============================================================================================
# static audit and import modes
# ==============================================================================================
class StaticAuditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.source = (ROOT / 'src' / 'geocarto_pro' / 'standalone_renderer.py').read_text(encoding='utf-8')
        cls.tree = ast.parse(cls.source)

    def test_never_imports_a_module_of_the_previous_plug_in(self):
        names = all_names(self.tree)
        self.assertTrue(set(FORBIDDEN_MODULES).isdisjoint(names), set(FORBIDDEN_MODULES) & names)
        # not even dynamically: no string constant names one of them
        for node in ast.walk(self.tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                for module in FORBIDDEN_MODULES:
                    self.assertNotIn(module, node.value)
        self.assertEqual(set(sr.SIBLING_MODULES), set(SIBLING_MODULES))

    def test_top_level_imports_are_standard_library_and_numpy_only(self):
        top_level = {node for node in self.tree.body if isinstance(node, (ast.Import, ast.ImportFrom))}
        names = set()
        for node in top_level:
            names |= all_names(ast.Module(body=[node], type_ignores=[]))
        self.assertLessEqual(names - {'numpy'}, set(sys.stdlib_module_names))

    def test_arcpy_and_gdal_are_imported_lazily_only(self):
        functions = [node for node in ast.walk(self.tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))]
        inside = {getattr(child, 'lineno', None) for function in functions for child in ast.walk(function)}
        for module in ('arcpy', 'osgeo'):
            lines = lazy_import_lines(self.tree, module)
            self.assertTrue(lines, '%s is imported somewhere' % module)
            self.assertTrue(set(lines) <= inside, '%s must only be imported inside functions' % module)
        self.assertNotIn('import arcpy\n', self.source.split('def ')[0])

    def test_only_the_six_sibling_modules_are_loaded_dynamically(self):
        requested = set()
        for node in ast.walk(self.tree):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id in ('_module', '_import_sibling') and node.args
                    and isinstance(node.args[0], ast.Constant)):
                requested.add(node.args[0].value)
        self.assertTrue(requested)
        self.assertLessEqual(requested, set(SIBLING_MODULES))

    def test_exception_hierarchy(self):
        self.assertTrue(issubclass(sr.RenderError, RuntimeError))
        self.assertTrue(issubclass(sr.RenderConfigError, sr.RenderError))
        self.assertTrue(issubclass(sr.RenderConfigError, ValueError))
        self.assertTrue(issubclass(sr.QABlockedError, sr.RenderError))
        report = sr._module('map_qa_checker').run_map_qa({})
        error = sr.QABlockedError(report)
        self.assertIs(error.qa_report, report)
        self.assertEqual(error.failed_rules, ['QA01_EXPORT_DPI', 'QA02_TITLE_PRESENT'])
        with self.assertRaises(sr.RenderConfigError):
            sr.QABlockedError({'passed': False})


class ImportModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix='standalone_renderer_')

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_package_import_from_the_repository_root(self):
        request = dem_request(title='t', topic=None, values=[1, 2, 3, 4, 5, 6, 7, 8])
        code = ('import sys; sys.path.insert(0, %r)\n'
                'from scripts import standalone_renderer as m\n'
                'plan = m.StandaloneAcademicRenderer().build_plan(%r)\n'
                'print(plan["qa_report"]["score"], m._module("layout_optimizer").__name__, '
                'm._module("map_qa_checker").__name__)' % (str(ROOT), request))
        code, stdout, stderr = run_python(code, self.tmp)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stdout.split(), [
            '100.0', 'geocarto_pro.layout_optimizer', 'geocarto_pro.map_qa_checker'])

    def test_direct_import_from_the_scripts_folder(self):
        request = dem_request(title='t', topic=None, values=[1, 2, 3, 4, 5, 6, 7, 8])
        code = ('import sys; sys.path.insert(0, %r)\n'
                'import standalone_renderer as m\n'
                'plan = m.StandaloneAcademicRenderer().build_plan(%r)\n'
                'print(plan["qa_report"]["score"], m._module("classify_engine").__name__)' % (
                    str(ROOT / 'scripts'), request))
        code, stdout, stderr = run_python(code, self.tmp)
        self.assertEqual(code, 0, stderr)
        self.assertEqual(stdout.split(), ['100.0', 'geocarto_pro.classify_engine'])


# ==============================================================================================
# plans
# ==============================================================================================
class PlanTests(unittest.TestCase):
    def setUp(self):
        self.renderer = sr.StandaloneAcademicRenderer()

    def test_plan_contract_keys(self):
        plan = self.renderer.build_plan(dem_request())
        for key in sr.PLAN_KEYS:
            self.assertIn(key, plan, key)
        self.assertEqual((plan['title'], plan['english'], plan['font']), ('庆阳盆地高程图', False, 'SimSun'))
        self.assertEqual(plan['page_mm'], [420.0, 297.0])
        self.assertEqual(plan['frame_rect'], list(lo.DEFAULT_FRAME_RECT))
        self.assertEqual((plan['export_dpi'], plan['data_source']), (300, 'local'))
        self.assertIsNone(plan['cloud_meta'])
        self.assertEqual(sorted(plan['live_steps'][0]), ['arguments', 'description', 'enabled', 'endpoint',
                                                        'method', 'name', 'step'])
        self.assertEqual([step['name'] for step in plan['live_steps']],
                         ['ensure_project', 'create_map', 'add_layer', 'style_layer',
                          'create_layout', 'assemble_academic_layout', 'export_layout',
                          'save_project'])

    def test_acta_template_applies_geometry_font_and_style(self):
        plan = self.renderer.build_plan(dem_request(template='地理学报'))
        self.assertEqual(plan['template'], 'acta_geographica')
        self.assertEqual(plan['page_mm'], [420.0, 297.0])
        self.assertEqual(plan['frame_rect'], [26.0, 24.0, 368.0, 238.0])
        self.assertFalse(plan['english'])
        self.assertEqual(plan['font'], 'SimSun')
        style = plan['template_style']
        self.assertEqual(len(style), 14)
        self.assertEqual(style['graticule_style'], 'grid')
        self.assertEqual(style['note_offset_mm'], 11.0)
        self.assertFalse(style['legend_show_layer_name'])
        self.assertFalse(style['legend_show_heading'])

    def test_template_defaults_yield_to_explicit_request_fields(self):
        plan = self.renderer.build_plan(dem_request(
            template='compact_report', page_mm=[420, 297], frame_rect=[25.8, 22.8, 368.4, 242.4],
            font='SimHei', template_style={'title_pt': 26, 'note_offset_mm': 14}))
        self.assertEqual(plan['page_mm'], [420.0, 297.0])
        self.assertEqual(plan['frame_rect'], [25.8, 22.8, 368.4, 242.4])
        self.assertEqual(plan['font'], 'SimHei')
        self.assertEqual(plan['template_style']['title_pt'], 26.0)
        self.assertEqual(plan['template_style']['note_offset_mm'], 14.0)
        self.assertEqual(plan['template_style']['graticule_style'], 'none')

    def test_sci_template_sets_english_and_times_new_roman(self):
        request = {'title': 'Elevation of the Loess Plateau', 'template': 'sci_journal',
                   'topic': 'dem_elevation', 'data_path': 'C:/data/dem.tif',
                   'values': list(ELEVATION), 'sample_kind': 'wide'}
        plan = self.renderer.build_plan(request)
        self.assertEqual((plan['template'], plan['english'], plan['font']),
                         ('sci_journal', True, 'Times New Roman'))
        self.assertEqual(plan['template_style']['graticule_style'], 'ticks_only')
        self.assertTrue(plan['qa_report']['passed'])

    def test_compact_report_uses_a4_page(self):
        plan = self.renderer.build_plan(dem_request(template='a4'))
        self.assertEqual(plan['template'], 'compact_report')
        self.assertEqual(plan['page_mm'], [297.0, 210.0])
        x, y, width, height = plan['frame_rect']
        self.assertLessEqual(x + width, 297.0)
        self.assertLessEqual(y + height, 210.0)
        self.assertGreaterEqual(plan['template_style']['title_pt'], 18.0)

    def test_template_errors_are_config_errors(self):
        with self.assertRaises(sr.RenderConfigError):
            self.renderer.build_plan(dem_request(template='unknown-template'))
        with self.assertRaises(sr.RenderConfigError):
            self.renderer.build_plan(dem_request(template='acta_geographica',
                                                 template_style={'unknown_key': 1}))
        with self.assertRaises(sr.RenderConfigError):
            self.renderer.build_plan(dem_request(template_pagx='   '))

    def test_chinese_continuous_topic_uses_t01_t04_and_t05(self):
        plan = self.renderer.build_plan(dem_request())
        classification = plan['classification']
        self.assertEqual((classification['kind'], classification['topic'], classification['classes']),
                         ('graduated', 'dem_elevation', 9))
        self.assertEqual(len(classification['breaks']), 10)
        self.assertEqual(len(classification['class_labels']), 9)
        self.assertEqual(classification['colors'], cp.sample_palette('terrain_dem', 9))
        self.assertEqual((plan['legend_title'], plan['font']), ('高程（m）', 'SimSun'))
        self.assertIn('Copernicus', plan['source_note'])
        self.assertIn('102012', plan['crs_note'])
        self.assertTrue(plan['qa_report']['passed'])
        self.assertEqual(plan['qa_report']['score'], 100.0)
        self.assertIn('# 学术制图规范 QA 报告', plan['qa_markdown'])
        self.assertEqual(plan['layout']['geometry_type'], 'wide')
        self.assertEqual(set(plan['layout']['placements']), set(lo.ELEMENTS))
        self.assertLessEqual(plan['layout']['metrics']['overlap_ratio'],
                             plan['layout']['metrics']['baseline_overlap_ratio'])
        self.assertEqual(plan['live_steps'][2]['arguments']['data_path'], 'C:/data/dem.tif')
        self.assertEqual(plan['live_steps'][2]['arguments']['layer_name'], 'dem')

    def test_english_sci_topic_has_no_cjk_display_text(self):
        request = {'title': 'Population density of the Loess Plateau, 2020', 'english': True,
                   'topic': 'population_density', 'data_path': 'C:/data/pop.tif', 'values': POPULATION,
                   'bbox_wgs84': BBOX}
        plan = self.renderer.build_plan(request)
        classification = plan['classification']
        self.assertIsNone(CJK.search(display_text(plan)), display_text(plan))
        self.assertTrue(plan['english'])
        self.assertEqual(plan['font'], 'Times New Roman')
        self.assertTrue(classification['method_used'].startswith('log'), classification['method_used'])
        self.assertEqual((classification['classes'], classification['category']), (7, 'sequential'))
        self.assertEqual(classification['colors'], cp.sample_palette('ylorrd', 7))
        self.assertEqual(plan['legend_title'], 'Population density (persons/km²)')
        self.assertTrue(plan['source_note'].startswith('Data source:'))
        statuses = {check['id']: check['status'] for check in plan['qa_report']['checks']}
        self.assertEqual(statuses['QA03_ENGLISH_NO_CJK'], 'pass')
        self.assertEqual(statuses['QA04_CHINESE_FONT_CONSISTENCY'], 'pass')
        self.assertTrue(plan['qa_report']['passed'])
        self.assertEqual(plan['layout']['extent_basis'], 'bbox_wgs84')
        west, south, east, north = plan['layout']['extent']['wgs84']
        # the padded viewport contains the bbox (T05 never pushes the study area out of the frame)
        self.assertTrue(west < BBOX[0] < BBOX[2] < east and south < BBOX[1] < BBOX[3] < north)

    def test_landcover_tables(self):
        plan = self.renderer.build_plan({'title': '土地利用', 'landcover_system': 'esa_worldcover',
                                         'data_path': 'C:/data/cover.tif'})
        classification = plan['classification']
        self.assertEqual((classification['kind'], classification['system']), ('unique_values', 'esa_worldcover'))
        self.assertEqual(classification['unique_values'], cp.get_landcover_table('esa_worldcover', english=False))
        self.assertIsNone(classification['breaks'])
        self.assertEqual((plan['legend_title'], plan['source_note']), ('土地利用类型', '数据来源：ESA WorldCover 10m'))
        self.assertEqual(plan['qa_report']['passed'], True)
        self.assertTrue(all(check['status'] == 'pass' for check in plan['qa_report']['checks']))
        english = self.renderer.build_plan({'title': 'Land cover', 'english': True, 'landcover_system': 'esri_lulc',
                                            'data_path': 'C:/data/cover.tif', 'map_name': 'M', 'layout_name': 'L'})
        self.assertEqual(english['classification']['unique_values'], cp.get_landcover_table('esri_lulc', english=True))
        self.assertIsNone(CJK.search(display_text(english)))
        self.assertEqual((english['map_name'], english['layout_name'], english['layer_name']), ('M', 'L', 'cover'))
        for alias in ('esa', 'ESA-WorldCover', 'clcd', 'cnlucc'):
            with self.subTest(alias=alias):
                self.assertEqual(self.renderer.build_plan({'title': 'c', 'landcover_system': alias,
                                                           'data_path': 'c.tif'})['qa_report']['passed'], True)

    def test_cloud_request_uses_the_injected_engine(self):
        engine = FakeCloudEngine()
        request = {'title': '高程', 'topic': 'dem_elevation', 'values': [1, 2, 3, 4, 5, 9],
                   'cloud_request': {'dataset_kind': 'dem', 'bbox_wgs84': BBOX, 'target_crs': 102012}}
        plan = sr.StandaloneAcademicRenderer(cloud_engine=engine).build_plan(request)
        self.assertEqual(engine.calls, [('dem', tuple(BBOX), None, 102012, None, {})])
        self.assertEqual((plan['data_source'], plan['data_path']), ('cloud', 'C:/cache/dem_2021_30m_ab12.tif'))
        self.assertEqual(plan['cloud_meta'], engine.result)
        self.assertEqual(plan['layer_name'], 'dem_2021_30m_ab12')
        self.assertIn('WKID 102012', plan['crs_note'])
        self.assertEqual(plan['layout']['extent_basis'], 'bbox_wgs84')
        self.assertTrue(plan['live_steps'][2]['arguments']['data_path'].endswith('.tif'))

    def test_cloud_engine_is_created_on_demand_and_reused(self):
        cloud = sr._module('cloud_data_engine')
        instance = FakeCloudEngine()
        with mock.patch.object(cloud, 'CloudDataEngine', return_value=instance) as factory:
            renderer = sr.StandaloneAcademicRenderer()
            first = renderer.build_plan({'title': 'h', 'topic': 'dem_elevation', 'values': [1, 2, 3, 4, 9, 20],
                                          'cloud_request': {'dataset_kind': 'dem', 'bbox_wgs84': BBOX,
                                                            'year': 2021, 'resolution_m': 30}})
            second = renderer.build_plan({'title': 'h', 'topic': 'dem_elevation', 'values': [1, 2, 3, 4, 9, 20],
                                           'cloud_request': {'dataset_kind': 'dem', 'bbox_wgs84': BBOX,
                                                             'year': 2021, 'resolution_m': 30}})
        self.assertEqual(factory.call_count, 1)
        self.assertEqual(Path(factory.call_args[0][0]).parent, Path(tempfile.gettempdir()))
        self.assertEqual(first, second)
        self.assertEqual(instance.calls[0][2:5], (2021, None, 30))

    def test_cloud_engine_failures(self):
        engine = FakeCloudEngine(error=RuntimeError('STAC unreachable'))
        request = {'title': 'h', 'topic': 'ndvi', 'values': [1, 2, 3, 4, 5, 9],
                   'cloud_request': {'dataset_kind': 'ndvi', 'bbox_wgs84': BBOX}}
        with self.assertRaisesRegex(sr.RenderError, 'STAC unreachable'):
            sr.StandaloneAcademicRenderer(cloud_engine=engine).build_plan(request)
        engine = FakeCloudEngine(error=ValueError('bad year'))
        with self.assertRaises(sr.RenderConfigError):
            sr.StandaloneAcademicRenderer(cloud_engine=engine).build_plan(request)
        engine = FakeCloudEngine(result={'path': ''})
        with self.assertRaisesRegex(sr.RenderError, 'no usable raster'):
            sr.StandaloneAcademicRenderer(cloud_engine=engine).build_plan(request)
        with self.assertRaises(sr.RenderConfigError):
            sr.StandaloneAcademicRenderer(cloud_engine=object()).build_plan(request)

    def test_manual_breaks_labels_and_colors_override(self):
        plan = self.renderer.build_plan(dem_request(values=None, breaks=[0, 100, 500, 1000],
                                                    class_labels=['low', 'mid', 'high'],
                                                    colors=[[1, 2, 3], [4, 5, 6], [7, 8, 9]]))
        classification = plan['classification']
        self.assertEqual(classification['breaks'], [0.0, 100.0, 500.0, 1000.0])
        self.assertEqual(classification['class_labels'], ['low', 'mid', 'high'])
        self.assertEqual(classification['colors'], [[1, 2, 3], [4, 5, 6], [7, 8, 9]])
        self.assertEqual((classification['method_used'], classification['breaks_source']), ('manual', 'manual_breaks'))
        self.assertEqual([item['upper_bound'] for item in classification['cim']['classes']], [100.0, 500.0, 1000.0])
        self.assertEqual(plan['qa_report']['passed'], True)
        with mock.patch.object(cp, 'sample_palette', side_effect=AssertionError('palette must not be sampled')):
            self.renderer.build_plan(dem_request(values=None, breaks=[0, 1, 2], colors=[[9, 9, 9], [1, 1, 1]]))
        # labels generated from the breaks, colours sampled by T04 to the class count
        generated = self.renderer.build_plan(dem_request(values=None, breaks=[0, 10, 50, 100], classes=4))
        self.assertEqual(generated['classification']['class_labels'], ['0–10', '10–50', '50–100'])
        self.assertEqual(generated['classification']['colors'], cp.sample_palette('terrain_dem', 3))

    def test_class_count_override_resamples_the_palette(self):
        plan = self.renderer.build_plan(dem_request(classes=5))
        self.assertEqual(plan['classification']['classes'], 5)
        self.assertEqual(plan['classification']['colors'], cp.sample_palette('terrain_dem', 5))
        with self.assertRaisesRegex(sr.RenderConfigError, 'class_labels must have 5'):
            self.renderer.build_plan(dem_request(classes=5, class_labels=['a', 'b']))
        with self.assertRaisesRegex(sr.RenderConfigError, 'colors must have 5'):
            self.renderer.build_plan(dem_request(classes=5, colors=[[1, 1, 1], [2, 2, 2]]))

    def test_diverging_topic_keeps_zero_as_a_break(self):
        plan = self.renderer.build_plan(dem_request(topic='gwr_coefficient', values=[-3, -1, 0.2, 2, 8, -0.5, 1, 4]))
        classification = plan['classification']
        self.assertEqual((classification['category'], classification['method_used']), ('diverging', 'zero_centered'))
        self.assertIn(0.0, classification['breaks'])
        self.assertEqual(classification['colors'], cp.sample_palette('rdbu', classification['classes']))
        self.assertEqual(plan['qa_report']['passed'], True)

    def test_layout_integration(self):
        for kind in lo.GEOMETRY_TYPES:
            with self.subTest(kind=kind):
                plan = self.renderer.build_plan(dem_request(sample_kind=kind))
                layout = plan['layout']
                self.assertEqual(layout['geometry_type'], kind)
                self.assertEqual(sorted(layout['qa_layout_meta']['elements']), sorted(lo.ELEMENTS))
                report = sr._module('map_qa_checker').run_map_qa(plan['qa_spec'], layout['qa_layout_meta'])
                self.assertEqual(report, plan['qa_report'])
        polygons = [[(0.0, 0.0), (300.0, 0.0), (300.0, 200.0), (0.0, 200.0)]]
        plan = self.renderer.build_plan(dem_request(sample_kind=None, polygons=polygons, legend_size=(50.0, 40.0)))
        self.assertEqual(plan['layout']['extent_basis'], 'polygons')
        self.assertEqual(plan['layout']['placements']['legend']['rect'][2:], [50.0, 40.0])
        self.assertNotIn('elapsed_ms', plan['layout']['metrics'])
        self.assertTrue(json.dumps(plan))
        self.assertIsInstance(plan['layout']['data_extent'], list)
        # a non-array geometry and a frame that does not fit are rejected
        with self.assertRaises(sr.RenderConfigError):
            self.renderer.build_plan(dem_request(sample_kind=None, polygons='bad'))
        with self.assertRaises(sr.RenderConfigError):
            self.renderer.build_plan(dem_request(sample_kind=None, polygons=[], bbox_wgs84=BBOX))

    def test_plan_is_deterministic_and_json_safe(self):
        request = dem_request()
        first = self.renderer.build_plan(request)
        second = self.renderer.build_plan(json.loads(json.dumps(request)))
        self.assertEqual(first, second)
        text = json.dumps(first, ensure_ascii=False)
        self.assertEqual(json.loads(text), first)
        self.assertNotIn('NaN', text)

    def test_notes_and_font_overrides(self):
        plan = self.renderer.build_plan(dem_request(legend_title='高程分级', source_note='来源：自测',
                                                     crs_note='坐标系：CGCS2000', font='SimHei'))
        self.assertEqual((plan['legend_title'], plan['source_note'], plan['crs_note'], plan['font']),
                         ('高程分级', '来源：自测', '坐标系：CGCS2000', 'SimHei'))
        self.assertEqual(plan['qa_report']['passed'], True)

    def test_live_steps_follow_the_request(self):
        plan = self.renderer.build_plan(dem_request(output_path='C:/out/a.png', open_view=False, save_project=False,
                                                     map_name='M', layout_name='L'))
        steps = {step['name']: step for step in plan['live_steps']}
        self.assertEqual([step['step'] for step in plan['live_steps']], list(range(1, 9)))
        self.assertEqual(steps['create_layout']['arguments'],
                         {'name': 'L', 'width_mm': 420.0, 'height_mm': 297.0,
                          'open_view': False, 'template_pagx': None})
        self.assertEqual(steps['export_layout']['arguments'],
                         {'layout_name': 'L', 'output_path': 'C:/out/a.png', 'dpi': 300})
        self.assertTrue(steps['export_layout']['enabled'])
        self.assertFalse(steps['save_project']['enabled'])
        self.assertEqual(steps['add_layer']['arguments']['map_name'], 'M')
        self.assertEqual(steps['ensure_project']['endpoint'], '/project/ensure')
        self.assertEqual(steps['style_layer']['endpoint'], '/layer/style')
        self.assertEqual(steps['style_layer']['arguments']['style_kind'], 'raster_classify')
        self.assertEqual(steps['style_layer']['arguments']['resampling'], 'bilinear')
        self.assertNotIn('blend_mode', steps['style_layer']['arguments'])
        self.assertIsNone(plan['style_blend_mode'])
        self.assertEqual(steps['assemble_academic_layout']['endpoint'], '/layout/assemble_academic')
        self.assertEqual(steps['assemble_academic_layout']['arguments']['double_neatline'], True)
        self.assertEqual(steps['assemble_academic_layout']['arguments']['graticule'], True)
        self.assertFalse(steps['assemble_academic_layout']['arguments']['open_view'])
        self.assertEqual(len(steps['assemble_academic_layout']['arguments']['template_style']), 14)

    def test_render_entry_dispatches_and_validates_the_mode(self):
        request = dem_request()
        self.assertEqual(self.renderer.render(request)['title'], request['title'])
        for mode in ('LIVE', ' live '):
            with self.assertRaises(sr.RenderConfigError) as caught:
                self.renderer.render(request, mode)             # no bridge client injected
            self.assertIn('bridge_client', str(caught.exception))
        with self.assertRaisesRegex(sr.RenderConfigError, 'template_aprx and output_aprx'):
            self.renderer.render(request, mode='headless')
        for mode in ('fast', '', 3, None):
            with self.assertRaises(sr.RenderConfigError):
                self.renderer.render(request, mode)
        with self.assertRaisesRegex(sr.RenderConfigError, 'no keyword arguments'):
            self.renderer.render(request, 'plan', strict_qa=False)
        plan = sr.render(request)
        self.assertEqual(plan['title'], request['title'])
        result = sr.render(request, mode='live', bridge_client=RecordingClient())
        self.assertEqual(result['mode'], 'live')

    def test_constructor_and_argument_validation(self):
        for dpi in (0, -1, None, '300', True):
            with self.assertRaises(sr.RenderConfigError):
                sr.StandaloneAcademicRenderer(default_dpi=dpi)
        self.assertEqual(sr.StandaloneAcademicRenderer(default_dpi=600).build_plan(dem_request())['export_dpi'], 600)
        self.assertIsInstance(sr.StandaloneAcademicRenderer(default_dpi=450.5).default_dpi, float)
        for call in (lambda: self.renderer.render_live(dem_request(), strict_qa='yes'),
                     lambda: self.renderer.render_live(dem_request(), create_project_if_missing=1),
                     lambda: self.renderer.render_live(dem_request(), aprx_path='  '),
                     lambda: self.renderer.render_live(dem_request(), require_academic_endpoints='yes'),
                     lambda: self.renderer.render_headless(dem_request(), 'x', 'y', strict_qa=None),
                     lambda: self.renderer.render_headless(dem_request(), 'x', ''),
                     lambda: self.renderer.render_headless(dem_request(), None, 'y')):
            with self.assertRaises(sr.RenderConfigError):
                call()

    def test_invalid_requests(self):
        good = dem_request()
        cases = {
            'not a dict': None,
            'empty title': dem_request(title='   '),
            'no title': {key: value for key, value in good.items() if key != 'title'},
            'title not text': dem_request(title=5),
            'unknown key': dem_request(titel='x'),
            'no data': {key: value for key, value in good.items() if key != 'data_path'},
            'two data sources': dem_request(cloud_request={'dataset_kind': 'dem', 'bbox_wgs84': BBOX}),
            'empty data path': dem_request(data_path='  '),
            'english not bool': dem_request(english=1),
            'open_view not bool': dem_request(open_view='yes'),
            'save_project not bool': dem_request(save_project=0),
            'topic and landcover': dem_request(landcover_system='esa_worldcover'),
            'empty topic': dem_request(topic=' '),
            'unknown topic': dem_request(topic='no_such_topic'),
            'unknown landcover': dem_request(topic=None, landcover_system='martian_cover'),
            'landcover with breaks': dem_request(topic=None, landcover_system='esa_worldcover', breaks=[1, 2]),
            'classes too small': dem_request(classes=1),
            'classes not int': dem_request(classes=7.0),
            'classes bool': dem_request(classes=True),
            'unknown method': dem_request(classify_method='kmeans'),
            'breaks too short': dem_request(breaks=[1]),
            'breaks reversed': dem_request(breaks=[5, 3, 1]),
            'breaks nan': dem_request(breaks=[0, float('nan'), 1]),
            'labels not strings': dem_request(class_labels=['a', 2, 'c', 'd', 'e', 'f', 'g', 'h', 'i']),
            'colors not rgb': dem_request(colors=[[1, 2], [3, 4, 5]]),
            'colors out of range': dem_request(colors=[[300, 0, 0]] * 9),
            'values not numeric': dem_request(values=['a', 'b']),
            'values empty': dem_request(values=[]),
            'values constant': dem_request(values=[7, 7, 7]),
            'no values or breaks': dem_request(values=None),
            'sample kind': dem_request(sample_kind='blob'),
            'bbox reversed': dem_request(bbox_wgs84=[108, 36, 107, 35]),
            'bbox out of range': dem_request(bbox_wgs84=[0, 0, 200, 1]),
            'bbox short': dem_request(bbox_wgs84=[0, 0, 1]),
            'dpi zero': dem_request(export_dpi=0),
            'dpi nan': dem_request(export_dpi=float('inf')),
            'output path': dem_request(output_path=42),
            'map name': dem_request(map_name=''),
            'notes not text': dem_request(source_note=5),
            'frame too small': dem_request(frame_rect=(0, 0, 0, 10)),
            'frame outside page': dem_request(frame_rect=(10, 10, 500, 400)),
            'page invalid': dem_request(page_mm=(420, 0)),
            'element size invalid': dem_request(legend_size=(68,)),
            'pad invalid': dem_request(pad=0),
            'cloud not dict': dem_request(cloud_request='dem'),
            'cloud unknown key': dem_request(cloud_request={'dataset_kind': 'dem', 'bbox_wgs84': BBOX, 'x': 1}),
            'cloud no kind': dem_request(cloud_request={'bbox_wgs84': BBOX}),
            'cloud no bbox': dem_request(cloud_request={'dataset_kind': 'dem'}),
            'cloud year': dem_request(cloud_request={'dataset_kind': 'dem', 'bbox_wgs84': BBOX, 'year': 'x'}),
            'bad blend mode': dem_request(blend_mode='glow'),
            'landcover with dem data': {'title': 'c', 'landcover_system': 'esa_worldcover',
                                        'cloud_request': {'dataset_kind': 'dem', 'bbox_wgs84': BBOX}},
        }
        for label, request in cases.items():
            with self.subTest(case=label):
                with self.assertRaises(sr.RenderConfigError):
                    self.renderer.build_plan(request)
        with self.assertRaisesRegex(sr.RenderConfigError, 'mutually exclusive'):
            self.renderer.build_plan(cases['topic and landcover'])
        with self.assertRaisesRegex(sr.RenderConfigError, 'not both'):
            self.renderer.build_plan(cases['two data sources'])


@unittest.skipUnless(HAS_GDAL, 'needs osgeo.gdal (shipped with the ArcGIS Pro Python)')
class LocalRasterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='standalone_raster_'))
        self.path = self.tmp / 'dem.tif'
        driver = gdal.GetDriverByName('GTiff')
        dataset = driver.Create(str(self.path), 64, 48, 1, gdal.GDT_Float32)
        dataset.SetGeoTransform((107.0, 0.001, 0.0, 36.0, 0.0, -0.001))
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(4326)
        dataset.SetProjection(srs.ExportToWkt())
        values = (np.arange(64 * 48, dtype=np.float32).reshape(48, 64) % 97) + 100
        values[0, :] = -9999.0
        dataset.GetRasterBand(1).WriteArray(values)
        dataset.GetRasterBand(1).SetNoDataValue(-9999.0)
        dataset = None

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_breaks_and_footprint_are_read_from_the_local_raster(self):
        plan = sr.StandaloneAcademicRenderer().build_plan(
            {'title': '自动分级', 'topic': 'dem_elevation', 'data_path': str(self.path)})
        classification = plan['classification']
        self.assertEqual(classification['breaks_source'], 'auto_breaks')
        self.assertEqual(classification['breaks'][0], 100.0)       # NoData row excluded
        self.assertEqual(classification['breaks'][-1], 196.0)
        self.assertEqual(plan['qa_report']['passed'], True)
        extent = plan['layout']['extent']
        self.assertEqual(plan['layout']['extent_basis'], 'raster_footprint')
        west, south, east, north = extent['wgs84']
        # the camera extent is the padded (possibly shifted) viewport: it contains the raster footprint
        self.assertTrue(west < 107.0 < 107.064 < east and south < 35.952 < 36.0 < north)
        self.assertGreater(west, 106.9)
        self.assertLess(north, 36.1)

    def test_unreadable_file_needs_values_or_breaks(self):
        shapefile = self.tmp / 'polygons.shp'
        shapefile.write_bytes(b'not a raster')
        with self.assertRaisesRegex(sr.RenderConfigError, 'values or breaks are required'):
            sr.StandaloneAcademicRenderer().build_plan({'title': 'x', 'data_path': str(shapefile)})
        plan = sr.StandaloneAcademicRenderer().build_plan({'title': 'x', 'data_path': str(shapefile), 'values': [1, 2, 3]})
        self.assertEqual(plan['layout']['extent_basis'], 'default_rectangle')


# ==============================================================================================
# live mode
# ==============================================================================================
class LiveModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='standalone_live_'))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def host(server):
        return sr.StandaloneAcademicRenderer(bridge_client=RecordingProxy(pb.ProHttpBridgeClient(port=server.port)))

    def test_qa_block_sends_no_http_request(self):
        server = pb.MockProBridgeServer()
        with server, mock.patch.object(server, '_serve_request', wraps=server._serve_request) as served:
            renderer = self.host(server)
            proxy = renderer.bridge_client
            blocked = dem_request(export_dpi=100)
            with self.assertRaises(sr.QABlockedError) as caught:
                renderer.render_live(blocked)
            self.assertEqual(caught.exception.qa_report,
                             sr.StandaloneAcademicRenderer().build_plan(blocked)['qa_report'])
            self.assertFalse(caught.exception.qa_report['passed'])
            self.assertEqual(caught.exception.failed_rules, ['QA01_EXPORT_DPI'])
            self.assertEqual(proxy.calls, [])
            self.assertEqual(served.call_count, 0)
            self.assertEqual((server.maps, server.layouts), ({}, {}))
            # a zero-crossing classification without a 0 break is caught by QA06, before Pro is touched
            with self.assertRaises(sr.QABlockedError) as caught:
                renderer.render_live(dem_request(values=None, breaks=[-5, -1, 3]))
            self.assertEqual(caught.exception.failed_rules, ['QA06_SIGNED_ZERO_BREAK'])
            self.assertEqual(served.call_count, 0)
            # English mode with a Chinese title fails QA03
            with self.assertRaises(sr.QABlockedError) as caught:
                renderer.render_live(dem_request(english=True))
            self.assertEqual(caught.exception.failed_rules, ['QA03_ENGLISH_NO_CJK'])
            self.assertEqual(proxy.calls, [])
            self.assertEqual(served.call_count, 0)

    def test_non_strict_mode_renders_despite_a_failed_qa(self):
        server = pb.MockProBridgeServer()
        with server, mock.patch.object(server, '_serve_request', wraps=server._serve_request) as served:
            result = self.host(server).render_live(
                dem_request(export_dpi=100, output_path=str(self.tmp / 'low.png')), strict_qa=False)
        self.assertEqual((result['mode'], result['ok'], result['qa_passed']), ('live', True, False))
        self.assertIn(b'@ 100 DPI', (self.tmp / 'low.png').read_bytes())
        self.assertEqual(result['qa_score'], result['plan']['qa_report']['score'])
        self.assertAlmostEqual(result['qa_score'], 100.0 * 11 / 12, 1)
        self.assertEqual(len(result['steps_completed']), 8)
        self.assertEqual(served.call_count, 8)

    def test_live_mode_requires_a_bridge_client(self):
        renderer = sr.StandaloneAcademicRenderer()
        with self.assertRaisesRegex(sr.RenderConfigError, 'bridge_client'):
            renderer.render_live(dem_request())
        renderer.bridge_client = object()
        with self.assertRaisesRegex(sr.RenderConfigError, 'style_layer'):
            renderer.render_live(dem_request())
        partial = RecordingClient()
        partial.save_project = None
        with self.assertRaisesRegex(sr.RenderConfigError, 'save_project'):
            sr.StandaloneAcademicRenderer(bridge_client=partial).render_live(dem_request())
        self.assertEqual([call[0] for call in partial.calls],
                         ['ensure_project', 'create_map', 'add_layer', 'style_layer',
                          'create_layout', 'assemble_academic_layout'])

    def test_no_open_project_raises_before_anything_is_built(self):
        server = pb.MockProBridgeServer(project_open=False)
        with server:
            with self.assertRaises(pb.NoOpenProjectError):
                self.host(server).render_live(dem_request())
            self.assertEqual((server.maps, server.layouts), ({}, {}))
            self.assertFalse(server.project_open)

    def test_all_eight_steps_over_localhost_http(self):
        server = pb.MockProBridgeServer()
        output = self.tmp / 'nested' / 'figure.png'
        request = dem_request(output_path=str(output), map_name='研究区图', layout_name='学术版面')
        with server:
            result = self.host(server).render_live(request)
        self.assertEqual(set(sr.LIVE_RESULT_KEYS) <= set(result), True)
        self.assertEqual((result['mode'], result['ok'], result['qa_passed'], result['qa_score']),
                         ('live', True, True, 100.0))
        self.assertEqual(result['steps_completed'],
                         ['ensure_project', 'create_map', 'add_layer', 'style_layer',
                          'create_layout', 'assemble_academic_layout', 'export_layout', 'save_project'])
        self.assertEqual(sorted(result['bridge_results']),
                         ['add_layer', 'assemble_academic_layout', 'create_layout', 'create_map',
                          'ensure_project', 'export_layout', 'save_project', 'style_layer'])
        self.assertEqual(result['bridge_results']['create_map']['map'], '研究区图')
        self.assertEqual(result['bridge_results']['add_layer']['data_path'], 'C:/data/dem.tif')
        self.assertEqual(result['bridge_results']['add_layer']['layer'], 'dem')
        self.assertEqual(result['bridge_results']['style_layer']['style_kind'], 'raster_classify')
        self.assertIn(('研究区图', 'dem'), server.layer_styles)
        self.assertTrue(result['bridge_results']['assemble_academic_layout']['assembled'])
        self.assertEqual(result['bridge_results']['export_layout']['dpi'], 300)
        self.assertEqual(result['bridge_results']['save_project'], {'saved': True, 'project_path': None})
        self.assertEqual(result['plan']['title'], request['title'])
        self.assertTrue(output.is_file())
        self.assertIn(b'@ 300 DPI', output.read_bytes())
        self.assertEqual(server.layouts['学术版面'],
                         {'width_mm': 420.0, 'height_mm': 297.0, 'open_view': True,
                          'template_pagx': None})
        self.assertEqual(server.maps['研究区图'], [{'name': 'dem', 'data_path': 'C:/data/dem.tif', 'visible': True}])
        style = server.layer_styles[('研究区图', 'dem')]
        self.assertEqual(style['style_kind'], 'raster_classify')
        self.assertEqual(style['resampling'], 'bilinear')
        self.assertEqual(len(style['colors']), len(style['breaks']) - 1)
        academic = server.academic_layouts['学术版面']['request']
        self.assertEqual(academic['title'], request['title'])
        self.assertEqual(academic['font'], 'SimSun')
        self.assertEqual(academic['frame_rect'], [25.8, 22.8, 368.4, 242.4])
        # sample_kind carries synthetic coordinates, so live mode lets ArcGIS Pro zoom to the real layer
        self.assertIsNone(academic['data_extent'])
        self.assertIsInstance(academic['placements'], dict)
        self.assertTrue(academic['double_neatline'])
        self.assertTrue(academic['graticule'])
        self.assertTrue(academic['open_view'])
        self.assertIsInstance(result['elapsed_ms'], float)
        json.dumps(result)

    def test_live_template_pagx_and_chinese_step_descriptions(self):
        template = self.tmp / 'journal.pagx'
        template.write_bytes(b'original pagx template')
        output = self.tmp / 'template_figure.png'
        server = pb.MockProBridgeServer()
        request = dem_request(template='acta_geographica', template_pagx=str(template),
                              output_path=str(output))
        with server:
            client = pb.ProHttpBridgeClient(base_url=server.base_url, agent_name='Antigravity',
                                            agent_version='3.0')
            renderer = sr.StandaloneAcademicRenderer(bridge_client=client)
            result = renderer.render_live(request)
            status = client.status()
        self.assertEqual(len(result['steps_completed']), 8)
        saved_layout = server.layouts['GeoCartoLayout']
        self.assertEqual(saved_layout['template_pagx'], str(template))
        academic = server.academic_layouts['GeoCartoLayout']['request']
        self.assertEqual(academic['template_style']['graticule_style'], 'grid')
        self.assertEqual(academic['template_style']['note_offset_mm'], 11.0)
        self.assertTrue(output.exists())
        self.assertEqual(status['agent_name'], 'Antigravity')
        self.assertTrue(status['agent_connected'])
        logs = status['recent_logs'][-8:]
        self.assertEqual(len(logs), 8)
        for index, entry in enumerate(logs, start=1):
            self.assertTrue(entry['step_desc'].startswith('[%d/8]' % index), entry)
            self.assertEqual(entry['agent_name'], 'Antigravity')
            self.assertIsNone(entry['diagnostic'])
        self.assertIsNone(status['current_activity'])

    def test_step_descriptions_are_gracefully_dropped_for_old_stubs(self):
        client = RecordingClient()
        result = sr.StandaloneAcademicRenderer(bridge_client=client).render_live(dem_request())
        self.assertEqual(len(result['steps_completed']), 7)
        self.assertNotIn('step_desc', client.calls[0][2])

    def test_landcover_uses_unique_value_style(self):
        server = pb.MockProBridgeServer()
        request = {'title': '土地利用图', 'landcover_system': 'esa_worldcover',
                   'data_path': 'C:/data/lc.tif', 'sample_kind': 'wide'}
        with server:
            result = self.host(server).render_live(request)
        style = server.layer_styles[('GeoCartoMap', 'lc')]
        self.assertEqual(style['style_kind'], 'raster_unique')
        self.assertEqual(style['resampling'], 'nearest')
        self.assertGreaterEqual(len(style['unique_values']), 11)
        self.assertIn('style_layer', result['steps_completed'])
        self.assertTrue(result['bridge_results']['assemble_academic_layout']['assembled'])

    def test_english_mode_delivers_english_font_and_texts(self):
        server = pb.MockProBridgeServer()
        request = dem_request(title='Qingyang elevation', english=True)
        with server:
            result = self.host(server).render_live(request)
        style = server.layer_styles[('GeoCartoMap', 'dem')]
        academic = server.academic_layouts['GeoCartoLayout']['request']
        self.assertEqual(style['style_kind'], 'raster_classify')
        self.assertEqual(academic['english'], True)
        self.assertEqual(academic['font'], 'Times New Roman')
        self.assertEqual(academic['latin_font'], 'Times New Roman')
        self.assertEqual(academic['title'], 'Qingyang elevation')
        self.assertNotIn('庆阳', academic['legend_title'])
        self.assertTrue(result['qa_passed'])

    def test_require_academic_endpoints_false_skips_old_client_steps(self):
        old = RecordingClient()
        old.style_layer = None
        old.assemble_academic_layout = None
        renderer = sr.StandaloneAcademicRenderer(bridge_client=old)
        result = renderer.render_live(dem_request(), require_academic_endpoints=False)
        self.assertEqual([call[0] for call in old.calls],
                         ['ensure_project', 'create_map', 'add_layer', 'create_layout',
                          'save_project'])
        self.assertNotIn('style_layer', result['steps_completed'])
        self.assertNotIn('assemble_academic_layout', result['steps_completed'])
        with self.assertRaisesRegex(sr.RenderConfigError, 'style_layer'):
            renderer.render_live(dem_request())
        self.assertEqual([call[0] for call in old.calls],
                         ['ensure_project', 'create_map', 'add_layer', 'create_layout',
                          'save_project'])

    def test_live_steps_constant_is_eight(self):
        self.assertEqual([name for name, _ in sr.LIVE_STEPS],
                         ['ensure_project', 'create_map', 'add_layer', 'style_layer',
                          'create_layout', 'assemble_academic_layout', 'export_layout',
                          'save_project'])
        self.assertEqual(sr.LIVE_STEPS[3][1], '/layer/style')
        self.assertEqual(sr.LIVE_STEPS[5][1], '/layout/assemble_academic')

    def test_live_data_extent_respects_extent_basis(self):
        # Synthetic sample_kind & bbox_wgs84 omit data_extent so Pro zooms to the actual layer;
        # user polygons pass map-unit data_extent; geographic rasters pass wgs84 extent.
        plan_bbox = sr.StandaloneAcademicRenderer().build_plan({
            'title': '云端高程图', 'topic': 'dem_elevation', 'data_path': 'C:/data/dem.tif',
            'values': list(ELEVATION), 'bbox_wgs84': list(BBOX),
        })
        self.assertIsNone(plan_bbox['live_steps'][5]['arguments']['data_extent'])
        ring = [(350000.0, 3900000.0), (450000.0, 3900000.0), (450000.0, 4000000.0),
                (350000.0, 4000000.0), (350000.0, 3900000.0)]
        plan_poly = sr.StandaloneAcademicRenderer().build_plan({
            'title': '边界高程图', 'topic': 'dem_elevation', 'data_path': 'C:/data/dem.tif',
            'values': list(ELEVATION), 'polygons': [ring],
        })
        ext = plan_poly['live_steps'][5]['arguments']['data_extent']
        self.assertIsInstance(ext, list)
        self.assertEqual(len(ext), 4)
        self.assertGreater(ext[2], ext[0])
        self.assertGreater(ext[3], ext[1])

    def test_optional_export_and_save_steps(self):
        server = pb.MockProBridgeServer()
        with server, mock.patch.object(server, '_serve_request', wraps=server._serve_request) as served:
            result = self.host(server).render_live(dem_request(output_path=None))
            self.assertNotIn('export_layout', result['bridge_results'])
            self.assertIsNone(result['output_path'])
            self.assertFalse(list(self.tmp.iterdir()))
            self.assertEqual(result['steps_completed'],
                             ['ensure_project', 'create_map', 'add_layer', 'style_layer',
                              'create_layout', 'assemble_academic_layout', 'save_project'])
            server.layouts.clear()
            server.maps.clear()
            server.layer_styles.clear()
            server.academic_layouts.clear()
            result = self.host(server).render_live(dem_request(output_path=None, save_project=False))
            self.assertNotIn('save_project', result['bridge_results'])
            self.assertEqual(result['steps_completed'],
                             ['ensure_project', 'create_map', 'add_layer', 'style_layer',
                              'create_layout', 'assemble_academic_layout'])
            self.assertEqual(served.call_count, 13)

    def test_create_project_when_pro_is_on_its_start_page(self):
        server = pb.MockProBridgeServer(project_open=False)
        with server:
            result = self.host(server).render_live(dem_request(), create_project_if_missing=True)
        self.assertEqual(result['bridge_results']['ensure_project'],
                         {'project_open': True, 'project_path': 'mock_untitled.aprx', 'opened': True, 'created': True})
        self.assertTrue(server.project_open)
        server = pb.MockProBridgeServer(project_open=False)
        with server:
            result = self.host(server).render_live(dem_request(), aprx_path='C:/projects/p.aprx')
        self.assertEqual(result['bridge_results']['ensure_project']['project_path'], 'C:/projects/p.aprx')

    def test_bridge_failures_are_passed_through(self):
        server = pb.MockProBridgeServer(failures={'/layout/export': {'status': 500, 'code': 'EXPORT_FAILED',
                                                                     'message': 'export broke'}})
        with server:
            with self.assertRaises(pb.BridgeCommandError) as caught:
                self.host(server).render_live(dem_request(output_path=str(self.tmp / 'x.png')))
        self.assertEqual((caught.exception.code, caught.exception.http_status), ('EXPORT_FAILED', 500))
        # the failing step is the fifth: the map and the layout already exist in Pro
        self.assertEqual(sorted(server.layouts), ['GeoCartoLayout'])
        with server:
            with self.assertRaises(sr.RenderConfigError):
                self.host(server).render_live(dem_request(export_dpi=72), strict_qa='nope')

    def test_names_adopted_by_pro_are_used_for_the_following_steps(self):
        client = RecordingClient(create_map={'map': 'GeoCartoMap1', 'created': False},
                                 create_layout={'layout': 'GeoCartoLayout1', 'created': False})
        result = sr.StandaloneAcademicRenderer(bridge_client=client).render_live(dem_request())
        self.assertEqual([call[0] for call in client.calls],
                         ['ensure_project', 'create_map', 'add_layer', 'style_layer',
                          'create_layout', 'assemble_academic_layout', 'save_project'])
        self.assertEqual(client.calls[2][1][0], 'GeoCartoMap1')
        self.assertEqual(client.calls[3][1][0], 'GeoCartoMap1')
        self.assertEqual(client.calls[5][1][1], 'GeoCartoMap1')
        self.assertEqual(client.calls[5][1][0], 'GeoCartoLayout1')
        self.assertEqual((result['map_name'], result['layout_name']), ('GeoCartoMap1', 'GeoCartoLayout1'))
        self.assertEqual(client.calls[0][1:], ((None, False), {}))
        self.assertEqual(client.calls[1][1:], (('GeoCartoMap', True), {}))
        self.assertEqual(client.calls[4][1:], (('GeoCartoLayout', 420.0, 297.0, True), {}))

    def test_unexpected_client_errors_become_render_errors(self):
        client = RecordingClient(add_layer=RuntimeError('socket gone'))
        with self.assertRaisesRegex(sr.RenderError, 'add_layer'):
            sr.StandaloneAcademicRenderer(bridge_client=client).render_live(dem_request())


# ==============================================================================================
# headless mode
# ==============================================================================================
class HeadlessModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='standalone_headless_'))
        self.renderer = sr.StandaloneAcademicRenderer()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def output(self, name='out.aprx'):
        return self.tmp / name

    def test_full_flow_with_the_cim_colorizer_camera_and_texts(self):
        template, arcpy, project, layer, frame, layout = rich_template(self.tmp)
        png = self.tmp / 'png' / 'figure.png'
        result = self.renderer.render_headless(dem_request(output_path=str(png)), str(template),
                                                str(self.output()), arcpy_module=arcpy)
        self.assertEqual(set(sr.HEADLESS_RESULT_KEYS) <= set(result), True)
        self.assertEqual((result['mode'], result['ok'], result['qa_passed'], result['qa_score']),
                         ('headless', True, True, 100.0))
        self.assertEqual(Path(result['output_aprx']).read_bytes(), b'template project')
        self.assertTrue(template.is_file(), 'the template is kept')
        self.assertEqual(result['applied_steps'], ['open_project', 'apply_symbology', 'apply_camera',
                                                    'apply_texts', 'export_png', 'save'])
        colorizer = layer.definition.colorizer
        self.assertEqual((colorizer.cim_class, colorizer.field, colorizer.minimumBreak), (
            'CIMRasterClassifyColorizer', 'Value', result['plan']['classification']['breaks'][0]))
        self.assertEqual(colorizer.classificationMethod, 'Manual')
        self.assertEqual([item.upperBound for item in colorizer.classBreaks],
                         result['plan']['classification']['breaks'][1:])
        self.assertEqual([item.label for item in colorizer.classBreaks], result['plan']['classification']['class_labels'])
        self.assertEqual([item.color.values for item in colorizer.classBreaks][:1],
                         [result['plan']['classification']['colors'][0] + [100]])
        self.assertEqual((layer.version, layer.name), ('V3', 'dem'))
        self.assertIs(frame.map, project.maps[0])
        self.assertEqual(frame.camera.extents[0].bounds, tuple(result['plan']['layout']['data_extent']))
        self.assertIsNone(frame.camera.extents[0].spatial_reference)
        self.assertEqual([element.text for element in layout.elements[:5]],
                         [result['plan']['title'], result['plan']['source_note'], result['plan']['crs_note'],
                          result['plan']['legend_title'], 'keep me'])
        self.assertEqual(png.read_bytes(), b'PNG 300')
        self.assertEqual((project.saved, project.closed), (1, 1))
        self.assertEqual(result['output_path'], str(png))
        self.assertEqual(arcpy.calls[0], ('ArcGISProject', str(self.output())))
        self.assertEqual([call[1] for call in arcpy.calls if call[0] == 'CreateCIMObjectFromClassName'][:2],
                         ['CIMRasterClassifyColorizer', 'CIMRasterClassBreak'])
        json.dumps(result)

    def test_unique_value_colorizer_for_land_cover(self):
        template, arcpy, project, layer, frame, layout = rich_template(self.tmp)
        result = self.renderer.render_headless(
            {'title': '土地利用', 'landcover_system': 'esa_worldcover', 'data_path': 'C:/data/cover.tif'},
            str(template), str(self.output()), arcpy_module=arcpy)
        added = project.maps[0].layers[-1]                  # the template layer holds other data
        colorizer = added.definition.colorizer
        self.assertEqual((colorizer.cim_class, colorizer.fieldName), ('CIMRasterUniqueValueColorizer', 'Value'))
        self.assertEqual(len(colorizer.groups), 1)
        classes = colorizer.groups[0].classes
        self.assertEqual([item.values for item in classes], [[str(row[0])] for row in cp.get_landcover_table('esa_worldcover')])
        self.assertEqual([item.label for item in classes], [row[1] for row in cp.get_landcover_table('esa_worldcover')])
        self.assertEqual(classes[0].color.values, [0, 100, 0, 100])
        self.assertEqual((added.name, result['step_details']['add_layer']),
                         ('cover', 'C:/data/cover.tif -> cover'))

    def test_missing_template_or_same_output_is_rejected(self):
        with self.assertRaisesRegex(sr.RenderConfigError, 'does not exist'):
            self.renderer.render_headless(dem_request(), str(self.tmp / 'missing.aprx'), str(self.output()))
        template = make_template(self.tmp)
        arcpy = FakeArcPy(FakeProject('p'))
        with self.assertRaisesRegex(sr.RenderConfigError, 'must differ'):
            self.renderer.render_headless(dem_request(), str(template), str(template), arcpy_module=arcpy)
        with self.assertRaisesRegex(sr.RenderConfigError, 'must differ'):
            self.renderer.render_headless(dem_request(), str(template),
                                          str(self.tmp / '.' / template.name), arcpy_module=arcpy)
        self.assertEqual(arcpy.calls, [])

    def test_qa_block_copies_nothing(self):
        template, arcpy, project, _, _, _ = rich_template(self.tmp)
        with self.assertRaises(sr.QABlockedError) as caught:
            self.renderer.render_headless(dem_request(export_dpi=100), str(template), str(self.output()),
                                          arcpy_module=arcpy)
        self.assertEqual(caught.exception.failed_rules, ['QA01_EXPORT_DPI'])
        self.assertFalse(self.output().exists())
        self.assertEqual(arcpy.calls, [])
        result = self.renderer.render_headless(dem_request(export_dpi=100), str(template), str(self.output()),
                                                strict_qa=False, arcpy_module=arcpy)
        self.assertEqual((result['ok'], result['qa_passed']), (True, False))

    def test_map_layer_and_layout_are_created_when_the_template_lacks_them(self):
        template = make_template(self.tmp)
        arcpy = FakeArcPy(FakeProject('p'))
        result = self.renderer.render_headless(dem_request(save_project=True), str(template), str(self.output()),
                                               arcpy_module=arcpy)
        self.assertEqual(result['applied_steps'],
                         ['open_project', 'create_map', 'add_layer', 'apply_symbology', 'create_layout', 'save'])
        self.assertEqual(arcpy.calls[1], ('MakeRasterLayer', 'C:/data/dem.tif', 'dem'))
        self.assertEqual(arcpy.project.layouts[0].name, 'GeoCartoLayout')
        self.assertEqual([item.name for item in arcpy.project.maps[0].layers], ['dem'])   # default basemap removed
        self.assertEqual(result['step_details']['basemap_layers_removed'], ['Topographic'])
        self.assertEqual(result['step_details']['apply_camera'], 'skipped: the layout has no map frame')
        self.assertEqual(result['step_details']['text_title'], 'skipped: no matching text element in the layout')
        self.assertNotIn('apply_texts', result['applied_steps'])

    def test_symbology_is_written_to_the_instance_the_map_owns(self):
        """The MakeRasterLayer result is a transient object; ArcGIS Pro only saves edits made to the
        layer instance held by the map (found back through listLayers)."""
        template = make_template(self.tmp)
        arcpy = FakeArcPy(FakeProject('p'))
        result = self.renderer.render_headless(dem_request(), str(template), str(self.output()), arcpy_module=arcpy)
        self.assertIsNone(arcpy.made[0].definition.colorizer)                  # the transient object
        owned = arcpy.project.maps[0].layers[-1]
        self.assertIsNot(owned, arcpy.made[0])
        self.assertEqual(owned.definition.colorizer.cim_class, 'CIMRasterClassifyColorizer')
        self.assertIn('apply_symbology', result['applied_steps'])

    def test_layer_is_found_by_data_path_and_rasters_from_cloud_work_too(self):
        template, arcpy, project, layer, frame, layout = rich_template(self.tmp)
        layer.name = 'something else'
        result = self.renderer.render_headless(dem_request(), str(template), str(self.output()), arcpy_module=arcpy)
        self.assertEqual(result['step_details']['layer'], "found by data path 'C:/data/dem.tif'")
        self.assertNotIn('add_layer', result['applied_steps'])
        self.assertFalse([call for call in arcpy.calls if call[0] == 'MakeRasterLayer'])

    def test_camera_extent_from_bbox_is_in_wgs84(self):
        template, arcpy, project, layer, frame, layout = rich_template(self.tmp)
        request = {'title': 'Elevation', 'english': True, 'topic': 'dem_elevation', 'values': ELEVATION,
                   'data_path': 'C:/data/dem.tif', 'bbox_wgs84': BBOX}
        result = self.renderer.render_headless(request, str(template), str(self.output()), arcpy_module=arcpy)
        extent = frame.camera.extents[0]
        self.assertEqual(extent.spatial_reference.value, 4326)
        west, south, east, north = extent.bounds
        # the padded viewport contains the bbox (T05 never pushes the study area out of the frame):
        # ArcGIS must receive real degrees, not the local metric frame used for the layout
        self.assertTrue(107.2 < west < BBOX[0] < BBOX[2] < east < 108.1, extent.bounds)
        self.assertTrue(35.3 < south < BBOX[1] < BBOX[3] < north < 36.2, extent.bounds)

    def test_vector_layer_skips_the_raster_colorizer(self):
        template, arcpy, project, layer, frame, layout = rich_template(self.tmp)
        request = dem_request(data_path='C:/data/zones.shp', values=None, breaks=[0, 1, 2])
        result = self.renderer.render_headless(request, str(template), str(self.output()), arcpy_module=arcpy)
        self.assertEqual(arcpy.calls[1], ('MakeFeatureLayer', 'C:/data/zones.shp', 'zones'))
        self.assertEqual(result['step_details']['apply_symbology'], 'skipped: vector layer (the request classifies raster cells)')
        self.assertNotIn('apply_symbology', result['applied_steps'])
        self.assertNotIn('export_png', result['applied_steps'])           # no output_path in the request

    def test_arcpy_failures_become_render_errors(self):
        template, arcpy, project, _, _, _ = rich_template(self.tmp)
        project.fail_on_save = True
        with self.assertRaisesRegex(sr.RenderError, 'disk full'):
            self.renderer.render_headless(dem_request(), str(template), str(self.output()), arcpy_module=arcpy)
        self.assertEqual(project.closed, 1)
        template2, arcpy2, project2, _, _, _ = rich_template(self.tmp)
        project2.maps = []
        with self.assertRaisesRegex(sr.RenderError, 'arcpy_module.management is missing'):
            self.renderer.render_headless(dem_request(), str(template2), str(self.tmp / 'second.aprx'),
                                          arcpy_module=type('NoManagement', (), {'mp': arcpy2.mp})())

    def test_arcpy_must_be_importable_for_headless(self):
        template = make_template(self.tmp)
        real_import = builtins.__import__

        def blocked(name, *args, **kwargs):
            if name == 'arcpy':
                raise ImportError('no arcpy here')
            return real_import(name, *args, **kwargs)

        with mock.patch.object(builtins, '__import__', side_effect=blocked):
            with self.assertRaisesRegex(sr.RenderError, 'arcpy'):
                self.renderer.render_headless(dem_request(), str(template), str(self.output()))

    def test_magic_mock_arcpy_runs_through(self):
        template = make_template(self.tmp)
        arcpy = mock.MagicMock()
        arcpy.Extent = FakeExtent                              # a real value, so setExtent gets a box
        result = self.renderer.render_headless(dem_request(output_path=str(self.tmp / 'x.png')), str(template),
                                                str(self.output()), arcpy_module=arcpy)
        self.assertEqual(result['ok'], True)
        arcpy.mp.ArcGISProject.assert_called_once_with(str(self.output()))
        arcpy.mp.ArcGISProject.return_value.save.assert_called_once_with()
        arcpy.mp.ArcGISProject.return_value.createLayout.return_value.exportToPNG.assert_called_once_with(
            str(self.tmp / 'x.png'), resolution=300)
        self.assertEqual(result['applied_steps'][:3], ['open_project', 'create_map', 'add_layer'])
        arcpy.cim.CreateCIMObjectFromClassName.assert_any_call('CIMRasterClassifyColorizer', 'V3')


class WaterContextAutoBasemapTests(unittest.TestCase):
    def test_plan_attaches_water_context_for_coastal_and_inland_bboxes(self):
        renderer = sr.StandaloneAcademicRenderer()
        coastal_plan = renderer.build_plan(dem_request(
            title='青岛市人口热力分布图',
            bbox_wgs84=[119.5, 35.58, 121.0, 37.15],
            sample_kind=None,
        ))
        self.assertEqual(coastal_plan['water_context']['scene_type'], 'coastal_ocean')
        self.assertTrue(coastal_plan['water_context']['is_coastal'])
        self.assertEqual(len(coastal_plan['water_context']['recommended_basemaps']), 2)

        inland_plan = renderer.build_plan(dem_request(
            title='庆阳市地形高程分布图',
            bbox_wgs84=[106.34, 35.24, 108.76, 37.17],
            sample_kind=None,
        ))
        self.assertEqual(inland_plan['water_context']['scene_type'], 'inland_terrestrial')
        self.assertFalse(inland_plan['water_context']['is_coastal'])
        self.assertEqual(len(inland_plan['water_context']['recommended_basemaps']), 1)

    def test_live_auto_basemap_loads_ocean_stack_for_coastal_and_hillshade_for_inland(self):
        with pb.MockProBridgeServer(project_open=True, aprx_path='C:/work/t.aprx') as server:
            client = pb.ProHttpBridgeClient(server.base_url)
            renderer = sr.StandaloneAcademicRenderer(bridge_client=client)

            coastal_res = renderer.render_live(dem_request(
                title='青岛自动底图测试',
                map_name='QingdaoMap',
                layout_name='QingdaoLayout',
                bbox_wgs84=[119.5, 35.58, 121.0, 37.15],
                sample_kind=None,
                auto_basemap=True,
                save_project=False,
            ))
            self.assertTrue(coastal_res['ok'])
            self.assertEqual(len(coastal_res['bridge_results']['auto_basemaps']), 2)
            layer_names = [entry['name'] for entry in server.maps['QingdaoMap']]
            self.assertEqual(layer_names[:2], ['World Ocean Base', 'World Hillshade'])
            self.assertEqual(server.maps['QingdaoMap'][1].get('blend_mode'), 'multiply')
            self.assertEqual(server.layer_styles[('QingdaoMap', 'dem')].get('blend_mode'), 'multiply')

            inland_res = renderer.render_live(dem_request(
                title='庆阳自动底图测试',
                map_name='QingyangMap',
                layout_name='QingyangLayout',
                bbox_wgs84=[106.34, 35.24, 108.76, 37.17],
                sample_kind=None,
                auto_basemap=True,
                save_project=False,
            ))
            self.assertTrue(inland_res['ok'])
            self.assertEqual(len(inland_res['bridge_results']['auto_basemaps']), 1)
            inland_names = [entry['name'] for entry in server.maps['QingyangMap']]
            self.assertEqual(inland_names[0], 'World Hillshade')
            self.assertEqual(len(inland_names), 2)

    def test_auto_basemap_multiplies_landcover_and_plan_reflects_it(self):
        with pb.MockProBridgeServer(project_open=True, aprx_path='C:/work/t.aprx') as server:
            client = pb.ProHttpBridgeClient(server.base_url)
            renderer = sr.StandaloneAcademicRenderer(bridge_client=client)
            result = renderer.render_live({
                'title': '甘肃土地利用自动浮雕',
                'landcover_system': 'esa_worldcover_academic',
                'data_path': 'C:/data/lc.tif',
                'bbox_wgs84': [106.34, 35.24, 108.76, 37.17],
                'auto_basemap': True,
                'map_name': 'LandcoverMap',
                'layout_name': 'LandcoverLayout',
                'save_project': False,
            })
            self.assertTrue(result['ok'])
            self.assertEqual(result['plan']['blend_mode'], 'multiply')
            self.assertEqual(result['plan']['style_blend_mode'], 'multiply')
            self.assertEqual(result['plan']['live_steps'][3]['arguments']['blend_mode'],
                             'multiply')
            self.assertEqual(
                server.layer_styles[('LandcoverMap', 'lc')].get('blend_mode'), 'multiply')
            self.assertEqual(server.maps['LandcoverMap'][0]['name'], 'World Hillshade')

    def test_explicit_blend_mode_overrides_auto_hillshade(self):
        with pb.MockProBridgeServer(project_open=True, aprx_path='C:/work/t.aprx') as server:
            client = pb.ProHttpBridgeClient(server.base_url)
            renderer = sr.StandaloneAcademicRenderer(bridge_client=client)
            result = renderer.render_live({
                'title': '甘肃土地利用自动浮雕',
                'landcover_system': 'esa_worldcover_academic',
                'data_path': 'C:/data/lc.tif',
                'bbox_wgs84': [106.34, 35.24, 108.76, 37.17],
                'auto_basemap': True,
                'blend_mode': 'screen',
                'map_name': 'OverrideMap',
                'layout_name': 'OverrideLayout',
                'save_project': False,
            })
            self.assertTrue(result['ok'])
            self.assertEqual(result['plan']['blend_mode'], 'screen')
            self.assertEqual(result['plan']['style_blend_mode'], 'screen')
            self.assertEqual(result['plan']['live_steps'][3]['arguments']['blend_mode'],
                             'screen')
            self.assertEqual(
                server.layer_styles[('OverrideMap', 'lc')].get('blend_mode'), 'screen')


if __name__ == '__main__':
    unittest.main()
