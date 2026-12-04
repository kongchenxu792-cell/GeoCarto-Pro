"""Command-line smoke test of the cloud STAC/COG engine: fetch one small area for real.

Example (Qingyang, ~0.3 deg, 30 m Copernicus DEM reprojected to WKID 102012):

    python scripts/smoke_cloud_cog.py --dataset dem --bbox 107.5,35.6,107.8,35.9 \
        --cache-dir cloud_cache --target-crs 102012

It needs network access and is not part of the offline unit tests. The first call streams the COG
from the cloud; the second one is served from the local hot cache. Both print size and elapsed time.
"""
import argparse
import json
import sys
import time
import warnings
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cloud_data_engine import COLLECTIONS, CloudDataEngine, normalize_target_crs  # noqa: E402

# GDAL's Python wrapper nudges to call UseExceptions()/DontUseExceptions() on first use; the engine
# works with either and must not change that global setting itself, so the nudge is hidden here.
warnings.filterwarnings('ignore', category=FutureWarning, message='.*UseExceptions.*')


def parse_bbox(text):
    """'min_lon,min_lat,max_lon,max_lat' -> tuple of floats (argparse error when not 4 numbers)."""
    try:
        values = tuple(float(part) for part in text.split(','))
    except ValueError:
        raise argparse.ArgumentTypeError('bbox must be 4 comma-separated numbers') from None
    if len(values) != 4:
        raise argparse.ArgumentTypeError('bbox must have exactly 4 values: min_lon,min_lat,max_lon,max_lat')
    return values


def parse_fallback(text):
    """'dataset_kind=path[,dataset_kind=path]' -> dict."""
    pairs = {}
    for item in text.split(';'):
        if not item.strip():
            continue
        kind, _, path = item.partition('=')
        if not kind.strip() or not path.strip():
            raise argparse.ArgumentTypeError("fallback must look like 'dem=D:/data/dem.tif'")
        pairs[kind.strip()] = path.strip()
    return pairs


def build_parser():
    """CLI definition."""
    parser = argparse.ArgumentParser(description='Smoke-test the cloud-native STAC/COG engine.')
    parser.add_argument('--dataset', default='dem', choices=sorted(COLLECTIONS),
                        help='dataset kind (default: dem)')
    parser.add_argument('--bbox', type=parse_bbox, required=True,
                        help='WGS84 rectangle: min_lon,min_lat,max_lon,max_lat')
    parser.add_argument('--year', type=int, default=None,
                        help='year filter (default: none for the static DEM, 2021 for ESA, 2020 for Esri LULC)')
    parser.add_argument('--target-crs', default=None,
                        help='WKID such as 102012, "WKID:102012", "EPSG:4326" or a PROJ4 string')
    parser.add_argument('--resolution', type=float, default=None,
                        help='output pixel size in target CRS units (needs --target-crs)')
    parser.add_argument('--cache-dir', default='cloud_cache', help='local hot cache directory')
    parser.add_argument('--max-cache-mb', type=float, default=1024.0, help='cache budget in MB')
    parser.add_argument('--force-refresh', action='store_true', help='ignore and replace the cache entry')
    parser.add_argument('--fallback', type=parse_fallback, default={},
                        help='local fallback rasters: "dem=path;landcover=path"')
    parser.add_argument('--json', action='store_true', help='print machine-readable JSON only')
    return parser


def main(argv=None):
    """Run the smoke fetch twice (cold, then warm) and print size / timing metrics."""
    args = build_parser().parse_args(argv)
    engine = CloudDataEngine(args.cache_dir, max_cache_mb=args.max_cache_mb, fallback_paths=args.fallback)
    target_crs = normalize_target_crs(args.target_crs)
    started = time.perf_counter()
    result = engine.fetch(args.dataset, args.bbox, year=args.year, target_crs=target_crs,
                          resolution_m=args.resolution, force_refresh=args.force_refresh)
    cold_ms = (time.perf_counter() - started) * 1000.0
    warm = None
    if result['status'] == 'cloud_fetched':
        warm = engine.fetch(args.dataset, args.bbox, year=args.year, target_crs=target_crs,
                            resolution_m=args.resolution)
    report = {
        'request': {'dataset': args.dataset, 'bbox': list(args.bbox), 'year': result['meta'].get('year'),
                    'target_crs': target_crs, 'resolution_m': args.resolution},
        'first_fetch': dict(result, wall_ms=round(cold_ms, 1)),
        'second_fetch': ({'status': warm['status'], 'elapsed_ms': warm['elapsed_ms']}
                         if warm else 'skipped (not a cloud fetch)'),
        'cache_stats': engine.cache_stats(),
        'cache_dir': str(Path(args.cache_dir).resolve()),
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    print('dataset      : %s (%s, year %s)' % (result['dataset_kind'], result['collection'],
                                              result['meta'].get('year')))
    print('bbox         : %s' % (list(args.bbox),))
    print('target CRS   : %s, resolution %s' % (target_crs or 'EPSG:4326 (native)', args.resolution))
    print('first fetch  : %s, %.1f ms (engine %.1f ms), %.2f MB, %d tile(s)'
          % (result['status'], cold_ms, result['elapsed_ms'], result['size_bytes'] / 1048576.0,
             result['tile_count']))
    if warm:
        print('second fetch : %s, %.3f ms, %.2f MB (speed-up %.0fx)'
              % (warm['status'], warm['elapsed_ms'], warm['size_bytes'] / 1048576.0,
                 cold_ms / warm['elapsed_ms'] if warm['elapsed_ms'] else float('inf')))
    for url in result['source_urls']:
        print('  source     : %s' % url)
    if result['warning']:
        print('warning      : %s' % result['warning'])
        print('local file   : %s' % result['path'])
    print('output       : %s' % result['path'])
    print('cache stats  : %s' % json.dumps(report['cache_stats']))
    return 0


if __name__ == '__main__':
    sys.exit(main())
