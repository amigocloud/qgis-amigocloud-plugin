"""Demo datasets for manual use of the plugin."""
import math
import random


def seed(server):
    """Create the demo datasets; returns {name: id}."""
    rnd = random.Random(7)
    west, south = -68.15, -16.52

    def near(spread=0.03):
        return west + rnd.uniform(0, spread), south + rnd.uniform(0, spread)

    ids = {}

    def add(name, schema, rows, **info):
        ids[name] = server.create_dataset(name, schema, rows, **info)

    species = ["Jacarandá", "Molle", "Kiswara", "Ciprés", "Álamo", "Queñua"]
    add("Árboles urbanos", [
        {"name": "nombre", "type": "string", "alias": "Nombre", "max_length": 80, "nullable": False},
        {"name": "estado", "type": "string", "alias": "Estado", "choices": [
            {"code": "B", "value": "Bueno"}, {"code": "R", "value": "Regular"},
            {"code": "M", "value": "Muy malo, ¡reemplazar!"}]},
        {"name": "altura", "type": "float", "alias": "Altura (m)"},
        {"name": "protegido", "type": "boolean", "alias": "Protegido", "default": False},
        {"name": "plantado", "type": "date", "alias": "Fecha de plantación"},
        {"name": "visita", "type": "datetime", "alias": "Última visita"},
        {"name": "numero", "type": "integer", "default": "SEQUENCE", "auto_populate": True,
         "editable": False},
        {"name": "updated_at", "type": "datetime", "auto_update": True, "editable": False},
        {"name": "geom", "type": "geometry", "geometry_type": "POINT"},
    ], [{
        "nombre": "%s %d" % (rnd.choice(species), i), "estado": rnd.choice("BRM"),
        "altura": round(rnd.uniform(1, 25), 2), "protegido": rnd.random() < 0.2,
        "plantado": "20%02d-%02d-%02d" % (rnd.randint(0, 24), rnd.randint(1, 12), rnd.randint(1, 28)),
        "visita": "2026-11-%02d %02d:30:00.5" % (rnd.randint(1, 30), rnd.randint(0, 23)),
        "geom": "POINT(%r %r)" % near(),
    } for i in range(1, 301)])

    def road():
        x, y = near()
        points = []
        for _ in range(8):
            points.append("%r %r" % (x, y))
            x, y = x + rnd.uniform(0, 0.002), y + rnd.uniform(-0.001, 0.001)
        return "LINESTRING(%s)" % ",".join(points)
    add("Roads", [
        {"name": "name", "type": "string"},
        {"name": "lanes", "type": "integer", "default": 2},
        {"name": "surface", "type": "string", "choices": [
            {"code": "paved", "value": "Paved"}, {"code": "gravel", "value": "Gravel"}]},
        {"name": "geom", "type": "geometry", "geometry_type": "MULTILINESTRING"},
    ], [{"name": "Road %d" % i, "lanes": rnd.randint(1, 4),
         "surface": rnd.choice(["paved", "gravel"]), "geom": road()} for i in range(1, 61)])

    parcels = []
    for i in range(120):
        x, y = west + (i % 12) * 0.002, south + (i // 12) * 0.002
        ring = [(x, y), (x + .0018, y), (x + .0018, y + .0018), (x, y + .0018), (x, y)]
        parcels.append({"amigo_id": "%032x" % (i + 1), "code": "P-%04d" % i, "area_m2": 38000 + i / 3.0, "owners": rnd.randint(1, 5),
                        "geom": "POLYGON((%s))" % ",".join("%r %r" % p for p in ring)})
    add("Parcels", [
        {"name": "code", "type": "string", "max_length": 10, "nullable": False},
        {"name": "area_m2", "type": "float", "alias": "Area (m2)"},
        {"name": "owners", "type": "integer"},
        {"name": "geom", "type": "geometry", "geometry_type": "MULTIPOLYGON"},
    ], parcels)

    add("Inspections", [
        {"name": "inspector", "type": "string"},
        {"name": "parcel", "type": "string", "alias": "Parcel", "max_length": 32,
         "related_to": ids["Parcels"]},
        {"name": "day", "type": "date"},
        {"name": "start_time", "type": "time"},
        {"name": "tags", "type": "string_array"},
        {"name": "notes", "type": "string"},
    ], [{"inspector": rnd.choice(["Inés", "Tom", "Zoë"]), "parcel": "%032x" % (i % 7 + 1), "day": "2026-12-%02d" % (i % 28 + 1),
         "start_time": "%02d:15:00" % (i % 24), "tags": ["a", "b"][:i % 3],
         "notes": "Visit %d" % i} for i in range(1, 41)])

    add("Sensors (20k points)", [
        {"name": "serial", "type": "bigint"},
        {"name": "reading", "type": "float"},
        {"name": "geom", "type": "geometry", "geometry_type": "POINT"},
    ], [{"serial": 10 ** 10 + i, "reading": math.sin(i / 50.0),
         "geom": "POINT(%r %r)" % near(0.2)} for i in range(20000)])
    return ids
