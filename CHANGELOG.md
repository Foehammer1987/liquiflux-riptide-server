# Changelog

## 0.10.4

Sign-in hardening from the first security review. Liquiflux and the web page sign in as before.

- **Pin your Plex server.** Without `PLEX_SERVER_ID`, the server id is taken from whatever
  answers at `PLEX_URL` at start, which then decides who counts as the owner. The API now warns
  about that at every start and prints the id to copy into `PLEX_SERVER_ID`. Until it's set,
  owner features (status page, pack upload, scan settings) are refused; sign-in and timelines
  work as before. A later release will require it.
- **Shared users' server tokens** (checked with your Plex server at `PLEX_URL`, usually over
  plain HTTP) are accepted by default only when `PLEX_SERVER_ID` is set, and not when
  `PLEX_URL` names a different server (a guard against a wrong `PLEX_URL`; against someone on
  the network path, use an https `PLEX_URL` or `RIPTIDE_PMS_FALLBACK=0`).
  `RIPTIDE_PMS_FALLBACK=1` keeps the old behaviour without the pin. Current Liquiflux signs in
  with the plex.tv account token and isn't affected; an old Liquiflux or a pasted server token is.
- **Web sign-in PINs are single-use.** The server remembers the PINs it hands out; a copy of
  the PIN cookie can't sign in again after the PIN was used or expired. PIN polls are limited
  per PIN as well as per address.
- **Sign-out from another site is refused** (403) and clears no cookies; before, a cross-site
  form could sign a browser out.
- Version 0.10.4 (API and scanner).

## 0.10.3

Security update: no changes to how the API or the scanner behave.

- **Go 1.27.4** for the API (was 1.27.3), which fixes CVE-2026-97054 (medium) in `net/http`'s
  `MaxBytesReader`. It didn't look reachable from the API's routes, but the fix is cheap.
- Fresh base images: `golang:1.27.4-trixie`, `distroless/static-debian13:nonroot` and
  `python:3.13-slim-trixie` pinned to their 2026-12-01 digests (Debian security fixes).
- Version 0.10.3 (API and scanner).

## 0.10.2

One film can no longer hold the scanner for an hour.

- **Films that can't seek.** Some files have no keyframe index (seen on a 720p WebDL .mp4):
  every seek lands on the first frame, so the animation check, which looks at 40 frames spread
  over the film, decoded from the start for each one. On Comedy Central Roast of Charlie Sheen
  it took 77 minutes before an 8-minute scan. When a seek lands more than a minute before its
  time, the scanner now reads straight on from there instead: 3 minutes for that film, with the
  same result. Films that seek normally are unchanged.
- **A time limit on the animation check:** 4 minutes (`RIPTIDE_PROBE_SECONDS`; it normally
  takes 10-30 s). Past it, the check judges from the frames it has, and with fewer than 10 the
  film is scanned as live action, the usual case. The log says when it stopped early.
- Version 0.10.2 (API and scanner).

## 0.10.1

Scanner rev 2: denser, cleaner timelines. Served timelines keep the same format, so every
Liquiflux (including Samsung 1.0.16 and Roku) reads them as before.

- **The frame at each sample time.** The scanner decoded keyframes only, so films whose
  keyframes are 5-10 s apart were looked at every 5-10 s instead of every 2.5 s (half the library
  read under 50% of its planned frames). It now decodes the reference frames and takes the one at
  each sample time (`RIPTIDE_DECODE=ref`; `all` decodes every frame, `key` is the old behaviour).
- `RIPTIDE_HWDEC=cuda` decodes the video on the NVIDIA card: decoding every reference frame
  of a 4K HEVC film on the CPU is slow.
- **Several photos per actor with a TMDB key.** Found through the film's own TMDB credits (no
  mix-ups between actors with the same name), up to 8 per actor, group shots left out, photos that
  disagree with the rest dropped, and their average used as one more reference. A TMDB set that
  doesn't look like Plex's photo is ignored. v4 read access tokens work too (sent as a header).
  Without a key the log now says so: matching then uses Plex's one photo per actor.
- **Face sidecars.** Every face a scan sees (time, actor, similarity, next-best, size, detector
  score, signature) is kept in `cache/faces/<ratingKey>.npz`, so `riptide_scan.py --rebuild`
  can redo the spans and matching later without the video.
- **More looks in fast-cut films.** Every shot of 1-4 s gets at least 2 looks and longer
  shots 3 (`RIPTIDE_SHOT_LOOKS`, default 2; 0 = the 2.5 s grid only), picked from frames the
  scanner decodes anyway. On two fast-cut 4K action films the leads were named 10-15% longer
  for about 1% more scan time; slow-cut films barely change.
- **Span rules tuned on six test films:** spans are written from 0.45 (the level Liquiflux
  names from; was 0.55), hits up to 10 s apart join (was 2.5 samples), and side-on faces no
  longer count for less (the pose estimate read faces in helmets as side-on). Someone is named
  10-17 points more of the runtime; in 48 hand-checked frames of The Martian, one more frame
  was wrongly tagged. Names linger a little over cutaways and reverse shots in dialogue.
- **Weaker faces kept for later.** The detector now keeps faces down to a score of 0.3
  (helmets, profiles, blur, dark scenes) in the face sidecar, with their signature and
  landmarks. Only faces from 0.5 are named, as before, so timelines are unchanged;
  `--rebuild --det-use 0.4` (say) can try naming the weaker ones without the video.
- **Recognition model setting** (`RIPTIDE_REC_MODEL`, default `w600k_r50.onnx`), stamped in
  timelines and sidecars. Tested against InsightFace's larger ResNet-100 (`glintr100.onnx`) on six
  films: within -1% to +5% of the default, about 4% slower, so the default stays.
- **More rebuild options:** `--group` names faces by their face track (same spot, same shot) and
  their closest sure faces in the film, one face per actor per frame; `--boot-n` sets how many of
  the film's own surest faces join each actor's references. On the test films these add 0.1-2
  points; they're there to tune from the sidecars, not on by default.
- **`--claim`**: several scanners (other cards, other PCs) share one output folder and take
  films one at a time (claim files in `<out>/.claims`, created exclusively, so none is scanned
  twice; a claim older than 3 hours with no timeline, from a machine that died, is taken over).
- **`--share I/N`** splits one library between N scanners (another graphics card, another PC)
  writing to one output folder: each title always lands in the same share, so none is done twice.
- **Shot cuts** are found while the first pass decodes (from each decoded picture's luma, at
  almost no cost) and kept in the face sidecar. `--rebuild` can try other span rules without
  the video: `--span-join SECONDS`, `--span-keep CONF`, `--pose-penalty` (rev 1's head-angle penalty) and `--cut-stop` (spans never bridge a cut). 
- **Rescanning older scans:** `RIPTIDE_REDO=weak` rescans, a batch at a time after new films,
  films scanned before rev 2 that read under 70% of their frames; `RIPTIDE_REDO=old` all of
  them. Resumable: each film done is stamped `"rev": 2`.
- Titles Plex has no cast for (home videos, game clips) get a `"skipped": "nocast"` timeline
  instead of failing every run and sitting in the retry list for ever. They're looked at again
  once a day, and scanned if Plex gets a cast for them.
- Pack import: a timeline rebuilt from its sidecar (`"rebuilt"` later than the server's copy)
  replaces it.

## 0.10.0

X-Ray is now **Riptide** (Liquiflux Riptide). Installs from before the rename keep working; see
[Upgrading from X-Ray](README.md#upgrading-from-x-ray).

- Images `ghcr.io/foehammer1987/liquiflux-riptide-api` and `liquiflux-riptide-scanner`; Unraid
  templates `unraid/liquiflux-riptide-api.xml` and `unraid/liquiflux-riptide-scanner.xml`;
  Compose project `liquiflux-riptide` with services `riptide-api` and `riptide-scanner`; default
  appdata `/mnt/user/appdata/liquiflux-riptide`.
- Settings are `RIPTIDE_*`. The old `XRAY_*` names are still read when the new one is unset, with
  a one-line notice in the log.
- `unraid-setup.sh` keeps using an existing `liquiflux-xray` folder when the new one isn't there.
- Web page cookies are `riptide_session` / `riptide_pin`; the old `xray_*` cookies are still
  accepted, and signing out clears both.
- The scanner is `scanner/riptide_scan.py` (was `xray_scan.py`).
- Plex sees the API and scanner as "Liquiflux Riptide" and "Liquiflux Riptide scanner" (same
  client identifiers as before, so no new devices on plex.tv).
- Unchanged on purpose, for compatibility: session tokens (`xr1.`), the API routes, `.xrpack`
  packs and their `liquiflux-xray-pack` format (`liquiflux-riptide-pack` is accepted too), and
  the `liquiflux-xray 1` scanner id in timelines.
