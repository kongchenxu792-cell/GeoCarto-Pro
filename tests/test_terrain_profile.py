"""Offline unit tests for the T23 terrain (A-A') profile engine.

The array statistics, SVG renderer and CLI run with no GDAL and no Pillow.
PNG cases are skipped when Pillow is absent; DEM cases are skipped when
``osgeo.gdal`` is absent, mirroring ``tests/test_cloud_cog.py`` and
``tests/test_spatial_evolution.py``.
"""

import ast
import json
import math
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
import xml.etree.ElementTree as ElementTree
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import terrain_profile as tp  # noqa: E402

try:  # ArcGIS Pro Python ships GDAL; the minimal CI image does not
    from osgeo import gdal, ogr, osr
    if hasattr(gdal, 'DontUseExceptions'):
        gdal.DontUseExceptions()
    HAS_GDAL = True
except ImportError:  # pragma: no cover - exercised on GDAL-less runners
    gdal = ogr = osr = None
    HAS_GDAL = False

try:  # Pillow ships with ArcGIS Pro but is optional on minimal CI images
    from PIL import Image
    HAS_PIL = True
except ImportError:  # pragma: no cover - depends on the CI image
    Image = None
    HAS_PIL = False

SVG_NS = '{http://www.w3.org/2000/svg}'
PROFILE_DISTANCES = [0, 1, 2, 3, 4]
PROFILE_ELEVATIONS = [100, 150, 120, 180, 140]


def run_python(code, timeout=60):
    return subprocess.run(
        [sys.executable, '-c', code], cwd=str(ROOT), capture_output=True,
        text=True, encoding='utf-8', timeout=timeout,
    )


def block_missing_imports(real_import):
    def blocked(name, *args, **kwargs):
        root = name.split('.')[0]
        if root in ('osgeo', 'PIL'):
            raise ImportError('No module named %s' % root)
        return real_import(name, *args, **kwargs)
    return blocked


def write_dem(path, values, geotransform, epsg=32650, nodata=-9999.0):
    driver = gdal.GetDriverByName('GTiff')
    dataset = driver.Create(str(path), values.shape[1], values.shape[0], 1,
                            gdal.GDT_Float32)
    dataset.SetGeoTransform(geotransform)
    if epsg is not None:
        srs = osr.SpatialReference()
        srs.ImportFromEPSG(epsg)
        dataset.SetProjection(srs.ExportToWkt())
    band = dataset.GetRasterBand(1)
    band.WriteArray(values.astype(np.float32))
    if nodata is not None:
        band.SetNoDataValue(float(nodata))
    dataset = None
    return path


def plane_values(rows, cols):
    row_index, col_index = np.mgrid[0:rows, 0:cols]
    return 1000.0 + 2.5 * (col_index + 0.5) + 4.0 * (row_index + 0.5)


def plane_elevation(x_value, y_value):
    return 1000.0 + 2.5 * ((x_value - 1000.0) / 100.0) \
        + 4.0 * ((5000.0 - y_value) / 100.0)


# ==============================================================================================
# Offline array statistics
# ==============================================================================================
class ArrayStatisticsTests(unittest.TestCase):
    def test_complete_statistics(self):
        result = tp.generate_terrain_profile(
            distances_km=PROFILE_DISTANCES, elevations_m=PROFILE_ELEVATIONS)
        self.assertEqual(result['mode'], 'arrays')
        self.assertAlmostEqual(result['total_length_km'], 4.0)
        self.assertAlmostEqual(result['min_elevation_m'], 100.0)
        self.assertAlmostEqual(result['max_elevation_m'], 180.0)
        self.assertAlmostEqual(result['mean_elevation_m'], 138.0)
        self.assertAlmostEqual(result['relief_m'], 80.0)
        self.assertAlmostEqual(result['cumulative_ascent_m'], 110.0)
        self.assertAlmostEqual(result['cumulative_descent_m'], 70.0)
        self.assertEqual(result['valid_sample_count'], 5)
        self.assertEqual(result['sample_count'], 5)
        self.assertEqual(len(result['samples']), 5)
        self.assertIsNone(result['outputs']['svg'])
        self.assertIsNone(result['outputs']['png'])

    def test_none_and_nan_samples_are_skipped(self):
        result = tp.generate_terrain_profile(
            distances_km=[0, 1, 2, 3, 4],
            elevations_m=[100, None, 150, float('nan'), 200])
        self.assertEqual(result['valid_sample_count'], 3)
        self.assertAlmostEqual(result['min_elevation_m'], 100.0)
        self.assertAlmostEqual(result['max_elevation_m'], 200.0)
        self.assertAlmostEqual(result['cumulative_ascent_m'], 100.0)
        self.assertAlmostEqual(result['cumulative_descent_m'], 0.0)
        self.assertIsNone(result['samples'][1]['elevation_m'])
        self.assertIsNone(result['samples'][3]['elevation_m'])

    def test_non_zero_origin_is_normalised(self):
        result = tp.generate_terrain_profile(
            distances_km=[10, 11, 12.5], elevations_m=[50, 60, 55])
        self.assertAlmostEqual(result['total_length_km'], 2.5)
        self.assertAlmostEqual(result['samples'][0]['distance_km'], 0.0)
        self.assertAlmostEqual(result['samples'][-1]['distance_km'], 2.5)

    def test_invalid_array_inputs(self):
        cases = (
            dict(distances_km=[0, 1], elevations_m=[1]),
            dict(distances_km=[0, 1, 2], elevations_m=[1, 2]),
            dict(distances_km=[0, 2, 1], elevations_m=[1, 2, 3]),
            dict(distances_km=[0, 0], elevations_m=[1, 2]),
            dict(distances_km=[0, 'x'], elevations_m=[1, 2]),
            dict(distances_km=[0, 1], elevations_m=[1, 'x']),
            dict(distances_km=[0, 1], elevations_m=[float('inf'), 2]),
        )
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(tp.TerrainProfileError):
                    tp.generate_terrain_profile(**kwargs)
        with self.assertRaises(tp.TerrainProfileError):
            tp.generate_terrain_profile(distances_km=[0, 1], elevations_m=[None, None])

    def test_mixed_input_modes_are_rejected(self):
        with self.assertRaises(tp.TerrainProfileError):
            tp.generate_terrain_profile(
                dem_path='a.tif', line_coords=[[0, 0], [1, 1]],
                distances_km=[0, 1], elevations_m=[1, 2])
        with self.assertRaises(tp.TerrainProfileError):
            tp.generate_terrain_profile()
        with self.assertRaises(tp.TerrainProfileError):
            tp.generate_terrain_profile(dem_path='a.tif')
        with self.assertRaises(tp.TerrainProfileError):
            tp.generate_terrain_profile(distances_km=[0, 1])

    def test_statistics_helper_validates(self):
        with self.assertRaises(tp.TerrainProfileError):
            tp.terrain_statistics([0, 1], [1])
        with self.assertRaises(tp.TerrainProfileError):
            tp.terrain_statistics([0, 1], [float('nan'), float('nan')])
        with self.assertRaises(tp.TerrainProfileError):
            tp.terrain_statistics([0, 1], [1, None])


# ==============================================================================================
# Publication-card layout, typography and hypsometric palette
# ==============================================================================================
class PublicationCardTests(unittest.TestCase):
    def _result(self, **overrides):
        options = dict(distances_km=PROFILE_DISTANCES,
                       elevations_m=PROFILE_ELEVATIONS)
        options.update(overrides)
        return tp.generate_terrain_profile(**options)

    def test_compact_layout_fills_eighty_percent_and_labels_are_safe(self):
        chart = self._result()['chart']
        self.assertTrue(chart['compact'])
        self.assertGreaterEqual(chart['plot_area_ratio'], 0.80)
        self.assertTrue(chart['endpoint_label_safe'])
        for key in ('start', 'end'):
            label = chart['endpoint_labels'][key]
            self.assertTrue(label['capsule'])
            box = label['box']
            self.assertLess(box[0], box[2])
            self.assertLess(box[1], box[3])
            self.assertGreaterEqual(box[0], chart['margins_px']['left'])
            self.assertLessEqual(
                box[2], chart['width_px'] - chart['margins_px']['right'] + 0.01)
            self.assertGreaterEqual(box[1], chart['margins_px']['top'])
            self.assertLessEqual(
                box[3], chart['height_px'] - chart['margins_px']['bottom'] + 0.01)
        start = chart['endpoint_labels']['start']['box']
        end = chart['endpoint_labels']['end']['box']
        self.assertTrue(start[2] <= end[0] or end[2] <= start[0]
                        or start[3] <= end[1] or end[3] <= start[1])

    def test_non_compact_has_larger_margins_and_smaller_plot(self):
        compact = self._result(compact=True)['chart']
        poster = self._result(compact=False)['chart']
        self.assertLess(poster['plot_area_ratio'], compact['plot_area_ratio'])
        self.assertGreater(poster['margins_px']['left'],
                           compact['margins_px']['left'])
        self.assertFalse(poster['compact'])

    def test_font_scale_scales_all_publication_fonts(self):
        base = self._result()['chart']['fonts_px']
        result = self._result(font_scale=1.35)
        scaled = result['chart']['fonts_px']
        for key in ('tick', 'unit', 'marker', 'endpoint', 'title'):
            self.assertAlmostEqual(scaled[key], base[key] * 1.35, places=6)
        self.assertAlmostEqual(result['parameters']['font_scale'], 1.35)

    def test_invalid_compact_and_font_scale(self):
        for kwargs in ({'compact': 'yes'}, {'compact': 1},
                       {'font_scale': 0.4}, {'font_scale': 3.1},
                       {'font_scale': 'big'}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(tp.TerrainProfileError):
                    self._result(**kwargs)

    def test_hypsometric_palette_is_three_stop_and_mirrored_alias(self):
        self.assertIn('hypsometric', tp.PALETTES)
        self.assertIn('nature_hypsometric', tp.PALETTES)
        self.assertEqual(tp.PALETTES['hypsometric']['gradient_stops'],
                         tp.PALETTES['nature_hypsometric']['gradient_stops'])
        self.assertEqual(len(tp.PALETTES['hypsometric']['gradient_stops']), 3)
        with tempfile.TemporaryDirectory() as folder:
            result = self._result(
                palette='hypsometric', title='Hypsometric',
                output_svg=str(Path(folder) / 'hyp.svg'))
            text = Path(result['outputs']['svg']).read_text(encoding='utf-8')
        self.assertEqual(text.count('<stop '), 3)
        self.assertIn('#C49C6C', text)  # ridge ochre
        self.assertIn('#BEDCD0', text)  # valley teal
        self.assertTrue(result['chart']['endpoint_label_safe'])

    def test_compact_title_is_inside_the_plot(self):
        compact = self._result(title='Study area', compact=True)['chart']
        self.assertTrue(compact['title_inside_plot'])
        self.assertLess(compact['margins_px']['top'], 30)
        poster = self._result(title='Study area', compact=False)['chart']
        self.assertFalse(poster['title_inside_plot'])
        self.assertGreater(poster['margins_px']['top'], 30)

    def test_chart_metrics_are_json_safe(self):
        result = self._result(
            title='A-A', markers=[{'distance_km': 1.5, 'label': 'Canyon'}])
        json.dumps(result['chart'])


# ==============================================================================================
# SVG renderer (standard library only)
# ==============================================================================================
class SvgTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.folder = Path(self.tempdir.name)

    def render(self, **overrides):
        options = dict(
            distances_km=PROFILE_DISTANCES, elevations_m=PROFILE_ELEVATIONS,
            output_svg=str(self.folder / 'profile.svg'))
        options.update(overrides)
        return tp.generate_terrain_profile(**options)

    def test_svg_is_well_formed_and_contains_expected_elements(self):
        result = self.render(
            title="A-A' Profile",
            markers=[{'distance_km': 1.5, 'label': 'Yellow River'}])
        path = Path(result['outputs']['svg'])
        self.assertTrue(path.is_file())
        text = path.read_text(encoding='utf-8')
        root = ElementTree.fromstring(text)
        self.assertEqual(root.tag, SVG_NS + 'svg')
        self.assertEqual(root.attrib['width'], '1400')
        self.assertEqual(root.attrib['height'], '460')
        self.assertEqual(root.attrib['viewBox'], '0 0 1400 460')
        self.assertIn('<polygon', text)
        self.assertIn('<path', text)
        self.assertIn('terrain-fill', text)
        self.assertIn("A'", text)
        self.assertIn('Yellow River', text)
        self.assertIn('Distance (km)', text)
        self.assertIn('Elevation (m)', text)
        self.assertEqual(text.count('fill-opacity="0.97"'), 2)
        self.assertIn('paint-order="stroke"', text)
        title = root.find(SVG_NS + 'title')
        self.assertIsNotNone(title)
        self.assertEqual(title.text, "A-A' Profile")

    def test_svg_custom_colours_and_palette(self):
        custom = self.render(fill_rgb=[10, 20, 30], line_rgb=[1, 2, 3],
                             output_svg=str(self.folder / 'custom.svg'))
        text = Path(custom['outputs']['svg']).read_text(encoding='utf-8')
        self.assertIn('#0A141E', text)
        self.assertIn('#010203', text)
        caramel = self.render(palette='caramel',
                              output_svg=str(self.folder / 'caramel.svg'))
        caramel_text = Path(caramel['outputs']['svg']).read_text(encoding='utf-8')
        self.assertIn('#CCA883', caramel_text)
        self.assertNotEqual(text, caramel_text)

    def test_svg_gap_creates_multiple_filled_runs(self):
        result = self.render(
            distances_km=[0, 1, 2, 3, 4, 5],
            elevations_m=[100, 110, None, 150, 120, 200],
            output_svg=str(self.folder / 'gap.svg'))
        text = Path(result['outputs']['svg']).read_text(encoding='utf-8')
        self.assertGreaterEqual(text.count('<polygon'), 2)
        self.assertGreaterEqual(text.count('<path'), 2)

    def test_svg_escapes_xml_text(self):
        result = self.render(
            title='Elevation <A&B>',
            markers=[{'distance_km': 2.0, 'label': 'Creek & Ridge'}],
            output_svg=str(self.folder / 'escape.svg'))
        text = Path(result['outputs']['svg']).read_text(encoding='utf-8')
        self.assertIn('&lt;A&amp;B&gt;', text)
        self.assertIn('Creek &amp; Ridge', text)
        root = ElementTree.fromstring(text)
        self.assertEqual(root.find(SVG_NS + 'title').text, 'Elevation <A&B>')

    def test_svg_labels_and_sizes_are_configurable(self):
        result = self.render(
            start_label='甲', end_label='甲′', width_px=640, height_px=220,
            output_svg=str(self.folder / 'small.svg'))
        text = Path(result['outputs']['svg']).read_text(encoding='utf-8')
        root = ElementTree.fromstring(text)
        self.assertEqual(root.attrib['width'], '640')
        self.assertEqual(root.attrib['height'], '220')
        self.assertIn('甲', text)
        self.assertIn('甲′', text)

    def test_marker_outside_profile_is_rejected(self):
        with self.assertRaises(tp.TerrainProfileError):
            self.render(markers=[{'distance_km': 12.5, 'label': 'Too far'}])

    def test_output_path_suffix_is_validated(self):
        with self.assertRaises(tp.TerrainProfileError):
            tp.generate_terrain_profile(
                distances_km=PROFILE_DISTANCES, elevations_m=PROFILE_ELEVATIONS,
                output_svg=str(self.folder / 'profile.txt'))


# ==============================================================================================
# PNG renderer (lazy Pillow)
# ==============================================================================================
@unittest.skipUnless(HAS_PIL, 'Pillow is required for the PNG renderer tests')
class PngTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.folder = Path(self.tempdir.name)

    def test_png_dimensions_dpi_and_content(self):
        result = tp.generate_terrain_profile(
            distances_km=PROFILE_DISTANCES, elevations_m=PROFILE_ELEVATIONS,
            output_png=str(self.folder / 'profile.png'),
            width_px=640, height_px=220, dpi=300,
            title="A-A' Profile",
            markers=[{'distance_km': 1.5, 'label': 'River'}])
        path = Path(result['outputs']['png'])
        self.assertTrue(path.is_file())
        with Image.open(path) as image:
            self.assertEqual(image.size, (640, 220))
            self.assertEqual(image.format, 'PNG')
            dpi = image.info.get('dpi')
            self.assertIsNotNone(dpi)
            self.assertAlmostEqual(dpi[0], 300, delta=1.0)
            extrema = image.convert('RGB').getextrema()
            self.assertFalse(
                all(channel == (255, 255) for channel in extrema), extrema)

    def test_png_default_dimensions(self):
        result = tp.generate_terrain_profile(
            distances_km=[0, 1, 2], elevations_m=[100, 200, 150],
            output_png=str(self.folder / 'default.png'))
        with Image.open(result['outputs']['png']) as image:
            self.assertEqual(image.size, (1400, 460))


class PngFallbackTests(unittest.TestCase):
    def test_png_without_pillow_raises_a_clear_fallback(self):
        """Runs even on a Pillow-less CI runner: the error path must stay clear."""
        real_import = __import__
        with tempfile.TemporaryDirectory() as folder:
            png_path = Path(folder) / 'blocked.png'
            with unittest.mock.patch(
                    'builtins.__import__',
                    side_effect=block_missing_imports(real_import)):
                with self.assertRaises(tp.TerrainProfileError) as caught:
                    tp.generate_terrain_profile(
                        distances_km=PROFILE_DISTANCES, elevations_m=PROFILE_ELEVATIONS,
                        output_png=str(png_path))
            message = str(caught.exception)
            self.assertIn('Pillow', message)
            self.assertIn('output_svg', message)
            self.assertFalse(png_path.exists())


# ==============================================================================================
# DEM GeoTIFF sampling (skipped without GDAL)
# ==============================================================================================
@unittest.skipUnless(HAS_GDAL, 'osgeo.gdal/osr is required for DEM profile tests')
class DemProfileTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.folder = Path(self.tempdir.name)
        self.geotransform = (1000.0, 100.0, 0.0, 5000.0, 0.0, -100.0)

    def test_diagonal_bilinear_sampling_matches_an_exact_plane(self):
        path = write_dem(self.folder / 'plane.tif', plane_values(30, 40),
                         self.geotransform)
        result = tp.generate_terrain_profile(
            dem_path=str(path), line_coords=[[1050.0, 4950.0], [3050.0, 3950.0]],
            n_samples=50)
        self.assertEqual(result['mode'], 'dem')
        self.assertEqual(result['valid_sample_count'], 50)
        self.assertAlmostEqual(result['total_length_km'],
                               math.hypot(2000.0, 1000.0) / 1000.0, places=9)
        self.assertEqual(result['distance_basis'], 'projected')
        self.assertTrue(result['crs'])
        self.assertEqual(len(result['samples']), 50)
        self.assertAlmostEqual(result['samples'][0]['distance_km'], 0.0)
        self.assertAlmostEqual(result['samples'][-1]['distance_km'],
                               result['total_length_km'], places=9)
        max_error = 0.0
        for sample in result['samples']:
            expected = plane_elevation(sample['x'], sample['y'])
            max_error = max(max_error, abs(expected - sample['elevation_m']))
        self.assertLess(max_error, 1e-6)
        self.assertAlmostEqual(result['samples'][0]['x'], 1050.0)
        self.assertAlmostEqual(result['samples'][-1]['x'], 3050.0)

    def test_multivertex_polyline_length_and_sample_count(self):
        path = write_dem(self.folder / 'plane.tif', plane_values(30, 40),
                         self.geotransform)
        result = tp.generate_terrain_profile(
            dem_path=str(path),
            line_coords=[[1050.0, 4950.0], [2050.0, 4450.0], [3050.0, 3950.0]],
            n_samples=31)
        expected = 2.0 * math.hypot(1000.0, 500.0) / 1000.0
        self.assertAlmostEqual(result['total_length_km'], expected, places=9)
        self.assertEqual(len(result['samples']), 31)
        self.assertAlmostEqual(result['samples'][-1]['distance_km'], expected,
                               places=9)

    def test_nodata_is_skipped_and_reported(self):
        values = plane_values(30, 40)
        values[3:7, 10:15] = -9999.0
        path = write_dem(self.folder / 'nodata.tif', values, self.geotransform)
        result = tp.generate_terrain_profile(
            dem_path=str(path), line_coords=[[1050.0, 4950.0], [3050.0, 3950.0]],
            n_samples=50)
        self.assertLess(result['valid_sample_count'], 50)
        self.assertTrue(any('NoData' in warning for warning in result['warnings']))
        invalid = [sample for sample in result['samples']
                   if sample['elevation_m'] is None]
        self.assertTrue(invalid)
        self.assertEqual(result['valid_sample_count'],
                         50 - len(invalid))
        self.assertGreaterEqual(result['relief_m'], 0.0)

    def test_line_outside_the_dem_raises(self):
        path = write_dem(self.folder / 'plane.tif', plane_values(30, 40),
                         self.geotransform)
        with self.assertRaises(tp.TerrainProfileError) as caught:
            tp.generate_terrain_profile(
                dem_path=str(path), line_coords=[[0.0, 0.0], [100.0, 100.0]])
        self.assertIn('outside', str(caught.exception))

    def test_nodata_override_makes_flagged_values_valid(self):
        values = np.full((30, 40), 500.0, dtype=np.float64)
        path = write_dem(self.folder / 'flagged.tif', values, self.geotransform,
                         nodata=500.0)
        with self.assertRaises(tp.TerrainProfileError):
            tp.generate_terrain_profile(
                dem_path=str(path), line_coords=[[1050.0, 4950.0], [3050.0, 3950.0]],
                n_samples=20)
        result = tp.generate_terrain_profile(
            dem_path=str(path), line_coords=[[1050.0, 4950.0], [3050.0, 3950.0]],
            n_samples=20, nodata_value=-9999.0)
        self.assertEqual(result['valid_sample_count'], 20)
        self.assertAlmostEqual(result['min_elevation_m'], 500.0)

    def test_coords_wgs84_reprojection(self):
        source = osr.SpatialReference()
        source.ImportFromEPSG(4326)
        source.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
        target = osr.SpatialReference()
        target.ImportFromEPSG(3857)
        transform = osr.CoordinateTransformation(source, target)
        start = transform.TransformPoint(109.8, 35.1)
        end = transform.TransformPoint(110.0, 35.3)
        geotransform = (start[0] - 5000.0, 1000.0, 0.0, end[1] + 5000.0, 0.0, -1000.0)
        values = np.full((60, 60), 800.0, dtype=np.float64)
        path = write_dem(self.folder / 'mercator.tif', values, geotransform,
                         epsg=3857)
        result = tp.generate_terrain_profile(
            dem_path=str(path), coords_wgs84=True,
            line_coords=[[109.8, 35.1], [110.0, 35.3]], n_samples=25)
        self.assertEqual(result['valid_sample_count'], 25)
        self.assertEqual(result['distance_basis'], 'projected')
        self.assertAlmostEqual(result['samples'][0]['x'], start[0], places=6)
        self.assertAlmostEqual(result['samples'][0]['y'], start[1], places=6)
        self.assertAlmostEqual(result['samples'][-1]['x'], end[0], places=6)
        self.assertAlmostEqual(result['samples'][-1]['y'], end[1], places=6)
        self.assertAlmostEqual(result['min_elevation_m'], 800.0, places=4)

    def test_coords_wgs84_requires_a_dem_crs(self):
        path = write_dem(self.folder / 'no_crs.tif', plane_values(10, 10),
                         self.geotransform, epsg=None)
        with self.assertRaises(tp.TerrainProfileError) as caught:
            tp.generate_terrain_profile(
                dem_path=str(path), coords_wgs84=True,
                line_coords=[[109.0, 35.0], [109.1, 35.1]])
        self.assertIn('coordinate reference system', str(caught.exception))

    def test_geographic_dem_uses_an_approximate_metric_length(self):
        values = np.full((40, 40), 500.0, dtype=np.float64)
        path = write_dem(self.folder / 'geographic.tif', values,
                         (109.0, 0.01, 0.0, 36.0, 0.0, -0.01), epsg=4326)
        result = tp.generate_terrain_profile(
            dem_path=str(path), coords_wgs84=True,
            line_coords=[[109.05, 35.95], [109.35, 35.65]], n_samples=20)
        self.assertEqual(result['distance_basis'], 'geographic_approx')
        self.assertTrue(any('geographic CRS' in warning
                            for warning in result['warnings']))
        self.assertGreater(result['total_length_km'], 40.0)
        self.assertLess(result['total_length_km'], 46.0)
        self.assertEqual(result['valid_sample_count'], 20)
        self.assertAlmostEqual(result['samples'][0]['x'], 109.05, places=6)
        self.assertAlmostEqual(result['samples'][0]['y'], 35.95, places=6)

    def test_missing_dem_file_raises(self):
        with self.assertRaises(tp.TerrainProfileError):
            tp.generate_terrain_profile(
                dem_path=str(self.folder / 'missing.tif'),
                line_coords=[[0, 0], [1, 1]])


# ==============================================================================================
# Dependency isolation
# ==============================================================================================
class DependencyIsolationTests(unittest.TestCase):
    def test_module_level_imports_are_stdlib_plus_numpy_only(self):
        source = Path(tp.__file__).read_text(encoding='utf-8')
        tree = ast.parse(source)
        allowed = {'__future__', 'argparse', 'io', 'json', 'math', 'os', 'sys',
                   'pathlib', 'xml', 'numpy'}
        forbidden = {'osgeo', 'scipy', 'shapely', 'pyproj', 'sklearn', 'geopandas',
                     'rasterio', 'arcpy', 'PIL', 'requests', 'matplotlib', 'pandas'}
        for node in tree.body:
            roots = []
            if isinstance(node, ast.Import):
                roots = [alias.name.split('.')[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                roots = [(node.module or '').split('.')[0]]
            for root in roots:
                self.assertIn(root, allowed, 'unexpected top-level import %r' % root)
                self.assertNotIn(root, forbidden)

    def test_importing_the_module_loads_neither_gdal_nor_pillow(self):
        code = (
            "import sys\n"
            "sys.path.insert(0, 'src')\n"
            "import geocarto_pro.terrain_profile as tp\n"
            "assert 'osgeo' not in sys.modules, sorted(sys.modules)\n"
            "assert 'PIL' not in sys.modules, sorted(sys.modules)\n"
            "print('clean-import')\n"
        )
        completed = run_python(code)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), 'clean-import')

    def test_array_mode_and_svg_run_with_gdal_and_pillow_blocked(self):
        real_import = __import__
        with tempfile.TemporaryDirectory() as folder:
            with unittest.mock.patch(
                    'builtins.__import__',
                    side_effect=block_missing_imports(real_import)):
                result = tp.generate_terrain_profile(
                    distances_km=PROFILE_DISTANCES, elevations_m=PROFILE_ELEVATIONS,
                    output_svg=str(Path(folder) / 'offline.svg'))
            self.assertTrue(Path(result['outputs']['svg']).is_file())
            self.assertAlmostEqual(result['relief_m'], 80.0)

    def test_dem_mode_without_gdal_raises_a_clear_error(self):
        real_import = __import__
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'fake.tif'
            path.write_bytes(b'not a real raster')
            with unittest.mock.patch(
                    'builtins.__import__',
                    side_effect=block_missing_imports(real_import)):
                with self.assertRaises(tp.TerrainProfileError) as caught:
                    tp.generate_terrain_profile(
                        dem_path=str(path), line_coords=[[0, 0], [1, 1]])
        self.assertIn('osgeo.gdal', str(caught.exception))
        self.assertIn('array mode', str(caught.exception))


# ==============================================================================================
# Tool schema / CLI
# ==============================================================================================
class ToolSchemaTests(unittest.TestCase):
    def test_schema_contract(self):
        schema = tp.TERRAIN_PROFILE_TOOL_SCHEMA
        self.assertEqual(schema['name'], 'generate_terrain_profile')
        self.assertIn('DEM', schema['description'])
        self.assertIn('SVG', schema['description'])
        self.assertIn('A-A', schema['description'])
        input_schema = schema['inputSchema']
        self.assertEqual(input_schema['required'], [])
        self.assertFalse(input_schema['additionalProperties'])
        self.assertEqual(len(input_schema['oneOf']), 2)
        properties = input_schema['properties']
        for key in ('dem_path', 'line_coords', 'coords_wgs84', 'n_samples',
                    'distances_km', 'elevations_m', 'output_svg', 'output_png',
                    'width_px', 'height_px', 'dpi', 'title', 'start_label',
                    'end_label', 'markers', 'palette', 'fill_rgb', 'line_rgb',
                    'nodata_value'):
            self.assertIn(key, properties)
        self.assertEqual(properties['n_samples']['default'], 200)
        self.assertEqual(properties['width_px']['default'], 1400)
        self.assertEqual(properties['height_px']['default'], 460)
        self.assertEqual(properties['dpi']['default'], 300)
        self.assertEqual(properties['compact']['default'], True)
        self.assertEqual(properties['font_scale']['default'], 1.0)
        self.assertEqual(properties['coords_wgs84']['default'], False)
        self.assertEqual(properties['palette']['enum'], sorted(tp.PALETTES))
        self.assertIn('hypsometric', properties['palette']['enum'])
        self.assertIn('nature_hypsometric', properties['palette']['enum'])
        self.assertIsInstance(json.dumps(schema), str)


class CliTests(unittest.TestCase):
    def test_help(self):
        completed = subprocess.run(
            [sys.executable, str(ROOT / 'scripts' / 'terrain_profile.py'), '--help'],
            cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8',
            timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn('usage:', completed.stdout.lower())

    def test_cli_analyses_a_json_request(self):
        with tempfile.TemporaryDirectory() as folder:
            svg_path = Path(folder) / 'cli.svg'
            request = Path(folder) / 'request.json'
            request.write_text(json.dumps({
                'distances_km': PROFILE_DISTANCES,
                'elevations_m': PROFILE_ELEVATIONS,
                'output_svg': str(svg_path),
                'markers': [{'distance_km': 2.0, 'label': 'Pass'}],
            }), encoding='utf-8')
            completed = subprocess.run(
                [sys.executable, str(ROOT / 'scripts' / 'terrain_profile.py'),
                 str(request), '--compact', '--width-px', '640'],
                cwd=str(ROOT), capture_output=True, text=True, encoding='utf-8',
                timeout=60)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertTrue(svg_path.is_file())
            payload = json.loads(completed.stdout)
            self.assertEqual(payload['mode'], 'arrays')
            self.assertAlmostEqual(payload['relief_m'], 80.0)
            self.assertEqual(payload['parameters']['width_px'], 640)
            self.assertTrue(Path(payload['outputs']['svg']).is_file())

    def test_cli_request_and_flag_control_compact_profile(self):
        with tempfile.TemporaryDirectory() as folder:
            request = Path(folder) / 'request.json'
            request.write_text(json.dumps({
                'distances_km': PROFILE_DISTANCES,
                'elevations_m': PROFILE_ELEVATIONS,
                'compact': False,
            }), encoding='utf-8')
            script = [sys.executable, str(ROOT / 'scripts' / 'terrain_profile.py'),
                      str(request), '--compact']
            poster = subprocess.run(script, cwd=str(ROOT), capture_output=True,
                                    text=True, encoding='utf-8', timeout=60)
            self.assertEqual(poster.returncode, 0, poster.stderr)
            self.assertFalse(json.loads(poster.stdout)['parameters']['compact'])
            forced = subprocess.run(script + ['--compact-profile'], cwd=str(ROOT),
                                    capture_output=True, text=True, encoding='utf-8',
                                    timeout=60)
            self.assertEqual(forced.returncode, 0, forced.stderr)
            self.assertTrue(json.loads(forced.stdout)['parameters']['compact'])


if __name__ == '__main__':
    unittest.main()
