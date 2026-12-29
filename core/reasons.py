"""Why the server refused a row, in words that say which field to fix."""
import re

_NULL = re.compile(r'null value in column "([^"]+)"')
_LONG = re.compile(r"value too long for type character varying\((\d+)\)")
_CHECK = re.compile(r'violates check constraint "([^"]+)"')
_LINK = re.compile(r'violates foreign key constraint "([^"]+)"')
_UNIQUE = re.compile(r'violates unique constraint "([^"]+)"')


def explain(text, columns, values, datasets=None):
    """``text`` is PostgreSQL's message, ``values`` the row that was sent (names to
    local values), ``datasets`` {id: name} of the linked ones. A message this does not
    know is returned as it is."""
    columns = [c for c in columns if c.name in values]

    found = _NULL.search(text)
    if found:
        column = next((c for c in columns if c.name == found.group(1)), None)
        return "“%s” can't be empty." % (column.label if column else found.group(1))

    found = _LONG.search(text)
    if found:
        limit = int(found.group(1))
        for column in columns:
            value = values.get(column.name)
            if column.max_length == limit and isinstance(value, str) and len(value) > limit:
                return "“%s” is too long: %d characters, and the limit is %d." % (
                    column.label, len(value), limit)

    found = _CHECK.search(text)
    column = found and _of_constraint(found.group(1), columns)
    if column:
        value = values.get(column.name)
        if column.choices and value is not None:
            return "“%s” is not one of the choices for “%s”." % (_short(value), column.label)
        return "AmigoCloud does not allow this value in “%s”: %s" % (column.label, _short(value))

    found = _LINK.search(text)
    linked = [c for c in columns if c.related_to and values.get(c.name) is not None]
    column = found and (_of_constraint(found.group(1), linked)
                        or (linked[0] if len(linked) == 1 else None))
    if column:
        name = (datasets or {}).get(column.related_to)
        return ("“%s” links to a row that is not on AmigoCloud. If you added that row in QGIS, "
                "check in %s first." % (column.label, "“%s”" % name if name else "its dataset"))

    found = _UNIQUE.search(text)
    column = found and _of_constraint(found.group(1), columns)
    if column:
        return "Another row already has “%s” in “%s”." % (
            _short(values.get(column.name)), column.label)
    return text


def _of_constraint(constraint, columns):
    """AmigoCloud calls them dataset_<id>_<column>_..."""
    rest = re.sub(r"^dataset_\d+_", "", constraint)
    names = [c for c in columns if rest.startswith(c.name + "_")]
    return max(names, key=lambda c: len(c.name), default=None)


def _short(value):
    text = "empty" if value is None else str(value)
    return text if len(text) <= 40 else text[:39] + "…"
