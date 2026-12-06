"""Offline unit tests for the T21 long time-series spatiotemporal evolution engine.

The point/weight core, weighted centroid, migration azimuths, 1-sigma SDE and
NumPy-only Gaussian KDE run with no GDAL and no arcpy at all.  Raster/vector
input and Shapefile/GeoTIFF export are skipped when ``osgeo`` is absent, exactly
like ``tests/test_cloud_cog.py`` and ``tests/test_admin_boundary.py``.
"""

import ast
import json
import math
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts import spatial_evolution as se  # noqa: E402

try:  # ArcGIS Pro Python ships GDAL; the minimal CI image does not
    from osgeo import gdal, ogr, osr
    if hasattr(gdal, "DontUseExceptions"):
        gdal.DontUseExceptions()
    HAS_GDAL = True
except ImportError:  # pragma: no cover - exercised on GDAL-less runners
    gdal = ogr = osr = None
    HAS_GDAL = False


def points_period(year, points):
    return {"year": year, "points": points}


def analyze(periods, **kwargs):
    return se.analyze_spatiotemporal_evolution(periods, **kwargs)


def run_python(code, timeout=60):
    return subprocess.run(
        [sys.executable, "-c", code], cwd=str(ROOT), capture_output=True,
        text=True, encoding="utf-8", timeout=timeout,
    )


def block_osgeo_import(real_import):
    def blocked(name, *args, **kwargs):
        if name == "osgeo" or name.startswith("osgeo."):
            raise ImportError("No module named osgeo")
        return real_import(name, *args, **kwargs)
    return blocked


# ==============================================================================================
# Input validation
# ==============================================================================================
class InputValidationTests(unittest.TestCase):
    def test_rejects_empty_or_non_sequence_snapshots(self):
        for value in (None, [], (), {"year": 2000}):
            with self.assertRaises(se.SpatialEvolutionError):
                analyze(value)

    def test_requires_integer_year_and_unique_years(self):
        with self.assertRaises(se.SpatialEvolutionError):
            analyze([{"points": [[0, 0]]}])
        with self.assertRaises(se.SpatialEvolutionError):
            analyze([{"year": "2000", "points": [[0, 0]]}])
        with self.assertRaises(se.SpatialEvolutionError):
            analyze([{"year": True, "points": [[0, 0]]}])
        with self.assertRaises(se.SpatialEvolutionError):
            analyze([points_period(2000, [[0, 0]]), points_period(2000, [[1, 1]])])

    def test_requires_exactly_one_source_per_period(self):
        with self.assertRaises(se.SpatialEvolutionError):
            analyze([{"year": 2000}])
        with self.assertRaises(se.SpatialEvolutionError):
            analyze([{"year": 2000, "points": [[0, 0]], "raster_path": "x.tif"}])

    def test_point_shapes_weights_and_finiteness(self):
        bad_cases = (
            [{"year": 2000, "points": []}],
            [{"year": 2000, "points": [[0, 0, 1, 2]]}],
            [{"year": 2000, "points": ["nope"]}],
            [{"year": 2000, "points": [[0, 0, -1]]}],
            [{"year": 2000, "points": [[float("nan"), 0]]}],
            [{"year": 2000, "points": [{"x": 1}]}],
        )
        for snapshots in bad_cases:
            with self.subTest(snapshots=snapshots):
                with self.assertRaises(se.SpatialEvolutionError):
                    analyze(snapshots)

    def test_numeric_options_are_validated(self):
        periods = [points_period(2000, [[0, 0]])]
        for kwargs in ({"min_value": "x"}, {"unit_scale": float("inf")},
                       {"unit_scale": 0}, {"unit_scale": -2},
                       {"kde_bandwidth_m": 0}, {"kde_bandwidth_m": -1},
                       {"kde_grid_size": 1}, {"kde_grid_size": 5000},
                       {"ellipse_vertices": 3}, {"ellipse_vertices": 1000}):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(se.SpatialEvolutionError):
                    analyze(periods, **kwargs)

    def test_single_period_is_allowed_with_unit_ratios(self):
        result = analyze([points_period(2000, [[0, 0, 2], [10, 10, 2]])])
        period = result["periods"][0]
        self.assertEqual(period["expansion_ratio"], 1.0)
        self.assertEqual(result["migration"]["segments"], [])

    def test_schema_contract(self):
        schema = se.SPATIAL_EVOLUTION_TOOL_SCHEMA
        self.assertEqual(schema["name"], "analyze_spatiotemporal_evolution")
        self.assertIn("KDE", schema["description"])
        self.assertIn("SDE", schema["description"].upper())
        self.assertIn("raster", schema["description"])
        self.assertIn("points", schema["description"])
        self.assertEqual(schema["inputSchema"]["required"], ["snapshots"])
        self.assertFalse(schema["inputSchema"]["additionalProperties"])
        properties = schema["inputSchema"]["properties"]
        for key in ("snapshots", "min_value", "unit_scale", "weight_field",
                    "kde_bandwidth_m", "kde_grid_size", "ellipse_vertices",
                    "output_dir", "crs"):
            self.assertIn(key, properties)
        self.assertEqual(properties["ellipse_vertices"]["default"], 72)
        self.assertEqual(properties["kde_grid_size"]["default"], 128)
        self.assertIsInstance(json.dumps(schema), str)


# ==============================================================================================
# Point/weight summaries
# ==============================================================================================
class PointStatisticsTests(unittest.TestCase):
    def test_weighted_centroid_and_expansion_ratio(self):
        result = analyze([
            points_period(1975, [[0, 0, 1], [10, 0, 3]]),
            points_period(2025, [[0, 0, 2], [20, 0, 6]]),
        ])
        first, second = result["periods"]
        self.assertAlmostEqual(first["centroid"]["x"], 7.5)
        self.assertAlmostEqual(first["centroid"]["y"], 0.0)
        self.assertAlmostEqual(second["centroid"]["x"], 15.0)
        self.assertAlmostEqual(first["total_value"], 4.0)
        self.assertAlmostEqual(second["total_value"], 8.0)
        self.assertAlmostEqual(second["expansion_ratio"], 2.0)
        self.assertEqual(result["baseline"]["year"], 1975)
        self.assertEqual(first["observation_count"], 2)

    def test_convex_hull_area_and_coverage(self):
        square = analyze([points_period(2000, [
            [0, 0], [0, 1000], [1000, 0], [1000, 1000]])])["periods"][0]
        self.assertAlmostEqual(square["total_area_km2"], 1.0)
        self.assertAlmostEqual(square["coverage_ratio"], 1.0)
        triangle = analyze([points_period(2000, [
            [0, 0], [1000, 0], [0, 1000]])])["periods"][0]
        self.assertAlmostEqual(triangle["total_area_km2"], 0.5)
        self.assertAlmostEqual(triangle["coverage_ratio"], 0.5)
        collinear = analyze([points_period(2000, [
            [0, 0], [1000, 0], [2000, 0]])])["periods"][0]
        self.assertEqual(collinear["total_area_km2"], 0.0)

    def test_min_value_unit_scale_and_zero_weights(self):
        snapshots = [points_period(2000, [[0, 0, 1], [10, 0, 1], [100, 0, 100]])]
        filtered = analyze(snapshots, min_value=50)["periods"][0]
        self.assertEqual(filtered["point_count"], 3)
        self.assertEqual(filtered["observation_count"], 1)
        self.assertAlmostEqual(filtered["total_value"], 100.0)
        self.assertAlmostEqual(filtered["centroid"]["x"], 100.0)

        scaled = analyze([points_period(2000, [[0, 0, 1], [10, 0, 3]])],
                         unit_scale=2.5)["periods"][0]
        self.assertAlmostEqual(scaled["total_value"], 10.0)
        self.assertAlmostEqual(scaled["centroid"]["x"], 7.5)

        zero = analyze([points_period(2000, [[0, 0, 0], [10, 0, 1]])])["periods"][0]
        self.assertEqual(zero["point_count"], 2)
        self.assertEqual(zero["observation_count"], 1)
        self.assertAlmostEqual(zero["centroid"]["x"], 10.0)
        self.assertEqual(zero["bbox_area_km2"], 0.0)
        self.assertEqual(zero["total_area_km2"], 0.0)

    def test_empty_period_degrades_without_crashing(self):
        result = analyze([
            points_period(2000, [[0, 0, 0], [10, 0, 0]]),
            points_period(2020, [[0, 0, 1], [10, 0, 1]]),
        ])
        first, second = result["periods"]
        self.assertEqual(first["total_value"], 0.0)
        self.assertIsNone(first["centroid"])
        self.assertIsNone(first["expansion_ratio"])
        self.assertIsNone(second["expansion_ratio"])
        self.assertIsNone(result["migration"]["segments"][0]["distance_m"])
        self.assertEqual(result["sde"]["periods"][0]["year"], 2020)

    def test_all_zero_periods_raise_a_clear_error(self):
        with self.assertRaises(se.SpatialEvolutionError) as caught:
            analyze([points_period(2000, [[0, 0, 0]])])
        self.assertIn("positive weight", str(caught.exception))


# ==============================================================================================
# Migration track
# ==============================================================================================
class MigrationTests(unittest.TestCase):
    def _segment(self, start, end, duration=10):
        result = analyze([points_period(2000, [start]),
                          points_period(2000 + duration, [end])])
        return result["migration"]["segments"][0]

    def test_north_clockwise_azimuths(self):
        cases = (((0, 0), (0, 1000), 0.0),
                 ((0, 0), (1000, 0), 90.0),
                 ((0, 0), (0, -1000), 180.0),
                 ((0, 0), (-1000, 0), 270.0),
                 ((0, 0), (1000, 1000), 45.0),
                 ((0, 0), (-1000, 1000), 315.0))
        for start, end, azimuth in cases:
            with self.subTest(end=end):
                segment = self._segment(start, end)
                expected = math.hypot(end[0] - start[0], end[1] - start[1])
                self.assertAlmostEqual(segment["distance_m"], expected)
                self.assertAlmostEqual(segment["azimuth_deg"] % 360.0, azimuth)

    def test_distance_units_velocity_and_cumulative_track(self):
        result = analyze([
            points_period(2000, [[0, 0]]),
            points_period(2010, [[0, 1000]]),
            points_period(2020, [[0, 3000]]),
        ])
        migration = result["migration"]
        self.assertEqual(len(migration["segments"]), 2)
        self.assertAlmostEqual(migration["segments"][0]["distance_m"], 1000.0)
        self.assertAlmostEqual(migration["segments"][1]["distance_m"], 2000.0)
        self.assertAlmostEqual(migration["cumulative_distance_m"], 3000.0)
        self.assertAlmostEqual(migration["cumulative_distance_km"], 3.0)
        self.assertAlmostEqual(migration["segments"][0]["velocity_km_per_year"], 0.1)
        self.assertAlmostEqual(migration["net"]["distance_m"], 3000.0)
        self.assertEqual(migration["net"]["azimuth_deg"], 0.0)
        self.assertEqual([item["year"] for item in result["centroid_track"]],
                         [2000, 2010, 2020])

    def test_net_azimuth_differs_from_sum_of_segments(self):
        result = analyze([
            points_period(2000, [[0, 0]]),
            points_period(2010, [[1000, 0]]),
            points_period(2020, [[1000, 1000]]),
        ])
        net = result["migration"]["net"]
        self.assertAlmostEqual(net["distance_m"], math.hypot(1000, 1000))
        self.assertAlmostEqual(net["azimuth_deg"], 45.0)
        self.assertAlmostEqual(result["migration"]["cumulative_distance_m"], 2000.0)

    def test_migration_azimuth_helper(self):
        self.assertEqual(se.migration_azimuth(0, 1), 0.0)
        self.assertEqual(se.migration_azimuth(1, 0), 90.0)
        self.assertEqual(se.migration_azimuth(0, -1), 180.0)
        self.assertEqual(se.migration_azimuth(-1, 0), 270.0)
        self.assertEqual(se.migration_azimuth(0, 0), 0.0)


# ==============================================================================================
# 1-sigma weighted standard deviational ellipse
# ==============================================================================================
class SdeTests(unittest.TestCase):
    def test_axis_aligned_ellipse_axes_orientation_and_ring(self):
        result = analyze([points_period(2000, [
            [-2, 0], [2, 0], [0, -0.5], [0, 0.5]])])
        ellipse = result["sde"]["periods"][0]
        self.assertAlmostEqual(ellipse["semi_major_m"], math.sqrt(2.0))
        self.assertAlmostEqual(ellipse["semi_minor_m"], math.sqrt(0.125))
        self.assertAlmostEqual(ellipse["azimuth_deg"], 90.0)
        self.assertAlmostEqual(ellipse["flattening"], 0.75)
        self.assertEqual(ellipse["vertex_count"], 72)
        ring = ellipse["ring"]
        self.assertEqual(len(ring), 73)
        self.assertEqual(ring[0], ring[-1])
        xs = [point[0] for point in ring]
        ys = [point[1] for point in ring]
        self.assertAlmostEqual(max(xs), math.sqrt(2.0))
        self.assertAlmostEqual(min(xs), -math.sqrt(2.0))
        self.assertAlmostEqual(max(ys), math.sqrt(0.125))
        self.assertAlmostEqual(min(ys), -math.sqrt(0.125))

    def test_north_major_axis(self):
        ellipse = analyze([points_period(2000, [
            [0, -2], [0, 2], [-0.5, 0], [0.5, 0]])])["sde"]["periods"][0]
        self.assertAlmostEqual(ellipse["azimuth_deg"], 0.0)
        self.assertAlmostEqual(ellipse["semi_major_m"], math.sqrt(2.0))

    def test_rotated_major_axis_and_one_sigma_calibration(self):
        angle = math.radians(30.0)
        dx, dy = 2.0 * math.sin(angle), 2.0 * math.cos(angle)
        ellipse = analyze([points_period(2000, [[-dx, -dy], [dx, dy]])])["sde"]["periods"][0]
        self.assertAlmostEqual(ellipse["azimuth_deg"], 30.0)
        self.assertAlmostEqual(ellipse["semi_major_m"], 2.0)
        self.assertAlmostEqual(ellipse["semi_minor_m"], 0.0)
        self.assertAlmostEqual(ellipse["flattening"], 1.0)

        calibration = analyze([points_period(2000, [[-1000, 0], [1000, 0]])])
        self.assertAlmostEqual(
            calibration["sde"]["periods"][0]["semi_major_m"], 1000.0)

    def test_ring_helper_is_closed_and_rotates(self):
        ring = se.sde_ellipse_ring(100.0, 200.0, 50.0, 20.0, 90.0, 8)
        self.assertEqual(len(ring), 9)
        self.assertEqual(ring[0], ring[-1])
        xs = [point[0] for point in ring]
        ys = [point[1] for point in ring]
        self.assertAlmostEqual(max(xs), 150.0)
        self.assertAlmostEqual(min(xs), 50.0)
        self.assertAlmostEqual(max(ys), 220.0)
        self.assertAlmostEqual(min(ys), 180.0)
        with self.assertRaises(se.SpatialEvolutionError):
            se.sde_ellipse_ring(0, 0, 10, 5, 0, 3)

    def test_single_sample_has_no_ellipse(self):
        result = analyze([points_period(2000, [[5, 5]])])
        self.assertEqual(result["sde"]["periods"], [])


# ==============================================================================================
# NumPy-only Gaussian KDE
# ==============================================================================================
class KdeTests(unittest.TestCase):
    def test_conservation_and_grid_metadata(self):
        kde = se.gaussian_kde_grid([0.0, 1000.0], [0.0, 0.0], [3.0, 7.0],
                                   bandwidth=100.0, grid_size=33)
        self.assertAlmostEqual(kde["density_sum"], 10.0, places=9)
        self.assertAlmostEqual(kde["total_weight"], 10.0)
        self.assertAlmostEqual(sum(sum(row) for row in kde["density"]), 10.0, places=9)
        self.assertEqual(kde["rows"], 13)
        self.assertEqual(kde["cols"], 33)
        self.assertAlmostEqual(kde["density_centroid"]["x"], 700.0, delta=2 * kde["cell_size_m"])

    def test_single_point_is_symmetric_with_peak_at_center(self):
        kde = se.gaussian_kde_grid([0.0], [0.0], [5.0], bandwidth=100.0, grid_size=33)
        density = np.asarray(kde["density"])
        self.assertAlmostEqual(kde["density_sum"], 5.0, places=9)
        self.assertTrue(np.allclose(density, density[::-1, ::-1], atol=1e-12))
        peak = kde["peak"]
        self.assertAlmostEqual(peak["x"], 0.0, delta=1e-9)
        self.assertAlmostEqual(peak["y"], 0.0, delta=1e-9)

    def test_explicit_bbox_is_respected(self):
        kde = se.gaussian_kde_grid([500.0], [500.0], [4.0], bandwidth=50.0,
                                   grid_size=10, bbox=[0.0, 0.0, 1000.0, 1000.0])
        self.assertEqual(kde["rows"], 10)
        self.assertEqual(kde["cols"], 10)
        self.assertEqual(kde["bbox"], [0.0, 0.0, 1000.0, 1000.0])
        self.assertAlmostEqual(kde["density_sum"], 4.0, places=9)

    def test_matrix_can_be_omitted(self):
        kde = se.gaussian_kde_grid([0.0], [0.0], [1.0], bandwidth=10.0, grid_size=9,
                                   include_matrix=False)
        self.assertIsNone(kde["density"])
        self.assertFalse(kde["density_embedded"])
        self.assertAlmostEqual(kde["density_sum"], 1.0, places=9)

    def test_invalid_inputs(self):
        for kwargs in (
                {"xs": [], "ys": [], "weights": [], "bandwidth": 10},
                {"xs": [0.0], "ys": [0.0], "weights": [0.0], "bandwidth": 10},
                {"xs": [0.0], "ys": [0.0], "weights": [1.0], "bandwidth": 0},
                {"xs": [0.0], "ys": [0.0], "weights": [1.0], "bandwidth": 10,
                 "bbox": [10, 0, 0, 10]},
                {"xs": [0.0], "ys": [0.0, 1.0], "weights": [1.0], "bandwidth": 10},
        ):
            with self.subTest(kwargs=kwargs):
                xs = kwargs.pop("xs")
                ys = kwargs.pop("ys")
                weights = kwargs.pop("weights")
                with self.assertRaises(se.SpatialEvolutionError):
                    se.gaussian_kde_grid(xs, ys, weights, **kwargs)

    def test_top_level_kde_periods_share_one_grid_and_conserve_mass(self):
        result = analyze([
            points_period(1975, [[0, 0, 2], [1000, 0, 2]]),
            points_period(2025, [[0, 0, 1], [3000, 0, 1]]),
        ], kde_bandwidth_m=200.0, kde_grid_size=33)
        periods = result["kde"]["periods"]
        self.assertEqual([period["year"] for period in periods], [1975, 2025])
        self.assertEqual(periods[0]["bbox"], periods[1]["bbox"])
        self.assertEqual(periods[0]["rows"], periods[1]["rows"])
        self.assertAlmostEqual(periods[0]["density_sum"], 4.0, places=9)
        self.assertAlmostEqual(periods[1]["density_sum"], 2.0, places=9)
        self.assertAlmostEqual(
            sum(sum(row) for row in periods[0]["density"]), 4.0, places=9)

    def test_top_level_kde_can_omit_the_matrix(self):
        result = analyze([points_period(2000, [[0, 0, 1]])],
                         kde_bandwidth_m=10.0, kde_grid_size=9,
                         include_kde_matrix=False)
        self.assertIsNone(result["kde"]["periods"][0]["density"])
        self.assertFalse(result["kde"]["periods"][0]["density_embedded"])


# ==============================================================================================
# Dependency isolation
# ==============================================================================================
class DependencyIsolationTests(unittest.TestCase):
    def test_module_level_imports_are_stdlib_plus_numpy_only(self):
        source = Path(se.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        allowed = {"__future__", "argparse", "json", "math", "os", "sys", "pathlib", "numpy"}
        forbidden = {"osgeo", "scipy", "shapely", "pyproj", "sklearn", "geopandas",
                     "rasterio", "arcpy", "PIL", "requests", "pandas"}
        for node in tree.body:
            roots = []
            if isinstance(node, ast.Import):
                roots = [alias.name.split(".")[0] for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                roots = [(node.module or "").split(".")[0]]
            for root in roots:
                self.assertIn(root, allowed, "unexpected top-level import %r" % root)
                self.assertNotIn(root, forbidden)

    def test_importing_the_module_does_not_load_osgeo(self):
        code = (
            "import sys\n"
            "sys.path.insert(0, 'src')\n"
            "import geocarto_pro.spatial_evolution as se\n"
            "assert 'osgeo' not in sys.modules, sorted(sys.modules)\n"
            "print('clean-import')\n"
        )
        completed = run_python(code)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(completed.stdout.strip(), "clean-import")

    def test_point_mode_runs_with_osgeo_blocked(self):
        real_import = __import__
        with unittest.mock.patch("builtins.__import__",
                                 side_effect=block_osgeo_import(real_import)):
            result = analyze([points_period(2000, [[0, 0, 1], [10, 0, 1]])])
        self.assertAlmostEqual(result["periods"][0]["centroid"]["x"], 5.0)

    def test_raster_mode_without_gdal_raises_a_clear_error(self):
        real_import = __import__
        with tempfile.TemporaryDirectory() as folder:
            raster = Path(folder) / "fake.tif"
            raster.write_bytes(b"not a real raster")
            with unittest.mock.patch("builtins.__import__",
                                     side_effect=block_osgeo_import(real_import)):
                with self.assertRaises(se.SpatialEvolutionError) as caught:
                    analyze([{"year": 2000, "raster_path": str(raster)}])
        self.assertIn("osgeo.gdal", str(caught.exception))
        self.assertIn("points", str(caught.exception))

    def test_vector_mode_without_gdal_raises_a_clear_error(self):
        real_import = __import__
        with tempfile.TemporaryDirectory() as folder:
            vector = Path(folder) / "fake.shp"
            vector.write_bytes(b"not a real shapefile")
            with unittest.mock.patch("builtins.__import__",
                                     side_effect=block_osgeo_import(real_import)):
                with self.assertRaises(se.SpatialEvolutionError) as caught:
                    analyze([{"year": 2000, "vector_path": str(vector)}])
        self.assertIn("osgeo.ogr", str(caught.exception))


# ==============================================================================================
# GDAL-backed raster/vector input and exports
# ==============================================================================================
def write_test_raster(path, values, geotransform=(0, 1000, 0, 10000, 0, -1000),
                      epsg=32650, nodata=-9999.0):
    driver = gdal.GetDriverByName("GTiff")
    dataset = driver.Create(str(path), values.shape[1], values.shape[0], 1, gdal.GDT_Float32)
    dataset.SetGeoTransform(geotransform)
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    dataset.SetProjection(srs.ExportToWkt())
    band = dataset.GetRasterBand(1)
    band.WriteArray(values.astype(np.float32))
    band.SetNoDataValue(nodata)
    dataset = None
    return path


def write_test_points(path, rows, epsg=32650):
    driver = ogr.GetDriverByName("ESRI Shapefile")
    if Path(path).exists():
        driver.DeleteDataSource(str(path))
    dataset = driver.CreateDataSource(str(path))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(epsg)
    layer = dataset.CreateLayer("points", srs, ogr.wkbPoint)
    layer.CreateField(ogr.FieldDefn("POP", ogr.OFTReal))
    for x_value, y_value, weight in rows:
        feature = ogr.Feature(layer.GetLayerDefn())
        feature.SetField("POP", float(weight))
        geometry = ogr.Geometry(ogr.wkbPoint)
        geometry.AddPoint_2D(float(x_value), float(y_value))
        feature.SetGeometry(geometry)
        layer.CreateFeature(feature)
    dataset = None
    return path


@unittest.skipUnless(HAS_GDAL, "osgeo.gdal/ogr is required for raster/vector IO tests")
class GdalRasterTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.folder = Path(self.tempdir.name)

    @staticmethod
    def block_raster(values=(0, 0)):
        array = np.zeros((10, 10), dtype=np.float64)
        array[2:6, 2:6] = values
        return array

    def test_raster_summary_centroid_area_and_coverage(self):
        path = write_test_raster(self.folder / "block.tif", self.block_raster(1))
        period = analyze([{"year": 2000, "raster_path": str(path)}])["periods"][0]
        self.assertEqual(period["mode"], "raster")
        self.assertEqual(period["valid_pixels"], 16)
        self.assertEqual(period["total_pixels"], 100)
        self.assertAlmostEqual(period["pixel_area_m2"], 1_000_000.0)
        self.assertAlmostEqual(period["total_value"], 16.0)
        self.assertAlmostEqual(period["total_area_km2"], 16.0)
        self.assertAlmostEqual(period["coverage_ratio"], 0.16)
        self.assertAlmostEqual(period["centroid"]["x"], 4000.0)
        self.assertAlmostEqual(period["centroid"]["y"], 6000.0)

    def test_raster_min_value_unit_scale_and_nodata(self):
        values = np.zeros((10, 10), dtype=np.float64)
        values[1, 1] = 1.0
        values[2, 2] = 5.0
        values[3, 3] = -9999.0
        path = write_test_raster(self.folder / "threshold.tif", values)
        period = analyze([{"year": 2000, "raster_path": str(path)}],
                         min_value=3, unit_scale=2)["periods"][0]
        self.assertEqual(period["valid_pixels"], 1)
        self.assertAlmostEqual(period["total_value"], 10.0)
        self.assertAlmostEqual(period["centroid"]["x"], 2500.0)
        self.assertAlmostEqual(period["centroid"]["y"], 7500.0)

    def test_raster_expansion_and_sde(self):
        first = write_test_raster(self.folder / "a.tif", self.block_raster(1))
        second = write_test_raster(self.folder / "b.tif", self.block_raster(4))
        result = analyze([
            {"year": 1975, "raster_path": str(first)},
            {"year": 2025, "raster_path": str(second)},
        ])
        self.assertAlmostEqual(result["periods"][1]["expansion_ratio"], 4.0)
        self.assertAlmostEqual(result["periods"][1]["area_expansion_ratio"], 1.0)
        ellipse = result["sde"]["periods"][0]
        self.assertAlmostEqual(ellipse["covariance"]["xx"], 1_250_000.0)
        self.assertAlmostEqual(ellipse["covariance"]["yy"], 1_250_000.0)
        self.assertAlmostEqual(ellipse["semi_major_m"], math.sqrt(1_250_000.0))
        self.assertAlmostEqual(ellipse["flattening"], 0.0)

    def test_raster_exports_shapefiles_geotiffs_and_summary(self):
        first = write_test_raster(self.folder / "a.tif", self.block_raster(1))
        second = write_test_raster(self.folder / "b.tif", self.block_raster(4))
        output = self.folder / "exports"
        result = analyze([
            {"year": 1975, "raster_path": str(first)},
            {"year": 2025, "raster_path": str(second)},
        ], kde_bandwidth_m=1000.0, output_dir=str(output))
        for name in ("centroids.shp", "centroid_track.shp", "sde_all_years.shp",
                     "evolution_summary.json", "kde_1975.tif", "kde_2025.tif"):
            self.assertTrue((output / name).is_file(), name)
        self.assertEqual(result["outputs"]["evolution_summary"],
                         str(output / "evolution_summary.json"))

        dataset = ogr.Open(str(output / "centroids.shp"))
        self.addCleanup(dataset.Close)
        layer = dataset.GetLayer(0)
        self.assertEqual(layer.GetFeatureCount(), 2)
        feature = layer.GetNextFeature()
        self.assertEqual(feature.GetField("year"), 1975)
        self.assertAlmostEqual(feature.GetGeometryRef().GetX(), 4000.0)
        self.assertEqual(layer.GetSpatialRef().GetAuthorityCode(None), "32650")

        track_dataset = ogr.Open(str(output / "centroid_track.shp"))
        self.addCleanup(track_dataset.Close)
        track = track_dataset.GetLayer(0)
        self.assertEqual(track.GetFeatureCount(), 1)
        self.assertAlmostEqual(track.GetNextFeature().GetField("dist_m"), 0.0)

        sde_dataset = ogr.Open(str(output / "sde_all_years.shp"))
        self.addCleanup(sde_dataset.Close)
        self.assertEqual(sde_dataset.GetLayer(0).GetFeatureCount(), 2)

        summary = json.loads((output / "evolution_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(len(summary["periods"]), 2)
        self.assertIsNone(summary["kde"]["periods"][0]["density"])
        self.assertTrue(summary["outputs"]["kde_geotiffs"])

        kde_dataset = gdal.Open(str(output / "kde_1975.tif"))
        self.addCleanup(kde_dataset.Close)
        density = kde_dataset.GetRasterBand(1).ReadAsArray().astype(np.float64)
        self.assertAlmostEqual(float(density.sum()), 16.0, places=4)
        self.assertIsNotNone(kde_dataset.GetProjection())

    def test_vector_snapshot_reads_weight_field(self):
        path = write_test_points(self.folder / "settlements.shp", [
            (1000.0, 2000.0, 5.0), (3000.0, 4000.0, 15.0)])
        result = analyze([{"year": 2005, "vector_path": str(path),
                           "weight_field": "POP"}])
        period = result["periods"][0]
        self.assertEqual(period["mode"], "vector")
        self.assertEqual(period["point_count"], 2)
        self.assertAlmostEqual(period["total_value"], 20.0)
        self.assertAlmostEqual(period["centroid"]["x"], 2500.0)
        self.assertAlmostEqual(period["centroid"]["y"], 3500.0)

    def test_vector_snapshot_rejects_unknown_weight_field(self):
        path = write_test_points(self.folder / "settlements.shp", [(0.0, 0.0, 1.0)])
        with self.assertRaises(se.SpatialEvolutionError) as caught:
            analyze([{"year": 2005, "vector_path": str(path),
                      "weight_field": "MISSING"}])
        self.assertIn("available", str(caught.exception))

    def test_vector_mode_exports_reuse_the_source_crs(self):
        path = write_test_points(self.folder / "settlements.shp", [
            (0.0, 0.0, 1.0), (1000.0, 1000.0, 1.0)])
        output = self.folder / "vector_exports"
        analyze([{"year": 2005, "vector_path": str(path), "weight_field": "POP"}],
                output_dir=str(output))
        dataset = ogr.Open(str(output / "centroids.shp"))
        self.addCleanup(dataset.Close)
        self.assertEqual(dataset.GetLayer(0).GetSpatialRef().GetAuthorityCode(None), "32650")


# ==============================================================================================
# CLI / forwarder
# ==============================================================================================
class CliTests(unittest.TestCase):
    def test_help_and_forwarder(self):
        completed = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "spatial_evolution.py"), "--help"],
            cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("usage:", completed.stdout.lower())

    def test_cli_analyses_a_json_request(self):
        with tempfile.TemporaryDirectory() as folder:
            request = Path(folder) / "request.json"
            request.write_text(json.dumps({
                "snapshots": [
                    {"year": 2000, "points": [[0, 0, 1], [10, 0, 3]]},
                    {"year": 2020, "points": [[0, 0, 1], [30, 0, 3]]},
                ],
                "kde_bandwidth_m": 5.0,
                "kde_grid_size": 9,
            }), encoding="utf-8")
            completed = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "spatial_evolution.py"),
                 str(request), "--compact"],
                cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8",
                timeout=60)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        payload = json.loads(completed.stdout)
        self.assertEqual(len(payload["periods"]), 2)
        self.assertAlmostEqual(payload["periods"][0]["centroid"]["x"], 7.5)
        self.assertEqual(len(payload["kde"]["periods"]), 2)


if __name__ == "__main__":
    unittest.main()
