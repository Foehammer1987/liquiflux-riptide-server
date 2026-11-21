"""python -m unittest test_importer (needs numpy)."""

import hashlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

import numpy as np

import importer

SID = "abcdef0123456789abcdef0123456789abcdef01"
MODELS = {"det_10g.onnx": "d" * 64, "w600k_r50.onnx": "w" * 64}


def tl(key, scanned="2026-11-01T10:00:00Z", guid=None, **kw):
    d = {"v": 1, "scanner": importer.SCANNER, "ratingKey": key, "title": "T", "animated": False, "people": [{"tag": "A", "id": 1}], "spans": [[1, 2, 0, 0.9]], "chapters": [{"start": 0, "end": 10, "confidence": 0.7}], "quality": 0.7}
    if scanned:
        d["scanned"] = scanned
    if guid:
        d["guid"] = guid
    d.update(kw)
    return json.dumps(d).encode()


def npy(n=2):
    b = io.BytesIO()
    np.save(b, np.ones((n, 512), np.float32), allow_pickle=False)
    return b.getvalue()


def make(path, files, manifest=None, extra=None, **mkw):
    m = {"format": importer.FORMAT, "version": 1, "scanner": importer.SCANNER, "server": {"machineIdentifier": SID}, "models": MODELS, "mode": "full", "files": {n: {"sha256": hashlib.sha256(b).hexdigest(), "bytes": len(b)} for n, b in files.items()}}
    m.update(mkw)
    if manifest:
        manifest(m)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        for n, b in files.items():
            z.writestr(n, b)
        for n, b in (extra or {}).items():
            z.writestr(n, b)
        z.writestr("manifest.json", json.dumps(m))


class T(unittest.TestCase):
    def setUp(self):
        self.d = Path(tempfile.mkdtemp())
        self.tl, self.cache = self.d / "timelines", self.d / "cache"
        self.tl.mkdir()
        (self.cache / "people").mkdir(parents=True)
        self.ov = self.d / "overrides.txt"
        self.ov.write_text("4242 animated\n")
        self.pack = self.d / "p.xrpack"

    def run_import(self, **kw):
        a = dict(server_id=SID, timelines=self.tl, cache=self.cache, overrides=self.ov, model_sha=MODELS)
        a.update(kw)
        return importer.import_pack(self.pack, **a)

    def test_good_pack(self):
        make(self.pack, {"timelines/1.json": tl("1"), "people/0123456789abcdef.npy": npy(), "overrides.txt": b"4242 live\n77 animated\n"})
        r = self.run_import()
        self.assertTrue(r.ok, r.error)
        self.assertEqual((r.timelines_new, r.people, r.overrides), (1, 1, 2))
        self.assertTrue((self.tl / "1.json").exists())
        self.assertTrue((self.cache / "people" / "0123456789abcdef.npy").exists())
        self.assertIn("4242 live", self.ov.read_text())
        self.assertIn("77 animated", self.ov.read_text())
        self.assertEqual([p.name for p in self.tl.iterdir()], ["1.json"])  # no staging left

    def test_newer_wins(self):
        (self.tl / "1.json").write_bytes(tl("1", scanned="2026-11-01T12:00:00Z"))
        (self.tl / "2.json").write_bytes(tl("2", scanned=None))
        make(self.pack, {"timelines/1.json": tl("1", scanned="2026-11-01T11:00:00Z"), "timelines/2.json": tl("2")})
        r = self.run_import()
        self.assertEqual((r.timelines_kept, r.timelines_replaced), (1, 1))
        self.assertIn("12:00", (self.tl / "1.json").read_text())
        r = self.run_import(replace_all=True)
        self.assertIn("11:00", (self.tl / "1.json").read_text())

    def bad(self, files, **kw):
        if "extra" not in kw and "manifest" not in kw and not any(k in kw for k in ("server", "scanner", "format")):
            pass
        make(self.pack, files, **kw)
        r = self.run_import()
        self.assertFalse(r.ok)
        self.assertEqual(list(self.tl.iterdir()), [])
        return r.error

    def test_rev2_timelines(self):
        """Scanner rev 2 files (rev, stats.planned, a later rebuild, nocast skips) import, and a
        rebuild of the same scan replaces the server's copy."""
        (self.tl / "1.json").write_bytes(tl("1", rev=2))
        nocast = json.dumps({"v": 1, "scanner": importer.SCANNER, "rev": 2, "ratingKey": "3", "animated": False, "skipped": "nocast", "castIds": [], "people": [], "spans": []}).encode()
        make(self.pack, {"timelines/1.json": tl("1", rev=2, rebuilt="2026-11-02T08:00:00Z", stats={"frames": 2400, "planned": 2410}), "timelines/2.json": tl("2", rev=2), "timelines/3.json": nocast})
        r = self.run_import()
        self.assertTrue(r.ok, r.error)
        self.assertEqual((r.timelines_new, r.timelines_replaced), (2, 1))
        d = json.loads((self.tl / "1.json").read_text())
        self.assertEqual((d["rev"], d["rebuilt"], d["stats"]["planned"]), (2, "2026-11-02T08:00:00Z", 2410))
        self.assertEqual(json.loads((self.tl / "3.json").read_text())["skipped"], "nocast")

    def test_pack_magic_old_and_new(self):
        # Packs from X-Ray Desktop and Riptide Desktop use the old magic; the new one is accepted too.
        self.assertEqual(importer.FORMAT, "liquiflux-xray-pack")
        for magic in ("liquiflux-xray-pack", "liquiflux-riptide-pack"):
            for p in self.tl.iterdir():
                p.unlink()
            make(self.pack, {"timelines/1.json": tl("1")}, format=magic)
            r = self.run_import()
            self.assertTrue(r.ok, f"{magic}: {r.error}")
        for p in self.tl.iterdir():
            p.unlink()
        self.assertIn("not a v1", self.bad({"timelines/1.json": tl("1")}, format="something-else"))

    def test_other_server(self):
        self.assertIn("different Plex server", self.bad({"timelines/1.json": tl("1")}, server={"machineIdentifier": "x" * 40}))

    def test_other_scanner(self):
        self.assertIn("scanner", self.bad({"timelines/1.json": tl("1")}, scanner="other 2"))

    def test_bad_names(self):
        for n in ("../evil.json", "/abs.json", "timelines/../../x.json", "timelines/1a.json", "people/zz.npy", "x.txt", "timelines/1.json/"):
            with self.subTest(n=n):
                self.bad({"timelines/1.json": tl("1"), n: b"{}"})

    def test_unlisted_and_missing(self):
        self.assertIn("don't match", self.bad({"timelines/1.json": tl("1")}, extra={"timelines/2.json": tl("2")}))
        self.assertIn("don't match", self.bad({"timelines/1.json": tl("1")}, manifest=lambda m: m["files"].update({"timelines/3.json": {"sha256": "0" * 64, "bytes": 1}})))

    def test_hash_mismatch(self):
        self.assertIn("sha256", self.bad({"timelines/1.json": tl("1")}, manifest=lambda m: m["files"]["timelines/1.json"].update(sha256="0" * 64)))

    def test_timeline_checks(self):
        self.bad({"timelines/1.json": tl("2")})
        self.bad({"timelines/1.json": b"not json"})
        self.bad({"timelines/1.json": tl("1", spans=[[1, 2, 5, 0.9]])})
        self.bad({"timelines/1.json": tl("1", people=[{"tag": 5}])})
        self.bad({"timelines/1.json": b'{"v":1,"ratingKey":"1","spans":[[1,2,0,NaN]],"people":[{"tag":"a"}]}'})

    def test_npy_checks(self):
        b = io.BytesIO()
        np.save(b, np.array([{"a": 1}], dtype=object), allow_pickle=True)
        self.bad({"people/0123456789abcdef.npy": b.getvalue()})
        b = io.BytesIO()
        np.save(b, np.ones((2, 512), np.float64))
        self.bad({"people/0123456789abcdef.npy": b.getvalue()})
        self.bad({"people/0123456789abcdef.npy": npy(65)})

    def test_people_need_same_model(self):
        make(self.pack, {"timelines/1.json": tl("1"), "people/0123456789abcdef.npy": npy()}, models={"w600k_r50.onnx": "other"})
        r = self.run_import()
        self.assertTrue(r.ok)
        self.assertEqual(r.people, 0)
        self.assertFalse((self.cache / "people" / "0123456789abcdef.npy").exists())

    def test_zip_bomb(self):
        self.assertIn("compressed", self.bad({"timelines/1.json": b'{"v":1,"ratingKey":"1","people":[],"spans":[]' + b" " * 3_000_000 + b"}"}))

    def test_symlink_member(self):
        make(self.pack, {"timelines/1.json": tl("1")})
        with zipfile.ZipFile(self.pack, "a") as z:
            zi = zipfile.ZipInfo("timelines/2.json")
            zi.external_attr = (0o120777 << 16)
            z.writestr(zi, "/etc/passwd")
        r = self.run_import()
        self.assertFalse(r.ok)

    def test_rekey_by_guid(self):
        make(self.pack, {"timelines/1.json": tl("1", guid="plex://movie/a"), "timelines/9.json": tl("9", guid="plex://movie/gone")})
        r = self.run_import(guids={"5": "plex://movie/a"})
        self.assertTrue(r.ok, r.error)
        self.assertEqual(r.rekeyed, 1)
        self.assertEqual(json.loads((self.tl / "5.json").read_text())["ratingKey"], "5")
        self.assertEqual(r.skipped, [{"ratingKey": "9", "reason": "not on this Plex server"}])

    def test_not_zip(self):
        self.pack.write_bytes(b"PK\x03\x04garbage")
        self.assertFalse(self.run_import().ok)


if __name__ == "__main__":
    unittest.main()
