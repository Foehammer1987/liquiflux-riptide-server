"""Liquiflux Riptide scanner: who's on screen when, for titles on a Plex server.

Samples a frame every few seconds, finds the faces in it and matches them against the cast's
photos (Plex's, plus TMDB's when a TMDB key is given). Each match gets a confidence weight from
how close the match is, how far ahead of the next-best actor it is, the face's size, the
detector's score and how front-on the face is. Chapters whose faces come out unsure are scanned
once more at double the resolution. Matches that hold for a few frames in a row become spans,
written to <out>/<ratingKey>.json for Liquiflux to read (see README.md).

Animated titles are never scanned: Liquiflux shows their whole cast instead.
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import itertools
import json
import math
import os
import queue
import re
import sys
import threading
import time
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path

import av
import cv2
import numpy as np
import onnxruntime as ort
import requests

try:
    from riptide_env import setting as _setting
except ImportError:  # run on its own, without the rest of the scanner folder
    def _setting(name: str, default: str = "") -> str:
        """RIPTIDE_<name>, else the X-Ray era's XRAY_<name>, else default."""
        return os.environ.get("RIPTIDE_" + name, "").strip() or os.environ.get("XRAY_" + name, "").strip() or default

# The scanner id keeps its X-Ray era name: every timeline and pack already made carries it,
# and Liquiflux and older servers compare it exactly.
SCANNER = "liquiflux-xray 1"
ANIMATED = {"animation", "anime"}

# What this scanner does differently from the files already out there, stamped in each timeline
# as "rev" (files from before it have none, read as 1). The served format is unchanged, so every
# Liquiflux reads either; "rev" only tells the scanner which films a rescan still has to do.
#   1: one keyframe per sample (thin wherever keyframes are far apart), one Plex photo per actor
#      unless a TMDB key was given.
#   2: the frame at each sample time; several cleaned-up photos per actor with a TMDB key; every
#      face kept in a sidecar file so timelines can be rebuilt without the video.
SCAN_REV = 2

# The animation probe's time limit in seconds (RIPTIDE_PROBE_SECONDS); it normally takes 10-30.
PROBE_SECONDS = 240
# A seek that lands further than this before its time means the file can't seek (see
# _seeking_dense); keyframes are normally a few seconds apart.
SEEK_MISS = 60.0

# Films whose first pass read under this share of the frames it meant to are "weak": --redo weak
# rescans them (and every film without a timeline).
WEAK_AT = 0.7

# Face detector scores: faces from DET_USE up are matched and named, as in rev 1. Weaker ones down
# to DET_KEEP (helmets, profiles, motion blur, dark scenes) are only kept in the face sidecar, so a
# later --rebuild (--det-use) can try them without reading the video again.
DET_USE = 0.5
DET_KEEP = 0.3

# The face recognition model (RIPTIDE_REC_MODEL), a file in the models folder. Signatures from
# different models can't be compared, so the cast-photo cache, sidecars and timelines say which.
REC_DEFAULT = "w600k_r50.onnx"

# Photos kept per actor (TMDB's, plus Plex's own).
MAX_PHOTOS = 8

# The weakest span written: the level Liquiflux names people from. (Rev 1 wrote spans from 0.55;
# with denser sampling, tests on six films named people 10-17 points more of the runtime at 0.45
# with about one more wrong tag in 48 hand-checked frames.)
NAME_AT = 0.45

# The longest gap between two hits of the same actor that a span bridges, in seconds. Names linger
# a little over glances away, cutaways and shots where the face can't be read. (Rev 1: 2.5 samples.)
SPAN_JOIN = 10.0

# The film's own surest faces that join each actor's references before the last match: at most
# BOOT_N, from confidence BOOT_CONF (their look in this film: age, makeup, lighting).
BOOT_N, BOOT_CONF = 30, 0.75

# Whether a side-on face counts for less. Off: the pose estimate reads faces in helmets and visors
# as side-on, which dropped most of them; the match and margin already weigh how sure a face is.
POSE_PENALTY = False

# ArcFace's five landmark spots (eyes, nose, mouth corners) in its 112x112 input.
ARCFACE_DST = np.array([[38.2946, 51.6963], [73.5318, 51.5014], [56.0252, 71.7366], [41.5493, 92.3655], [70.7299, 92.2041]], dtype=np.float32)

# --------------------------------------------------------------------------- models


def _fixed(s: ort.InferenceSession) -> bool:
    """DirectML (onnxruntime-directml 1.24) runs these models only at the shapes they were
    exported with: the detector at 640x640, the embedder one face at a time. CPU takes any.
    RIPTIDE_FIXED=1 (or the old XRAY_FIXED=1) forces the fixed-shape path anywhere, to test it."""
    return "DmlExecutionProvider" in s.get_providers() or _setting("FIXED") == "1"


def _session(path: Path) -> ort.InferenceSession:
    """An ONNX session on the GPU through DirectML (any DX12 card, AMD included) when the
    onnxruntime-directml package is installed, else on the CPU."""
    so = ort.SessionOptions()
    so.log_severity_level = 3
    available = ort.get_available_providers()
    if "DmlExecutionProvider" in available:
        so.enable_mem_pattern = False
        so.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
        # Which graphics adapter: RIPTIDE_GPU (or the old XRAY_GPU), else 0. Asking DirectML for
        # its "high performance"
        # adapter can pick integrated graphics on a PC that has both; set RIPTIDE_GPU to choose.
        # Check Task Manager's GPU graphs on a new PC.
        opts = {"device_id": _setting("GPU", "0")}
        try:
            return ort.InferenceSession(str(path), so, providers=[("DmlExecutionProvider", opts), "CPUExecutionProvider"])
        except Exception as e:  # noqa: BLE001 - an older onnxruntime without those options
            print(f"DirectML options {opts} refused ({e}); using its default adapter")
        return ort.InferenceSession(str(path), so, providers=["DmlExecutionProvider", "CPUExecutionProvider"])
    providers = [p for p in ("CUDAExecutionProvider",) if p in available]
    return ort.InferenceSession(str(path), so, providers=providers + ["CPUExecutionProvider"])


class Detector:
    """SCRFD (InsightFace det_10g): face boxes, scores and five landmarks."""

    def __init__(self, path: Path, threshold: float = 0.5, nms: float = 0.4):
        self.s = _session(path)
        self.input = self.s.get_inputs()[0].name
        self.threshold, self.nms = threshold, nms
        self._centers: dict[tuple[int, int, int], np.ndarray] = {}
        self.fixed = _fixed(self.s)

    def _anchors(self, h: int, w: int, stride: int) -> np.ndarray:
        key = (h, w, stride)
        if key not in self._centers:
            c = np.stack(np.mgrid[:h, :w][::-1], axis=-1).astype(np.float32)
            c = (c * stride).reshape(-1, 2)
            self._centers[key] = np.stack([c] * 2, axis=1).reshape(-1, 2)  # two anchors per spot
        return self._centers[key]

    def detect(self, img: np.ndarray) -> list[tuple[np.ndarray, float, np.ndarray]]:
        """Faces in a BGR image, found at the image's own resolution. With fixed 640x640
        input, a bigger image is looked at as overlapping 640 px tiles (small faces keep
        every pixel) plus once whole, shrunk to fit (close-ups too big for a tile)."""
        if not self.fixed:
            return self._nms(*self._run(img))
        h, w = img.shape[:2]
        parts: list[tuple[np.ndarray, np.ndarray, np.ndarray]] = []
        scale = min(1.0, 640 / max(h, w))
        small = img if scale == 1 else cv2.resize(img, (round(w * scale), round(h * scale)), interpolation=cv2.INTER_AREA)
        b, sc, k = self._run(small, 640)
        parts.append((b / scale, sc, k / scale))
        if scale < 1:
            # Tiles overlap by half, so any face up to 320 px across is whole in one of them.
            xs = sorted({*range(0, max(w - 640, 0) + 1, 320), max(w - 640, 0)})
            ys = sorted({*range(0, max(h - 640, 0) + 1, 320), max(h - 640, 0)})
            for y in ys:
                for x in xs:
                    b, sc, k = self._run(img[y : y + 640, x : x + 640], 640)
                    off = np.array([x, y], dtype=np.float32)
                    parts.append((b + np.tile(off, 2), sc, k + off))
        return self._nms(*(np.concatenate(p) for p in zip(*parts, strict=True)))

    def _run(self, img: np.ndarray, size: int | None = None) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Raw detections in [img]'s pixels: padded (to [size] square, or to a multiple of 32)."""
        h, w = img.shape[:2]
        H, W = (size, size) if size else (math.ceil(h / 32) * 32, math.ceil(w / 32) * 32)
        canvas = np.zeros((H, W, 3), dtype=np.uint8)
        canvas[:h, :w] = img
        blob = cv2.dnn.blobFromImage(canvas, 1.0 / 128, (W, H), (127.5, 127.5, 127.5), swapRB=True)
        out = self.s.run(None, {self.input: blob})
        boxes, scores, kpss = [], [], []
        for i, stride in enumerate((8, 16, 32)):
            sc, bb, kp = (o[0] if o.ndim == 3 else o for o in (out[i], out[i + 3], out[i + 6]))
            centers = self._anchors(H // stride, W // stride, stride)
            keep = np.where(sc[:, 0] >= self.threshold)[0]
            if not len(keep):
                continue
            c, d, k = centers[keep], bb[keep] * stride, kp[keep] * stride
            boxes.append(np.stack([c[:, 0] - d[:, 0], c[:, 1] - d[:, 1], c[:, 0] + d[:, 2], c[:, 1] + d[:, 3]], axis=-1))
            scores.append(sc[keep, 0])
            kpss.append(np.stack([np.stack([c[:, 0] + k[:, j], c[:, 1] + k[:, j + 1]], axis=-1) for j in range(0, 10, 2)], axis=1))
        if not boxes:
            return np.zeros((0, 4), np.float32), np.zeros(0, np.float32), np.zeros((0, 5, 2), np.float32)
        return np.concatenate(boxes), np.concatenate(scores), np.concatenate(kpss)

    def _nms(self, boxes: np.ndarray, scores: np.ndarray, kpss: np.ndarray) -> list[tuple[np.ndarray, float, np.ndarray]]:
        if not len(boxes):
            return []
        idx = cv2.dnn.NMSBoxes([[float(b[0]), float(b[1]), float(b[2] - b[0]), float(b[3] - b[1])] for b in boxes], scores.tolist(), self.threshold, self.nms)
        return [(boxes[i], float(scores[i]), kpss[i]) for i in np.array(idx).reshape(-1)]


class Embedder:
    """ArcFace (InsightFace w600k_r50): a 512-number signature of a face, the same for the same
    person across photos."""

    def __init__(self, path: Path):
        self.s = _session(path)
        self.input = self.s.get_inputs()[0].name
        self.fixed = _fixed(self.s)

    def embed(self, img: np.ndarray, kpss: list[np.ndarray]) -> np.ndarray:
        if not kpss:
            return np.zeros((0, 512), dtype=np.float32)
        crops = []
        for kps in kpss:
            m, _ = cv2.estimateAffinePartial2D(kps.astype(np.float32), ARCFACE_DST, method=cv2.LMEDS)
            crops.append(cv2.warpAffine(img, m, (112, 112), borderValue=0.0))
        blob = cv2.dnn.blobFromImages(crops, 1.0 / 127.5, (112, 112), (127.5, 127.5, 127.5), swapRB=True)
        if self.fixed:  # one face per run (see _fixed)
            e = np.concatenate([self.s.run(None, {self.input: blob[i : i + 1]})[0] for i in range(len(blob))])
        else:
            e = self.s.run(None, {self.input: blob})[0]
        return e / np.linalg.norm(e, axis=1, keepdims=True)


# --------------------------------------------------------------------------- Plex and TMDB

_SECRETS: set[str] = set()


def redact(text: object) -> str:
    """[text] with the Plex token taken out, for anything printed or written to a file."""
    out = re.sub(r"(X-Plex-Token[=:]\s*)[^&\s'\"]+", r"\1[token]", str(text))
    for secret in _SECRETS:
        out = out.replace(secret, "[token]")
    return out


def patiently(what: str, call, tries: int = 9):
    """Runs [call], waiting out a Plex restart or a busy server: connection refused, timeouts
    and 5xx answers are tried again after 5 s, 10 s, 20 s and so on, up to a minute apart
    (about six minutes in all). Anything else, or the last failure, is raised."""
    wait = 5
    for n in range(tries):
        try:
            return call()
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code < 500 or n == tries - 1:
                raise
            why = f"HTTP {e.response.status_code}"
        except (requests.ConnectionError, requests.Timeout) as e:
            if n == tries - 1:
                raise
            why = type(e).__name__
        print(f"  Plex not answering ({why}) for {what}; trying again in {wait}s")
        time.sleep(wait)
        wait = min(wait * 2, 60)
    raise RuntimeError("unreachable")


class Plex:
    def __init__(self, url: str, token: str):
        self.url, self.token = url.rstrip("/"), token
        _SECRETS.add(token)
        _SECRETS.add(urllib.parse.quote(token))
        self.http = requests.Session()
        self.http.headers.update({"X-Plex-Token": token, "Accept": "application/json"})

    def get(self, path: str, **params) -> dict:
        def call():
            r = self.http.get(self.url + path, params=params, timeout=30)
            r.raise_for_status()
            return r.json()["MediaContainer"]

        return patiently(path.rsplit("/", 1)[-1], call)

    def item(self, key: str) -> dict:
        return self.get(f"/library/metadata/{key}", includeChapters=1, includeMarkers=1, includeGuids=1)["Metadata"][0]

    def movies(self, section: str) -> list[dict]:
        return self.get(f"/library/sections/{section}/all", type=1, sort="addedAt:desc").get("Metadata", [])

    def photo(self, thumb: str) -> str:
        if thumb.startswith("http"):
            return thumb
        q = urllib.parse.urlencode({"url": thumb, "width": 400, "height": 400})
        return f"{self.url}/photo/:/transcode?{q}"

    def stream_url(self, part_key: str) -> str:
        """The file itself, read straight from Plex (it answers range requests, so seeking
        only fetches what's needed). The token goes in a header (see av_options), so it never
        shows up in an error message."""
        return f"{self.url}{part_key}?download=1"

    def av_options(self, src: str) -> dict:
        opts = {"rw_timeout": "30000000"}
        if src.startswith(self.url):
            opts["headers"] = f"X-Plex-Token: {self.token}\r\n"
        return opts


def tmdb_ids(item: dict) -> tuple[str, str] | None:
    """("movie" or "tv", TMDB id) from a Plex item's guids (tmdb://123), or None."""
    for g in item.get("Guid", []) or []:
        m = re.fullmatch(r"tmdb://(\d{1,10})", str(g.get("id", "")))
        if m:
            return ("tv" if item.get("type") in ("show", "episode", "season") else "movie", m.group(1))
    return None


class Tmdb:
    """More photos of each actor than Plex's one, when a TMDB key is given: a v3 API key, or a
    v4 read access token (sent as a header, never in a URL). The key is never printed: it joins
    the secrets every log line is cleaned of.

    Actors are found through the title's own TMDB credits when Plex knows the title's TMDB id,
    so two actors with the same name aren't mixed up; by a name search otherwise."""

    API = "https://api.themoviedb.org/3"

    def __init__(self, key: str | None):
        self.key = (key or "").strip() or None
        self.http = requests.Session()
        self.bearer = bool(self.key and self.key.startswith("eyJ"))
        if self.key:
            _SECRETS.add(self.key)
            if self.bearer:
                self.http.headers["Authorization"] = f"Bearer {self.key}"
        self._credits: dict[tuple[str, str], dict[str, int]] = {}
        self.failed = 0

    def _get(self, path: str, **params) -> dict:
        if not self.bearer:
            params["api_key"] = self.key
        r = self.http.get(self.API + path, params=params, timeout=20)
        r.raise_for_status()
        return r.json()

    def credits(self, title: tuple[str, str] | None) -> dict[str, int]:
        """Actor name (casefolded) to TMDB person id, from a title's credits."""
        if not self.key or not title:
            return {}
        if title not in self._credits:
            kind, tid = title
            try:
                j = self._get(f"/{kind}/{tid}/aggregate_credits" if kind == "tv" else f"/{kind}/{tid}/credits")
                self._credits[title] = {str(c.get("name", "")).casefold(): int(c["id"]) for c in j.get("cast", []) if c.get("id")}
            except Exception as e:  # noqa: BLE001 - falls back to name search
                print(f"  tmdb credits: {redact(e)}")
                self._credits[title] = {}
        return self._credits[title]

    def person(self, name: str, title: tuple[str, str] | None = None) -> int | None:
        if not self.key:
            return None
        pid = self.credits(title).get(name.casefold())
        if pid:
            return pid
        try:
            r = self._get("/search/person", query=name)
            hits = [p for p in r.get("results", []) if str(p.get("name", "")).casefold() == name.casefold()] or r.get("results", [])[:1]
            return int(hits[0]["id"]) if hits else None
        except Exception as e:  # noqa: BLE001 - extra photos are a bonus
            self.failed += 1
            print(f"  tmdb {name}: {redact(e)}")
            return None

    def photos(self, pid: int | None, limit: int = MAX_PHOTOS) -> list[str]:
        if not self.key or not pid:
            return []
        try:
            imgs = self._get(f"/person/{pid}/images")
            profiles = sorted(imgs.get("profiles", []), key=lambda p: -p.get("vote_count", 0))[:limit]
            return [f"https://image.tmdb.org/t/p/w342{p['file_path']}" for p in profiles]
        except Exception as e:  # noqa: BLE001 - extra photos are a bonus
            self.failed += 1
            print(f"  tmdb person {pid}: {redact(e)}")
            return []


def clean_refs(plex: np.ndarray | None, extra: list[np.ndarray], keep: int = MAX_PHOTOS) -> np.ndarray:
    """One actor's photo signatures, cleaned: TMDB's photos that disagree with the rest (a
    different person, a costume, a bad crop) are dropped, at most [keep] are kept, and with three
    or more their average joins them as one more reference (steadier than any single photo).

    If TMDB's photos as a group don't look like Plex's own photo, TMDB found someone else of
    that name, and only Plex's photo is used."""
    def unit(v):
        return v / max(float(np.linalg.norm(v)), 1e-6)

    if extra:
        E = np.stack(extra)
        if len(E) >= 3:
            c = unit(E.mean(0))
            s = E @ c
            ok = s >= max(0.35, float(np.median(s)) - 0.2)
            if ok.sum() >= 2:
                E = E[ok]
        if plex is not None and float(unit(E.mean(0)) @ plex) < 0.3:
            E = np.zeros((0, 512), np.float32)
        extra = list(E)
    embs = ([plex] if plex is not None else []) + extra
    if not embs:
        return np.zeros((0, 512), dtype=np.float32)
    E = np.stack(embs).astype(np.float32)
    if len(E) > keep:
        c = unit(E.mean(0))
        # Plex's own photo always stays; the rest by how well they agree.
        order = np.argsort(-(E @ c))
        first = [0] if plex is not None else []
        E = E[first + [int(i) for i in order if int(i) not in first][: keep - len(first)]]
    if len(E) >= 3:
        E = np.concatenate([E, unit(E.mean(0))[None]])
    return E.astype(np.float32)


# --------------------------------------------------------------------------- animation check


def flatness(img: np.ndarray) -> tuple[float, float]:
    """How drawn a frame looks. Returns (flat, colours):
    flat    - share of pixels in perfectly smooth patches (3x3 spread under 1 level). Film
              grain, sensor noise and real texture keep this low in live action; cel shading
              and clean renders push it up.
    colours - distinct colours per 1000 pixels after rounding to 5 bits a channel. Drawn
              frames use few."""
    small = cv2.resize(img, (480, round(480 * img.shape[0] / img.shape[1])), interpolation=cv2.INTER_AREA)
    g = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)
    mean = cv2.blur(g, (3, 3))
    spread = np.sqrt(np.maximum(cv2.blur(g * g, (3, 3)) - mean * mean, 0))
    # Black bars and black frames are flat in any film: leave them out.
    lit = g > 24
    if lit.mean() < 0.2:
        return math.nan, math.nan
    flat = float((spread[lit] < 1.0).mean())
    q = (small[lit] >> 3).astype(np.int32)
    colours = len(np.unique(q[:, 0] * 1024 + q[:, 1] * 32 + q[:, 2])) / lit.sum() * 1000
    return flat, float(colours)


@dataclass
class Probe:
    frames: int
    face_frames: float  # share of frames with a clearly visible face
    match_frames: float  # share with a face matched to the cast
    flat: float
    colours: float
    animated: bool
    reason: str
    kind: str = "live"  # "live", "animated", or "nomatch" (faces, but not the cast's)


def _onward(frames, tb: float, times: list[float], tol: float):
    """From decoded [frames] in order: for each time, the first picture at or after it, if one
    comes within [tol] (else that time is skipped)."""
    i = 0
    for f in frames:
        if f.pts is None:
            continue
        at = float(f.pts * tb)
        while i < len(times) and times[i] + tol < at:
            i += 1
        if i >= len(times):
            return
        if at >= times[i] - 0.02:
            yield times[i], f
            i += 1


def judge(frames: int, face_frames: float, match_frames: float, flat: float, colours: float) -> tuple[str, str]:
    """Animated (or mostly motion capture) or live action, from the probe's numbers. Matching
    real actors is the strongest sign of live action; many faces that aren't the cast's mean
    motion capture; a drawn look with no matches is the sign of animation. All but live
    action get the cast list only. Returns "live", "animated" or "nomatch", and why."""
    if frames < 10:
        return "live", "too few frames to judge; scanned as live action"
    if match_frames >= 0.12:
        return "live", f"cast matched in {match_frames:.0%} of frames"
    drawn = (flat >= 0.45) + (colours <= 25) + (face_frames < 0.15)
    if match_frames < 0.04 and drawn >= 2:
        return "animated", f"drawn look (flat {flat:.2f}, colours {colours:.0f}, faces in {face_frames:.0%}) and almost no cast matches"
    # Plenty of faces but hardly any of them the cast's (Avatar: faces in 68% of frames, cast
    # in 5%; live films 30-55%, Spaceman's bearded, helmet-lit Sandler 10% of 52%). Motion capture, or Plex matched the file to the wrong film,
    # or the cast's photos are decades newer than the film. A scan would name nobody, so it
    # isn't worth the time: the cast list shows, and the file is tried again if Plex's cast
    # for it changes (a fixed match).
    if face_frames >= 0.3 and match_frames < face_frames / 6:
        return "nomatch", f"faces in {face_frames:.0%} of frames but the cast in only {match_frames:.0%} (motion capture, a wrong Plex match, or old photos)"
    return "live", f"not clearly drawn (flat {flat:.2f}, colours {colours:.0f}, faces in {face_frames:.0%}, matches {match_frames:.0%})"


# --------------------------------------------------------------------------- the scan


@dataclass
class Person:
    tag: str
    id: int | None
    role: str | None  # several joined with " / " for an actor with more than one
    thumb: str | None
    roles: int = 1  # characters this actor plays: more than one can share a frame (twins by VFX)
    alike: list[int] = field(default_factory=list)  # cast too alike to tell apart (real twins)
    tmdb: int | None = None  # TMDB person id, when a TMDB key found one


def cast_from(roles: list[dict], limit: int = 60) -> list[Person]:
    """Plex's cast, one entry per actor. Plex lists an actor once per character, so an
    actor playing twins (or several parts) is merged, keeping every character name."""
    people: list[Person] = []
    by: dict[str, Person] = {}
    for r in roles:
        tag = r.get("tag")
        if not tag:
            continue
        key = str(r.get("id") or tag)
        if key in by:
            p = by[key]
            if r.get("role") and r.get("role") not in (p.role or "").split(" / "):
                p.role = f"{p.role} / {r['role']}" if p.role else r["role"]
                p.roles += 1
            continue
        if len(people) >= limit:
            continue
        p = Person(tag, r.get("id"), r.get("role"), r.get("thumb"))
        by[key] = p
        people.append(p)
    return people


def lookalikes(refs: list[np.ndarray], threshold: float = 0.45) -> dict[int, set[int]]:
    """Cast members whose own photos already match each other (twins, siblings, an actor
    and the double credited beside them). Different people's photos rarely score above
    0.3; at 0.45 the matcher can't be trusted to tell them apart."""
    out: dict[int, set[int]] = {}
    for i in range(len(refs)):
        for j in range(i + 1, len(refs)):
            if len(refs[i]) and len(refs[j]) and float((refs[i] @ refs[j].T).max()) >= threshold:
                out.setdefault(i, set()).add(j)
                out.setdefault(j, set()).add(i)
    return out


@dataclass
class Face:
    t: float
    box: np.ndarray
    det: float
    kps: np.ndarray
    emb: np.ndarray
    h_rel: float  # face height as a share of the frame's
    h_px: float  # face height in the pixels it was looked at in (a rescan doubles it)
    frontal: float  # 1 = looking at the camera, 0 = side on
    person: int = -1
    sim: float = 0.0
    best: float = 0.0  # closest any cast photo came, matched or not (under ~0.2: not in the cast list)
    second: float = 0.0  # closest the next-best actor came, for the matched actor
    w: int = 0  # width of the frame it was found in
    conf: float = 0.0


@dataclass
class Chapter:
    start: float
    end: float
    title: str = ""
    confidence: float | None = None
    rescanned: bool = False
    faces: int = 0


def cover(chapters: list[Chapter], dur: float, block: float = 600, gap: float = 60) -> list[Chapter]:
    """The film's chapters with every stretch they leave out (a minute or more) filled with
    ten-minute blocks. Some Plex chapter lists cover only part of the film (Jack's only chapter
    is its credits), and quality and rescans go by chapter, so a good scan rated 0.0."""
    chapters = sorted((c for c in chapters if c.end > c.start), key=lambda c: c.start)
    out: list[Chapter] = []
    at = 0.0

    def fill(a: float, b: float):
        if b - a < gap:
            return
        n = max(1, round((b - a) / block))
        step = (b - a) / n
        out.extend(Chapter(a + i * step, b if i == n - 1 else a + (i + 1) * step) for i in range(n))

    for c in chapters:
        fill(at, c.start)
        out.append(c)
        at = max(at, c.end)
    fill(at, dur)
    return out


@dataclass
class Scan:
    step: float
    width: int
    faces: dict[float, list[Face]] = field(default_factory=dict)  # by sample time
    planned: int = 0  # sample times the first pass meant to read (intro and credits left out)
    cuts: list[float] = field(default_factory=list)  # shot cuts seen in the first pass (seconds)
    extra_looks: int = 0  # looks added in fast-cut shots (RIPTIDE_SHOT_LOOKS), beyond the grid
    model_seconds: float = 0.0
    rec_model: str = REC_DEFAULT  # the face recognition model the signatures come from  # of the first pass, time in the face models (the rest: reading and decoding)


@dataclass
class Pending:
    """A title between its first pass and its finish: everything the rescan and the finish
    need, so another worker process can take it over (it travels pickled)."""

    key: str
    dest: Path
    base: dict
    probe: Probe
    people: list[Person]
    refs: list[np.ndarray]
    src: str
    scan: Scan
    chapters: list[Chapter]
    unsure: list[int]  # chapters that need their rescan
    clock: float
    first: float
    second: float = 0.0


def _clamp(x: float) -> float:
    return 0.0 if x < 0 else 1.0 if x > 1 else x


def frontal(kps: np.ndarray) -> float:
    le, re_, nose = kps[0], kps[1], kps[2]
    eyes = np.linalg.norm(re_ - le)
    if eyes < 1:
        return 0.0
    return float(_clamp(1 - abs(nose[0] - (le[0] + re_[0]) / 2) / eyes / 0.5))


def face_confidence(f: Face, second: float) -> float:
    """The weight of one match, 0-1. Each part scales it down from 1:
    match  - cosine similarity to the actor's best photo (0.28 = barely, 0.55+ = sure)
    margin - how far ahead of the next-best actor (0.12 apart counts fully)
    size   - faces seen small are less reliable (20 px tall counts little, 80 px fully);
             a rescan at double the resolution sees them twice as big
    det    - the detector's own score
    pose   - side-on faces match worse (only with POSE_PENALTY)."""
    match = _clamp((f.sim - 0.28) / (0.55 - 0.28)) ** 0.5
    margin = _clamp((f.sim - second) / 0.12)
    size = _clamp((f.h_px - 20) / (80 - 20))
    det = _clamp((f.det - 0.5) / 0.4)
    pose = (0.6 + 0.4 * f.frontal) if POSE_PENALTY else 1.0
    return float(match * (0.35 + 0.65 * margin) * (0.5 + 0.5 * size) * (0.6 + 0.4 * det) * pose)


class CutFinder:
    """Shot cuts from every decoded picture: each one's brightness on a coarse 32x18 grid, read
    straight from the decoder's luma plane (no conversion, so 4K costs no more than 1080p), and
    a cut where the change from the picture before jumps well above its recent level. Fades and
    camera moves change gradually and don't count. Only the frames the scan decodes anyway are
    looked at (rev 2 decodes every reference frame, a few per second)."""

    def __init__(self, jump: float = 18.0, ratio: float = 3.0):
        self.prev: np.ndarray | None = None
        self.diffs: list[float] = []
        self.jump, self.ratio = jump, ratio

    @staticmethod
    def thumb(frame) -> np.ndarray | None:
        name = frame.format.name
        wide = "10" in name or "12" in name or "16" in name or name.startswith("p0")
        try:
            plane = frame.planes[0]
            raw = np.frombuffer(plane, dtype=np.uint16 if wide else np.uint8)
            rows = raw.reshape(-1, plane.line_size // (2 if wide else 1))[: frame.height, : frame.width]
        except (ValueError, TypeError):
            return None
        g = rows[:: max(1, frame.height // 18), :: max(1, frame.width // 32)][:18, :32].astype(np.float32)
        # Back to 0-255: p010 keeps 10 bits at the top of 16, yuv420p10 at the bottom.
        return g / 256 if name.startswith("p0") else g / 4 if wide else g

    def feed(self, frame, at: float) -> bool:
        g = self.thumb(frame)
        if g is None:
            return False
        hit = False
        if self.prev is not None and self.prev.shape == g.shape:
            d = float(np.abs(g - self.prev).mean())
            recent = sorted(self.diffs[-11:]) or [d]
            hit = d > self.jump and d > self.ratio * (recent[len(recent) // 2] + 1)
            self.diffs.append(d)
        self.prev = g
        return hit


def dedupe_cuts(cuts: list[float], within: float = 0.3) -> list[float]:
    out: list[float] = []
    for c in sorted(cuts):
        if not out or c - out[-1] > within:
            out.append(round(c, 2))
    return out


def build_spans(faces: dict[float, list[Face]], people: int, step: float, join: float | None = None, keep: float = NAME_AT, cuts: list[float] | None = None) -> list[list]:
    """Runs of frames where the same actor was matched become one span. Its confidence is
    the mean of its three best faces, scaled by how many frames agreed (one frame alone
    counts for about 75%, three for about 90%).

    [join]: the longest gap (seconds) a run bridges (default SPAN_JOIN). [keep]: the weakest
    span written. [cuts]: when given, a run never bridges a shot cut, and a span's ends stop at
    the cuts around it (the half-step either side doesn't spill into the next shot)."""
    out = []
    times = sorted(faces)
    gap = SPAN_JOIN if join is None else join
    cuts = sorted(cuts) if cuts else []

    def shot(t: float) -> int:
        return bisect.bisect_right(cuts, t)

    for p in range(people):
        hits = [(t, f.conf) for t in times for f in faces[t] if f.person == p and f.conf >= 0.15]
        run: list[tuple[float, float]] = []
        for hit in hits + [(math.inf, 0.0)]:
            if run and (hit[0] - run[-1][0] > gap or (cuts and hit[0] != math.inf and shot(hit[0]) != shot(run[-1][0]))):
                best = sorted((c for _, c in run), reverse=True)[:3]
                agree = 1 - math.exp(-len(run) / 2)
                conf = sum(best) / len(best) * (0.55 + 0.45 * agree)
                # Spans under [keep] (NAME_AT, the level Liquiflux names people from) aren't
                # written. Rev 1 kept 0.55 and up; see NAME_AT.
                if conf >= keep:
                    a, b = max(0.0, run[0][0] - step / 2), run[-1][0] + step / 2
                    if cuts:
                        i = shot(run[0][0])
                        a = max(a, cuts[i - 1] if i > 0 else 0.0)
                        b = min(b, cuts[i] if i < len(cuts) else b)
                    out.append([round(a, 1), round(b, 1), p, round(conf, 3)])
                run = []
            run.append(hit)
    return sorted(out)


def sampled_share(d: dict) -> float | None:
    """The share of its planned frames a timeline's first pass read (None: not a scan). Files
    from before rev 2 don't say what was planned: runtime over step stands in for it."""
    stats, step = d.get("stats") or {}, d.get("step") or 2.5
    frames = stats.get("frames")
    if not isinstance(frames, (int, float)) or d.get("animated") or d.get("skipped"):
        return None
    planned = stats.get("planned")
    if not planned:
        ends = [c.get("end", 0) for c in d.get("chapters") or []] + [s[1] for s in d.get("spans") or [] if len(s) >= 2]
        planned = max(ends, default=0) / step
    return frames / planned if planned else None


# --claim: several scanners (cards, PCs) share one output folder and take films one at a time.
# A scanner about to start a film creates <out>/.claims/<ratingKey>.claim (an exclusive create,
# atomic on local disks and SMB shares alike); a film someone else has claimed is skipped, and the
# claim goes when the film's timeline is written or the scan of it fails. A claim older than
# CLAIM_STALE hours with no timeline (a machine that died mid-film) is taken over.
CLAIM_STALE = 3.0


def _claim_dir(out: Path) -> Path:
    return out / ".claims"


def claim(out: Path, key: str) -> bool:
    """Whether this scanner may scan [key] now (it then holds the claim until release_claim)."""
    import socket

    d = _claim_dir(out)
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"{key}.claim"
    me = f"{socket.gethostname()}.{os.getpid()}"
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except PermissionError:
            return False  # on an SMB share: another scanner is creating or deleting it right now
        except FileExistsError:
            try:
                age = (time.time() - path.stat().st_mtime) / 3600
            except FileNotFoundError:
                continue  # released just now: try again
            except OSError:
                return False  # SMB "delete pending" and the like: someone else's, leave it
            if age < CLAIM_STALE or (out / f"{key}.json").exists():
                return False
            try:  # stale: move it aside (only one scanner wins that), then claim afresh
                os.replace(path, d / f"{key}.stale-{me}")
            except OSError:
                return False
            continue
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"by": me, "at": time.strftime("%Y-%m-%dT%H:%M:%S")}))
        if (out / f"{key}.json").exists():  # finished elsewhere between our check and the claim
            release_claim(out, key)
            return False
        return True
    return False


def release_claim(out: Path, key: str) -> None:
    try:
        (_claim_dir(out) / f"{key}.claim").unlink()
    except OSError:
        pass


def in_share(key: str, share: str) -> bool:
    """Whether title [key] belongs to share "I/N" (1-based): by its ratingKey, so it's stable
    across runs and machines, whatever order Plex lists titles in."""
    i, n = (int(x) for x in share.split("/", 1))
    if not 1 <= i <= n:
        raise ValueError(f"--share {share}: needs I/N with 1 <= I <= N")
    return int(hashlib.sha1(str(key).encode()).hexdigest(), 16) % n == i - 1


def needs_redo(d: dict, mode: str | None) -> bool:
    """Whether --redo [mode] scans a title with timeline [d] again: "old" every scan made before
    this scanner's rev, "weak" only those whose first pass read under WEAK_AT of its frames.
    Skipped and animated titles keep their own rules."""
    if not mode or (d.get("rev") or 1) >= SCAN_REV:
        return False
    share = sampled_share(d)
    if share is None:
        return False
    return mode == "old" or (mode == "weak" and share < WEAK_AT)


def _iou(a: np.ndarray, b: np.ndarray) -> float:
    x1, y1, x2, y2 = max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])
    inter = max(0.0, x2 - x1) * max(0.0, y2 - y1)
    u = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return float(inter / u) if u > 0 else 0.0


def group_faces(faces: dict[float, list[Face]], people: list[Person], cuts: list[float] | None, step: float, sure: float = 0.6, carry: float = 0.6) -> int:
    """Names faces the matcher couldn't by the company they keep, the way research systems do
    (face tracks, not single frames). Two ways, both conservative:

    tracks    - a face in about the same place as a face in the previous look of the same shot
                (box overlap, looks at most 1.5 steps apart, no cut between) is the same person.
                A track with sure matches (conf >= [sure]) of exactly one actor, and no sure match
                of anyone else, names its other faces that actor.
    neighbours - a face whose 10 closest sure faces in the film (by signature) are at least 8 of
                one actor, at an average similarity of 0.45 or more, is that actor (the film's own
                look: costume, age, lighting).
    Faces named this way get confidence [carry]. One actor never gets two faces in a frame (an
    actor with several roles excepted): the surer one keeps the name. Returns how many faces it
    named. Faces under DET_USE stay out of it."""
    multi = {i for i, p in enumerate(people) if p.roles > 1}
    times = sorted(faces)
    cutlist = sorted(cuts or [])

    def shot(t):
        return bisect.bisect_right(cutlist, t)

    # tracks: union-find over faces
    parent: dict[int, int] = {}

    def find(x):
        while parent.get(x, x) != x:
            parent[x] = parent.get(parent[x], parent[x])
            x = parent[x]
        return x

    use = {t: [f for f in faces[t] if f.det >= DET_USE] for t in times}
    prev_t = None
    for t in times:
        if prev_t is not None and t - prev_t <= step * 1.5 and shot(t) == shot(prev_t):
            for f in use[t]:
                best, bo = None, 0.3
                for g in use[prev_t]:
                    o = _iou(f.box / (f.w or 960), g.box / (g.w or 960))
                    if o > bo:
                        best, bo = g, o
                if best is not None:
                    parent[find(id(f))] = find(id(best))
        prev_t = t
    members: dict[int, list[Face]] = {}
    for t in times:
        for f in use[t]:
            members.setdefault(find(id(f)), []).append(f)
    named = 0
    for fs in members.values():
        if len(fs) < 2:
            continue
        sure_ids = {f.person for f in fs if f.person >= 0 and f.conf >= sure}
        if len(sure_ids) != 1:
            continue
        p = next(iter(sure_ids))
        for f in fs:
            if f.person != p and (f.person < 0 or f.conf < sure):
                f.person, f.conf = p, max(carry, f.conf if f.person == p else 0.0)
                named += 1
    # neighbours: the film's sure faces as references
    sure_faces = [f for t in times for f in use[t] if f.person >= 0 and f.conf >= 0.75]
    if len(sure_faces) >= 20:
        E = np.stack([f.emb for f in sure_faces])
        owner = np.array([f.person for f in sure_faces])
        for t in times:
            for f in use[t]:
                if f.person >= 0 and f.conf >= 0.45:
                    continue
                sims = E @ f.emb
                top = np.argsort(-sims)[:10]
                vals, counts = np.unique(owner[top], return_counts=True)
                k = int(np.argmax(counts))
                if counts[k] >= 8 and float(sims[top][owner[top] == vals[k]].mean()) >= 0.45:
                    f.person, f.conf = int(vals[k]), carry
                    named += 1
    # one actor, one face per frame
    for t in times:
        seen: dict[int, Face] = {}
        for f in sorted(use[t], key=lambda f: -f.conf):
            if f.person < 0:
                continue
            if f.person in seen and f.person not in multi:
                f.person, f.conf = -1, 0.0
                named -= 1
            else:
                seen[f.person] = f
    return named


def settle(faces: dict[float, list[Face]], refs: list[np.ndarray], people: list[Person], chapters: list[Chapter], step: float, group: bool = False, film_cuts: list[float] | None = None, **span_rules) -> tuple[list[list], float]:
    """The last steps of a title, from its faces: learns the film's look, matches again, rates
    the chapters, builds the spans and the file's quality. Shared by a scan and --rebuild."""
    # The surest faces from this title become more photos of each actor (their look in this
    # film: age, makeup, lighting), then everything is matched again.
    boot = []
    for i, r in enumerate(refs):
        sure = sorted((f for fs in faces.values() for f in fs if f.person == i and f.conf >= BOOT_CONF), key=lambda f: -f.conf)[:BOOT_N]
        # Not for lookalikes: one twin's faces would teach the other's to match too.
        boot.append(np.concatenate([r, np.stack([f.emb for f in sure])]) if len(sure) >= 3 and not people[i].alike else r)
    Scanner.match(faces, boot, people)
    if group:
        group_faces(faces, people, film_cuts, step)
    for ch in chapters:
        Scanner.rate(ch, faces)
    spans = build_spans(faces, len(people), step, **span_rules)
    # How far to trust the whole file: its chapters' confidence, weighted by their faces.
    # Liquiflux ignores a file below 0.45 and shows the cast list instead.
    judged = [c for c in chapters if c.confidence is not None]
    weight = sum(c.faces for c in judged)
    quality = sum(c.confidence * c.faces for c in judged) / weight if weight else 0.0
    # A lead with no usable photo can't be named at all, so "in this scene" would leave them
    # out: scale by how many of the top five billed have one.
    top = refs[:5]
    return spans, round(quality * (sum(1 for r in top if len(r)) / len(top) if top else 0), 3)


# --------------------------------------------------------------------------- face sidecars
#
# <faces>/<ratingKey>.npz, written next to each scan (not part of packs or what the server
# serves): every face the scan saw, with its signature, so the span rules, thresholds and the
# matching itself can be redone later (--rebuild) without reading the video again.
#
#   meta        JSON text: {"v":1, "rev", "step", "planned", "people":[{tag,id,role,roles,alike,tmdb}],
#               "chapters":[{title,start,end,rescanned}]}
#   frames      float32 [S]      every sample time read, faces or not
#   cuts        float32 [C]      shot cuts seen in the first pass (missing in the earliest sidecars)
#   t           float32 [F]      each face's sample time
#   box         float32 [F,4]    in the pixels of the frame it was found in (width w)
#   w           int32   [F]
#   kps         float16 [F,5,2]  the five landmarks (eyes, nose, mouth corners), frame pixels
#   det, h_rel, h_px, frontal    float32 [F]   detector score (faces from DET_KEEP; named from DET_USE)
#   person      int16   [F]      the actor it was matched to at the end (-1: nobody)
#   sim, second, best, conf      float32 [F]   that match; the next-best actor; closest any actor came; weight
#   emb         float16 [F,512]  the face's signature
#   ref         float16 [R,512]  the cast photos' signatures, ref_owner int16 [R] whose they are
#
# Loaded with allow_pickle=False; float16 signatures match to within 0.001.

FACES_V = 1


def save_faces(path: Path, scan: Scan, refs: list[np.ndarray], people: list[Person], chapters: list[Chapter]) -> None:
    fs = [f for t in sorted(scan.faces) for f in scan.faces[t]]
    meta = {
        "v": FACES_V, "rev": SCAN_REV, "step": scan.step, "planned": scan.planned, "detUse": DET_USE, "detKeep": DET_KEEP, "recModel": scan.rec_model,
        "people": [{"tag": p.tag, "id": p.id, "role": p.role, "roles": p.roles, "alike": p.alike, "tmdb": p.tmdb} for p in people],
        "chapters": [{"title": c.title, "start": c.start, "end": c.end, "rescanned": c.rescanned} for c in chapters],
    }

    def col(name, dtype):
        return np.array([getattr(f, name) for f in fs], dtype=dtype)

    R = [r for r in refs if len(r)]
    arrays = {
        "meta": np.array(json.dumps(meta, ensure_ascii=False)),
        "frames": np.array(sorted(scan.faces), dtype=np.float32),
        "cuts": np.array(scan.cuts, dtype=np.float32),
        "t": col("t", np.float32),
        "box": np.array([f.box for f in fs], dtype=np.float32).reshape(-1, 4),
        "w": col("w", np.int32),
        "kps": np.array([f.kps for f in fs], dtype=np.float16).reshape(-1, 5, 2),
        "det": col("det", np.float32), "h_rel": col("h_rel", np.float32), "h_px": col("h_px", np.float32), "frontal": col("frontal", np.float32),
        "person": col("person", np.int16), "sim": col("sim", np.float32), "second": col("second", np.float32), "best": col("best", np.float32), "conf": col("conf", np.float32),
        "emb": np.array([f.emb for f in fs], dtype=np.float16).reshape(-1, 512),
        "ref": (np.concatenate(R) if R else np.zeros((0, 512))).astype(np.float16),
        "ref_owner": np.concatenate([np.full(len(r), i) for i, r in enumerate(refs)] or [np.zeros(0)]).astype(np.int16),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.stem}.{os.getpid()}.tmp.npz")
    np.savez_compressed(tmp, **arrays)
    os.replace(tmp, path)


def load_faces(path: Path) -> tuple[dict, dict[float, list[Face]], list[np.ndarray], list[Person], list[Chapter]]:
    """(meta, faces by sample time, refs per person, people, chapters) from a sidecar."""
    with np.load(path, allow_pickle=False) as z:
        meta = json.loads(str(z["meta"]))
        meta["cuts"] = [float(c) for c in z["cuts"]] if "cuts" in z.files else None
        if meta.get("v") != FACES_V:
            raise ValueError(f"{path.name}: sidecar v{meta.get('v')}, this scanner reads v{FACES_V}")
        faces: dict[float, list[Face]] = {float(t): [] for t in z["frames"]}
        emb = z["emb"].astype(np.float32)
        emb /= np.maximum(np.linalg.norm(emb, axis=1, keepdims=True), 1e-6)
        for i in range(len(z["t"])):
            t = float(z["t"][i])
            f = Face(t=t, box=z["box"][i].copy(), det=float(z["det"][i]), kps=(z["kps"][i].astype(np.float32) if "kps" in z.files else np.zeros((5, 2), np.float32)), emb=emb[i], h_rel=float(z["h_rel"][i]), h_px=float(z["h_px"][i]), frontal=float(z["frontal"][i]), w=int(z["w"][i]))
            faces.setdefault(t, []).append(f)
        people = [Person(p["tag"], p.get("id"), p.get("role"), None, roles=p.get("roles", 1), alike=list(p.get("alike") or []), tmdb=p.get("tmdb")) for p in meta["people"]]
        ref, owner = z["ref"].astype(np.float32), z["ref_owner"]
        ref /= np.maximum(np.linalg.norm(ref, axis=1, keepdims=True), 1e-6)
        refs = [ref[owner == i] for i in range(len(people))]
    chapters = [Chapter(c["start"], c["end"], c.get("title", ""), rescanned=bool(c.get("rescanned"))) for c in meta["chapters"]]
    return meta, faces, refs, people, chapters


def rebuild(out: Path, faces_dir: Path, keys: list[str] | None = None, join: float | None = None, keep: float = NAME_AT, pose_penalty: bool = False, cut_stop: bool = False, det_use: float | None = None, group: bool = False, boot_n: int | None = None) -> int:
    """Rewrites the timelines in [out] from their sidecars in [faces_dir] with the scanner's
    current matching and span rules; no Plex, models or video needed. A timeline without a
    sidecar (made before rev 2) is left alone.

    Rules to try (defaults: as a scan writes them): [join] seconds bridged between hits,
    [keep] the weakest span written, [pose_penalty] brings back rev 1's head-angle penalty,
    [cut_stop] keeps runs and span ends inside their shot (sidecars with cuts only)."""
    global POSE_PENALTY, DET_USE, BOOT_N
    was = POSE_PENALTY, DET_USE, BOOT_N
    if boot_n is not None:
        BOOT_N = boot_n
    POSE_PENALTY = pose_penalty
    if det_use is not None:
        DET_USE = det_use  # name faces down to this detector score (sidecars keep them from DET_KEEP)
    try:
        return _rebuild(out, faces_dir, keys, join, keep, cut_stop, group)
    finally:
        POSE_PENALTY, DET_USE, BOOT_N = was


def _rebuild(out: Path, faces_dir: Path, keys: list[str] | None, join: float | None, keep: float, cut_stop: bool, group: bool = False) -> int:
    done = 0
    for path in sorted(faces_dir.glob("*.npz")):
        key = path.stem
        if keys and key not in keys:
            continue
        dest = out / f"{key}.json"
        try:
            had = json.loads(dest.read_text(encoding="utf-8")) if dest.exists() else {}
            meta, faces, refs, people, chapters = load_faces(path)
        except (OSError, ValueError, KeyError) as e:
            print(f"{key}: can't rebuild ({e})")
            continue
        Scanner.match(faces, refs, people)
        spans, quality = settle(faces, refs, people, chapters, meta["step"], join=join, keep=keep, cuts=meta["cuts"] if cut_stop else None, group=group, film_cuts=meta["cuts"])
        result = {
            **{k: v for k, v in had.items() if k not in ("spans", "quality", "chapters", "people")},
            "v": 1, "scanner": SCANNER, "ratingKey": key, "animated": False,
            "rev": had.get("rev", meta.get("rev", SCAN_REV)),
            "quality": quality,
            "people": [{"tag": p.tag, "id": p.id, "role": p.role, **({"alike": p.alike} if p.alike else {})} for p in people],
            "spans": spans,
            "chapters": [{"title": c.title, "start": round(c.start, 1), "end": round(c.end, 1), "confidence": c.confidence, "rescanned": c.rescanned, "faces": c.faces} for c in chapters],
            "rebuilt": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        out.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, dest)
        done += 1
        print(f"{result.get('title', key)}: rebuilt, {len(spans)} spans, quality {quality}")
    print(f"rebuilt {done} timeline(s)")
    return 0


class Scanner:
    def __init__(self, models: Path, plex: Plex, tmdb: Tmdb, cache: Path, step: float, width: int, proof: Path | None = None, readers: int = 3, faces: Path | None = None, redo: str | None = None):
        self.det = Detector(models / "det_10g.onnx", threshold=DET_KEEP)
        self.rec_model = (_setting("REC_MODEL", REC_DEFAULT) or REC_DEFAULT).strip()
        self.emb = Embedder(models / self.rec_model)
        self.plex, self.tmdb, self.cache = plex, tmdb, cache
        self.step, self.width, self.proof, self.readers = step, width, proof, readers
        self.faces_dir, self.redo = faces, redo
        self.decode = (_setting("DECODE", "ref") or "ref").lower()
        if self.decode not in ("ref", "all", "key"):
            print(f"RIPTIDE_DECODE={self.decode} isn't ref, all or key; using ref")
            self.decode = "ref"
        (cache / "people").mkdir(parents=True, exist_ok=True)
        self._photo_lock = threading.Lock()
        self.read_errors: list[float] = []  # where reading the current film broke off
        self.cuts: list[float] | None = None  # shot cuts, collected during a first pass only
        self.claiming = _setting("CLAIM") == "1"  # --claim: share the output folder with other scanners
        self.held: set[str] = set()  # films this process has claimed
        # Fewest looks a shot of 1-4 s gets (one more from 4 s): RIPTIDE_SHOT_LOOKS, 0 = the grid
        # only. Fast-cut films get looked at more often where they need it, slow ones barely
        # change: on two fast-cut 4K action films the lead was named 10-15% longer for about 1%
        # more scan time.
        self.shot_looks = max(0, int(_setting("SHOT_LOOKS", "2") or 0))
        self.extra_looks = 0
        self._width = width

    # ---- reference photos

    def _photo_faces(self, url: str) -> tuple[np.ndarray, bool] | None:
        """The signature of the biggest face in a photo, and whether another face in it is
        nearly as big (a group shot, so it may not be the actor's face). None: no face."""
        mine = url.startswith(self.plex.url)
        try:
            def call():
                r = (self.plex.http if mine else requests).get(url, timeout=20)
                r.raise_for_status()
                return r

            # Only Plex's own photos are worth waiting for; another site's missing photo is
            # just missing.
            r = patiently("a cast photo", call) if mine else call()
            img = cv2.imdecode(np.frombuffer(r.content, np.uint8), cv2.IMREAD_COLOR)
        except Exception:  # noqa: BLE001
            return None
        if img is None:
            return None
        with self._photo_lock:  # photos are fetched several at once; the models run one at a time
            return self._headshot(img)

    def _headshot(self, img: np.ndarray) -> tuple[np.ndarray, bool] | None:
        # A headshot: the biggest face in it. A face filling the photo is too big for the
        # detector at full size (Fassbender's Plex photo found nothing at 640 px), so the photo
        # is tried at a few sizes, longest side first at 320 px.
        faces = []
        for side in (320, 480, 240, 640):
            k = side / max(img.shape[:2])
            sized = cv2.resize(img, None, fx=k, fy=k, interpolation=cv2.INTER_AREA if k < 1 else cv2.INTER_CUBIC)
            faces = [f for f in self.det.detect(sized) if f[1] >= DET_USE]
            if faces:
                img = sized
                break
        if not faces:
            return None
        def area(f):
            return float((f[0][2] - f[0][0]) * (f[0][3] - f[0][1]))

        faces = sorted(faces, key=area, reverse=True)
        crowded = len(faces) > 1 and area(faces[1]) >= 0.25 * area(faces[0])
        return self.emb.embed(img, [faces[0][2]])[0], crowded

    def references(self, p: Person, title: tuple[str, str] | None = None) -> np.ndarray:
        """Signatures of [p]'s face from their photos (see clean_refs), cached by actor.

        Plex's photo is used even if it shows others too (it's the only one Plex has); a TMDB
        photo with another face nearly as big is left out."""
        p.tmdb = self.tmdb.person(p.tag, title) if self.tmdb.key else None
        model = "" if self.rec_model == REC_DEFAULT else f"|{self.rec_model}"
        name = hashlib.sha1(f"{p.tag}|{p.thumb}|{p.tmdb or 'none'}|refs3{model}".encode()).hexdigest()[:16]
        f = self.cache / "people" / f"{name}.npy"
        if f.exists():
            return np.load(f, allow_pickle=False)
        plex = self._photo_faces(self.plex.photo(p.thumb)) if p.thumb else None
        extra = [r[0] for r in (self._photo_faces(u) for u in self.tmdb.photos(p.tmdb)) if r is not None and not r[1]]
        arr = clean_refs(plex[0] if plex else None, extra)
        if not len(arr):
            return arr  # not cached: a later run (or a better photo in Plex) may find a face
        # Several workers may meet the same actor at once: write aside, then swap in whole.
        tmp = f.with_name(f"{f.stem}.{os.getpid()}.npy")
        np.save(tmp, arr)
        os.replace(tmp, f)
        return arr

    # ---- frames

    def frames(self, src: str, times: list[float], width: int):
        """(time, BGR frame [width] wide) at the keyframe at or just before each time.

        [readers] threads each read and decode their own stretch of the film, a few frames
        ahead, while the caller has the GPU look at the frames already here. Reading over the
        network and decoding is most of the time a frame takes."""
        n = self.readers if len(times) >= self.readers * 8 else 1
        if n <= 1:
            yield from self._frames(src, times, width)
            return
        q: queue.Queue = queue.Queue(maxsize=n * 4)
        stop = threading.Event()
        done = object()

        def read(part: list[float]):
            try:
                for item in self._frames(src, part, width):
                    while not stop.is_set():
                        try:
                            q.put(item, timeout=0.5)
                            break
                        except queue.Full:
                            pass
                    if stop.is_set():
                        return
            except Exception as e:  # noqa: BLE001 - the other stretches carry on
                print(f"  reader: {redact(e)}")
                self.read_errors.append(part[0] if part else 0.0)
            finally:
                q.put(done)

        size = math.ceil(len(times) / n)
        threads = [threading.Thread(target=read, args=(times[i : i + size],), daemon=True) for i in range(0, len(times), size)]
        for th in threads:
            th.start()
        seen: set[int] = set()
        left = len(threads)
        try:
            while left:
                item = q.get()
                if item is done:
                    left -= 1
                    continue
                key = round(item[0] * 20)  # two stretches can meet on the same keyframe
                if key in seen:
                    continue
                seen.add(key)
                yield item
        finally:
            stop.set()

    def _frames(self, src: str, times: list[float], width: int):
        """[frames] for one reader, in order.

        Which pictures are decoded (RIPTIDE_DECODE):
          ref (default) - every picture other frames are built from (all but the throwaway
                          B-frames), and for each sample time the first one at or after it:
                          within a frame or two of the time.
          all           - every picture; the sample time's own frame.
          key           - keyframes only (scanner rev 1). Cheapest, but a film whose keyframes
                          are 5-10 s apart got one look every 5-10 s, not every [step].
        In ref and all modes each frame is handed back under its sample time.

        Two ways to reach them. Seeking to each time fetches a burst of the file around it
        (measured on a test PC: ~74 MB/s pulled for a 2.7 Mbps film, mostly thrown away).
        Reading straight through fetches every byte once. Whichever moves fewer bytes wins:
        straight through for ordinary films and stretches of dense samples, seeking for sparse
        samples in a big 4K remux."""
        if not times:
            return
        self._width = width
        with self._open(src) as c:
            v = c.streams.video[0]
            key = self.decode == "key"
            v.codec_context.skip_frame = "NONKEY" if key else "NONREF" if self.decode == "ref" else "DEFAULT"
            tb = float(v.time_base)
            rate = (c.bit_rate or 20_000_000) / 8  # bytes a second
            span = max(times[-1] - times[0], 1.0)
            per_seek = max(4_000_000, rate * 4)
            through = rate * span <= len(times) * per_seek
            # Keyframes alone: frame threading holds pictures back a few packets, which reading
            # straight through can't wait for, so slice threading hands each one back at once.
            # Decoding every picture keeps the decoder fed, so frame threading pays.
            v.thread_type = "SLICE" if key and through else "AUTO"
            if key:
                frames = self._through(c, v, tb, times) if through else self._seeking(c, v, tb, times)
            else:
                frames = self._through_dense(c, v, tb, times) if through else self._seeking_dense(c, v, tb, times)
            for at, frame in frames:
                if isinstance(frame, np.ndarray):  # an extra look, already made small
                    yield at, frame
                    continue
                h = round(frame.height * width / frame.width / 2) * 2
                yield at, frame.reformat(width=width, height=h, format="bgr24").to_ndarray()

    def _hwaccel(self):
        """Video decoding on the graphics card (RIPTIDE_HWDEC): "auto" (the default) is D3D11VA
        on Windows and none elsewhere (in the Unraid container, cuda decodes on the NVIDIA card); or
        a device type such as d3d11va, cuda, vaapi; "none" decodes on the CPU. Rev 2 decodes many
        more frames than keyframes alone, and a 4K HEVC film decoded on the CPU kept an 8-core
        CPU at 100% at about 17 frames a second (D3D11VA on an RX 9070 XT: 62). Formats the card
        can't decode fall back to the CPU by themselves."""
        want = (_setting("HWDEC", "auto") or "auto").lower()
        if want == "auto":
            want = "d3d11va" if sys.platform == "win32" else "none"
        if want == "none":
            return None
        try:
            from av.codec.hwaccel import HWAccel, hwdevices_available
        except ImportError:
            return None
        if want not in hwdevices_available():
            return None
        device = (_setting("GPU") or None) if want in ("d3d11va", "dxva2", "d3d12va", "cuda") else None
        return HWAccel(device_type=want, device=device, allow_software_fallback=True)

    def _open(self, src: str):
        """Opens the film, waiting out a Plex restart the way Plex.get does."""
        wait = 5
        hw = self._hwaccel() if self.decode != "key" else None
        for n in range(9):
            try:
                if hw is not None:
                    try:
                        return av.open(src, options=self.plex.av_options(src), hwaccel=hw)
                    except (av.error.FFmpegError, OSError, ValueError, TypeError) as e:
                        if any(k in str(e) for k in ("5XX", "Connection refused", "timed out", "Server returned 5")):
                            raise
                        print(f"  hardware decoding not available ({redact(e)[:80]}); decoding on the CPU")
                        hw = None
                return av.open(src, options=self.plex.av_options(src))
            except (av.error.FFmpegError, OSError) as e:
                text = str(e)
                busy = any(k in text for k in ("5XX", "Connection refused", "timed out", "Server returned 5"))
                if not busy or n == 8:
                    raise RuntimeError(redact(text)) from None
                print(f"  Plex not answering the film ({redact(text)[:80]}); trying again in {wait}s")
                time.sleep(wait)
                wait = min(wait * 2, 60)
        raise RuntimeError("unreachable")

    def _seeking(self, c, v, tb: float, times: list[float]):
        last = None
        for t in times:
            try:
                c.seek(int(t / tb), stream=v, backward=True, any_frame=False)
                frame = next(c.decode(v))
            except (StopIteration, av.error.FFmpegError):
                continue
            at = float(frame.pts * tb) if frame.pts is not None else t
            if last is not None and abs(at - last) < 0.05:
                continue  # the same keyframe as the last sample
            last = at
            yield at, frame

    def _through(self, c, v, tb: float, times: list[float]):
        """Reads from just before the first time to the last, decoding for each time the
        first keyframe within half a step of it (none there: that time is skipped)."""
        tol = self.step / 2
        if times[0] > tol:
            try:
                c.seek(int((times[0] - tol) / tb), stream=v, backward=True, any_frame=False)
            except av.error.FFmpegError:
                pass
        i = 0
        try:
            for pkt in c.demux(v):
                if pkt.pts is None or not pkt.is_keyframe:
                    continue
                at = float(pkt.pts * tb)
                while i < len(times) and times[i] + tol < at:
                    i += 1  # no keyframe near this time
                if i >= len(times):
                    break
                if at < times[i] - tol:
                    continue
                try:
                    decoded = v.codec_context.decode(pkt)
                except av.error.FFmpegError:
                    decoded = []
                # A frame carries its own time; a decoder may still hand one back late.
                for f in decoded:
                    yield (float(f.pts * tb) if f.pts is not None else at), f
                while i < len(times) and times[i] - tol <= at:
                    i += 1
        except av.error.FFmpegError as e:
            print(f"  read stopped at {times[min(i, len(times) - 1)]:.0f}s: {redact(e)}")
            self.read_errors.append(times[min(i, len(times) - 1)])
        try:
            for f in v.codec_context.decode(None):
                yield (float(f.pts * tb) if f.pts is not None else times[-1]), f
        except av.error.FFmpegError:
            pass

    def _through_dense(self, c, v, tb: float, times: list[float]):
        """Reads from the keyframe before the first time to the last time, decoding as it goes,
        and hands back for each time the first decoded picture at or after it, if one comes
        within half a step (none there: a gap in the file, and that time is skipped)."""
        tol = self.step / 2
        if times[0] > tol:
            try:
                c.seek(int((times[0] - tol) / tb), stream=v, backward=True, any_frame=False)
            except av.error.FFmpegError:
                pass
        i, n = 0, len(times)
        cut = CutFinder() if self.cuts is not None else None
        # Looks per shot (RIPTIDE_SHOT_LOOKS, first pass only): a shot the grid gives fewer looks
        # than it should (fast cutting) gets more, chosen from the pictures between samples.
        # They're kept small while the shot lasts and used once its cut shows where it ends.
        per_shot = self.shot_looks if cut is not None else 0
        shot = {"start": None, "looks": [], "cands": []}

        def small(f):
            h = round(f.height * self._width / f.width / 2) * 2
            return f.reformat(width=self._width, height=h, format="bgr24").to_ndarray()

        def close_shot(end: float):
            """Extra looks for the shot that just ended, as (time, picture)."""
            out = []
            start, looks, cands = shot["start"], shot["looks"], shot["cands"]
            if per_shot and start is not None and end - start >= 1.0:
                want = per_shot if end - start < 4.0 else per_shot + 1
                taken = list(looks)
                while len(taken) < want and cands:
                    best = max(cands, key=lambda c: min((abs(c[0] - x) for x in taken), default=99.0))
                    if min((abs(best[0] - x) for x in taken), default=99.0) < 0.4:
                        break
                    taken.append(best[0])
                    out.append(best)
                    cands.remove(best)
            shot.update(start=end, looks=[], cands=[])
            return out

        def pick(f):
            """(sample time [f] stands for or None, extra looks from a shot that just ended)."""
            nonlocal i
            if f.pts is None:
                return None, []
            at = float(f.pts * tb)
            extra = []
            if cut is not None and times[0] - tol <= at <= times[-1] + tol:
                if shot["start"] is None:
                    shot["start"] = at
                if cut.feed(f, at):
                    self.cuts.append(at)
                    extra = close_shot(at)
                elif per_shot and len(shot["looks"]) <= per_shot and (not shot["cands"] or at - shot["cands"][-1][0] >= 0.5):
                    shot["cands"].append((at, small(f)))
                    if len(shot["cands"]) > 16:
                        del shot["cands"][1::2]  # a long shot: keep every other one
            hit = None
            while i < n and at >= times[i] - 0.02:
                if hit is None and at <= times[i] + tol:
                    hit = times[i]
                i += 1
            if hit is not None and per_shot:
                shot["looks"].append(at)
            return hit, extra

        def emit(f):
            t, extra = pick(f)
            for at, img in extra:
                self.extra_looks += 1
                yield round(at, 2), img
            if t is not None:
                yield t, f

        try:
            for pkt in c.demux(v):
                if i >= n:
                    break
                try:
                    decoded = v.codec_context.decode(pkt)
                except av.error.FFmpegError:
                    continue  # one broken packet: the next keyframe recovers
                for f in decoded:
                    yield from emit(f)
        except av.error.FFmpegError as e:
            print(f"  read stopped at {times[min(i, n - 1)]:.0f}s: {redact(e)}")
            self.read_errors.append(times[min(i, n - 1)])
        try:
            for f in v.codec_context.decode(None):
                yield from emit(f)
        except av.error.FFmpegError:
            pass
        if per_shot and shot["start"] is not None:
            for at, img in close_shot(times[-1] + tol):
                self.extra_looks += 1
                yield round(at, 2), img

    def _seeking_dense(self, c, v, tb: float, times: list[float]):
        """For each time: seek to the keyframe before it and decode up to it.

        A file without a keyframe index (seen on a WebDL .mp4) can't seek: every seek lands
        on its first frame, and decoding from there up to each time took 77 minutes for the
        probe's 40 frames of a 77-minute film. When a seek lands more than SEEK_MISS before its
        time, the rest is read straight on from there instead, one pass."""
        tol = self.step / 2
        for i, t in enumerate(times):
            try:
                c.seek(int(t / tb), stream=v, backward=True, any_frame=False)
                frames = c.decode(v)
                for f in frames:
                    if f.pts is None:
                        continue
                    at = float(f.pts * tb)
                    if t - at > SEEK_MISS:
                        print(f"  seeking landed at {at:.0f}s for {t:.0f}s (no keyframe index?): reading straight on")
                        yield from _onward(itertools.chain([f], frames), tb, times[i:], tol)
                        return
                    if at >= t - 0.02:
                        if at <= t + tol:
                            yield t, f
                        break
            except av.error.FFmpegError:
                continue

    def analyse(self, img: np.ndarray, t: float) -> list[Face]:
        found = self.det.detect(img)
        if not found:
            return []
        embs = self.emb.embed(img, [k for _, _, k in found])
        H = img.shape[0]
        return [Face(t=t, box=b, det=s, kps=k, emb=e, h_rel=float((b[3] - b[1]) / H), h_px=float(b[3] - b[1]), frontal=frontal(k), w=img.shape[1]) for (b, s, k), e in zip(found, embs)]

    # ---- animation check

    def probe(self, src: str, dur: float, refs: list[np.ndarray], people: list[Person], n: int = 40) -> Probe:
        """Looks at [n] frames spread over the middle 90% of the title to tell animation
        from live action."""
        times = np.linspace(dur * 0.05, dur * 0.95, n).tolist()
        faces: dict[float, list[Face]] = {}
        flats, colours = [], []
        self.read_errors.clear()
        # One film must never hold the scanner for long: past the limit the probe judges from
        # the frames it has (under 10: scanned as live action, the usual case).
        limit = max(10.0, float(_setting("PROBE_SECONDS", str(PROBE_SECONDS)) or PROBE_SECONDS))
        started, cut_short = time.monotonic(), False
        for t, img in self.frames(src, times, self.width):
            faces[t] = self.analyse(img, t)
            f, c = flatness(img)
            if not math.isnan(f):
                flats.append(f)
                colours.append(c)
            if time.monotonic() - started > limit and len(faces) < n:
                cut_short = True
                break
        self.match(faces, refs, people)
        k = max(len(faces), 1)
        face_frames = sum(1 for fs in faces.values() if any(f.h_rel >= 0.06 and f.det >= DET_USE for f in fs)) / k
        match_frames = sum(1 for fs in faces.values() if any(f.conf >= 0.45 for f in fs)) / k
        flat = float(np.median(flats)) if flats else 0.0
        col = float(np.median(colours)) if colours else 999.0
        if self.read_errors and len(faces) < n // 2 and not cut_short:
            raise RuntimeError(f"reading the film broke off ({len(faces)} of {n} probe frames); not written, the next run tries again")
        kind, reason = judge(len(faces), face_frames, match_frames, flat, col)
        if cut_short:
            reason += f" (probe stopped after {limit:.0f}s with {len(faces)} of {n} frames)"
        return Probe(len(faces), round(face_frames, 3), round(match_frames, 3), round(flat, 3), round(col, 1), kind == "animated", reason, kind)

    # ---- matching

    @staticmethod
    def match(faces: dict[float, list[Face]], refs: list[np.ndarray], people: list[Person] | None = None):
        """Gives each face its likeliest actor and weight. One actor per frame, normally: the
        surest pair wins and the other face falls back to its next choice. An actor who
        plays several characters may fill several faces in a frame. For lookalikes, the
        margin is taken over everyone else, since a close call between twins says nothing
        about whether it's one of them."""
        people = people or []
        multi = {i for i, p in enumerate(people) if p.roles > 1}
        alike = {i: set(p.alike) for i, p in enumerate(people) if p.alike}
        owners = np.concatenate([np.full(len(r), i) for i, r in enumerate(refs)]) if refs else np.zeros(0, int)
        R = np.concatenate([r for r in refs if len(r)]) if any(len(r) for r in refs) else np.zeros((0, 512), np.float32)
        n = len(refs)
        for allfs in faces.values():
            for f in allfs:
                if f.det < DET_USE:  # kept for later rebuilds only
                    f.person, f.sim, f.conf, f.second, f.best = -1, 0.0, 0.0, 0.0, 0.0
            fs = [f for f in allfs if f.det >= DET_USE]
            if not fs or not len(R):
                continue
            sims = np.stack([f.emb for f in fs]) @ R.T  # faces x photos
            per = np.full((len(fs), n), -1.0)
            for j in range(n):
                cols = owners == j
                if cols.any():
                    per[:, j] = sims[:, cols].max(axis=1)
            for i, f in enumerate(fs):
                f.person, f.sim, f.conf, f.second, f.best = -1, 0.0, 0.0, 0.0, float(per[i].max())
            pairs = sorted(((per[i, j], i, j) for i in range(len(fs)) for j in range(n) if per[i, j] >= 0.28), reverse=True)
            taken_f, taken_p = set(), set()
            for s, i, j in pairs:
                if i in taken_f or (j in taken_p and j not in multi):
                    continue
                taken_f.add(i)
                taken_p.add(j)
                f = fs[i]
                f.person, f.sim = j, float(s)
                second = max([per[i, k] for k in range(n) if k != j and k not in alike.get(j, ())] or [0.0])
                f.second = float(second)
                f.conf = face_confidence(f, float(second))

    # ---- chapters

    @staticmethod
    def rate(ch: Chapter, faces: dict[float, list[Face]]):
        """A chapter's confidence: the average weight of its faces big enough to judge (32 px
        or more where they were looked at) that look like someone in the cast (closest photo
        0.3 or more; a cast face nobody could name surely counts against it). Faces like
        nobody in the cast (extras, passers-by, Avatar's Na'vi) neither help nor count
        against it, so a motion-capture film still gets its human scenes. Also returns how
        many faces were too small to judge, and how many cast-like faces were near misses
        (closest photo 0.3-0.45 but not named surely): the ones a sharper look might settle."""
        inside = [f for t, fs in faces.items() if ch.start <= t < ch.end for f in fs if f.det >= DET_USE]
        big = [f for f in inside if f.h_px >= 32 and f.best >= 0.3]
        small = sum(1 for f in inside if f.h_px < 32)
        near = sum(1 for f in big if f.conf < 0.45 and f.best < 0.45)
        ch.faces = len(inside)
        ch.confidence = round(sum(f.conf for f in big) / len(big), 3) if big else None
        return ch.confidence, len(big), small, near

    # ---- spans

    def spans(self, faces: dict[float, list[Face]], people: int) -> list[list]:
        return build_spans(faces, people, self.step)

    # ---- one title

    def scan(self, key: str, src: str | None, out: Path, force: bool = False, treat: str | None = None, probe_only: bool = False) -> dict | None:
        """Scans one title start to finish. [treat] is an override ("animated" or "live")
        that skips the animation check."""
        p = self.first_pass(key, src, out, force, treat, probe_only)
        if not isinstance(p, Pending):
            return p
        if p.unsure:
            self.rescan(p)
        return self.finish(p)

    def first_pass(self, key: str, src: str | None, out: Path, force: bool = False, treat: str | None = None, probe_only: bool = False) -> dict | Pending | None:
        try:
            p = self._first_pass(key, src, out, force, treat, probe_only)
        except BaseException:
            self.drop_claim(out, key)
            raise
        if not isinstance(p, Pending):
            self.drop_claim(out, key)  # done without a scan (skipped, animated, no cast)
        return p

    def drop_claim(self, out: Path, key: str) -> None:
        """Lets go of [key]'s claim if this scanner holds it (never another scanner's)."""
        if key in self.held:
            self.held.discard(key)
            release_claim(out, key)

    def _first_pass(self, key: str, src: str | None, out: Path, force: bool = False, treat: str | None = None, probe_only: bool = False) -> dict | Pending | None:
        """Everything up to the rescans: cast photos, the animation check, the first pass,
        matching, and which chapters came out unsure. A dict or None when there's nothing
        more to do (probe only, animated, already scanned, no cast)."""
        item = self.plex.item(key)
        title = item.get("title", key)
        genres = {g.get("tag", "").lower() for g in item.get("Genre", [])}
        roles = item.get("Role", [])
        tmdb_title = tmdb_ids(item)
        if item.get("type") == "episode" and item.get("grandparentRatingKey"):
            show = self.plex.item(item["grandparentRatingKey"])
            genres |= {g.get("tag", "").lower() for g in show.get("Genre", [])}
            roles = roles + [r for r in show.get("Role", []) if r.get("tag") not in {x.get("tag") for x in roles}]
            tmdb_title = tmdb_ids(show)
        dest = out / f"{key}.json"
        people = cast_from(roles)
        cast_ids = sorted(p.id for p in people if p.id is not None)
        if dest.exists() and not force and not probe_only:
            try:
                had = json.loads(dest.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                had = {}
            # A title skipped because its faces weren't the cast's, or its cast had no usable
            # photos (or none at all), is tried again once Plex's cast for it changes (its match
            # was fixed). (Files from the first version of that rule said "mostly motion
            # capture" instead.)
            older = str(had.get("probe", {}).get("reason", "")).startswith("mostly motion capture")
            recast = had.get("skipped") in ("nomatch", "nophotos", "nocast") and had.get("castIds") != cast_ids
            if not older and not recast and not needs_redo(had, self.redo):
                print(f"{title}: already scanned")
                return None
        if self.claiming and not probe_only:
            if not claim(out, key):
                print(f"{title}: being scanned by another scanner")
                return None
            self.held.add(key)
        if not people:
            # Written, so a library run (and the Unraid scanner's retry list) doesn't try it
            # again and again: home videos and game clips have no cast. Tried again if Plex
            # gets a cast for it.
            print(f"{title}: Plex has no cast")
            if not probe_only:
                out.mkdir(parents=True, exist_ok=True)
                dest.write_text(json.dumps({"v": 1, "scanner": SCANNER, "rev": SCAN_REV, "ratingKey": key, "guid": item.get("guid"), "title": title, "animated": False, "skipped": "nocast", "castIds": [], "people": [], "spans": []}), encoding="utf-8")
            return None

        clock = time.time()
        print(f"{title}: {len(people)} cast, fetching photos{'' if self.tmdb.key else ' (Plex only: no TMDB key)'}")
        # Several actors at once: fetching photos (and asking TMDB) is mostly waiting on the
        # network, about 5 s an actor one at a time with 9 photos each.
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=6) as pool:
            refs = list(pool.map(lambda p: self.references(p, tmdb_title), people))
        n_ref = [len(r) - (1 if len(r) >= 4 else 0) for r in refs]  # photos, not counting the average
        print(f"  photos with a usable face: {sum(1 for r in refs if len(r))}/{len(people)}, {sum(n_ref) / max(1, sum(1 for r in refs if len(r))):.1f} per actor")
        for i, others in lookalikes(refs).items():
            people[i].alike = sorted(others)
            print(f"  lookalikes: {people[i].tag} ~ {', '.join(people[k].tag for k in sorted(others))}")
        for p in people:
            if p.roles > 1:
                print(f"  several roles: {p.tag} as {p.role}")
        if not any(len(r) for r in refs) and not probe_only:
            # Nobody can be named without a photo: not worth reading the film.
            print("  skipped: no cast photo has a usable face")
            out.mkdir(parents=True, exist_ok=True)
            dest.write_text(json.dumps({"v": 1, "scanner": SCANNER, "rev": SCAN_REV, "ratingKey": key, "guid": item.get("guid"), "title": title, "animated": False, "skipped": "nophotos", "castIds": cast_ids, "people": [], "spans": []}), encoding="utf-8")
            return None

        part = item["Media"][0]["Part"][0]
        src = src or self.plex.stream_url(part["key"])
        dur = item.get("duration", 0) / 1000
        # Leave out the intro and credits Plex has found.
        skip = [(m["startTimeOffset"] / 1000, m["endTimeOffset"] / 1000) for m in item.get("Marker", []) if m.get("type") in ("intro", "credits")]
        times = [t for t in np.arange(self.step / 2, dur, self.step).tolist() if not any(a <= t < b for a, b in skip)]

        # Animated or not: an override, else a quick look at the frames themselves. Plex's
        # genres can't decide it (only some animated films are tagged Animation), but a tag
        # is a hint the frames must back up.
        if treat:
            probe = Probe(0, 0, 0, 0, 0, treat == "animated", "override", treat)
        else:
            probe = self.probe(src, dur, refs, people)
            if genres & ANIMATED and not probe.animated and probe.match_frames < 0.12:
                probe.animated, probe.kind, probe.reason = True, "animated", f"tagged {'/'.join(sorted(genres & ANIMATED))}, and {probe.reason}"
        label = {"animated": "animated", "nomatch": "skipped, faces aren't the cast's"}.get(probe.kind, "live action")
        print(f"  {label}: {probe.reason}  ({time.time() - clock:.0f}s)")
        base = {"v": 1, "scanner": SCANNER, "rev": SCAN_REV, "ratingKey": key, "guid": item.get("guid"), "title": title, "scanned": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        if probe_only:
            return {**base, "probe": probe.__dict__}
        if probe.kind in ("animated", "nomatch"):
            # Written all the same, so the library run doesn't look at it again; with no spans
            # Liquiflux shows the cast list.
            out.mkdir(parents=True, exist_ok=True)
            skipped = {"skipped": "nomatch", "castIds": cast_ids} if probe.kind == "nomatch" else {}
            dest.write_text(json.dumps({**base, "animated": probe.kind == "animated", **skipped, "probe": probe.__dict__, "people": [], "spans": []}), encoding="utf-8")
            return None

        scan = Scan(self.step, self.width, planned=len(times), rec_model=self.rec_model)
        t0 = time.time()
        self.read_errors.clear()
        self.cuts = []
        self.extra_looks = 0
        models = 0.0
        try:
            for n, (t, img) in enumerate(self.frames(src, times, self.width)):
                tm = time.time()
                scan.faces[t] = self.analyse(img, t)
                models += time.time() - tm
                if n and n % 200 == 0:
                    done = t / max(dur, 1)
                    print(f"  {done:5.1%}  {n} frames  {time.time() - t0:.0f}s")
            scan.cuts = dedupe_cuts(self.cuts)
        finally:
            self.cuts = None
        first = time.time() - t0
        scan.model_seconds = models
        scan.extra_looks = self.extra_looks
        # Reading broke off (Plex restarted mid-film, say) and much of the film is missing:
        # write nothing, so a later run scans it again.
        if self.read_errors and len(scan.faces) < 0.8 * len(times):
            raise RuntimeError(f"reading the film broke off ({len(scan.faces)} of {len(times)} frames); not written, the next run tries again")
        self.match(scan.faces, refs, people)

        chapters = cover([Chapter(c["startTimeOffset"] / 1000, c["endTimeOffset"] / 1000, c.get("tag", "")) for c in item.get("Chapter", [])], dur)

        unsure = []
        for i, ch in enumerate(chapters):
            conf, big, small, near = self.rate(ch, scan.faces)
            # Rescan only where more pixels can help: mostly small faces, or near misses. Big,
            # clear faces that match nobody are a photo problem, not a resolution one (seen on
            # The Counselor: rescans took half the time and helped nothing).
            if (small >= 4 and small > 2 * big) or (big >= 3 and conf is not None and conf < 0.5 and near >= max(2, big // 4)):
                unsure.append(i)
        if unsure:
            print(f"  {len(unsure)} unsure chapter(s) to rescan")
        return Pending(key, dest, base, probe, people, refs, src, scan, chapters, unsure, clock, first)

    def rescan(self, p: Pending):
        """One rescan at double the resolution for each chapter that came out unsure."""
        t1 = time.time()
        scan, refs, people, src = p.scan, p.refs, p.people, p.src
        print(f"{p.base['title']}: rescanning {len(p.unsure)} chapter(s)")
        for i in p.unsure:
            ch = p.chapters[i]
            conf = ch.confidence
            at = [t for t in scan.faces if ch.start <= t < ch.end]
            if not at:
                continue
            again = {t: self.analyse(img, t) for t, img in self.frames(src, at, self.width * 2)}
            self.match(again, refs, people)
            # Keep whichever look at each frame found more, by total weight. (A seek to a
            # keyframe's own time lands on it again, give or take rounding.)
            for t, fs in again.items():
                near = min(at, key=lambda x: abs(x - t))
                if abs(near - t) < 0.05 and sum(f.conf for f in fs) >= sum(f.conf for f in scan.faces[near]):
                    for f in fs:
                        f.t = near
                    scan.faces[near] = fs
            before = conf
            ch.rescanned = True
            self.rate(ch, scan.faces)
            print(f"  rescanned {ch.title or f'{ch.start / 60:.0f} min'}: {before} -> {ch.confidence}")
        p.unsure = []
        p.second += time.time() - t1

    def finish(self, p: Pending) -> dict:
        """Learns the film's look, matches again, builds the spans and writes the file."""
        scan, refs, people, chapters, base, probe = p.scan, p.refs, p.people, p.chapters, p.base, p.probe
        first, second, clock, dest, src, key = p.first, p.second, p.clock, p.dest, p.src, p.key

        spans, quality = settle(scan.faces, refs, people, chapters, self.step)
        result = {
            **base,
            "animated": False,
            "quality": quality,
            "probe": probe.__dict__,
            "step": self.step,
            "width": self.width,
            "people": [{"tag": p.tag, "id": p.id, "role": p.role, **({"alike": p.alike} if p.alike else {})} for p in people],
            "spans": spans,
            "chapters": [{"title": c.title, "start": round(c.start, 1), "end": round(c.end, 1), "confidence": c.confidence, "rescanned": c.rescanned, "faces": c.faces} for c in chapters],
            "stats": {
                "frames": len(scan.faces),
                "faces": sum(1 for fs in scan.faces.values() for f in fs if f.det >= DET_USE),
                "weakFaces": sum(1 for fs in scan.faces.values() for f in fs if f.det < DET_USE),
                "matched": sum(1 for fs in scan.faces.values() for f in fs if f.conf >= 0.45),
                "firstPassSeconds": round(first),
                "rescanSeconds": round(second),
                "totalSeconds": round(time.time() - clock),
                "planned": scan.planned,
                "firstPassModelSeconds": round(scan.model_seconds),
                "recModel": self.rec_model,
                "extraLooks": scan.extra_looks,
                "shotLooks": self.shot_looks,
                "cuts": len(scan.cuts),
                "decode": self.decode,
            },
        }
        if self.faces_dir:
            save_faces(self.faces_dir / f"{key}.npz", scan, refs, people, chapters)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(".tmp")
        tmp.write_text(json.dumps(result, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, dest)
        if self.claiming:  # a Pending is only made for a film this scanner claimed
            self.held.discard(key)
            release_claim(dest.parent, key)
        self._summary(result, people)
        if self.proof:
            self._proof(src, scan, people, self.proof / key)
        return result

    @staticmethod
    def _summary(r: dict, people: list[Person]):
        s = r["stats"]
        print(f"  {s['frames']} frames, {s['faces']} faces, {s['matched']} named; first pass {s['firstPassSeconds']}s, rescans {s['rescanSeconds']}s, total {s['totalSeconds']}s")
        screen: dict[int, float] = {}
        for a, b, p, c in r["spans"]:
            if c >= NAME_AT:
                screen[p] = screen.get(p, 0) + b - a
        for p, secs in sorted(screen.items(), key=lambda x: -x[1])[:15]:
            print(f"    {people[p].tag:28s} {secs / 60:6.1f} min on screen")
        rescanned = [c for c in r["chapters"] if c["rescanned"]]
        print(f"  chapters rescanned: {len(rescanned)}/{len(r['chapters'])}; quality {r['quality']} (Liquiflux uses it from 0.45)")

    def _proof(self, src: str, scan: Scan, people: list[Person], folder: Path):
        """A contact sheet per actor of the faces matched to them (surest first, and a few of
        the least sure that still count), to check the scan by eye."""
        folder.mkdir(parents=True, exist_ok=True)
        picks: dict[float, list[Face]] = {}
        for i in range(len(people)):
            mine = sorted((f for fs in scan.faces.values() for f in fs if f.person == i and f.conf >= NAME_AT), key=lambda f: -f.conf)
            for f in mine[:6] + mine[max(6, len(mine) - 4) :]:
                picks.setdefault(f.t, []).append(f)
        crops: dict[int, list[tuple[float, np.ndarray]]] = {}
        for t, img in self.frames(src, sorted(picks), self.width * 2):
            near = min(picks, key=lambda x: abs(x - t))
            # A seek can land on the keyframe next door: a different picture, so skip it.
            if abs(near - t) > 0.05:
                continue
            for f in picks[near]:
                # Boxes are in the pixels of the frame each face was found in (a rescan's are
                # already double size).
                x1, y1, x2, y2 = (f.box * img.shape[1] / (f.w or self.width)).astype(int)
                pad = int((y2 - y1) * 0.25)
                crop = img[max(0, y1 - pad) : y2 + pad, max(0, x1 - pad) : x2 + pad]
                if crop.size:
                    crops.setdefault(f.person, []).append((f.conf, cv2.resize(crop, (128, 128))))
        for p, cs in crops.items():
            tiles = []
            for conf, c in cs[:10]:
                c = c.copy()
                cv2.putText(c, f"{conf:.2f}", (4, 122), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 255), 1)
                tiles.append(c)
            sheet = np.hstack(tiles + [np.zeros((128, 128, 3), np.uint8)] * (10 - len(tiles)))
            name = re.sub(r"[^A-Za-z0-9]+", "_", people[p].tag)
            cv2.imwrite(str(folder / f"{name}.jpg"), sheet)


# --------------------------------------------------------------------------- command line


def main(argv=None):
    ap = argparse.ArgumentParser(description="Liquiflux Riptide scanner")
    ap.add_argument("--plex", default=os.environ.get("PLEX_URL"), help="Plex server address (or PLEX_URL)")
    ap.add_argument("--token", default=os.environ.get("PLEX_TOKEN"), help="Plex token (or PLEX_TOKEN, or a plex-token.txt next to this script)")
    ap.add_argument("--tmdb", default=os.environ.get("TMDB_API_KEY"), help="TMDB API key (v3) or read access token (v4) for up to 8 photos per actor instead of Plex's one (or TMDB_API_KEY, or a tmdb-key.txt next to this script). Recommended: matches are noticeably better")
    ap.add_argument("--out", required=True, type=Path, help="folder the timelines go to (the one Liquiflux's Riptide server shares)")
    ap.add_argument("--models", type=Path, default=Path(__file__).with_name("models"), help="folder with det_10g.onnx and w600k_r50.onnx")
    ap.add_argument("--cache", type=Path, default=Path(__file__).with_name("cache"))
    ap.add_argument("--item", action="append", default=[], help="a Plex ratingKey to scan (repeatable)")
    ap.add_argument("--section", help="scan this Plex movie library section, newest added first")
    ap.add_argument("--limit", type=int, default=0, help="stop after this many scanned titles")
    ap.add_argument("--file", help="read the video from this path instead of streaming it from Plex (one --item only)")
    ap.add_argument("--map", action="append", default=[], help="FROM=TO: read Plex's file paths from a share instead, e.g. /data/movies=\\\\NAS\\movies")
    ap.add_argument("--step", type=float, default=2.5, help="seconds between sampled frames (default 2.5)")
    ap.add_argument("--width", type=int, default=960, help="first-pass frame width; rescans use double (default 960)")
    ap.add_argument("--force", action="store_true", help="scan again even if a timeline exists")
    ap.add_argument("--redo", choices=("weak", "old"), help="also scan again films scanned before this scanner's rev: weak = only those whose first pass read under 70%% of its frames (keyframes far apart), old = all of them. Resumable: a film done is stamped with the new rev and skipped next time")
    ap.add_argument("--claim", action="store_true", help="share --out with other scanners (cards, PCs): each takes films one at a time, none is scanned twice (claim files in <out>/.claims)")
    ap.add_argument("--share", help="I/N: scan only share I of N (1-based), so N scanners (other cards or PCs) can split one library into one output folder without doubling up; each film always lands in the same share")
    ap.add_argument("--faces", help="folder for the face sidecars (<ratingKey>.npz) that --rebuild works from (default: 'faces' beside --out; 'none' to keep none)")
    ap.add_argument("--rebuild", action="store_true", help="rewrite the timelines in --out from their face sidecars with the current rules (no Plex, models or video), then stop; --item limits it")
    ap.add_argument("--span-join", type=float, help=f"--rebuild: longest gap in seconds a span bridges (default {SPAN_JOIN:g})")
    ap.add_argument("--span-keep", type=float, default=NAME_AT, help=f"--rebuild: weakest span written (default {NAME_AT}; Liquiflux names from 0.45)")
    ap.add_argument("--pose-penalty", action="store_true", help="--rebuild: count side-on faces for less, as rev 1 did")
    ap.add_argument("--group", action="store_true", help="--rebuild: also name faces by their face track and their closest sure faces in the film, one face per actor per frame")
    ap.add_argument("--boot-n", type=int, help=f"--rebuild: the film's own surest faces added to each actor's references (default {BOOT_N})")
    ap.add_argument("--det-use", type=float, help=f"--rebuild: name faces from this detector score (default {DET_USE}; sidecars keep faces from {DET_KEEP})")
    ap.add_argument("--cut-stop", action="store_true", help="--rebuild: spans never bridge a shot cut and end at it")
    ap.add_argument("--proof", type=Path, help="write per-actor contact sheets of matched faces here")
    ap.add_argument("--overrides", type=Path, default=Path(__file__).with_name("overrides.txt"), help="lines of '<ratingKey> animated' or '<ratingKey> live' for titles the animation check gets wrong")
    ap.add_argument("--probe-only", action="store_true", help="only run the animation check and print its numbers")
    ap.add_argument("--retrim", action="store_true", help="drop spans under the current naming cut from the files already in --out, then stop")
    ap.add_argument("--readers", type=int, default=3, help="threads reading and decoding each film ahead of the GPU (default 3)")
    ap.add_argument("--workers", type=int, default=1, help="first-pass worker processes; above 1, one more process works the rescan queue, and the first-pass workers join it when they run out (default 1: one film at a time)")
    a = ap.parse_args(argv)
    if a.claim:
        os.environ["RIPTIDE_CLAIM"] = "1"  # worker processes inherit it
    a.faces = None if (a.faces or "").lower() == "none" else Path(a.faces) if a.faces else a.out.parent / "faces"
    if a.retrim:
        return _retrim(a.out)
    if a.rebuild:
        if not a.faces:
            ap.error("--rebuild needs the face sidecars (--faces)")
        return rebuild(a.out, a.faces, a.item or None, join=a.span_join, keep=a.span_keep, pose_penalty=a.pose_penalty, cut_stop=a.cut_stop, det_use=a.det_use, group=a.group, boot_n=a.boot_n)
    tmdb_file = Path(__file__).with_name("tmdb-key.txt")
    if not a.tmdb and tmdb_file.exists():
        a.tmdb = tmdb_file.read_text(encoding="utf-8-sig").strip() or None
    if a.tmdb:
        _SECRETS.add(a.tmdb.strip())
    else:
        print("No TMDB key: each actor is matched from Plex's one photo. A free TMDB API key (themoviedb.org/settings/api) gives up to 8 photos per actor and noticeably better matches.")
    saved = Path(__file__).with_name("plex-token.txt")
    if not a.token and saved.exists():
        a.token = saved.read_text(encoding="utf-8-sig").strip()
    if not a.plex or not a.token:
        ap.error("needs --plex and --token (or PLEX_URL and PLEX_TOKEN)")

    plex = Plex(a.plex, a.token)
    keys = list(a.item)
    if a.section:
        keys += [m["ratingKey"] for m in plex.movies(a.section)]

    def source(key: str) -> str | None:
        if a.file:
            return a.file
        if not a.map:
            return None
        path = plex.item(key)["Media"][0]["Part"][0]["file"]
        # Longest Plex path first, and only on a folder boundary, so /movies doesn't catch
        # /movies4k/... when both are mapped.
        rules = sorted((r.split("=", 1) for r in a.map), key=lambda r: len(r[0].rstrip("/\\")), reverse=True)
        for src, dst in rules:
            src = src.rstrip("/\\")
            if src and path.startswith(src) and (len(path) == len(src) or path[len(src)] in "/\\"):
                mapped = dst.rstrip("/\\") + path[len(src) :].replace("/", "\\" if "\\" in dst else "/")
                if os.path.exists(mapped):
                    return mapped
                # Not readable from here (share not signed in, moved file): stream it from Plex.
                print(f"{key}: the mapped file isn't readable here; reading it through Plex")
                return None
        return None

    overrides: dict[str, str] = {}
    if a.overrides.exists():
        for line in a.overrides.read_text(encoding="utf-8").splitlines():
            bits = line.split("#", 1)[0].split()
            if len(bits) >= 2 and bits[1] in ("animated", "live"):
                overrides[bits[0]] = bits[1]

    if a.redo and not a.force:
        # Only what --redo (or a first scan, or a skipped title's recheck) will actually look
        # at, so a resumed run doesn't ask Plex about every film.
        def wanted(key: str) -> bool:
            f = a.out / f"{key}.json"
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                return True
            return d.get("skipped") in ("nomatch", "nophotos", "nocast") or needs_redo(d, a.redo)

        before = len(keys)
        keys = [k for k in keys if wanted(k)]
        print(f"--redo {a.redo}: {len(keys)} of {before} titles to look at")
    if a.share:
        keys = [k for k in keys if in_share(k, a.share)]
        print(f"share {a.share}: {len(keys)} titles")
    jobs = [(key, source(key), overrides.get(key)) for key in keys]
    setup = (a.models, a.plex, a.token, a.tmdb, a.cache, a.step, a.width, a.proof, a.readers, a.faces, a.redo)
    done = 0
    if a.workers <= 1:
        _start_worker(*setup)
        for key, src, treat in jobs:
            done += _report(a, key, _scan(key, src, a.out, a.force, treat, a.probe_only))
            if a.limit and done >= a.limit:
                break
    else:
        done = _parallel(a, jobs, setup)
    print(f"scanned {done}")
    if a.workers > 1:
        # Nothing left to wait for; don't let a stuck queue thread keep the process alive.
        sys.stdout.flush()
        os._exit(0)


def _retrim(out: Path) -> int:
    """Files written before the naming cut went up keep spans Liquiflux would now show; this
    drops them in place."""
    changed = 0
    uncovered = []
    for f in sorted(out.glob("*.json")):
        try:
            d = json.loads(f.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        spans = d.get("spans") or []
        # Written before cover(): its chapters may leave much of the film unrated, so its
        # quality is off. Those need a fresh scan (the per-frame faces aren't kept).
        chs = d.get("chapters") or []
        if spans and chs and not d.get("animated") and not d.get("skipped"):
            end = max([c.get("end", 0) for c in chs] + [s[1] for s in spans if len(s) >= 2])
            covered, at = 0.0, 0.0
            for a, b in sorted((c["start"], c["end"]) for c in chs):
                covered += max(0.0, b - max(a, at))
                at = max(at, b)
            gaps = end - covered
            if gaps > 0.2 * end:
                uncovered.append(d.get("ratingKey", f.stem))
                print(f"{d.get('title', f.stem)}: chapters leave {gaps / 60:.0f} of {end / 60:.0f} min unrated (quality {d.get('quality')}); needs a fresh scan")
        keep = [s for s in spans if len(s) >= 4 and s[3] >= NAME_AT]
        if len(keep) == len(spans):
            continue
        d["spans"] = keep
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
        os.replace(tmp, f)
        changed += 1
        print(f"{d.get('title', f.stem)}: {len(spans) - len(keep)} of {len(spans)} spans dropped")
    print(f"retrimmed {changed} files (spans under {NAME_AT})")
    if uncovered:
        (out / "uncovered.txt").write_text("".join(f"{k}\n" for k in uncovered), encoding="utf-8")
        print(f"{len(uncovered)} files need a fresh scan for chapter coverage; their keys are in {out / 'uncovered.txt'}")
    return 0


_SC: Scanner | None = None


def _parallel(a, jobs, setup) -> int:
    """[a.workers] processes take titles off the first-pass queue. A chapter that comes out
    unsure sends its title to the rescan queue, which one more process works on from the
    start; first-pass workers join it once every title is handed out. Each title's file is
    written when its rescans are done (or straight away if it needs none).

    Titles are handed out a few at a time, so at --limit no more are started and the ones
    already under way are finished, not thrown away."""
    import multiprocessing as mp

    ctx = mp.get_context("spawn")
    firsts, rescans, results = ctx.Queue(), ctx.Queue(), ctx.Queue()
    left = ctx.Value("i", len(jobs))  # titles not finished yet; workers stop at 0
    more = ctx.Value("b", 1)  # whether more titles may still be handed out
    roles = ["first"] * a.workers + ["rescan"]
    procs = [ctx.Process(target=_worker, args=(f"[{'r' if role == 'rescan' else i + 1}] ", role, setup, a.out, a.force, a.probe_only, firsts, rescans, results, left, more), daemon=True) for i, role in enumerate(roles)]
    pending = list(jobs)

    def feed(n):
        for _ in range(n):
            if pending:
                firsts.put(pending.pop(0))
        if not pending:
            more.value = 0

    def stop_feeding():
        # The titles never handed out don't count as left to do.
        with left.get_lock():
            left.value -= len(pending)
        pending.clear()
        more.value = 0

    feed(a.workers + 1)
    for p in procs:
        p.start()
    done = 0
    try:
        while True:
            with left.get_lock():
                if left.value <= 0:
                    break
            try:
                key, r = results.get(timeout=5)
            except queue.Empty:
                if not any(p.is_alive() for p in procs):
                    print("all workers stopped early")
                    break
                continue
            done += _report(a, key, r)
            if a.limit and done >= a.limit:
                if pending:
                    print(f"limit of {a.limit} reached: finishing the titles under way")
                stop_feeding()
            else:
                feed(1)
    finally:
        for p in procs:
            p.join(timeout=10)
            if p.is_alive():
                p.terminate()
        # Don't wait at exit for queue items nobody will read.
        for q in (firsts, rescans, results):
            q.cancel_join_thread()
    return done


def _worker(tag, role, setup, out, force, probe_only, firsts, rescans, results, left, more):
    _start_worker(*setup, tag=tag)

    def finished(key, r):
        results.put((key, r))
        with left.get_lock():
            left.value -= 1

    while True:
        with left.get_lock():
            if left.value <= 0:
                return
        if role == "first":
            try:
                key, src, treat = firsts.get(timeout=1)
            except queue.Empty:
                if not more.value:
                    role = "rescan"  # first passes all handed out: help with the rescans
                    print("first passes done; helping with rescans")
                continue
            try:
                p = _SC.first_pass(key, src, out, force, treat, probe_only)
                if isinstance(p, Pending) and p.unsure:
                    rescans.put(p)
                else:
                    finished(key, _SC.finish(p) if isinstance(p, Pending) else p)
            except Exception as e:  # noqa: BLE001 - one bad file shouldn't stop the run
                _SC.drop_claim(out, key)
                finished(key, {"error": redact(e)})
            continue
        try:
            p = rescans.get(timeout=2)
        except queue.Empty:
            continue
        try:
            _SC.rescan(p)
            finished(p.key, _SC.finish(p))
        except Exception as e:  # noqa: BLE001
            if _SC.claiming:  # the film's Pending came from a first pass that claimed it
                release_claim(out, p.key)
            finished(p.key, {"error": redact(e)})


class _Prefixed:
    """Puts a worker's tag in front of each line it prints."""

    def __init__(self, out, tag: str):
        self.out, self.tag, self.fresh = out, tag, True

    def write(self, text: str):
        for part in text.splitlines(keepends=True):
            self.out.write((self.tag if self.fresh else "") + part)
            self.fresh = part.endswith("\n")

    def flush(self):
        self.out.flush()


def _start_worker(models, plex_url, token, tmdb, cache, step, width, proof, readers, faces=None, redo=None, tag: str = ""):
    global _SC
    if tag:
        sys.stdout = _Prefixed(sys.stdout, tag)
    _SC = Scanner(models, Plex(plex_url, token), Tmdb(tmdb), cache, step, width, proof, readers, faces, redo)
    print(f"onnxruntime providers: {_SC.det.s.get_providers()} {_SC.det.s.get_provider_options().get('DmlExecutionProvider', '')}")


def _scan(key, src, out, force, treat, probe_only):
    """One title in this process; a failure is returned, not raised, so a library run goes on."""
    try:
        return _SC.scan(key, src, out, force, treat, probe_only)
    except KeyboardInterrupt:
        _SC.drop_claim(out, key)
        raise
    except Exception as e:  # noqa: BLE001
        _SC.drop_claim(out, key)
        return {"error": redact(e)}


def _report(a, key, r) -> int:
    if r and "error" in r:
        print(f"{key}: failed: {redact(r['error'])}")
        return 0
    if a.probe_only and r:
        print(json.dumps({"ratingKey": key, "title": r["title"], **r["probe"]}))
    return 1 if r else 0


if __name__ == "__main__":
    sys.exit(main())
