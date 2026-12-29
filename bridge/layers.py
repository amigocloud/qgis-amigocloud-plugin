"""QGIS layers over checked-out datasets. Main thread only."""
import math
import os
from functools import partial
from pathlib import Path

from qgis.core import (
    QgsApplication, QgsDataProvider, QgsDefaultValue, QgsEditorWidgetSetup, QgsFieldConstraints,
    QgsFillSymbol, QgsLayerTree, QgsLineSymbol, QgsMarkerSymbol, QgsProject, QgsProperty,
    QgsPropertyCollection, QgsProviderRegistry, QgsRelation, QgsSingleSymbolRenderer,
    QgsVectorLayer, QgsWkbTypes)
from qgis.gui import QgsLayerTreeViewIndicator, QgsWidgetWrapper
from qgis.PyQt.QtCore import QRectF, Qt, QTimer
from qgis.PyQt.QtGui import QColor, QIcon, QPainter, QPalette, QPixmap

from ._compat import errors, photos, schema as schemas, store

HOST, PROJECT, DATASET, COLUMNS, FORM = (
    "amigocloud/" + key for key in ("host", "project_id", "dataset_id", "columns", "form"))
# Layers of photos have these too: their gallery, and where their form finds the pictures.
GALLERY, PICTURES = "amigocloud/gallery_id", "amigocloud/pictures"
STORAGE = "AmigoCloud"          # the type of pictures.PhotoStorage
# Goes up when _widget() changes; layers from before then are set up again.
FORM_VERSION = 3
RELATION = "amigocloud_"        # how the ids of our relations start
# New rows get their id at once and not when they are saved, so that rows of other
# datasets can be linked to them before that.
_NEW_ID = "uuid('Id128')"
# What the ValueMap widget stores for "no value".
_NO_VALUE = "{2839923C-8B7D-419E-B84B-CA2FE9B80EC7}"
_NOT_NULL = QgsFieldConstraints.Constraint.ConstraintNotNull
_EXPRESSION = QgsFieldConstraints.Constraint.ConstraintExpression
_HARD = QgsFieldConstraints.ConstraintStrength.ConstraintStrengthHard


# -- where things are ---------------------------------------------------------

def checkout_path(host, project_id, ds):
    root = os.path.join(QgsApplication.qgisSettingsDirPath(), "amigocloud")
    return store.checkout_path(root, host, project_id, ds)


def checkouts(host, project_id):
    """{dataset id: path} of the project's checkout files on this computer."""
    folder = Path(checkout_path(host, project_id, 0)).parent
    return {int(f.stem[1:]): str(f) for f in folder.glob("d*.gpkg") if f.stem[1:].isdigit()}


def source_uri(path):
    return "%s|layername=data" % path


def identity(layer):
    """(host, project_id, dataset_id) of one of our layers, else None."""
    if not isinstance(layer, QgsVectorLayer):
        return None
    try:
        return (str(layer.customProperty(HOST, "") or ""),
                int(layer.customProperty(PROJECT, "")),
                int(layer.customProperty(DATASET, "")))
    except (TypeError, ValueError):
        return None


def gallery(layer):
    """The id of the photo gallery the layer shows; None for the dataset itself."""
    try:
        return int(layer.customProperty(GALLERY, ""))
    except (TypeError, ValueError):
        return None


def file_of(layer):
    """The checkout file that one of our layers belongs to."""
    path, number = checkout_path(*identity(layer)), gallery(layer)
    return path if number is None else photos.gallery_path(path, number)


def is_checkout(layer):
    """True if the layer shows a local copy, or did until the file went missing.

    The properties alone prove nothing: QGIS can paste them onto another layer
    together with a style, and that layer must be left alone.
    """
    known = identity(layer)
    if not known or layer.providerType() != "ogr":
        return False
    path = QgsProviderRegistry.instance().decodeUri("ogr", layer.source()).get("path") or ""
    wanted = file_of(layer)
    if not layer.isValid():
        return os.path.basename(path) == os.path.basename(wanted)
    return os.path.realpath(path) == os.path.realpath(wanted)


def adopt():
    """Point layers at the copies of this QGIS profile. Returns the names without one.

    QGIS 4 starts with a copy of the QGIS 3 profile, and people copy profiles to a new
    computer. Project files still name the file in the old one: it opens, but edits
    there would never be seen here.
    """
    missing = []
    for layer in QgsProject.instance().mapLayers().values():
        known = identity(layer)
        if not known or layer.providerType() != "ogr" or is_checkout(layer):
            continue
        path = QgsProviderRegistry.instance().decodeUri("ogr", layer.source()).get("path") or ""
        wanted = file_of(layer)
        if Path(path).parts[-4:] != Path(wanted).parts[-4:]:
            continue        # not a copy of ours, see is_checkout()
        if not os.path.exists(wanted):
            missing.append(layer.name())
        elif not layer.isEditable():
            reopen(layer, wanted)
            show_pictures(layer)
    return missing


def find(host, project_id, ds=None):
    """Our layers in the open QGIS project, for one dataset or the whole project. The
    layers of its photos are among them."""
    return [layer for layer in QgsProject.instance().mapLayers().values()
            if is_checkout(layer) and identity(layer)[:2] == (host, project_id)
            and ds in (None, identity(layer)[2])]


# -- loading ------------------------------------------------------------------

def load(path, name, host, project_id, ds, project_name, schema, can_edit,
         style=None, display_field="", gallery_id=None):
    """Add the checkout to the QGIS project, in the group of its AmigoCloud project."""
    layer = QgsVectorLayer(source_uri(path), name, "ogr")
    if not layer.isValid():
        return None
    layer.setCustomProperty(HOST, host)
    layer.setCustomProperty(PROJECT, project_id)
    layer.setCustomProperty(DATASET, ds)
    layer.setCustomProperty(COLUMNS, schema.to_json())
    layer.setCustomProperty(FORM, FORM_VERSION)
    _hide_row_number(layer)
    configure(layer, [c.name for c in schema.columns], schema)
    if gallery_id is not None:
        layer.setCustomProperty(GALLERY, gallery_id)
        _hide(layer, "amigo_id")
        show_pictures(layer)
    if display_field and layer.fields().indexOf(display_field) >= 0:
        layer.setDisplayExpression('"%s"' % display_field.replace('"', '""'))
    apply_style(layer, style)
    layer.setReadOnly(not can_edit)
    QgsProject.instance().addMapLayer(layer, False)
    group = _group(host, project_id, project_name)
    below = [i for i, node in enumerate(group.children())
             if QgsLayerTree.isLayer(node) and _stacking(node.layer()) >= _stacking(layer)]
    group.insertLayer(below[0] if below else -1, layer)
    return layer


def _stacking(layer):
    """Points above lines above polygons, so nothing is hidden."""
    types = QgsWkbTypes.GeometryType
    order = [types.PointGeometry, types.LineGeometry, types.PolygonGeometry]
    kind = QgsWkbTypes.geometryType(layer.wkbType()) if layer else None
    return order.index(kind) if kind in order else len(order)


def _group(host, project_id, name):
    root = QgsProject.instance().layerTreeRoot()
    for group in root.findGroups(True):
        if (group.customProperty(HOST) == host
                and str(group.customProperty(PROJECT)) == str(project_id)):
            return group
    group = root.insertGroup(0, name or "AmigoCloud")
    group.setCustomProperty(HOST, host)
    group.setCustomProperty(PROJECT, project_id)
    return group


def reopen(layer, path=None):
    """Open the file again with everything the user set on the layer kept."""
    options = QgsDataProvider.ProviderOptions()
    options.transformContext = QgsProject.instance().transformContext()
    layer.setDataSource(source_uri(path) if path else layer.source(), layer.name(), "ogr",
                        options, False)
    layer.triggerRepaint()
    return layer.isValid()


def follow_columns(layer, schema):
    """Bring the layer in line with the dataset's columns.

    Only fields whose column really changed are set up again, so the user's own
    widget and form settings survive. True if there was something to do.
    """
    text = schema.to_json()
    if int(layer.customProperty(FORM, 1)) < FORM_VERSION:
        configure(layer, [c.name for c in schema.columns
                          if c.type in ("boolean", "time") or c.name == "amigo_id"], schema)
        layer.setCustomProperty(FORM, FORM_VERSION)
    before = layer.customProperty(COLUMNS, "")
    if before == text:
        return False
    changed = [c.name for c in schema.columns]
    if before:
        diff = schemas.diff_schema(schemas.Schema.from_json(before), schema)
        changed = [c.name for c in diff.added]
        changed += [new.name for _, new in diff.retyped + diff.changed_meta]
    reopen(layer)
    configure(layer, changed, schema)
    layer.setCustomProperty(COLUMNS, text)
    return True


def reload_data(layer):
    """Show rows that changed in the file behind QGIS's back."""
    layer.dataProvider().reloadData()
    layer.updateExtents()
    layer.triggerRepaint()


# -- fields -------------------------------------------------------------------

def _hide_row_number(layer):
    _hide(layer, "_fid")


def _hide(layer, name):
    index = layer.fields().indexOf(name)
    if index < 0:
        return
    layer.setEditorWidgetSetup(index, QgsEditorWidgetSetup("Hidden", {}))
    table = layer.attributeTableConfig()
    table.update(layer.fields())
    columns = table.columns()
    for column in columns:
        if column.name == name:
            column.hidden = True
    table.setColumns(columns)
    layer.setAttributeTableConfig(table)


def configure(layer, names, schema):
    """Labels, widgets and rules for the named columns."""
    form = layer.editFormConfig()
    for name in names:
        column, index = schema.column(name), layer.fields().indexOf(name)
        if column is None or index < 0:
            continue
        writable = column.writable and name != "amigo_id"
        form.setReadOnly(index, not writable)
        layer.setFieldAlias(index, column.alias or "")
        kind, options = _widget(column)
        layer.setEditorWidgetSetup(index, QgsEditorWidgetSetup(kind, options))

        preset = _preset(column) if writable else _NEW_ID if name == "amigo_id" else None
        layer.setDefaultValueDefinition(index, QgsDefaultValue(preset or ""))
        # A value AmigoCloud fills in by itself may stay empty here.
        if writable and not column.nullable and column.default is None:
            layer.setFieldConstraint(index, _NOT_NULL, _HARD)
        else:
            layer.removeFieldConstraint(index, _NOT_NULL)
        rule, reason = _rule(column) if writable else ("", "")
        if rule:
            layer.setConstraintExpression(index, rule, reason)
            layer.setFieldConstraint(index, _EXPRESSION, _HARD)
        else:
            layer.setConstraintExpression(index, "")
            layer.removeFieldConstraint(index, _EXPRESSION)
    layer.setEditFormConfig(form)


# -- photos -------------------------------------------------------------------

def show_pictures(layer):
    """Show the photo itself in the form, not only the name of its file. Also when the
    files are at another place now. A widget that the user chose is left alone."""
    index = layer.fields().indexOf(photos.FILE)
    setup = layer.editorWidgetSetup(index)
    ours = setup.config().get("StorageType") == STORAGE
    if index < 0 or not ours and setup.type() != "TextEdit":
        return
    # In the file only the name is kept. Together with this it is a place that no two
    # photos share, even if they have the same name.
    place = "'%s/' || \"amigo_id\"" % Path(photos.folder(file_of(layer))).as_posix() \
        .replace("\\", "\\\\").replace("'", "''")
    if ours and layer.customProperty(PICTURES) == place:
        return
    settings, names = QgsPropertyCollection(), QgsWidgetWrapper.Property
    settings.setProperty(names.RootPath, QgsProperty.fromExpression(place))
    settings.setProperty(names.StorageUrl, QgsProperty.fromExpression(
        place + " || '/' || file_name(@selected_file_path)"))
    layer.setEditorWidgetSetup(index, QgsEditorWidgetSetup("ExternalResource", {
        "StorageType": STORAGE, "StorageMode": 0, "RelativeStorage": 2, "FileWidget": True,
        "FileWidgetButton": True, "UseLink": False, "DocumentViewer": 1,
        "DocumentViewerWidth": 0, "DocumentViewerHeight": 300,
        "FileWidgetFilter": "Photos (*.jpg *.jpeg *.png *.gif *.webp *.heic *.tif *.tiff);;"
                            "All files (*)",
        "PropertyCollection": settings.toVariant(QgsWidgetWrapper.propertyDefinitions())}))
    layer.setCustomProperty(PICTURES, place)


def photo_file(layer, feature):
    """Where the file of a photo is, or will be once it is downloaded."""
    amigo_id, name = feature["amigo_id"], feature[photos.FILE]
    if not isinstance(amigo_id, str) or not photos.is_name(name):
        return None
    return os.path.join(photos.folder(file_of(layer)), amigo_id, name)


def is_photo_file(file):
    """Whether a path is one of photo_file() for a layer of the project. Does not touch
    the file: on Windows, already looking at a path can contact another computer."""
    def plain(path):
        return os.path.normcase(os.path.normpath(path))

    try:
        gallery_file, _, name = photos.split(file)
    except errors.AmigoError:
        return False
    return photos.is_name(name) and plain(gallery_file) in {
        plain(file_of(layer)) for layer in QgsProject.instance().mapLayers().values()
        if gallery(layer) is not None and is_checkout(layer)}


# -- links between datasets ---------------------------------------------------

def relate(going=()):
    """Make a QGIS relation of every link between two of our layers that are open.

    The form of the linking row then offers the rows to link to, and the form of the
    other row lists the rows linked to it. ``going``: ids of layers about to be removed.
    Without its relation, the widget that picks a row empties the link whenever the form
    is saved, so it has to go first.
    """
    project = QgsProject.instance()
    manager = project.relationManager()
    ours = [layer for layer in project.mapLayers().values()
            if layer.id() not in going and is_checkout(layer)]
    first = {}
    for layer in ours:
        if layer.isValid() and gallery(layer) is None:
            first.setdefault(identity(layer), layer)

    wanted = {}
    for layer in ours:
        try:
            columns = schemas.Schema.from_json(layer.customProperty(COLUMNS, "")).data_columns
        except (ValueError, KeyError, TypeError):
            continue
        parents = {c.name: first.get(identity(layer)[:2] + (c.related_to,))
                   for c in columns if c.related_to and layer.isValid()}
        for column in columns:
            index, parent = layer.fields().indexOf(column.name), parents.get(column.name)
            relation = None
            if parent is not None and index >= 0:
                relation = QgsRelation()
                relation.setId("%s%s_%s" % (RELATION, layer.id(), column.name))
                several = list(parents.values()).count(parent) > 1
                relation.setName("%s (%s)" % (layer.name(), column.label) if several
                                 else layer.name())
                relation.setReferencingLayer(layer.id())
                relation.setReferencedLayer(parent.id())
                relation.addFieldPair(column.name, "amigo_id")
                wanted[relation.id()] = relation
            if index >= 0:
                _offer_rows(layer, index, column, relation, parent)

    for old, relation in manager.relations().items():
        if old.startswith(RELATION) and old not in wanted:
            manager.removeRelation(old)
    for new, relation in wanted.items():
        if not _same_relation(manager.relation(new), relation):
            manager.addRelation(relation)


def _same_relation(one, other):
    return one.isValid() and one.name() == other.name() and one.hasEqualDefinition(other)


def _offer_rows(layer, index, column, relation, parent):
    """Pick the linked row by its name while there is a relation, else show the bare id.
    A widget that the user chose is left alone."""
    setup = layer.editorWidgetSetup(index)
    picks = setup.type() == "RelationReference"
    mine = picks and str(setup.config().get("Relation", "")).startswith(RELATION)
    if relation is None:
        if mine:
            layer.setEditorWidgetSetup(index, QgsEditorWidgetSetup(*_widget(column)))
    elif mine or setup.type() == "TextEdit":
        config = {"Relation": relation.id(), "AllowNULL": column.nullable, "OrderByValue": True,
                  "ShowForm": False, "ShowOpenFormButton": True, "AllowAddFeatures": False,
                  "MapIdentification": parent.isSpatial(), "FetchLimitActive": True,
                  "FetchLimit": 100}
        if not mine or setup.config() != config:
            layer.setEditorWidgetSetup(index, QgsEditorWidgetSetup("RelationReference", config))


def _rule(column):
    """(expression, explanation) that a value has to meet, or empty texts."""
    field = '"%s"' % column.name.replace('"', '""')
    if column.type == "string" and column.max_length:
        return ("%s IS NULL OR length(%s) <= %d" % (field, field, column.max_length),
                "At most %d characters" % column.max_length)
    if column.type == "time":
        return (r"%s IS NULL OR regexp_match(%s, '^\\s*([01]?\\d|2[0-3]):[0-5]\\d"
                r"(:[0-5]\\d([.,]\\d+)?)?\\s*$')" % (field, field), "A time such as 14:30")
    return "", ""


def _widget(column):
    if not column.visible:
        return "Hidden", {}
    if column.choices:
        choices = [{str(c.get("value")): _text(c.get("code"))} for c in column.choices]
        if column.nullable:
            choices.insert(0, {"": _NO_VALUE})
        return "ValueMap", {"map": choices}
    if column.type == "boolean" and column.nullable:
        # A check box turns "no value" into "no" whenever the form is saved. Its
        # option against that is missing in QGIS before 3.34.
        return "ValueMap", {"map": [{"": _NO_VALUE}, {"Yes": "true"}, {"No": "false"}]}
    if column.type == "boolean":
        return "CheckBox", {}
    if column.type == "integer":
        return "Range", {"AllowNull": True, "Min": -2147483648, "Max": 2147483647,
                         "Step": 1, "Style": "SpinBox"}
    # Floats and big integers stay in a text box: spin boxes would round them. So
    # do times: the time widget empties one with a fraction of a second.
    shown = {"date": "yyyy-MM-dd", "datetime": "yyyy-MM-dd HH:mm:ss"}
    if column.type in shown:
        # QGIS reads a time typed into an empty field in the computer's zone, and
        # one that replaces a value in UTC. Both are saved right; show which.
        zone = " t" if column.type == "datetime" else ""
        return "DateTime", {"allow_null": True, "calendar_popup": True,
                            "field_iso_format": False, "field_format": shown[column.type],
                            "display_format": shown[column.type] + zone}
    return "TextEdit", {"IsMultiline": False, "UseHtml": False}


def _text(code):
    """A choice code as text, the way QGIS writes the same value from the field."""
    if isinstance(code, bool):
        return str(code).lower()
    if isinstance(code, float) and math.isfinite(code) and code == int(code):
        return str(int(code))
    return _NO_VALUE if code is None else str(code)


def _preset(column):
    """The server's default as a QGIS expression, if it is a plain value."""
    value = column.default
    if value is None or column.type not in ("string", "boolean", "integer", "bigint", "float"):
        return None
    if column.type == "string":
        return "'%s'" % str(value).replace("\\", "\\\\").replace("'", "''")
    if column.type == "boolean":
        return "true" if str(value).lower() in ("true", "t", "1") else "false"
    try:
        return repr(float(value) if column.type == "float" else int(value))
    except (TypeError, ValueError):
        return None


# -- style --------------------------------------------------------------------

def apply_style(layer, style):
    """A plain symbol in the dataset's AmigoCloud colours. Ignores what it can't read."""
    kind = QgsWkbTypes.geometryType(layer.wkbType())
    types = QgsWkbTypes.GeometryType
    wanted = {types.PointGeometry: "point", types.LineGeometry: "line",
              types.PolygonGeometry: "polygon"}.get(kind)
    part = next((s for s in style or [] if isinstance(s, dict) and s.get("type") == wanted), None)
    if not wanted or part is None:
        return
    color = _color(part.get("color"), part.get("opacity"))
    if color is None:
        return
    outline = (_color(part.get("outline-color"), part.get("outline-opacity"))
               or QColor(color).darker(140))
    width = _millimetres(part.get("outline-size"), 0.2)
    if wanted == "point":
        symbol = QgsMarkerSymbol.createSimple({
            "name": "circle", "color": _rgba(color), "outline_color": _rgba(outline),
            "outline_width": str(width), "size": str(_millimetres(part.get("size"), 2.4))})
    elif wanted == "line":
        symbol = QgsLineSymbol.createSimple({
            "color": _rgba(color), "capstyle": "round", "joinstyle": "round",
            "width": str(_millimetres(part.get("size") or part.get("width"), 0.6))})
    else:
        symbol = QgsFillSymbol.createSimple({
            "color": _rgba(color), "outline_color": _rgba(outline), "outline_width": str(width)})
    layer.setRenderer(QgsSingleSymbolRenderer(symbol))


def _color(text, opacity):
    color = QColor(str(text or ""))
    if not color.isValid():
        return None
    try:
        color.setAlphaF(min(1.0, max(0.0, float(opacity))))
    except (TypeError, ValueError):
        pass
    return color


def _rgba(color):
    return "%d,%d,%d,%d" % (color.red(), color.green(), color.blue(), color.alpha())


def _millimetres(pixels, fallback):
    try:
        return round(min(20.0, max(0.0, float(pixels))) * 25.4 / 96, 3)
    except (TypeError, ValueError):
        return fallback


# -- pending badge in the layer tree ------------------------------------------

class Badges:
    """Shows the number of changes not checked in next to each layer's name.

    The view lists badges by the address of the tree node and does not notice when
    the node is deleted: closing a project or dragging a layer does that. A badge has
    to be taken off before, or QGIS crashes when another node gets the same address.
    """

    def __init__(self, tree_view):
        self._view = tree_view
        self._shown = {}        # layer id -> (count, indicator, node)
        self._open = True
        self._root = QgsProject.instance().layerTreeRoot()
        self._root.willRemoveChildren.connect(self._nodes_go)

    def close(self):
        self._open = False
        self.clear()
        self._root.willRemoveChildren.disconnect(self._nodes_go)

    def show(self, layer, count):
        if self._shown.get(layer.id(), (0,))[0] == count:
            return
        self.remove(layer.id())
        node = self._root.findLayer(layer.id())
        if not count or node is None or self._view is None:
            return
        badge = QgsLayerTreeViewIndicator(self._view)
        badge.setIcon(_badge_icon(count, self._view.palette()))
        badge.setToolTip("%d change%s not checked in to AmigoCloud"
                         % (count, "" if count == 1 else "s"))
        self._view.addIndicator(node, badge)
        self._shown[layer.id()] = (count, badge, node)

    def remove(self, layer_id):
        _, badge, node = self._shown.pop(layer_id, (0, None, None))
        if badge is not None:
            self._view.removeIndicator(node, badge)
            badge.deleteLater()

    def clear(self):
        for layer_id in list(self._shown):
            self.remove(layer_id)

    def _nodes_go(self, parent, first, last):
        going = []
        for child in parent.children()[first:last + 1]:
            going += [child] if QgsLayerTree.isLayer(child) else child.findLayers()
        for layer_id, (count, _, node) in list(self._shown.items()):
            if node in going:
                self.remove(layer_id)
                QTimer.singleShot(0, partial(self._follow, layer_id, count))

    def _follow(self, layer_id, count):
        """The layer was only moved: show the badge at its new place."""
        layer = QgsProject.instance().mapLayer(layer_id)
        if layer is not None and self._open and layer_id not in self._shown:
            self.show(layer, count)


def _badge_icon(count, palette):
    side = 64
    picture = QPixmap(side, side)
    picture.fill(Qt.GlobalColor.transparent)
    painter = QPainter(picture)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(palette.color(QPalette.ColorRole.Highlight))
    painter.drawEllipse(2, 2, side - 4, side - 4)
    painter.setPen(palette.color(QPalette.ColorRole.HighlightedText))
    font = painter.font()
    font.setBold(True)
    text = str(count) if count < 100 else "99+"
    font.setPixelSize({1: 44, 2: 34, 3: 24}[len(text)])
    painter.setFont(font)
    painter.drawText(QRectF(0, 0, side, side), Qt.AlignmentFlag.AlignCenter, text)
    painter.end()
    return QIcon(picture)
