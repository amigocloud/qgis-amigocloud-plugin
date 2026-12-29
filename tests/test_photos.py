"""Photo galleries: the lists in their checkouts, the files, and the check-in."""
import os
import shutil
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from core import api, photos, store, sync
from core.api import Client, UrllibTransport
from core.errors import AmigoError, BadRequest, Cancelled, NetworkError, PermissionDenied
from core.links import parse_connection

try:
    from .server import TestServer
except ImportError as error:
    raise unittest.SkipTest("AmigoCloud test server: %s" % error)


def key(number):
    return "%032x" % number


ONE, TWO, THREE = key(1), key(2), key(3)
COMPLETE = r"^POST \S*/chunked_upload/complete"


class Photos(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = TestServer(state_delay=0)
        cls.server.start()
        cls.addClassCleanup(cls.server.stop)
        cls.server.hang_seconds = 0.5

    def setUp(self):
        self.addCleanup(self.server.clear_faults)
        self.folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.folder)
        self.ds = self.server.create_dataset(
            "Trees", [{"name": "name", "type": "string"}],
            [{"amigo_id": ONE, "name": "Oak"}, {"amigo_id": TWO, "name": "Elm"}])
        self.gallery = self.server.create_gallery(self.ds, "Fotos ñ")
        self.path = os.path.join(self.folder, "año", "d%d.gpkg" % self.ds)
        self.file = photos.gallery_path(self.path, self.gallery)

    def client(self, level="ADMIN", cancelled=lambda: False):
        return Client(parse_connection(self.server.token_for(level), self.server.link),
                      UrllibTransport(), cancelled, sleep=lambda seconds: None)

    def check_out(self):
        client = self.client()
        sync.check_out(client, client.dataset(self.ds), self.path)
        return photos.update(client, self.path)

    def update(self):
        with store.Checkout.open(self.path) as checkout:
            sync.get_updates(self.client(), checkout)
        return photos.update(self.client(), self.path)

    def check_in(self, ids=None, client=None, **more):
        client = client or self.client()
        with store.Checkout.open(self.path) as checkout:
            result = sync.check_in(client, checkout, ids)
        return photos.check_in(client, self.path, ids, result, **more)

    def sql(self, query, *args, path=None):
        """What QGIS does to the file."""
        db = sqlite3.connect(path or self.file)
        try:
            with db:
                return db.execute(query, args).fetchall()
        finally:
            db.close()

    def add(self, row=ONE, name="árbol 1.jpg", data=b"picture", number=100):
        """Add a photo as the layer's form does."""
        place = os.path.join(photos.folder(self.file), key(number))
        os.makedirs(place)
        with open(os.path.join(place, name), "wb") as file:
            file.write(data)
        self.sql("INSERT INTO data (amigo_id, source_amigo_id, filename) VALUES (?, ?, ?)",
                 key(number), row, name)
        return key(number)

    def rows(self):
        return {r[0]: r[1:] for r in self.sql(
            "SELECT amigo_id, source_amigo_id, filename, mime_type FROM data")}

    def waiting(self):
        return [(c.amigo_id, c.op) for c in photos.pending(self.path)]

    # -- lists

    def test_list(self):
        mine, _ = self.server.add_photo(self.gallery, ONE, name="a.jpg")
        self.server.add_photo(self.gallery, key(9), name="its row is gone.jpg")
        applied = self.check_out()
        self.assertEqual((applied.added, self.rows()), (1, {mine: (ONE, "a.jpg", "image/jpeg")}))
        self.assertEqual(photos.changes(self.client(), self.path), (0, 0, 0))
        self.assertEqual(photos.local(self.path), {self.gallery: self.file})

        other, _ = self.server.add_photo(self.gallery, TWO, name="b.jpg")
        self.server.delete_photo(self.gallery, mine)
        self.assertEqual(photos.changes(self.client(), self.path), (1, 0, 1))
        applied = self.update()
        self.assertEqual((applied.added, applied.removed), (1, 1))
        self.assertEqual(list(self.rows()), [other])

    def test_moving_the_file_on_the_server_is_no_change(self):
        self.server.add_photo(self.gallery, ONE)
        self.check_out()
        self.server.move_to_storage(self.gallery)
        self.assertEqual(photos.changes(self.client(), self.path), (0, 0, 0))
        applied = self.update()
        self.assertEqual((applied.added, applied.changed, applied.removed), (0, 0, 0))

    def test_gallery_that_is_new_or_gone(self):
        self.check_out()
        later = self.server.create_gallery(self.ds, "Old", without=("mime_type", "amigocloud_url"))
        self.server.add_photo(later, ONE)
        self.assertEqual(photos.changes(self.client(), self.path), (1, 0, 0))
        self.assertEqual(self.update().added, 1)
        self.assertEqual(set(photos.local(self.path)), {self.gallery, later})
        self.assertEqual(photos.gone(self.client(), self.path), [])
        self.server.delete_gallery(later)
        file = photos.gallery_path(self.path, later)
        self.update()
        self.assertEqual(photos.gone(self.client(), self.path), [file])
        self.sql("DELETE FROM data", path=file)
        self.assertEqual(photos.gone(self.client(), self.path), [])
        result = self.check_in()
        self.assertEqual([text for _, text in result.rejected], [photos.NO_GALLERY])

    def test_dataset_without_photos(self):
        self.server.delete_gallery(self.gallery)
        self.check_out()
        self.assertEqual(photos.local(self.path), {})
        self.assertEqual(photos.pending(self.path), [])
        self.assertEqual(photos.changes(self.client(), self.path), (0, 0, 0))

    def test_interrupted_list_continues(self):
        self.server.add_photo(self.gallery, ONE)
        client = self.client()
        sync.check_out(client, client.dataset(self.ds), self.path)
        self.server.fail_next("500_before", 3, r"^GET \S*/sql")
        with self.assertRaises(AmigoError):
            photos.update(client, self.path)
        self.assertEqual(photos.pending(self.path), [])
        self.server.clear_faults()
        self.assertEqual(photos.update(client, self.path).added, 1)
        self.sql("DELETE FROM data")
        self.assertEqual(len(self.waiting()), 1)

    # -- looking

    def test_fetch(self):
        mine, name = self.server.add_photo(self.gallery, ONE, b"the photo", "azul 100%.jpg")
        self.check_out()
        file = os.path.join(photos.folder(self.file), mine, name)
        self.assertIsNone(photos.at_hand(file))
        small = photos.fetch(self.client("READ"), file)
        self.assertEqual(Path(small).read_bytes()[:4], b"\x89PNG")
        self.assertEqual((photos.at_hand(file), photos.at_hand(file, full=True)), (small, None))
        self.server.move_to_storage(self.gallery)
        self.assertEqual(photos.fetch(self.client("READ"), file, full=True), file)
        self.assertEqual(Path(file).read_bytes(), b"the photo")
        self.assertEqual(photos.at_hand(file), file)
        requests = len(self.server.requests)
        self.assertEqual(photos.fetch(self.client(), file), file)
        self.assertEqual(len(self.server.requests), requests)

    def test_fetch_refuses(self):
        self.check_out()
        root = photos.folder(self.file)
        added = self.add()
        os.remove(os.path.join(root, added, "árbol 1.jpg"))
        for file in (os.path.join(root, key(7), "x.jpg"), os.path.join(root, added, "árbol 1.jpg"),
                     os.path.join(root, "x.jpg"), os.path.join(root, key(7), "..", "x.jpg"), ""):
            with self.subTest(file=file), self.assertRaises(AmigoError):
                photos.fetch(self.client(), file)

    # -- check in

    def test_add_and_delete(self):
        old, _ = self.server.add_photo(self.gallery, TWO)
        self.check_out()
        self.sql("DELETE FROM data")
        new = self.add(name="a+b #1.jpg")
        changes = photos.pending(self.path)
        self.assertEqual([(c.op, c.label, c.row, c.can_be_saved) for c in changes],
                         [("D", "photo.jpg (Elm)", TWO, True), ("I", "a+b #1.jpg (Oak)", ONE, True)])
        seen = []
        result = self.check_in(
            describe=lambda file: {"datetime": "2026-12-02T03:04:05",
                                   "location": "SRID=4326;POINT(-117.2 32.8)"},
            progress=lambda *news: seen.append(news))
        self.assertEqual((result.added, result.deleted, result.rejected), (1, 1, []))
        there = self.server.photos(self.gallery)
        self.assertEqual(list(there), [new])
        self.assertEqual(there[new]["place"], "POINT(-117.2 32.8)")
        self.assertEqual(self.server.gallery(self.gallery).files[new], ("a_b _1.jpg", b"picture"))
        self.assertEqual(self.rows(), {new: (ONE, "a_b _1.jpg", "image/jpeg")})
        self.assertEqual(self.waiting(), [])
        self.assertTrue(os.path.isfile(os.path.join(photos.folder(self.file), new, "a_b _1.jpg")))
        self.assertTrue(all(0 <= done <= total for done, total, _ in seen))
        self.assertEqual(photos.changes(self.client(), self.path), (0, 0, 0))

    def test_big_file_goes_in_parts(self):
        self.check_out()
        data = os.urandom(2 * api.CHUNK + 5)
        new = self.add(data=data)
        self.assertEqual(self.check_in().added, 1)
        self.assertEqual(self.server.gallery(self.gallery).files[new][1], data)
        parts = [r for r in self.server.requests if r.path.endswith("/chunked_upload")]
        self.assertEqual(len(parts[-3:]), 3)

    def test_new_row_with_its_photo(self):
        self.check_out()
        self.sql("INSERT INTO data (amigo_id, name) VALUES (?, 'Ash')", THREE, path=self.path)
        new = self.add(row=THREE)
        self.assertEqual(photos.pending(self.path)[0].label, "árbol 1.jpg (Ash)")
        result = self.check_in([new])       # without its row
        self.assertEqual(result.rejected, [(new, photos.NO_ROW)])
        self.assertEqual(photos.pending(self.path)[0].error, photos.NO_ROW)
        result = self.check_in()
        self.assertEqual((result.added, result.rejected), (2, []))
        self.assertEqual(self.waiting(), [])

    def test_photo_that_cannot_be_sent(self):
        self.check_out()
        lost, empty, there = self.add(number=1001), self.add(number=1002, data=b""), \
            self.add(number=1003)
        shutil.rmtree(os.path.join(photos.folder(self.file), lost))
        picture = os.path.join(self.folder, "elsewhere.jpg")
        shutil.copy(__file__, picture)
        self.sql("UPDATE data SET filename = ? WHERE amigo_id = ?", picture, there)
        result = self.check_in()
        self.assertEqual(dict(result.rejected), {
            lost: photos.NO_FILE, there: photos.NO_FILE,
            empty: "The file of this photo is empty."})
        self.assertEqual(result.added, 0)

    def replace(self, amigo_id, name="new.jpg", data=b"another"):
        """Choose another file for a photo, as its form does."""
        place = photos.place_for(os.path.join(photos.folder(self.file), amigo_id, name))
        os.makedirs(os.path.dirname(place), exist_ok=True)
        with open(place, "wb") as file:
            file.write(data)
        self.sql("UPDATE data SET filename = ? WHERE amigo_id = ?", os.path.basename(place),
                 amigo_id)
        return os.path.basename(place)

    def test_replace_a_photo(self):
        mine, _ = self.server.add_photo(self.gallery, ONE)
        self.check_out()
        self.assertEqual(self.replace(mine, "photo.jpg"), "photo_2.jpg")    # a new name shows it
        change, = photos.pending(self.path)
        self.assertEqual((change.op, change.can_be_saved, change.label),
                         ("U", True, "photo_2.jpg (Oak)"))
        self.server.move_to_storage(self.gallery)
        result = self.check_in()
        self.assertEqual((result.edited, result.rejected, self.waiting()), (1, [], []))
        for number, (kind, where) in enumerate((
                ("500_after_commit", COMPLETE), ("500_before", COMPLETE),
                ("500_after_commit", "^DELETE"), ("500_before", "^DELETE"))):
            (now, (row, name, _)), = self.rows().items()
            self.assertEqual(row, ONE)
            place = os.path.join(photos.folder(self.file), now, name)
            self.assertTrue(os.path.isfile(place))
            os.remove(place)
            photos.fetch(self.client(), place, full=True)
            name = self.replace(now, "%d.jpg" % number, (kind + where).encode())
            self.server.fail_next(kind, 1, where)
            result = self.check_in()
            self.assertEqual((result.edited, result.added, result.unknown, self.waiting()),
                             (1, 0, [], []))
            self.assertEqual(list(self.server.gallery(self.gallery).files.values()),
                             [(name, (kind + where).encode())])
            self.assertEqual(self.server.gallery(self.gallery).received.count(name), 1)

    def test_replacing_ends_half_way(self):
        """The new photo is there, the old one is not deleted yet: nothing is lost."""
        mine, _ = self.server.add_photo(self.gallery, ONE)
        self.check_out()
        self.replace(mine)
        self.server.fail_next("500_before", 2, "^DELETE")
        result = self.check_in()
        self.assertEqual((result.edited, result.not_sent), (0, [mine]))
        self.assertEqual(sorted(r["filename"] for r in self.server.photos(self.gallery).values()),
                         ["new.jpg", "photo.jpg"])
        self.assertEqual(self.waiting(), [(mine, "U")])
        result = self.check_in()
        self.assertEqual((result.edited, self.waiting()), (1, []))
        self.assertEqual(self.server.gallery(self.gallery).received, ["photo.jpg", "new.jpg"])
        self.assertEqual([r[1] for r in self.rows().values()], ["new.jpg"])

    def test_replacing_ends_half_way_and_another_file_is_chosen(self):
        """Also under the same name: the last choice is what AmigoCloud gets."""
        mine, _ = self.server.add_photo(self.gallery, ONE)
        self.check_out()
        self.replace(mine)
        self.server.fail_next("500_before", 2, "^DELETE")
        self.check_in()
        photos.discard(self.path, [mine])
        os.remove(os.path.join(photos.folder(self.file), mine, "new.jpg"))
        self.assertEqual(self.replace(mine, data=b"the last"), "new.jpg")
        self.assertEqual(self.check_in().edited, 1)
        self.assertNotIn(mine, self.server.photos(self.gallery))
        self.assertIn(b"the last", [d for _, d in self.server.gallery(self.gallery).files.values()])

    def test_name_does_not_choose_what_is_sent(self):
        """The name of a photo from AmigoCloud can be the path of a file here."""
        secret = os.path.join(self.folder, "secret.txt")
        Path(secret).write_bytes(b"private")
        mine, _ = self.server.add_photo(self.gallery, ONE, name=secret)
        self.check_out()
        self.sql("UPDATE data SET source_amigo_id = ? WHERE amigo_id = ?", TWO, mine)
        self.server.delete_photo(self.gallery, mine)
        self.update()
        self.assertEqual(self.waiting(), [])        # deleted there: the move is dropped
        new = self.add()
        self.sql("UPDATE data SET filename = ? WHERE amigo_id = ?", secret, new)
        self.assertEqual(self.check_in().rejected, [(new, photos.NO_FILE)])
        self.assertEqual(self.server.gallery(self.gallery).files, {})
        for name in ("", ".", "..", None, 5, "../a.jpg", "/a.jpg", "a\\b.jpg", "C:a.jpg",
                     "\\\\host\\share\\a.jpg", "//host/share/a.jpg", "a\0.jpg"):
            self.assertFalse(photos.is_name(name), name)
        for name in ("a.jpg", "ñandú & más.jpg", "a..b.jpg", ".a.jpg", "12:30.jpg"):
            self.assertTrue(photos.is_name(name), name)

    def test_replaced_for_another_row(self):
        mine, _ = self.server.add_photo(self.gallery, ONE)
        self.check_out()
        self.replace(mine)
        self.sql("UPDATE data SET source_amigo_id = ? WHERE amigo_id = ?", TWO, mine)
        change, = photos.pending(self.path)
        self.assertTrue(all(f.writable for f in change.fields))
        self.assertEqual(self.check_in().edited, 1)
        self.assertEqual([r[0] for r in self.rows().values()], [TWO])

    def test_replaced_here_and_changed_there(self):
        first, second = (self.server.add_photo(self.gallery, ONE, name=n)[0] for n in "ab")
        self.check_out()
        self.replace(first), self.replace(second, "other.jpg")
        self.server.add_photo(self.gallery, ONE, b"theirs", "theirs.jpg", first)
        self.server.delete_photo(self.gallery, second)
        self.update()
        self.assertEqual(self.waiting(), [(first, "U"), (second, "I")])
        result = self.check_in()
        self.assertEqual((result.edited, result.added), (1, 1))
        self.assertEqual(sorted(self.server.gallery(self.gallery).files.values()),
                         [("new.jpg", b"another"), ("other.jpg", b"another")])

    def test_photo_cannot_move_to_another_row(self):
        mine, _ = self.server.add_photo(self.gallery, ONE)
        self.check_out()
        self.sql("UPDATE data SET source_amigo_id = ?", TWO)
        change = photos.pending(self.path)[0]
        self.assertEqual((change.op, change.can_be_saved), ("U", False))
        result = self.check_in()
        self.assertEqual(result.rejected, [(mine, photos.NO_MOVE)])
        photos.discard(self.path, [mine])
        self.assertEqual((self.waiting(), self.rows()[mine][0]), ([], ONE))

    def test_lost_answers(self):
        """Nothing is sent twice, and nothing is lost."""
        self.check_out()
        for kind in ("500_after_commit", "drop_connection", "500_before"):
            with self.subTest(kind=kind):
                name = kind + ".jpg"
                new = self.add(name=name, number=len(self.server.requests) + 5000)
                self.server.fail_next(kind, 1, COMPLETE)
                result = self.check_in()
                self.assertEqual((result.added, result.unknown), (1, []))
                self.assertEqual(self.server.gallery(self.gallery).received.count(name), 1)
                self.server.fail_next(kind, 1, "^DELETE")
                self.sql("DELETE FROM data WHERE amigo_id = ?", new)
                result = self.check_in()
                self.assertEqual((result.deleted, result.unknown, self.waiting()), (1, [], []))
        self.assertEqual(self.server.photos(self.gallery), {})

    def test_connection_goes(self):
        self.check_out()
        first, second = self.add(number=1001), self.add(number=1002, name="b.jpg")
        self.server.fail_next("drop_connection", 1, COMPLETE)
        client = self.client()
        real = client.select

        def select(sql):        # the look after the lost answer fails too
            if self.server.photos(self.gallery):
                raise NetworkError()
            return real(sql)
        client.select = select
        result = self.check_in(client=client)
        self.assertEqual((result.unknown, result.not_sent), ([first], [second]))
        result = self.check_in()
        self.assertEqual((result.already_there, result.added), ([first], 1))
        self.assertEqual(self.server.gallery(self.gallery).received, ["árbol 1.jpg", "b.jpg"])
        self.assertEqual(self.waiting(), [])

    def test_no_connection_for_long(self):
        self.check_out()
        new = self.add()
        self.server.fail_next("500_before", 2, r"chunked_upload")
        result = self.check_in()
        self.assertEqual((result.not_sent, result.unknown, result.added), ([new], [], 0))
        self.assertEqual(self.waiting(), [(new, "I")])

    def test_cancel(self):
        self.check_out()
        self.add(number=1001), self.add(number=1002, name="b.jpg")
        stop = []
        with self.assertRaises(Cancelled):
            self.check_in(cancelled=lambda: True)
        self.assertEqual(len(self.waiting()), 2)
        client = self.client(cancelled=lambda: bool(stop))
        real = client.add_photo

        def add_photo(*args):
            out = real(*args)
            stop.append(1)
            return out
        client.add_photo = add_photo
        result = self.check_in(client=client, cancelled=lambda: bool(stop))
        self.assertEqual((result.added, len(result.not_sent), result.stopped), (1, 1, True))
        stop.clear()
        self.assertEqual(self.update().added, 0)
        self.assertEqual(len(self.waiting()), 1)

    def test_rights(self):
        self.check_out()
        self.add()
        with self.assertRaises(PermissionDenied):
            self.check_in(client=self.client("COLLECT"))
        self.server.fail_next("429", 1, "chunked_upload")
        with self.assertRaises(AmigoError):
            self.check_in()
        self.assertEqual(len(self.waiting()), 1)

    def test_refused_by_the_server(self):
        self.check_out()
        new, client = self.add(), self.client()

        def refuse(*args):
            raise BadRequest("no", detail="This kind of file is not allowed")
        client.add_photo = refuse
        self.assertEqual(self.check_in(client=client).rejected,
                         [(new, "This kind of file is not allowed")])

    def test_others_were_faster(self):
        mine, _ = self.server.add_photo(self.gallery, ONE)
        other, _ = self.server.add_photo(self.gallery, ONE, name="b.jpg")
        self.check_out()
        self.sql("DELETE FROM data")
        self.server.delete_photo(self.gallery, mine)
        self.server.sql("UPDATE gallery_%d SET filename = 'c.jpg'" % self.gallery)
        result = self.check_in()
        self.assertEqual((result.already_there, result.deleted), ([mine], 1))
        self.assertEqual((self.server.photos(self.gallery), self.waiting()), ({}, []))

    # -- small things

    def test_discard(self):
        self.server.add_photo(self.gallery, ONE)
        self.check_out()
        self.sql("INSERT INTO data (amigo_id, name) VALUES (?, 'Ash')", THREE, path=self.path)
        self.add(row=THREE)
        kept = self.add(row=ONE, number=101, name="b.jpg")
        with store.Checkout.open(self.path) as checkout:
            checkout.discard([THREE])
        photos.discard(self.path, [THREE])      # its photo makes no sense without it
        self.assertEqual(self.waiting(), [(kept, "I")])
        self.sql("DELETE FROM data")
        photos.discard(self.path)
        self.assertEqual((self.waiting(), len(self.rows())), ([], 1))

    def test_files_of_photos_that_are_gone(self):
        mine, _ = self.server.add_photo(self.gallery, ONE)
        self.check_out()
        root = photos.folder(self.file)
        added = self.add()
        for name in (mine, key(500), key(501)):
            os.makedirs(os.path.join(root, name))
        old = time.time() - 2 * photos.STALE_SECONDS
        for name in (mine, added, key(500)):
            os.utime(os.path.join(root, name), (old, old))
        self.update()
        self.assertEqual(set(os.listdir(root)), {mine, added, key(501)})
        photos.remove(self.file)
        self.assertFalse(os.path.exists(self.file) or os.path.exists(root))


if __name__ == "__main__":
    unittest.main()
