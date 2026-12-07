"""QGIS plugin entry point for the GeoCarto live-UI HTTP bridge."""


def classFactory(iface):  # noqa: N802 - QGIS API name
    from .plugin import GeoCartoBridgePlugin
    return GeoCartoBridgePlugin(iface)
