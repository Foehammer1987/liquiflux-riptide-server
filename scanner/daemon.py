"""Liquiflux Riptide scanner service for Unraid.

Every RIPTIDE_INTERVAL_MIN minutes: import any .xrpack dropped in /data/import, then scan
movies Plex has added that have no timeline yet, on the GPU (the round-7 riptide_scan.py,
unchanged). No ports: it talks to nothing but your Plex server (and TMDB if you give it a key).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import requests

import importer
from riptide_env import setting

APP = Path(__file__).resolve().parent
DATA = Path(setting("DATA", "/data"))
TIMELINES = DATA / "timelines"
CACHE = DATA / "cache"
FACES = CACHE / "faces"  # face sidecars (scanner rev 2), to rebuild timelines without video; in the cache mount
IMPORT = DATA / "import"
STATUS = DATA / "status" / "status.json"
STATE = DATA / "status" / "state.json"
OVERRIDES = DATA / "config" / "overrides.txt"
LINKED_TOKEN = DATA / "config" / "plex_token"
SETTINGS = DATA / "config" / "settings.json"
SETTINGS_REQUEST = IMPORT / "settings.request.json"  # written by the API (owner, LAN page)
CLIENT_ID = DATA / "config" / "client_id"
PLEX_TV = "https://plex.tv"
MODELS = Path(setting("MODELS", "/models"))

stopping = False


def log(*a) -> None:
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def env_int(name: str, default: int, lo: int, hi: int) -> int:
    """RIPTIDE_<name> (or the old XRAY_<name>) as a number from lo to hi."""
    try:
        v = int(setting(name, str(default)))
    except ValueError:
        v = default
    return max(lo, min(hi, v))


def secret(name: str, env: str) -> str:
    """Docker secrets (files) only; never baked into the image."""
    path = Path(os.environ.get(env, f"/run/secrets/{name}"))
    try:
        return path.read_text(encoding="utf-8-sig").strip()
    except OSError:
        return ""


def _mtime(path: Path) -> float | None:
    try:
        return path.stat().st_mtime
    except OSError:
        return None


def write_json(path: Path, obj) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    os.replace(tmp, path)


class Plex:
    def __init__(self, url: str, token: str):
        self.url = url.rstrip("/")
        self.http = requests.Session()
        self.http.headers.update({"X-Plex-Token": token, "Accept": "application/json"})
        self.token = token

    def get(self, path: str, **params) -> dict:
        r = self.http.get(self.url + path, params=params, timeout=30, allow_redirects=False)
        r.raise_for_status()
        return r.json()["MediaContainer"]

    def redact(self, s: str) -> str:
        return s.replace(self.token, "[token]") if self.token else s


def gpu_check() -> str:
    """Runs the detector once on the GPU, so a broken CUDA setup shows up at start, not as a
    silently slow CPU scan."""
    code = (
        "import numpy as np, onnxruntime as ort, sys\n"
        "av = ort.get_available_providers()\n"
        "if 'CUDAExecutionProvider' not in av: print('no CUDA provider: ' + ','.join(av)); sys.exit(3)\n"
        f"s = ort.InferenceSession({str(MODELS / 'det_10g.onnx')!r}, providers=['CUDAExecutionProvider'])\n"
        "i = s.get_inputs()[0]\n"
        "s.run(None, {i.name: np.zeros((1, 3, 640, 640), np.float32)})\n"
        "print('ok ' + s.get_providers()[0])\n"
    )
    try:
        p = subprocess.run([sys.executable, "-I", "-c", code], capture_output=True, text=True, timeout=180)
    except subprocess.TimeoutExpired:
        return "CPU (GPU check timed out)"
    # onnxruntime prints harmless warnings on stderr (e.g. a few shape nodes left on the CPU),
    # so judge by our own stdout line, not by whatever was printed last.
    out = (p.stdout + "\n" + p.stderr).strip().splitlines()
    ok = [l for l in p.stdout.splitlines() if l.startswith("ok ")]
    last = (p.stdout.strip().splitlines() or out or [""])[-1]
    if p.returncode == 0 and ok and ok[-1].startswith("ok CUDAExecutionProvider"):
        try:
            name = subprocess.run(["nvidia-smi", "--query-gpu=name", "--format=csv,noheader"], capture_output=True, text=True, timeout=20).stdout.strip().splitlines()[0]
        except (OSError, IndexError, subprocess.TimeoutExpired):
            name = "GPU"
        return f"CUDA ({name})"
    m = re.search(r"CUDA failure \d+: ([^;]+)", "\n".join(out))
    why = m.group(1).strip() if m else last
    return f"CPU (CUDA not working: {why[:200]})"


def model_hashes() -> dict:
    out = {}
    for n in ("det_10g.onnx", "w600k_r50.onnx"):
        h = hashlib.sha256()
        with open(MODELS / n, "rb") as f:
            for b in iter(lambda: f.read(1 << 20), b""):
                h.update(b)
        out[n] = h.hexdigest()
    return out


# Owner-tunable scan settings. The template's variables are the defaults; the status page
# (owner, LAN port) can change them, and they're kept in config/settings.json. Same limits as
# the API enforces (api/settings.go).
LIMITS = {"workers": (1, 8), "readers": (1, 8), "batch": (1, 500), "intervalMin": (5, 1440)}
HOURS_RE = re.compile(r"^$|^([01]\d|2[0-3])-([01]\d|2[0-3])$")


def clean_settings(raw: dict, base: dict) -> dict:
    out = dict(base)
    if not isinstance(raw, dict):
        return out
    if isinstance(raw.get("scanning"), bool):
        out["scanning"] = raw["scanning"]
    for k, (lo, hi) in LIMITS.items():
        v = raw.get(k)
        if isinstance(v, int) and not isinstance(v, bool) and lo <= v <= hi:
            out[k] = v
    if isinstance(raw.get("hours"), str) and HOURS_RE.match(raw["hours"]):
        out["hours"] = raw["hours"]
    return out


def in_hours(hours: str, now: time.struct_time | None = None) -> bool:
    """'' = any time; '01-07' = from 01:00 to 06:59 (wraps past midnight, e.g. '22-06')."""
    if not hours:
        return True
    a, b = (int(x) for x in hours.split("-"))
    h = (now or time.localtime()).tm_hour
    return a <= h < b if a < b else (h >= a or h < b) if a != b else True


VERSION = "0.10.2"


class Service:
    def __init__(self):
        log("Liquiflux Riptide scanner", VERSION)
        self.plex_url = os.environ.get("PLEX_URL", "").strip().rstrip("/")
        if self.plex_url and "://" not in self.plex_url:
            self.plex_url = "http://" + self.plex_url  # "192.168.1.10:32400" is what people type
        if not self.plex_url.startswith(("http://", "https://")):
            log("can't start: PLEX_URL isn't set (your Plex server, e.g. http://192.168.1.10:32400)")
            sleep(300)  # don't restart-loop so fast that the log can't be read
            sys.exit(2)
        self.token = ""
        self.linked = False
        self.plex = Plex(self.plex_url, "")
        self.tmdb = secret("tmdb_key", "TMDB_KEY_FILE")
        self.defaults = {"scanning": False, "workers": env_int("WORKERS", 1, 1, 8), "readers": env_int("READERS", 3, 1, 8),
                         "batch": env_int("BATCH", 20, 1, 500), "intervalMin": env_int("INTERVAL_MIN", 30, 5, 1440),
                         "hours": setting("HOURS") if HOURS_RE.match(setting("HOURS")) else ""}
        self.settings = dict(self.defaults)
        self.settle = env_int("SETTLE_MIN", 15, 0, 1440) * 60
        self.sections = [s.strip() for s in setting("SECTIONS", "auto").split(",") if s.strip()]
        self.maps = [m.strip() for m in setting("MAP").split(";") if "=" in m]
        self.require_gpu = setting("REQUIRE_GPU", "0").lower() in ("1", "true", "yes")
        # RIPTIDE_REDO=weak (or old): also rescan, a batch at a time, films scanned before scanner
        # rev 2 that came out thin (or all of them). Resumable: each one done is stamped rev 2.
        self.redo = setting("REDO", "").lower() if setting("REDO", "").lower() in ("weak", "old") else ""
        self.status = {"state": "starting", "version": VERSION}
        self.state = self._load_state()
        self.server_id = ""
        self.models = {}

    def _load_state(self) -> dict:
        try:
            s = json.loads(STATE.read_text(encoding="utf-8"))
            return s if isinstance(s, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self) -> None:
        self.status["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        write_json(STATUS, self.status)
        write_json(STATE, self.state)

    # ---- Plex token ----
    def _plex_tv(self, method: str, path: str, token: str = "", **kw):
        h = {"Accept": "application/json", "X-Plex-Product": "Liquiflux Riptide scanner", "X-Plex-Version": VERSION,
             "X-Plex-Client-Identifier": self.client_id, "X-Plex-Device-Name": "Liquiflux Riptide scanner"}
        if token:
            h["X-Plex-Token"] = token
        r = requests.request(method, PLEX_TV + path, headers=h, timeout=15, allow_redirects=False, **kw)
        r.raise_for_status()
        return r.json()

    def _owns_server(self, token: str) -> bool:
        """The linked account must own the Plex server at PLEX_URL, or its token is refused."""
        mid = requests.get(self.plex_url + "/identity", headers={"Accept": "application/json"}, timeout=15, allow_redirects=False).json()["MediaContainer"]["machineIdentifier"]
        for r in self._plex_tv("GET", "/api/v2/resources", token, params={"includeHttps": 1}):
            if r.get("clientIdentifier") == mid and "server" in (r.get("provides") or "") and r.get("owned"):
                return True
        return False

    def get_token(self) -> str:
        """1. a secret file (unraid-setup.sh), 2. a token linked earlier, 3. link now: show a
        plex.tv/link code in the log and status page and wait for the owner to enter it. The
        token is only ever written to files readable by this container's user, never logged."""
        token = secret("plex_token", "PLEX_TOKEN_FILE")
        if token:
            log("Plex token: secret file")
            return token
        try:
            token = LINKED_TOKEN.read_text(encoding="utf-8").strip()
        except OSError:
            token = ""
        if token:
            log("Plex token: linked through plex.tv/link (delete config/plex_token to link again)")
            self.linked = True
            return token
        try:
            self.client_id = CLIENT_ID.read_text(encoding="utf-8").strip()
        except OSError:
            self.client_id = ""
        if not re.fullmatch(r"[0-9a-f]{32}", self.client_id):
            self.client_id = os.urandom(16).hex()
            CLIENT_ID.write_text(self.client_id, encoding="utf-8")
        while not stopping:
            try:
                pin = self._plex_tv("POST", "/api/v2/pins")
                code, pid = pin["code"], pin["id"]
            except Exception as e:  # noqa: BLE001
                log("can't reach plex.tv to link:", str(e)[:200])
                sleep(60)
                continue
            msg = f"Link this scanner to Plex: go to https://plex.tv/link (signed in as the server owner) and enter {code}"
            log(msg)
            self.status.update(state="waiting for Plex link", message=msg)
            self.save()
            end = time.time() + 14 * 60  # codes expire after 15 minutes; get a fresh one before that
            while not stopping and time.time() < end:
                sleep(5)
                try:
                    tok = (self._plex_tv("GET", f"/api/v2/pins/{pid}").get("authToken") or "").strip()
                except Exception:  # noqa: BLE001
                    continue
                if not tok:
                    continue
                if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", tok):
                    log("plex.tv sent something that isn't a token; ignored")
                    break
                try:
                    owner = self._owns_server(tok)
                except Exception as e:  # noqa: BLE001
                    log("couldn't check the linked account owns this server:", str(e).replace(tok, "[token]")[:200])
                    break
                if not owner:
                    log("that Plex account doesn't own the server at PLEX_URL; link with the owner account")
                    break
                tmp = LINKED_TOKEN.with_name("plex_token.tmp")
                fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(tok)
                os.replace(tmp, LINKED_TOKEN)
                self.linked = True
                log("linked to Plex; token saved in config/plex_token (readable only by this container's user)")
                self.status.update(state="starting", message="")
                self.save()
                return tok
        sys.exit(0)

    def setup(self) -> None:
        for d in (TIMELINES, CACHE / "people", FACES, IMPORT / "done", IMPORT / "failed", IMPORT / "work", STATUS.parent, OVERRIDES.parent):
            d.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(OVERRIDES.parent, 0o700)  # config/ may hold the linked token
        except OSError:
            pass
        self.token = self.get_token()
        self.plex = Plex(self.plex_url, self.token)
        if not OVERRIDES.exists():
            shutil.copyfile(APP / "overrides.txt", OVERRIDES)
        # A pack whose import was cut short (restart) goes back in the queue.
        for p in (IMPORT / "work").glob("*.xrpack"):
            os.replace(p, IMPORT / p.name)
        self.models = model_hashes()
        self.status["gpu"] = gpu_check()
        log("GPU:", self.status["gpu"])
        if self.require_gpu and not self.status["gpu"].startswith("CUDA"):
            self.status.update(state="error", message="RIPTIDE_REQUIRE_GPU is on and CUDA isn't working")
            self.save()
            sys.exit(3)
        while not stopping:
            try:
                self.server_id = self.plex.get("/identity")["machineIdentifier"]
                break
            except Exception as e:  # noqa: BLE001
                log("waiting for Plex:", self.plex.redact(str(e))[:200])
                self.status.update(state="waiting for Plex")
                self.save()
                sleep(30)
        log("Plex server", self.server_id)

    def movie_sections(self) -> list[str]:
        if self.sections != ["auto"]:
            return self.sections
        return [d["key"] for d in self.plex.get("/library/sections").get("Directory", []) if d.get("type") == "movie"]

    def library(self) -> dict[str, dict]:
        out = {}
        for s in self.movie_sections():
            for m in self.plex.get(f"/library/sections/{s}/all", type=1, sort="addedAt:desc").get("Metadata", []):
                if str(m.get("ratingKey", "")).isdigit():
                    out[str(m["ratingKey"])] = {"guid": m.get("guid"), "addedAt": m.get("addedAt", 0)}
        return out

    # ---- settings ----
    def load_settings(self) -> None:
        try:
            raw = json.loads(SETTINGS.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            # First start: wait for the owner (pack upload or "Start scanning"), unless this
            # server already has timelines (an upgrade), which means scanning was going on.
            raw = {"scanning": any(TIMELINES.glob("*.json"))}
        self.settings = clean_settings(raw, self.defaults)
        write_json(SETTINGS, self.settings)
        self.publish_settings()

    def publish_settings(self) -> None:
        self.status["settings"] = self.settings
        self.status["limits"] = {k: list(v) for k, v in LIMITS.items()}

    def apply_request(self) -> bool:
        """A settings change from the status page, dropped in import/ by the API. Returns True
        if scanning was just switched on (so the wait ends now)."""
        try:
            if not SETTINGS_REQUEST.is_file() or SETTINGS_REQUEST.is_symlink() or SETTINGS_REQUEST.stat().st_size > 4096:
                SETTINGS_REQUEST.unlink(missing_ok=True)
                return False
            raw = json.loads(SETTINGS_REQUEST.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            SETTINGS_REQUEST.unlink(missing_ok=True)
            return False
        SETTINGS_REQUEST.unlink(missing_ok=True)
        was = self.settings["scanning"]
        self.settings = clean_settings(raw, self.settings)
        write_json(SETTINGS, self.settings)
        self.publish_settings()
        log("settings:", json.dumps(self.settings, sort_keys=True))
        if not self.settings["scanning"]:
            self.status.update(state="paused" if was else "waiting for you", message="")
        self.save()
        return self.settings["scanning"] and not was

    def start_scanning(self, why: str) -> None:
        if not self.settings["scanning"]:
            self.settings["scanning"] = True
            write_json(SETTINGS, self.settings)
            self.publish_settings()
            log("scanning switched on:", why)

    # ---- packs ----
    def imports(self, lib: dict[str, dict]) -> None:
        now = time.time()
        for p in sorted(IMPORT.glob("*.xrpack")):
            try:
                st = p.lstat()
            except OSError:
                continue
            if not p.is_file() or p.is_symlink():
                continue
            # Dropped over SMB: wait until it's stopped growing.
            if not p.name.startswith("upload-") and now - st.st_mtime < 30:
                continue
            work = IMPORT / "work" / p.name
            os.replace(p, work)
            self.status.update(state="importing", message=f"importing {p.name}")
            self.save()
            log("importing", p.name)
            res = importer.import_pack(work, server_id=self.server_id, timelines=TIMELINES, cache=CACHE, overrides=OVERRIDES, model_sha=self.models, guids={k: v["guid"] for k, v in lib.items()}, replace_all=".replace." in p.name)
            out = IMPORT / ("done" if res.ok else "failed") / (p.name[: -len(".xrpack")] + ".result.json")
            write_json(out, res.__dict__)
            work.unlink(missing_ok=True)
            if res.ok:
                self.start_scanning("a pack was imported")
            log("import", "ok" if res.ok else "FAILED", p.name, res.error or f"{res.timelines_new} new, {res.timelines_replaced} replaced, {res.timelines_kept} kept")
        self.status["message"] = ""

    # ---- scanning ----
    def due(self, lib: dict[str, dict]) -> list[str]:
        now = time.time()
        fails = self.state.setdefault("fails", {})
        todo, retry = [], []
        for k, m in lib.items():
            f = fails.get(k)
            if f and now < f.get("next", 0):
                continue
            if not (TIMELINES / f"{k}.json").exists():
                if now - (m.get("addedAt") or 0) >= self.settle:
                    todo.append(k)
        # RIPTIDE_REDO: older scans to do again, after the new films.
        if self.redo and len(todo) < self.settings["batch"]:
            from riptide_scan import needs_redo  # only here: it loads the video and ONNX libraries

            for k in lib:
                f = fails.get(k)
                if f and now < f.get("next", 0):
                    continue
                try:
                    if needs_redo(json.loads((TIMELINES / f"{k}.json").read_text(encoding="utf-8")), self.redo):
                        todo.append(k)
                except (OSError, ValueError):
                    pass
                if len(todo) >= self.settings["batch"]:
                    break
        # Once a day, titles skipped as "nomatch"/"nophotos"/"nocast" get looked at again (the
        # scanner rescans one only if Plex's cast for it changed, e.g. after fixing its match).
        if now - self.state.get("lastRetry", 0) > 86400:
            self.state["lastRetry"] = now
            for f in TIMELINES.glob("*.json"):
                try:
                    if json.loads(f.read_text(encoding="utf-8")).get("skipped") in ("nomatch", "nophotos", "nocast"):
                        retry.append(f.stem)
                except (OSError, ValueError):
                    pass
        return todo[: self.settings["batch"]] + [k for k in retry if k in lib][:200]

    def scan(self, keys: list[str], lib: dict[str, dict]) -> None:
        """Scan in small chunks and import any waiting pack between them, so a pack uploaded
        while a batch runs (always the case on a first start with no timelines) is imported
        within a few minutes instead of after the whole batch, and its films aren't rescanned."""
        had = {k: (TIMELINES / f"{k}.json").exists() for k in keys}
        step = max(2, self.settings["workers"] * 2)
        i = 0
        while i < len(keys) and not stopping:
            self.apply_request()
            if not self.settings["scanning"] or not in_hours(self.settings["hours"]):
                break
            if any(IMPORT.glob("*.xrpack")):
                self.imports(lib)
                keys = keys[:i] + [k for k in keys[i:] if had[k] or not (TIMELINES / f"{k}.json").exists()]
            chunk, left = keys[i : i + step], len(keys) - i
            i += step
            if chunk:
                self._scan(chunk, left)

    def _scan(self, keys: list[str], queue: int) -> None:
        if not keys:
            return
        cmd = [sys.executable, "-I", str(APP / "riptide_scan.py"), "--plex", self.plex_url, "--out", str(TIMELINES), "--cache", str(CACHE), "--models", str(MODELS), "--overrides", str(OVERRIDES), "--faces", str(FACES), "--workers", str(self.settings["workers"]), "--readers", str(self.settings["readers"])]
        if self.redo:
            cmd += ["--redo", self.redo]
        for m in self.maps:
            cmd += ["--map", m]
        for k in keys:
            cmd += ["--item", k]
        env = {"PATH": os.environ.get("PATH", ""), "HOME": "/tmp", "LD_LIBRARY_PATH": os.environ.get("LD_LIBRARY_PATH", ""), "PLEX_TOKEN": self.token, "PYTHONUNBUFFERED": "1", "ORT_DISABLE_TELEMETRY": "1", "OMP_NUM_THREADS": os.environ.get("OMP_NUM_THREADS", "4")}
        for k in ("NVIDIA_VISIBLE_DEVICES", "CUDA_VISIBLE_DEVICES"):
            if k in os.environ:
                env[k] = os.environ[k]
        if self.tmdb:
            env["TMDB_API_KEY"] = self.tmdb
        self.status.update(state="scanning", queue=queue)
        self.save()
        log(f"scanning {len(keys)} title(s), {queue} left in this round")
        before = {k: (TIMELINES / f"{k}.json").exists() for k in keys}
        stamp = {k: _mtime(TIMELINES / f"{k}.json") for k in keys}
        p = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, preexec_fn=lambda: os.nice(10))
        assert p.stdout
        for line in p.stdout:
            print(self.plex.redact(line.rstrip())[:2000], flush=True)
            if stopping:
                p.terminate()
        p.wait()
        now = time.time()
        fails = self.state.setdefault("fails", {})
        for k in keys:
            # A rescan (RIPTIDE_REDO) only counts as done once it wrote the file anew.
            if (TIMELINES / f"{k}.json").exists() and (not before[k] or not self.redo or _mtime(TIMELINES / f"{k}.json") != stamp[k]):
                fails.pop(k, None)
                if not before[k]:
                    self.status["lastScanned"] = time.strftime("%Y-%m-%d %H:%M", time.localtime())
            else:
                n = fails.get(k, {}).get("n", 0) + 1
                fails[k] = {"n": n, "next": now + min(3600 * 2 ** (n - 1), 86400)}

    def run(self) -> None:
        self.setup()
        self.load_settings()
        while not stopping:
            try:
                self.apply_request()
                lib = self.library()
                self.imports(lib)
                waiting = len([k for k in lib if not (TIMELINES / f"{k}.json").exists()])
                if not self.settings["scanning"]:
                    self.status.update(state="waiting for you", queue=waiting, movies=len(lib),
                                       message="Upload a pack or press Start scanning on this page to begin.")
                elif not in_hours(self.settings["hours"]):
                    self.status.update(state="outside scan hours", queue=waiting, movies=len(lib), message=f"Scans run between {self.settings['hours'].replace('-', ':00 and ')}:00.")
                else:
                    keys = self.due(lib)
                    self.status["lastRun"] = time.strftime("%Y-%m-%d %H:%M", time.localtime())
                    self.scan(keys, lib)
                    waiting = len([k for k in lib if not (TIMELINES / f"{k}.json").exists()])
                    state = "idle" if self.settings["scanning"] else "paused"
                    self.status.update(state=state, queue=waiting, movies=len(lib), message="")
            except Exception as e:  # noqa: BLE001 - keep the service alive; say what happened
                if self.linked and isinstance(e, requests.HTTPError) and e.response is not None and e.response.status_code == 401:
                    log("Plex no longer accepts the linked token (device removed in Plex?); linking again")
                    LINKED_TOKEN.unlink(missing_ok=True)
                    sys.exit(1)  # the container restarts and shows a new plex.tv/link code
                msg = self.plex.redact(f"{type(e).__name__}: {e}")[:300]
                log("cycle failed:", msg)
                self.status.update(state="error", message=msg)
            self.save()
            # Packs and settings changes are picked up within a minute; scans run every interval
            # (or right away when scanning is switched on).
            end = time.time() + self.settings["intervalMin"] * 60
            while not stopping and time.time() < end:
                sleep(30)
                if self.apply_request():
                    break
                if any(IMPORT.glob("*.xrpack")):
                    was = self.settings["scanning"]
                    try:
                        self.imports(self.library())
                    except Exception as e:  # noqa: BLE001
                        log("import failed:", self.plex.redact(str(e))[:300])
                    self.save()
                    if self.settings["scanning"] and not was:
                        break


def sleep(sec: float) -> None:
    end = time.time() + sec
    while not stopping and time.time() < end:
        time.sleep(min(1, end - time.time()))


def _stop(*_):
    global stopping
    stopping = True


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    os.umask(0o027)
    Service().run()
