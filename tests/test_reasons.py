"""Rejections as the live server words them, and what the user reads."""
import unittest

from core.reasons import explain
from core.schema import Column

COLUMNS = [
    Column("name", "string", max_length=5, alias="Nombre"),
    Column("kind", "string", choices=[{"code": "a", "value": "Alpha"}], alias="Tipo"),
    Column("kind_old", "string"),
    Column("code", "string", nullable=False),
    Column("pole", "string", alias="Poste", related_to=7),
]


class Reasons(unittest.TestCase):
    def check(self, server, expected, **values):
        self.assertEqual(explain(server, COLUMNS, values), expected)

    def test_known_reasons(self):
        self.check('null value in column "code" violates not-null constraint',
                   "“code” can't be empty.", code=None)
        self.check('null value in column "secret" violates not-null constraint',
                   "“secret” can't be empty.", code="x")
        self.check("value too long for type character varying(5)",
                   "“Nombre” is too long: 6 characters, and the limit is 5.", name="ábcdef")
        choice = ('new row for relation "dataset_12" violates check constraint '
                  '"dataset_12_%s_iEhFuJBymyX_chk"')
        self.check(choice % "kind", "“zz” is not one of the choices for “Tipo”.",
                   kind="zz", kind_old="fine")
        self.check(choice % "kind_old", "AmigoCloud does not allow this value in “kind_old”: bad",
                   kind="a", kind_old="bad")
        self.check('duplicate key value violates unique constraint "dataset_12_code_key"',
                   "Another row already has “A1” in “code”.", code="A1")

    def test_links(self):
        text = ('insert or update on table "dataset_12" violates foreign key constraint '
                '"dataset_12_pole_fkey"')
        said = "“Poste” links to a row that is not on AmigoCloud. If you added that row in QGIS, " \
               "check in %s first."
        self.check(text, said % "its dataset", pole="a" * 32)
        self.assertEqual(explain(text, COLUMNS, {"pole": "a" * 32}, {7: "Poles"}),
                         said % "“Poles”")
        self.check(text, text, code="x")
        self.assertEqual(explain(text, COLUMNS, {}), text)      # a deleted row has no values
        two = COLUMNS + [Column("meter", "string", related_to=8)]
        values = {"pole": "a" * 32, "meter": "b" * 32}
        self.assertEqual(explain(text.replace("pole_", "pole_9aBcDeFgHiJ_"), two, values),
                         said % "its dataset")

    def test_anything_else_is_shown_as_it_is(self):
        for text in ('new row for relation "dataset_12" violates check constraint "tall"',
                     "value too long for type character varying(5)", "something new", ""):
            self.check(text, text, kind="a")

    def test_long_values_are_cut(self):
        text = explain('violates check constraint "dataset_1_kind_x_chk"', COLUMNS,
                       {"kind": "z" * 500})
        self.assertLess(len(text), 100)


if __name__ == "__main__":
    unittest.main()
