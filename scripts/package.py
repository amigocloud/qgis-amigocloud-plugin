#!/usr/bin/env python3
"""Build the zip that QGIS installs: python3 scripts/package.py [output.zip]

Only the files the plugin needs at run time go in, below the folder of the versions
that are on plugins.qgis.org: with another name it would be a different plugin there,
and QGIS would not offer it as an update.
"""
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAME = "qgis-amigocloud-plugin"
FILES = ("__init__.py", "plugin.py", "metadata.txt", "icon.png", "LICENSE", "README.md")
FOLDERS = ("bridge", "core", "gui")
TYPES = {".py", ".svg", ".png"}


def contents():
    for name in FILES:
        yield ROOT / name
    for folder in FOLDERS:
        for path in sorted((ROOT / folder).rglob("*")):
            if path.suffix in TYPES and path.is_file() and "__pycache__" not in path.parts:
                yield path


def build(output=None):
    output = Path(output or ROOT / "amigocloud.zip")
    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in contents():
            archive.write(path, "%s/%s" % (NAME, path.relative_to(ROOT).as_posix()))
    return output


if __name__ == "__main__":
    print(build(*sys.argv[1:2]))
