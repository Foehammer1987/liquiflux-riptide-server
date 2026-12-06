# Liquiflux Riptide server

Riptide was called X-Ray until 0.10.0. Existing installs keep working; see
[Upgrading from X-Ray](#upgrading-from-x-ray).

Shares Riptide timelines ("who's on screen right now") with the
Liquiflux Plex client, at home and through your Cloudflare Tunnel, to anyone who signs in
with a Plex account that can use your Plex server. It also scans movies Plex adds, on your
NVIDIA GPU, and imports packs made with [Riptide Desktop](https://github.com/Foehammer1987/Liquiflux-riptide-ML-PC). Built for Unraid; runs on any Docker
host.

> **Got a big library? Scan it on your PC first.** The server's scanner is made to keep up
> with the movies you add. A first scan of a whole library on a typical server GPU (or on
> the CPU) can take days to weeks; a recent gaming PC is many times faster. The recommended way to bulk
> process a library, unless your server has a powerful GPU, is
> **[Riptide Desktop](https://github.com/Foehammer1987/Liquiflux-riptide-ML-PC)**: a Windows app that scans your Plex
> movies on any NVIDIA, AMD or Intel graphics card and sends the results here as a pack.
> This server waits for you on first start (step 5 below), so import the pack before it
> starts scanning; from then on it only scans what's new.

<p align="center">
  <img src="images/architecture.svg" alt="Liquiflux reaches the public port 8090 through Cloudflare and cloudflared when away from home, and the LAN port 8089 at home. riptide-api reads timelines read-only; riptide-scanner, with the GPU and Plex token but no ports, writes them." width="100%">
</p>

- **Sign-in is Plex.** Liquiflux already holds your Plex sign-in, so it just works: it swaps
  it for a Riptide session (2 hours, renewed by itself) and never sends it anywhere else. The
  web page at the server's address has a "Sign in with Plex" button (the same flow Seerr
  uses), mainly so the owner can see the scanner's status and upload packs.
- **Who gets in:** you, and everyone your Plex server is shared with right now, checked live
  with plex.tv at every sign-in. Nothing to maintain. (You can narrow it with
  `RIPTIDE_ALLOWED_USERS` or `RIPTIDE_OWNER_ONLY=1`, but the default needs neither.)
- **Why two containers?** On purpose, for security. The API is the only part the internet
  can reach, and it holds nothing worth stealing: no Plex token, no GPU, timelines
  read-only, a tiny image with no shell. The scanner holds your Plex owner token (full
  control of your Plex account) and a large Python/CUDA stack, but has no ports at all. If
  they were one container, a bug in the web-facing code would be one step from your Plex
  token; split, someone who breaks in through the tunnel gets read-only cast timelines.
- **Two ports.** 8090 is the public port: sign-in and timelines only. 8089 is the LAN port:
  it also has the owner's status page and pack upload, only answers private addresses, and
  refuses anything that came through Cloudflare. Point the tunnel at **8090**.

What the two containers can and can't do is in [SECURITY.md](SECURITY.md).

## Images

Built from this repository by GitHub Actions ([images.yml](.github/workflows/images.yml)):

- `ghcr.io/foehammer1987/liquiflux-riptide-api` (static Go binary on distroless, ~10 MB)
- `ghcr.io/foehammer1987/liquiflux-riptide-scanner` (Python + CUDA 12 + face models, ~3 GB)

Tags: `latest`, the release in [VERSION](VERSION) (e.g. `0.10.0`), and `sha-<commit>`.

On a self-hosted Forgejo, [.forgejo/workflows/ci.yml](.forgejo/workflows/ci.yml) runs the API
and importer tests and builds both images on every pull request and push to `main`, without
pushing them anywhere. The builds go to a CI-only rootless BuildKit (`ci-buildkit` on the Docker
network `ci-net`), so CI jobs never get the host's Docker.

## Needs

- Unraid 6.12 or 7.x (or any Linux Docker host).
- For GPU scanning: the **Nvidia Driver** plugin (driver 525 or newer). GTX 10-series
  (Pascal) and newer work. Without a GPU the scanner still runs, slowly, on the CPU.
- Optional: Cloudflare Tunnel already running (for example the official
  `cloudflare/cloudflared` container). Without it, Riptide works at home only.

## Install on Unraid (templates)

1. Nothing to prepare: Unraid creates the appdata folders, and the scanner signs in to Plex
   itself (step 3).

2. **Add the templates.** Download them to Unraid's template folder (not `templates-user`,
   where Unraid keeps your saved settings: a copy there makes *Edit* open blank fields):

   ```bash
   mkdir -p /boot/config/plugins/dockerMan/templates/liquiflux-riptide
   cd /boot/config/plugins/dockerMan/templates/liquiflux-riptide
   for t in api scanner; do
     curl -fsSLo liquiflux-riptide-$t.xml https://raw.githubusercontent.com/Foehammer1987/liquiflux-riptide-server/main/unraid/liquiflux-riptide-$t.xml
   done
   ```

   Then Docker tab > Add Container > Template: pick each one (under the default templates).
   When you Apply, Unraid saves your values in `templates-user/my-<name>.xml`, and *Edit*
   opens those. Downloading the templates again later only adds new fields; it never
   touches your settings.

3. **liquiflux-riptide-scanner:** set *Plex URL* (e.g. `192.168.1.10:32400`; `http://` is optional), *Movies*
   (your movies share; *Movies 2* and *Movies 3* for more folders) and *Path map* (`<the path Plex uses>=/media/movies`; check a movie in
   Plex: Get Info > View XML > `Part file="..."`). Apply. The first pull is about 3 GB.
   **Link it to Plex:** open the scanner's log (Docker tab > its icon > Logs). It shows
   `go to https://plex.tv/link ... and enter ABCD`. Open plex.tv/link signed in as the
   **owner** of the Plex server and enter the code. The scanner checks the account owns this
   server, then saves its token in `appdata/liquiflux-riptide/config/plex_token`, readable only
   by the scanner's user. The token never goes into the template, the container's settings,
   or the log. (To link again later, delete that file and restart the scanner.)
   Its log then says `GPU: CUDA (<your GPU>)`. If it says `CPU`, see Troubleshooting.
   No NVIDIA GPU: remove `--runtime=nvidia` from Extra Parameters.

4. **liquiflux-riptide-api:** set *Plex URL* and *Plex server id* (open
   `http://<plex-ip>:32400/identity` in a browser and copy `machineIdentifier`). Leave *Allowed
   users* empty. Apply.

5. Open `http://<unraid-ip>:8089` (also the scanner's WebUI link) and sign in with Plex as
   the owner. The scanner is **waiting for you**: it scans nothing until you either upload a
   pack (*Import a pack*; the films the pack doesn't cover are then scanned) or press
   *Start scanning*. For a big library, make that pack with [Riptide Desktop](https://github.com/Foehammer1987/Liquiflux-riptide-ML-PC) on
   your PC first (see the note at the top); it can also *Send* it straight to this address. *Scan settings* there set films at once, decode threads, films per round,
   how often to look for new films, and the hours scans may run; *Pause scanning* stops after
   the films in progress.

6. In Liquiflux: Settings > Servers > Riptide Server (called X-Ray Server in older Liquiflux
   versions) = `http://<unraid-ip>:8089` and Save. It should say "Saved, signed in to Riptide"
   (or "... to X-Ray" in older versions).

Both templates already run the containers as `99:100` with a read-only root filesystem, all
capabilities dropped, `no-new-privileges`, and pid/memory/CPU limits (Extra Parameters). Keep
those. The scanner's memory and CPU limits (`--memory=8g --cpus=8`) can be changed there.

**Separate networks (recommended).** Compose puts each container on its own network. With the
templates, do the same once in the terminal, then pick the network in each template's
*Network Type* (Unraid lists custom networks there):

```bash
docker network create liquiflux-riptide-api
docker network create liquiflux-riptide-scanner
```

**Optional: a secret file instead of plex.tv/link.** For a token kept in a folder only root
can open, with tighter folder permissions than Unraid's default, run the setup script
before adding the scanner, then set the scanner's *Plex token file* (advanced view) to
`/mnt/user/appdata/liquiflux-riptide/secrets/plex_token`:

```bash
curl -fsSLo /tmp/riptide-setup.sh https://raw.githubusercontent.com/Foehammer1987/liquiflux-riptide-server/main/unraid-setup.sh
less /tmp/riptide-setup.sh                      # read it first
bash /tmp/riptide-setup.sh /mnt/user/appdata/liquiflux-riptide
```

**Updating or reinstalling.** Unraid only pulls an image it doesn't have yet, so removing
and re-adding a container keeps the old image. To get a new release: Docker tab > click the
container's icon > *Force update* (or `docker pull ghcr.io/foehammer1987/liquiflux-riptide-scanner:latest`
and the same for `-api`). The scanner's first log lines name its version.

## Install with Docker Compose

```bash
git clone https://github.com/Foehammer1987/liquiflux-riptide-server
cd liquiflux-riptide-server
cp .env.example .env
nano .env                      # PLEX_URL, PLEX_SERVER_ID, RIPTIDE_APPDATA, MOVIES_PATH and RIPTIDE_MAP at least
bash unraid-setup.sh           # makes the folders, asks for the Plex token (hidden)
docker compose up -d           # pulls the images; add --build to build them here instead
docker compose logs -f riptide-scanner
```

Unraid's Compose Manager plugin works too: point a stack at the cloned folder.

## Upgrading from X-Ray

0.10.0 renames X-Ray to Riptide. Nothing has to change for an install that's already running:

- **Settings.** Every `RIPTIDE_*` setting is also read under its old `XRAY_*` name when the new one
  isn't set (the new name wins if both are), so an existing `.env` or template keeps working. The
  logs say once per setting when an old name is used; rename them when convenient.
- **Data.** Keep your existing appdata folder (`/mnt/user/appdata/liquiflux-xray`); there's no need
  to copy or move anything. With the templates, point the *Timelines*, *Status*, *Import*, *Cache*
  and *Config* paths at the old folder (the new templates default to
  `/mnt/user/appdata/liquiflux-riptide`). With Compose, an `.env` with `XRAY_APPDATA` still works.
  `unraid-setup.sh` uses the old folder by itself when the new one doesn't exist yet.
- **Images and containers.** The images are now `ghcr.io/foehammer1987/liquiflux-riptide-api` and
  `-scanner`, and the containers `liquiflux-riptide-api` / `liquiflux-riptide-scanner`. The old
  `liquiflux-xray-*` images get no new releases. On Unraid, edit each container and change its
  *Repository* (and its name if you like), or install the new templates and stop the old
  containers. With Compose the project is now `liquiflux-riptide`: run
  `docker compose -p liquiflux-xray down` once before `docker compose up -d`, so the old
  containers free their ports.
- **Sign-ins.** Liquiflux sessions keep working (the session tokens are unchanged), and a browser
  signed in to the web page stays signed in (the old cookie names are still read).
- **Timelines and packs.** Unchanged: timelines still say `"scanner": "liquiflux-xray 1"` and
  packs are still `.xrpack` files with the `liquiflux-xray-pack` format, so packs and timelines
  move between old and new versions both ways. Plex keeps seeing the same device (its client
  identifier is unchanged); only its product name now reads "Liquiflux Riptide".

## Timelines you already have

Packs from Riptide Desktop do this through the upload on the web page. To copy files by hand:
put timeline `*.json` files in `appdata/liquiflux-riptide/timelines`, an `overrides.txt` in
`appdata/liquiflux-riptide/config/`, and a scanner `cache/people` folder in
`appdata/liquiflux-riptide/cache/people` (saves re-reading actors' photos). Then:
`chown -R 99:100 /mnt/user/appdata/liquiflux-riptide/{timelines,config,cache}`.

## Cloudflare Tunnel

In the Cloudflare dashboard: Zero Trust > Networks > Tunnels > your tunnel > Public
hostnames > Add:

- Subdomain: `riptide` (any), your domain
- Service: **HTTP**, URL: **`<unraid-ip>:8090`**

If your `cloudflared` container is on its own Docker network, connect it to the API's network
and use `liquiflux-riptide-api:8090`, e.g. `docker network connect liquiflux-riptide-api cloudflared`
(Compose names that network `liquiflux-riptide_riptide-api`).

Then on devices away from home, Riptide Server = `https://riptide.yourdomain`. Liquiflux only sends
a Plex sign-in over https (or plain http on your own network), so an `http://` address
outside your network gets nothing.

Recommended on the Cloudflare side (all free):
- SSL/TLS > Edge Certificates: Always Use HTTPS on, Minimum TLS 1.2.
- Security > WAF > Rate limiting rules: one rule, URI path starts with `/api/v1/auth/`,
  20 requests per 10 seconds per IP, block for 10 seconds. (The server limits sign-ins
  itself too; this stops floods before they reach your house.)
- Don't put Cloudflare Access in front of this hostname: Liquiflux can't do its login page.
  Plex sign-in is the gate.
- Set `RIPTIDE_TRUSTED_PROXIES` on the API to your cloudflared container's address.

## Settings

Template fields and `.env` (Compose) use the same names.

| Setting | Default | What |
|---|---|---|
| `PLEX_URL` | (required) | Your Plex server on the LAN, e.g. `http://192.168.1.10:32400` |
| `PLEX_SERVER_ID` | (required) | Your Plex server's `machineIdentifier`: it decides whose server this is (its owner is the owner here). Open `<Plex address>/identity` in a browser, or copy it from a Plex Web address (after `/media/`). If it's missing, the API's error names the id `PLEX_URL` reports |
| `RIPTIDE_PMS_FALLBACK` | `1` | Accept shared users' server tokens by asking your Plex server at `PLEX_URL` (old Liquiflux, pasted tokens). That check believes what answers there, over plain HTTP unless `PLEX_URL` is https. `0` = off |
| `RIPTIDE_APPDATA` | (Compose, required) | Folder for timelines, cache, status, packs and the token secret |
| `MOVIES_PATH`, `RIPTIDE_MAP` | `/mnt/user/movies`, `/movies=/media/movies` | Read films from disk. `RIPTIDE_MAP` is `<Plex's path>=<container path>`, one per movies folder, joined with `;` (e.g. `/movies=/media/movies;/movies4k=/media/movies2`). Films outside every mapped folder are read through Plex (slower, shows as a Plex stream) |
| `RIPTIDE_ALLOWED_USERS` | everyone with access | Leave empty. Or a comma list of Plex usernames or account ids |
| `RIPTIDE_OWNER_ONLY` | `0` | `1` = only the Plex server's owner |
| `RIPTIDE_SESSION_HOURS` | `2` | How long a sign-in lasts (1-168). Removing someone's Plex access cuts them off within this time |
| `RIPTIDE_LAN_PORT`, `RIPTIDE_PUBLIC_PORT` | `8089`, `8090` | Host ports |
| `RIPTIDE_TRUSTED_PROXIES` | private ranges | Who may say which address a visitor came from (`Cf-Connecting-Ip`). Set it to cloudflared's address to be strict |
| `RIPTIDE_LAN_CIDRS` | private ranges + 100.64/10 | Who the LAN port answers |
| `RIPTIDE_SECTIONS` | `auto` | Movie libraries to scan: `auto` = all, or Plex section ids |
| `RIPTIDE_INTERVAL_MIN`, `RIPTIDE_BATCH` | `30`, `20` | How often to look for new movies, and how many per round (starting values; the status page's Scan settings override them, as for the next three rows) |
| `RIPTIDE_HOURS` | empty | Only scan between these hours, e.g. `01-07`; empty = any time |
| `RIPTIDE_WORKERS`, `RIPTIDE_READERS` | `1`, `3` | Scanner parallelism (1-2 workers suit a GPU shared with Plex) |
| `RIPTIDE_CPUS`, `RIPTIDE_MEMORY` | `8`, `8g` | Container limits for the scanner (templates: Extra Parameters) |
| `RIPTIDE_REQUIRE_GPU` | `0` | `1` = stop with an error instead of falling back to the CPU |
| `NVIDIA_VISIBLE_DEVICES` | `all` | A GPU UUID (`nvidia-smi -L`) to pin one GPU |
| `RIPTIDE_REDO` | empty | `weak` = after new films, rescan films scanned before scanner rev 2 (0.10.1) that read under 70% of their frames; `old` = all of them. Resumable |
| `RIPTIDE_HWDEC` | `none` here | `cuda` = decode the video on the NVIDIA card (much faster for 4K HEVC; formats it can't decode fall back to the CPU) |
| `RIPTIDE_SHOT_LOOKS` | `2` | Fewest looks a shot of 1-4 s gets (3 from 4 s), from frames decoded anyway: more looks in fast-cut films for about 1% more time. `0` = the 2.5 s grid only |
| `RIPTIDE_PROBE_SECONDS` | `240` | Time limit for the animation check (normally 10-30 s). Past it, the check judges from the frames it has; with under 10 the film is scanned as live action |
| `RIPTIDE_REC_MODEL` | `w600k_r50.onnx` | Face recognition model file in the models folder. Timelines and sidecars record which; changing it means a rescan |
| `RIPTIDE_DECODE` | `ref` | Which frames are decoded: `ref` (the frame at each sample time, skipping only throwaway B-frames), `all`, or `key` (keyframes only, the pre-0.10.1 behaviour: cheaper, but thin where keyframes are far apart) |
| TMDB key | none | **Recommended.** A file holding a TMDB API key (v3) or read access token (v4), mounted read-only at `/run/secrets/tmdb_key` (or set `TMDB_KEY_FILE` to its path). Gives up to 8 photos per actor instead of Plex's one: noticeably better matches. Unraid: Add another Path, container path `/run/secrets/tmdb_key`, host path e.g. `/mnt/user/appdata/liquiflux-riptide/secrets/tmdb_key`, read only. Free key at themoviedb.org/settings/api |
| `RIPTIDE_VERSION` | `latest` | (Compose) image tag, e.g. `0.10.0` |

## How new movies get scanned

Once scanning is on (see step 5), every `RIPTIDE_INTERVAL_MIN` minutes the scanner lists Plex's movie libraries (one request each),
picks up to `RIPTIDE_BATCH` movies with no timeline that were added over 15 minutes ago (so Plex
has matched them), and scans them at low priority, matching faces only against each film's
own Plex cast list. Animated films are detected from their frames and get the cast list only.
A film that fails is tried again after 1 h, 2 h, 4 h... up to daily. Once a day, films skipped
as "nomatch", "nophotos" or "nocast" (no cast in Plex: home videos, game clips) are looked at
again (rescanned only if Plex's cast for them changed, e.g. after you fixed the match). Packs dropped into `appdata/liquiflux-riptide/import/`
are imported within a minute.

Each scan also keeps every face it saw in `cache/faces/<ratingKey>.npz` (a few MB per film), so
the timelines can be rebuilt with new rules without reading the films again:
`docker exec liquiflux-riptide-scanner python -I /app/riptide_scan.py --out /data/timelines --faces /data/cache/faces --rebuild`.

`config/overrides.txt` fixes titles the animation check gets wrong:
`<ratingKey> animated` or `<ratingKey> live`, one per line.

## Packs from Riptide Desktop

[Riptide Desktop](https://github.com/Foehammer1987/Liquiflux-riptide-ML-PC) is the fast way to scan a whole library: it runs the same
scanner on your PC's graphics card (NVIDIA, AMD or Intel, through DirectML) and its
*Send* button uploads the pack to `http://<server-ip>:8089` for you. Otherwise:
upload on the web page (LAN, signed in as the owner), or drop the `.xrpack` in
`appdata/liquiflux-riptide/import/`. Results: `import/done/<name>.result.json` or
`import/failed/...`. A pack must be made for this Plex server, by the same scanner version;
a timeline replaces the server's only when it's newer. Name a pack `*.replace.xrpack` to
replace regardless.

## API (for apps)

| | |
|---|---|
| `POST /api/v1/auth/plex` `{"plexToken":"..."}` | -> `{"token","expiresAt","user":{"id","username","owner"}}`. 401 bad token, 403 no access, 429 too many tries |
| `GET /api/v1/timeline/<ratingKey>` + `Authorization: Bearer <token>` | the timeline (no title, guid or scan stats), 404 if not scanned |
| `GET /api/v1/me` | who the session is |
| `POST /api/v1/auth/logout` | ends the session |
| LAN port, owner only: `GET /api/v1/status`, `POST /api/v1/admin/import` (raw zip body), `GET /api/v1/admin/import/<id>` | |

## Troubleshooting

- **`GPU: CPU (CUDA not working ...)`**: check `nvidia-smi` works in the Unraid terminal,
  that the Nvidia Driver plugin is installed and Docker restarted after it, and that the
  scanner runs with `--runtime=nvidia`. GTX 10-series cards need this image's CUDA 12 build;
  never "upgrade" onnxruntime-gpu past 1.26 or cuDNN past 9.10 (they dropped Pascal).
- **Scanner keeps showing a plex.tv/link code**: enter it at plex.tv/link while signed in
  as the Plex server's owner. Another account is refused (the log says so) and a new code
  appears. Codes are replaced every 14 minutes.
- **Liquiflux says "Saved, but Riptide: ..."** (older versions: "Saved, but X-Ray: ..."): the message is the server's reason. "no access
  to this server" means that Plex account isn't shared on this server.
- **The api log warns "Plex accepts requests from this container without a valid token"**:
  Plex > Settings > Network > "List of IP addresses and networks that are allowed without
  auth" covers the Docker network. Then only plex.tv sign-ins work (owner and Plex-account
  tokens), not shared users' server tokens. Remove the Docker range from that list.
- **A shared user can't get in**: Liquiflux 0.9.39 and later sign in with the plex.tv
  account token, which the server checks with plex.tv. An older Liquiflux (or a pasted
  token) only has a server token; that's checked with your Plex server directly, which needs
  `PLEX_URL` reachable from the API container. Signing in to Plex again in Liquiflux's
  Settings fixes it.
- **The api stops with "set PLEX_SERVER_ID"** (after updating to 0.10.4): check the id in the
  message is your Plex server (`<Plex address>/identity`), put it in `PLEX_SERVER_ID` and
  start it again. If it ever logs "PLEX_URL answers as a different Plex server", `PLEX_URL`
  points at the wrong server (or something else answers there).

## License

MIT, see [LICENSE](LICENSE).
