"""The only place where bridge looks for the engine package.

In QGIS the plugin is one package (``amigocloud.bridge``); the tests run from
the repository root, where ``bridge`` and ``core`` are top-level packages.
"""
if __package__ == "bridge":
    from core import api, errors, links, login, photos, schema, store, sync
else:
    from ..core import api, errors, links, login, photos, schema, store, sync

__all__ = ["api", "errors", "links", "login", "photos", "schema", "store", "sync"]
