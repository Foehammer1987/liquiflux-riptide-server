"""Imports a Riptide pack (.xrpack, see PACK-FORMAT.md) made by Riptide Desktop (X-Ray Desktop before 0.2.0).

A pack is untrusted input: it's checked completely (names, sizes, compression ratio, hashes,
JSON shapes, .npy headers without pickle) into a staging folder next to the destination,
and only if everything passes are the files moved into place, one atomic rename each.
"""

from __future__ import annotations

import hashlib
import io
import json
import math
import os
import re
import shutil
import stat
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

# Pack magic. Riptide Desktop keeps writing the X-Ray era's "liquiflux-xray-pack" so that servers
# from before the rename can still import its packs; "liquiflux-riptide-pack" is accepted too, for
# when the desktop app switches to it once older servers are gone.
FORMAT = "liquiflux-xray-pack"
FORMATS = (FORMAT, "liquiflux-riptide-pack")
# The scanner id keeps its X-Ray era name: every timeline already made carries it.
SCANNER = "liquiflux-xray 1"

MAX_PACK = 1 << 30
MAX_TOTAL = 4 << 30
MAX_MEMBERS = 200_000
MAX_RATIO = 100
MAX_TIMELINE = 2 << 20
MAX_NPY = 160 << 10
MAX_MANIFEST = 64 << 20  # a full library lists every file with its hash
MAX_OVERRIDES = 64 << 10

TIMELINE_RE = re.compile(r"timelines/([0-9]{1,12})\.json")
PEOPLE_RE = re.compile(r"people/([0-9a-f]{16})\.npy")
DIRS = {"timelines/", "people/"}
OVERRIDE_RE = re.compile(r"^\s*([0-9]{1,12})\s+(animated|live)\s*(#.*)?$")


class PackError(Exception):
    pass


@dataclass
class Result:
    ok: bool = False
    pack: str = ""
    mode: str = ""
    timelines_new: int = 0
    timelines_replaced: int = 0
    timelines_kept: int = 0
    rekeyed: int = 0
    people: int = 0
    people_skipped: str = ""
    overrides: int = 0
    skipped: list = field(default_factory=list)
    error: str = ""

    def skip(self, key: str, why: str) -> None:
        if len(self.skipped) < 500:
            self.skipped.append({"ratingKey": key, "reason": why})


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def check_timeline(key: str, raw: bytes) -> dict:
    try:
        d = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as e:
        raise PackError(f"timelines/{key}.json isn't valid UTF-8 JSON") from e
    if not isinstance(d, dict) or d.get("v") != 1:
        raise PackError(f"timelines/{key}.json isn't a v1 timeline")
    if str(d.get("ratingKey")) != key:
        raise PackError(f"timelines/{key}.json says ratingKey {str(d.get('ratingKey'))[:20]!r}")
    if d.get("scanner", SCANNER) != SCANNER:
        raise PackError(f"timelines/{key}.json is from scanner {str(d.get('scanner'))[:40]!r}")
    people = d.get("people", [])
    spans = d.get("spans", [])
    if not isinstance(people, list) or not isinstance(spans, list) or len(people) > 1000 or len(spans) > 200_000:
        raise PackError(f"timelines/{key}.json has a bad people/spans list")
    for p in people:
        if not isinstance(p, dict) or not isinstance(p.get("tag"), str) or len(p["tag"]) > 200:
            raise PackError(f"timelines/{key}.json has a bad person")
        if "id" in p and p["id"] is not None and not (isinstance(p["id"], int) and not isinstance(p["id"], bool)):
            raise PackError(f"timelines/{key}.json has a bad person id")
        if "role" in p and p["role"] is not None and (not isinstance(p["role"], str) or len(p["role"]) > 400):
            raise PackError(f"timelines/{key}.json has a bad role")
        if not all(isinstance(a, int) and not isinstance(a, bool) and 0 <= a < len(people) for a in p.get("alike", [])):
            raise PackError(f"timelines/{key}.json has a bad alike list")
    for s in spans:
        if not isinstance(s, list) or len(s) < 4 or not all(_num(x) for x in s[:4]) or not (0 <= s[2] < len(people)) or s[2] != int(s[2]):
            raise PackError(f"timelines/{key}.json has a bad span")
    for c in d.get("chapters", []) or []:
        if not isinstance(c, dict) or not _num(c.get("start")) or not _num(c.get("end")) or not (c.get("confidence") is None or _num(c.get("confidence"))):
            raise PackError(f"timelines/{key}.json has a bad chapter")
    for k in ("quality",):
        if k in d and d[k] is not None and not _num(d[k]):
            raise PackError(f"timelines/{key}.json has a bad {k}")
    for k in ("scanned", "rebuilt", "guid", "title", "skipped"):
        if k in d and d[k] is not None and (not isinstance(d[k], str) or len(d[k]) > 500):
            raise PackError(f"timelines/{key}.json has a bad {k}")
    return d


def check_npy(name: str, raw: bytes) -> np.ndarray:
    if len(raw) > MAX_NPY:
        raise PackError(f"{name} is too big")
    try:
        a = np.load(io.BytesIO(raw), allow_pickle=False)
    except Exception as e:  # noqa: BLE001 - any parse failure is a bad pack
        raise PackError(f"{name} isn't a plain .npy array") from e
    if not isinstance(a, np.ndarray) or a.dtype != np.dtype("<f4") or a.ndim != 2 or a.shape[1] != 512 or not (1 <= a.shape[0] <= 64):
        raise PackError(f"{name} isn't float32 (n, 512)")
    if not np.isfinite(a).all():
        raise PackError(f"{name} has NaN or infinite values")
    return a


def _read(z: zipfile.ZipFile, info: zipfile.ZipInfo, limit: int) -> bytes:
    """Reads a member, never more than its declared size (or limit), whatever the header says."""
    if info.file_size > limit:
        raise PackError(f"{info.filename} is too big")
    with z.open(info) as f:
        data = f.read(info.file_size + 1)
    if len(data) != info.file_size:
        raise PackError(f"{info.filename} isn't the size its header says")
    return data


def _stamp(d: dict) -> str | None:
    """When a timeline was last made: scanned, or rebuilt from its face sidecar (scanner rev 2's
    --rebuild keeps "scanned" and adds "rebuilt"), whichever is later. Both are ISO UTC times."""
    times = [str(d[k]) for k in ("scanned", "rebuilt") if isinstance(d.get(k), str) and d.get(k)]
    return max(times) if times else None


def _newer(pack: dict, have: dict | None) -> bool:
    if have is None:
        return True
    a, b = _stamp(pack), _stamp(have)
    if a and not b:
        return True
    if not a:
        return False
    return str(a) > str(b)


def import_pack(pack: Path, *, server_id: str, timelines: Path, cache: Path, overrides: Path, model_sha: dict, guids: dict[str, str] | None = None, replace_all: bool = False) -> Result:
    """guids: this server's {ratingKey: guid} for its movies, to re-key titles by guid."""
    res = Result(pack=pack.name)
    try:
        _import(pack, res, server_id, timelines, cache, overrides, model_sha, guids, replace_all)
        res.ok = True
    except PackError as e:
        res.error = str(e)[:500]
    except zipfile.BadZipFile as e:
        res.error = f"not a valid ZIP: {str(e)[:200]}"
    return res


def _import(pack: Path, res: Result, server_id, timelines: Path, cache: Path, overrides: Path, model_sha, guids, replace_all) -> None:
    st = pack.lstat()
    if not stat.S_ISREG(st.st_mode):
        raise PackError("not a regular file")
    if st.st_size > MAX_PACK:
        raise PackError("pack is over 1 GiB")
    with zipfile.ZipFile(pack) as z:
        infos = z.infolist()
        if len(infos) > MAX_MEMBERS:
            raise PackError("too many files in the pack")
        names, total = {}, 0
        for i in infos:
            n = i.filename
            if n in names:
                raise PackError(f"{n[:80]!r} is in the pack twice")
            names[n] = i
            if n in DIRS:
                continue
            if i.flag_bits & 0x1:
                raise PackError("encrypted members aren't allowed")
            if i.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
                raise PackError("only stored or deflated members are allowed")
            mode = (i.external_attr >> 16) & 0o170000
            if mode and mode != stat.S_IFREG:
                raise PackError(f"{n[:80]!r} isn't a plain file (symlink?)")
            if not (n == "manifest.json" or n == "overrides.txt" or TIMELINE_RE.fullmatch(n) or PEOPLE_RE.fullmatch(n)):
                raise PackError(f"unexpected file in the pack: {n[:80]!r}")
            total += i.file_size
            if total > MAX_TOTAL:
                raise PackError("pack unpacks to over 4 GiB")
            if i.file_size > 1024 and i.file_size > MAX_RATIO * max(i.compress_size, 1):
                raise PackError(f"{n[:80]!r} is compressed suspiciously well (zip bomb?)")
        if "manifest.json" not in names:
            raise PackError("no manifest.json")
        try:
            man = json.loads(_read(z, names["manifest.json"], MAX_MANIFEST).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise PackError("manifest.json isn't valid JSON") from e
        if not isinstance(man, dict) or man.get("format") not in FORMATS or man.get("version") != 1:
            raise PackError("not a v1 Riptide pack")
        if man.get("scanner") != SCANNER:
            raise PackError(f"pack is from scanner {str(man.get('scanner'))[:40]!r}, this server runs {SCANNER!r}")
        sid = (man.get("server") or {}).get("machineIdentifier") if isinstance(man.get("server"), dict) else None
        if sid != server_id:
            raise PackError("pack was made for a different Plex server")
        res.mode = man.get("mode") if man.get("mode") in ("full", "delta") else "full"
        files = man.get("files")
        if not isinstance(files, dict):
            raise PackError("manifest has no file list")
        present = {n for n in names if n not in DIRS and n != "manifest.json"}
        if set(files) != present:
            missing, extra = sorted(set(files) - present)[:3], sorted(present - set(files))[:3]
            raise PackError(f"manifest and pack don't match (missing {missing}, unlisted {extra})")
        for n, meta in files.items():
            if not isinstance(meta, dict) or not isinstance(meta.get("sha256"), str) or not isinstance(meta.get("bytes"), int):
                raise PackError(f"manifest entry for {n[:80]!r} is bad")
            if names[n].file_size != meta["bytes"]:
                raise PackError(f"{n[:80]!r} isn't the size the manifest says")
        models = man.get("models") if isinstance(man.get("models"), dict) else {}
        use_people = models.get("w600k_r50.onnx") == model_sha.get("w600k_r50.onnx")
        if not use_people:
            res.people_skipped = "pack was made with a different face model; photos will be redone here"

        # Check everything into memory-light staging folders on the destination filesystems.
        stage_t = timelines / f".staging-{os.getpid()}"
        stage_p = cache / "people" / f".staging-{os.getpid()}"
        for d in (stage_t, stage_p):
            shutil.rmtree(d, ignore_errors=True)
            d.mkdir(parents=True)
        try:
            moves: list[tuple[Path, Path]] = []
            override_text = None
            by_guid = {g: k for k, g in (guids or {}).items() if g}
            for n in sorted(files):
                data = _read(z, names[n], MAX_TIMELINE if n.startswith("timelines/") else MAX_NPY if n.startswith("people/") else MAX_OVERRIDES)
                if hashlib.sha256(data).hexdigest() != files[n]["sha256"].lower():
                    raise PackError(f"{n[:80]!r} doesn't match its sha256")
                if m := TIMELINE_RE.fullmatch(n):
                    key = m.group(1)
                    d = check_timeline(key, data)
                    if guids is not None:
                        g = d.get("guid")
                        if key not in guids or (g and guids[key] and guids[key] != g):
                            if g and g in by_guid:
                                key = by_guid[g]
                                d["ratingKey"] = key
                                res.rekeyed += 1
                            else:
                                res.skip(m.group(1), "not on this Plex server")
                                continue
                    dest = timelines / f"{key}.json"
                    have = None
                    if dest.exists():
                        try:
                            have = json.loads(dest.read_text(encoding="utf-8"))
                        except (OSError, ValueError):
                            have = None
                    if not replace_all and dest.exists() and not _newer(d, have):
                        res.timelines_kept += 1
                        continue
                    if dest.exists():
                        res.timelines_replaced += 1
                    else:
                        res.timelines_new += 1
                    tmp = stage_t / f"{key}.json"
                    tmp.write_text(json.dumps(d, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
                    moves.append((tmp, dest))
                elif m := PEOPLE_RE.fullmatch(n):
                    if not use_people:
                        continue
                    a = check_npy(n, data)
                    tmp = stage_p / f"{m.group(1)}.npy"
                    np.save(tmp, a, allow_pickle=False)
                    moves.append((tmp, cache / "people" / f"{m.group(1)}.npy"))
                    res.people += 1
                elif n == "overrides.txt":
                    try:
                        text = data.decode("utf-8")
                    except UnicodeDecodeError as e:
                        raise PackError("overrides.txt isn't UTF-8") from e
                    pack_ov = {}
                    for line in text.splitlines():
                        if not line.strip() or line.lstrip().startswith("#"):
                            continue
                        mm = OVERRIDE_RE.match(line)
                        if not mm:
                            raise PackError(f"bad overrides.txt line: {line[:60]!r}")
                        pack_ov[mm.group(1)] = mm.group(2)
                    res.overrides = len(pack_ov)
                    if pack_ov:
                        override_text = _merge_overrides(overrides, pack_ov)
            # Everything checked: move into place.
            for src, dst in moves:
                os.replace(src, dst)
            if override_text is not None:
                tmp = overrides.with_name(overrides.name + ".import")
                tmp.write_text(override_text, encoding="utf-8")
                os.replace(tmp, overrides)
        finally:
            shutil.rmtree(stage_t, ignore_errors=True)
            shutil.rmtree(stage_p, ignore_errors=True)


def _merge_overrides(path: Path, pack_ov: dict[str, str]) -> str:
    lines, seen = [], set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            m = OVERRIDE_RE.match(line)
            if m and m.group(1) in pack_ov:
                seen.add(m.group(1))
                lines.append(f"{m.group(1)} {pack_ov[m.group(1)]}  # from a pack")
            else:
                lines.append(line)
    for k, v in pack_ov.items():
        if k not in seen:
            lines.append(f"{k} {v}  # from a pack")
    return "\n".join(lines) + "\n"
