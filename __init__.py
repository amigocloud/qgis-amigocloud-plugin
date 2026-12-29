"""AmigoCloud plugin for QGIS.

Keep this file free of imports: the tests import the repository root without
QGIS, and QGIS itself only needs ``classFactory``.
"""


def classFactory(iface):  # noqa: N802 (QGIS looks for this exact name)
    from .plugin import AmigoCloudPlugin
    return AmigoCloudPlugin(iface)
