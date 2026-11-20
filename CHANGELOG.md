# Changelog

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
