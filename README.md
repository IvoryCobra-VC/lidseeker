<h1 align="center">Lidseeker</h1>

<p align="center">
  A self-hosted <b>music request &amp; discovery app for <a href="https://lidarr.audio/">Lidarr</a></b> — the "seerr" for music.<br/>
  Browse what's missing from your library, search, tap <b>Request</b>, and watch it go from search → download → import → available, with push notifications when it's ready.
</p>

<p align="center">
  <img alt="Status: beta" src="https://img.shields.io/badge/status-beta-orange">
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue.svg"></a>
  <a href="https://github.com/IvoryCobra-VC/lidseeker/actions/workflows/docker-publish.yml"><img alt="Build" src="https://github.com/IvoryCobra-VC/lidseeker/actions/workflows/docker-publish.yml/badge.svg"></a>
  <a href="https://github.com/IvoryCobra-VC/lidseeker/pkgs/container/lidseeker"><img alt="GHCR image" src="https://img.shields.io/badge/ghcr.io-lidseeker-blue?logo=docker&logoColor=white"></a>
</p>

<p align="center">
  <a href="https://ivorycobra-vc.github.io/lidseeker/launch.html">
    <img src="docs/lidseeker-launch-poster.jpg" width="720" alt="Lidseeker launch video: click to play (35 s, with sound)" />
  </a>
  <br/><sub>▶ <a href="https://ivorycobra-vc.github.io/lidseeker/launch.html">Watch the 35-second launch video</a> (with sound)</sub>
</p>

---

> [!WARNING]
> **Lidseeker is in beta.** It works and is in daily use, but it's early software — expect rough edges
> and the occasional breaking change. Back up the `/data` volume, and please
> [open an issue](https://github.com/IvoryCobra-VC/lidseeker/issues) for anything you hit. Feedback
> welcome!

Lidseeker has:

- **Backend + Web UI** — a FastAPI service that sits in front of Lidarr **and serves a built-in web app**,
  all in one Docker image. Just open it in a browser. It handles login, search, request orchestration, and
  live status; your Lidarr API key never leaves the server.
- **Android app** *(optional)* — a Kotlin / Jetpack Compose client. The server URL is entered at runtime,
  so one build works against any backend.

```
┌──────────┐
│ Browser  │ ─┐
└──────────┘  │   ┌─────────────┐      ┌────────┐      ┌──────────────────────┐
              ├─► │  Lidseeker  │ ───► │ Lidarr │ ───► │   download client     │
┌──────────┐  │   │   backend   │ HTTP │        │      │ (SABnzbd/qBit/slskd…) │
│ Android  │ ─┘   │  + web UI   │      └────────┘      └──────────────────────┘
└──────────┘      └─────────────┘
```

## Screenshots

<p align="center">
  <img src="docs/screenshots/discover.png" width="220" alt="Discover: the 1990s, best-known first" />
  <img src="docs/screenshots/search.png" width="220" alt="Searching an artist leads with their real albums" />
  <img src="docs/screenshots/artist.png" width="220" alt="Artist detail with multi-select request" />
  <img src="docs/screenshots/requests.png" width="220" alt="Live request pipeline" />
</p>
<p align="center"><sub>Discover (browsing the 1990s) · Search · Artist · Requests</sub></p>

<details>
<summary>More screenshots</summary>

<p align="center">
  <img src="docs/screenshots/login.png" width="220" alt="Login" />
  <img src="docs/screenshots/settings.png" width="220" alt="Settings" />
</p>
</details>

## Quick start

**Prerequisites:** Docker, and a running **Lidarr** instance with an API key and at least one
**download client** configured (any of SABnzbd, qBittorrent, NZBGet, Deluge, Transmission, …).

Create a `docker-compose.yml`:

```yaml
services:
  lidseeker:
    image: ghcr.io/ivorycobra-vc/lidseeker:latest
    container_name: lidseeker
    restart: unless-stopped
    network_mode: host                 # so it can reach Lidarr at localhost:8686
    user: "1000:1000"                  # uid:gid that owns ./lidseeker/data
    environment:
      - TZ=Etc/UTC
      - PORT=5056
      # --- Lidarr ---
      - LIDARR_URL=http://localhost:8686
      - LIDARR_API_KEY=your-lidarr-api-key
      # --- Login (single user) ---
      - APP_USER=admin
      - APP_PASSWORD=change-me                       # plaintext, hashed at startup
      - JWT_SECRET=change-me-to-a-long-random-string # any long random string
    volumes:
      - ./lidseeker/data:/data         # SQLite request store
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://localhost:5056/api/health')"]
      interval: 1m
      timeout: 5s
      retries: 3
```

Then:

```bash
docker compose up -d
curl localhost:5056/api/health      # {"status":"ok"}
```

Then open **`http://<host>:5056`** in a browser and sign in with your `APP_USER` / `APP_PASSWORD` — the
web UI is built into the backend, nothing else to deploy.

The image is multi-arch (amd64 + arm64), so it runs on x86 servers and ARM boxes (e.g. a Raspberry Pi)
alike.

### Exposing it safely (HTTPS)

Lidseeker speaks plain HTTP and is meant to sit behind a reverse proxy that terminates TLS — don't put
it on the public internet on `:5056` directly. On your LAN, `http://<host>:5056` is fine as-is.

For a public HTTPS URL you have two easy paths:

- **Cloudflare Tunnel / Tailscale** — no ports to open; point the tunnel at `http://<host>:5056`.
- **Bundled Caddy overlay** — automatic Let's Encrypt certificates, one command:

  ```bash
  DOMAIN=lidseeker.example.com \
  docker compose -f docker-compose.yml -f docker-compose.tls.yml up -d
  ```

  (`DOMAIN` must resolve to this host and ports 80 + 443 must be reachable for the ACME challenge.)
  Already run Traefik or nginx? Just proxy it to `http://<host>:5056` instead.
  (`docker-compose.tls.yml` lives in [`backend/`](backend) — clone the repo and run the command from
  there, or copy the file next to your own `docker-compose.yml`.)

**When exposing it, also:**

- Use a strong `APP_PASSWORD`. The login endpoint is rate-limited (failed attempts per IP), and a
  random `JWT_SECRET` is generated + persisted automatically if you don't set one.
- Set `TRUST_PROXY=true` so the rate-limiter sees real client IPs via `X-Forwarded-For`.
- Set `SECURITY_HSTS=true` once you're always on HTTPS.

The backend ships safe response headers (`X-Content-Type-Options`, `X-Frame-Options`, `Referrer-Policy`);
add a Content-Security-Policy at your proxy if you want one. See [`.env.example`](backend/.env.example)
for all hardening settings.

### Optional: Android app

Prefer a native app? **Download the latest `lidseeker-*.apk` from the
[releases page](https://github.com/IvoryCobra-VC/lidseeker/releases)** and sideload it (enable
"install from unknown sources"). A `SHA256` checksum file is published alongside each APK for
verification. On first launch, enter the backend URL and your `APP_USER` / `APP_PASSWORD`.

(You can also build it yourself — see [`android/`](android).)

## Recommended stack

| Component | Role | Required |
|---|---|---|
| [Lidarr](https://lidarr.audio/) | Music library manager + metadata | ✅ |
| A Lidarr **download client** (SABnzbd, qBittorrent, NZBGet, …) | Fetches the music | ✅ |
| [slskd](https://github.com/slskd/slskd) + [Soularr](https://github.com/mrusse/soularr) | Optional Soulseek adapter (live transfer progress + quality toggle) | optional |

## Download backends

Lidseeker works with **any** Lidarr download client out of the box — it reads download progress straight
from Lidarr's own queue ("Lidarr-native" mode). There's also an optional **Soularr + slskd (Soulseek)
adapter** that adds live Soulseek transfer progress and a FLAC/MP3 quality toggle; it auto-enables when an
slskd API key + Soularr config are present. Controls that only apply to that adapter are hidden in the app
when it's off.

| Capability | Lidarr-native | Soularr + slskd |
|---|---|---|
| Request → monitor → import → available | ✅ | ✅ |
| Live download progress | ✅ (Lidarr queue) | ✅ (Soulseek transfers, earlier visibility) |
| Give-up after N searches → "Failed" | ✅ | ✅ |
| FLAC/MP3 quality toggle | — | ✅ |
| "Search now" (per request) | ✅ (Lidarr AlbumSearch) | ✅ (restart Soularr) |
| Push notifications (ntfy) | ✅ | ✅ |

To enable the adapter, set the `SLSKD_*` / `SOULARR_*` vars and layer the overlay (it adds the Soularr
config mount + a locked-down docker-socket proxy — `docker-compose.soularr.yml` also lives in
[`backend/`](backend), so clone the repo for this one too):

```bash
docker compose -f docker-compose.yml -f docker-compose.soularr.yml up -d
```

## Features

**Find music**

- **Discover** — unowned releases from artists already in your library. **New** shows the latest
  releases; the **decade** and **genre** chips browse by popularity, so "1990s" opens with the decade's
  best-known records rather than whatever came out in December 1999. Filters combine, and on the web
  they live in the URL so Back restores your view.
- **For you** — "Because you have Radiohead, Portishead": artists similar to the ones you own, from
  [ListenBrainz](https://listenbrainz.org)'s public similar-artists data (no account or key; optional
  Last.fm fallback). Built in the background and refreshed daily, cached a week per artist so it barely
  touches the network. Every artist page also gets a **Similar artists** row.
- **Smart search** — artists, albums, and individual songs (MusicBrainz metadata via Lidarr). Search an
  artist's name on the Albums tab and their actual studio albums and EPs come first, ahead of
  bootlegs, tributes and other artists' songs that share the name.
- **Track lists before you request** — expand any album (Discover, Search, artist page) to see its
  songs and running times. Tap an album to jump to its artist's full discography.
- **"In library" badges** — based on real downloaded files, so you don't re-request what you own.
- **Cover art everywhere** — falls back to the Cover Art Archive when Lidarr has no image.

**Request and track**

- **One-tap requests** — Lidseeker adds the artist (unmonitored), monitors just that album, and kicks
  off a search. Pick several albums on an artist page and request them together. Song requests
  confirm that the whole album will be fetched.
- **Singles, EPs, live albums and soundtracks just work** — if the artist's Lidarr metadata profile
  filters that type out, Lidseeker moves the artist onto an all-types profile without monitoring any
  of the extra releases that appear (`AUTO_FIX_METADATA_PROFILE`, on by default).
- **Choose the edition** — albums with several editions (original, deluxe, remaster, bonus tracks) ask
  which one to download, with the standard edition recommended; change it later from the request row.
- **Request a whole artist** — **Request all…** on an artist page: pick studio albums, albums + EPs,
  or everything, see how many would be requested (and how many you already have), and optionally
  also get future releases. Each release becomes its own request, grouped under the artist's name;
  more than 25 at once asks you to confirm twice.
- **Playlist import** — paste a Spotify or ListenBrainz playlist link, a list of "Artist - Track"
  lines, or a CSV (Exportify exports work as-is). Lidseeker matches every track to its album, shows
  the unique albums ("4 tracks from this playlist") with owned ones greyed out and unmatched lines
  listed, and requests the ones you tick as one group.
- **Live request pipeline** — every request shows a 5-stage tracker (requested → searching →
  downloading → importing → available) with a progress bar, pushed instantly via **Server-Sent Events**.
- **Status at a glance** — the web UI shows a ready / downloading / pending / failed summary; the
  Android app turns those into **filter chips** (All · In progress · Ready · Failed).
- **Per-request "Search Now"**, **bulk-clear fulfilled requests**, and **graceful give-up** — a request
  that finds no source after a few search cycles is marked **Failed** with a one-tap **Retry**.
- **History + stats** — every request keeps a status timeline (Requested 14:02 → Downloading 14:09 →
  Available 14:31) shown in its expanded row. Clearing fulfilled requests only hides them: a **History**
  tab lists everything you've asked for, and a **Stats** page shows success rate, typical time to
  ready, requests per month, why requests failed and your most-requested artists (admins also get a
  per-user breakdown).
- **Push notifications** — optional [ntfy](https://ntfy.sh) push the moment an album is available. The
  Android app has a one-tap **Subscribe in ntfy** button (and **Copy topic**).

**Run it**

- **One container** — FastAPI backend + built-in web UI; optional native Android app. Your Lidarr API
  key never leaves the server.
- **Fast** — the Discover catalogue is warmed at startup and refreshed in the background, so it opens
  instantly even with thousands of albums.
- **Multi-user** — admin-managed accounts (Settings → Users). Everyone sees their own requests;
  admins see everyone's, with who asked for what. Anyone can change their own password.

## Configuration

All settings are environment variables on the backend container.

**Required**

| Variable | Description |
|---|---|
| `LIDARR_URL` | Your Lidarr base URL (e.g. `http://localhost:8686`) |
| `LIDARR_API_KEY` | Lidarr API key (Settings → General) |
| `APP_USER` | Username of the **first admin** (seeded on first start; add more users in-app) |
| `APP_PASSWORD` | First admin's password (plaintext; hashed at startup). *Or* set `APP_PASS_HASH` to a pre-computed bcrypt hash |
| `JWT_SECRET` | Any long random string used to sign sessions |

**Common optional**

| Variable | Default | Description |
|---|---|---|
| `PORT` | `5056` | Port the backend listens on |
| `TZ` | `UTC` | Timezone |
| `ROOT_FOLDER_PATH` | `/music` | Lidarr root folder used when adding artists |
| `QUALITY_PROFILE_ID` | `1` | Lidarr quality profile id |
| `METADATA_PROFILE_ID` | `1` | Lidarr metadata profile id |
| `AUTO_FIX_METADATA_PROFILE` | `true` | When a requested single / EP / live album is filtered out by the artist's metadata profile, switch that artist to a profile allowing every album type (creates "Lidseeker (all types)" if needed). Only the requested album is monitored |
| `NTFY_URL`, `NTFY_TOPIC` | – | Enable ntfy push notifications |
| `SERVICE_LINKS` | – | `Name\|url` chips shown under a request, comma-separated |
| `TRUST_PROXY` | `false` | Set `true` when behind a reverse proxy so rate-limiting uses `X-Forwarded-For` |
| `API_DOCS` | `true` | Serve the interactive API docs at `/docs`, `/redoc` and `/openapi.json` (no login). Set `false` on internet-facing servers |
| `RECOMMENDATIONS_ENABLED` | `true` | "For you" + Similar artists. Set `false` to make no calls to ListenBrainz / Last.fm |
| `IMAGE_PROXY` | `true` | Serve album/artist art as small cached thumbnails from `/api/img` (fetched once, shrunk to WebP). `false` = clients load the originals |
| `IMAGE_CACHE_MB` | `500` | Disk cap for the thumbnail cache (in the data dir, `imgcache/`); least-recently-used images are dropped first |
| `LISTENBRAINZ_SIMILAR_ALGORITHM` | `session_based_days_7500_session_300_contribution_5_threshold_10_limit_100_filter_True_skip_30` | ListenBrainz labs similar-artists dataset to query |
| `LASTFM_API_KEY` | – | Optional Last.fm fallback when ListenBrainz errors or knows nothing about an artist |
| `SPOTIFY_CLIENT_ID` | – | Spotify developer app client ID — enables Spotify links in **Import** (client-credentials, no user login) |
| `SPOTIFY_CLIENT_SECRET` | – | The matching client secret. Without both, Import still takes ListenBrainz links, pasted lists and CSV |

**Soularr + slskd adapter (optional)**

| Variable | Description |
|---|---|
| `SOULARR_ENABLED` | `auto` (on when `SLSKD_API_KEY` + Soularr config present), or `true`/`false` |
| `SLSKD_URL`, `SLSKD_API_KEY` | slskd connection |
| `SOULARR_CONTAINER`, `DOCKER_PROXY_URL` | Soularr container name + the docker-proxy URL (for "search now") |
| `SOULARR_CONFIG_PATH`, `SOULARR_DENYLIST_PATH` | Paths to Soularr's mounted config + denylist |

See [`backend/.env.example`](backend/.env.example) for the full annotated list, and
[`backend/README.md`](backend/README.md) for the API/endpoints reference (the backend also serves
interactive docs at `/docs`).

## Volumes

| Path | Purpose |
|---|---|
| `/data` | SQLite request store (`lidseeker.db`) — persist it to keep request history |

## Building from source

The image is published automatically to GHCR, but you can build it yourself:

```bash
git clone https://github.com/IvoryCobra-VC/lidseeker
cd lidseeker/backend
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

The Android app builds with `./gradlew assembleDebug` (Android SDK + JDK 17).

## Changelog

Full history and downloads on the [releases page](https://github.com/IvoryCobra-VC/lidseeker/releases).

### v0.6.5-beta
- Dependency updates: FastAPI 0.168.1, Vite 8.4.4, Compose BOM 2026.12, Kotlin plugins 2.5.0 and
  Gradle 9.9.4 (#149). The Android app now compiles against SDK 37.1; supported Android versions are unchanged.

### v0.6.4-beta
- **Fixed albums downloading again and again.** When Lidarr imported a request as a different release of an
  automatically chosen edition, Lidseeker switched it back, which unlinked the files. Lidarr's pick now stands
  once files are in. Editions you pick yourself are still enforced. Thanks @michadasis (#145).
- **Faster, more reliable album art.** Cover Art Archive images are fetched through Lidarr's image cache first,
  then directly if that fails. Thanks @michadasis (#146).
- New `API_DOCS` setting: `false` turns off the public API docs on internet-facing servers (#147).
- Dependency updates.

### v0.6.3-beta
- Dependency updates: FastAPI 0.165, Uvicorn 0.54, PyJWT 2.15.1, React 19.3, React Router 7.18,
  Vite 8.4, OkHttp 5.5.1, Navigation Compose 2.10.2, DataStore 1.3, Android Gradle Plugin 9.5.2,
  Kotlin 2.4.21. The Android app now compiles against SDK 37 (minimum and target SDK unchanged).
- No feature changes.

### v0.6.2-beta
- **Faster album art.** The server now fetches each cover once, shrinks it to a ~20 KB WebP thumbnail,
  caches it on disk and serves it with a one-year cache header, so phones download about 15× less and
  never ask for the same cover twice. Cover Art Archive's slow archive.org redirects happen once on the
  server, not on every device. The default Discover page, the For you list and an opened artist's covers
  are pre-fetched in the background. `/api/img/<key>/<size>` only serves images the server itself
  handed out (keys are hashes of registered source URLs), from an allowlist of image hosts re-checked on
  every redirect, so it can't be used as an open proxy. New `IMAGE_PROXY` / `IMAGE_CACHE_MB` settings.
- **Artist photos** on For you and Similar artists (fanart.tv images via Lidarr's metadata server,
  cached for 30 days) and in artist search results.
- Works with existing app versions; no app update needed.

### v0.6.1-beta
- **Android APKs now share one signing key.** Earlier releases were each signed with a throwaway
  key, so a new APK couldn't install over the previous one. From this release on, every APK is signed
  with the project's release key (certificate SHA-256
  `2da5c25ac223c0cfa06529978940f06c40e4326a9d5194101213b6fa36dff716`).
  **One-time step:** uninstall your current Lidseeker app, then install this APK and sign in again.
  Future updates install over the top. Building from source still works without the key (a local
  debug key is used).

### v0.6.0-beta
- **Retry clears Lidarr's blocklist** — a download Lidarr rejected now shows as failed (native mode) and Retry removes the album's blocklist entries before searching again, in both modes.
- **"Because you have X" recommendations** (web + Android) — a **For you** chip, first on Discover,
  lists artists similar to the ones in your library ("Because you have A, B"); the artist page gets a
  **Similar artists** row. Powered by ListenBrainz similar artists (optional Last.fm fallback via
  `LASTFM_API_KEY`), built in the background at startup and daily, cached per artist for 7 days in a
  new `similar_cache` table. New `GET /api/recommendations` (`{enabled, building, items, updatedAt}`)
  and `GET /api/artist/{id}/similar`.
- **Pick the edition before downloading** (web + Android) — tapping **Request** on an album with
  several editions (e.g. a 14-track original vs a 28-track deluxe) opens a picker like
  "14 tracks · CD, Vinyl · 1965 · Recommended"; albums with one edition request straight away. The chosen
  release is pinned in Lidarr (only that release monitored, no auto-switching) and re-asserted if a
  Lidarr refresh reverts it. Bulk requests (artist multi-select, older clients) get the recommended
  edition monitored automatically, but Lidarr may still match another release of it. Request rows show the edition, and unfinished ones get **Change edition**.
  New `GET /api/album/{id}/editions`, `POST /api/requests/{id}/edition`; `POST /api/request` accepts
  `releaseForeignId`; requests return `editionLabel`.
- **Request a whole artist** (web + Android) — **Request all…** on the artist page with a scope
  (studio albums / albums + EPs / everything), per-scope counts, an "Also get future releases" toggle
  (off by default) and a second confirm above 25 releases. New `GET /api/artist/{id}/request-all/preview`
  and `POST /api/artist/{id}/request-all`. The legacy `type: "artist"` request now fans out the same way
  (scope everything, no future releases) instead of monitoring the whole artist in one go.
- **Request history + stats** (web + Android) — each request records a status timeline, shown in the
  expanded row; a new **History** tab includes cleared requests; a new **Stats** page (web `/stats`,
  Android top bar / Settings) shows success rate, median / 90th-percentile time to available, requests
  per month, failure reasons and top artists. `GET /api/stats` gains these fields (old ones unchanged)
  and is now scoped to your own requests unless you're an admin; new `GET /api/requests/history` and
  `GET /api/requests/{id}/events`.
- **"Clear fulfilled" now hides instead of deleting**, so history and stats survive. Removing a single
  request still deletes it.
- **Grouped requests** — requests made together (a whole artist, a playlist) show under one collapsible
  "Artist: X — 3/12 ready" header.
- Existing databases migrate automatically; requests made before the upgrade get one history entry and
  are left out of the timing stats.
- **Metadata-profile self-heal** — requesting a single / EP / live / soundtrack release for an artist whose
  Lidarr metadata profile hides that type now moves the artist onto an all-types profile (only the
  requested album gets monitored) instead of failing with "Couldn't find this album in Lidarr".
- **Playlist import** (web `/import`, Android Search → top-bar icon) — Spotify playlist / album links
  (set `SPOTIFY_CLIENT_ID` + `SPOTIFY_CLIENT_SECRET`), ListenBrainz playlist links, pasted
  "Artist - Track" lines or CSV (Exportify). Tracks are matched to albums (album name first, then
  MusicBrainz recording / ISRC, rate-limited to 1 req/s), shown as a checklist, and requested as one
  playlist group. Up to 500 tracks per import. New `GET /api/import/sources`, `POST /api/import/preview`,
  `GET /api/import/{jobId}`, `POST /api/import/confirm`.
- **Full discography for library artists** — artists on an Albums-only metadata profile now show their EPs, singles and other releases (artist page + Request all).
- **Better song matching in playlist import** — pasted songs resolve to the studio album they're on, not their single or a live bootleg; Songs search also prefers the studio recording.

### v0.5.1-beta
Two community fixes — thank you!
- **Fix: requests for artists with 100+ albums no longer crash the server** — Lidarr ignores paging on
  its album list, so the fetch looped forever and ran out of memory (and crash-looped on restart as the
  request was re-queued). By [@xoorath](https://github.com/xoorath) in
  [#87](https://github.com/IvoryCobra-VC/lidseeker/pull/87).
- **Fix: album search "In library"** is now driven only by downloaded files — an album Lidarr merely
  knows about is always requestable, even if the statistics lookup fails. By
  [@isaacault](https://github.com/isaacault) ([#88](https://github.com/IvoryCobra-VC/lidseeker/issues/88),
  [#89](https://github.com/IvoryCobra-VC/lidseeker/pull/89)).

### v0.5.0-beta
Found by putting the Android app through a hands-on review on a real phone.
- **Discover decades and genres browse by popularity** — previously a decade chip listed newest-first,
  so "1990s" showed hundreds of 1999 releases before reaching 1998. "New" is unchanged.
- **Discover opens instantly** — the catalogue is warmed at startup and served stale-while-revalidate
  (10 min) instead of a multi-second cold fetch on first open.
- **Much better album search** — searching an artist's name now leads with that artist's albums and
  EPs; the remaining loose matches are ranked (artist match → studio over live/compilation → album
  over single → most-rated).
- **Search "In library" fixed** — it now reflects downloaded files, not merely Lidarr knowing the album.
- **No more "· 1" years** — Lidarr's `0001-01-01` "unknown" date is hidden instead of shown as year 1.
- **Cover Art Archive fallback** for albums without Lidarr artwork.
- **Tap an album to open its artist** (Discover + Search, web and Android); artist pages list albums
  newest first.
- **Android:** Discover albums expand to show their track list; titles wrap to two lines with a
  compact Request button instead of being cut off; the keyboard hides when you search; Requests get
  status filter chips; Settings gets **Subscribe in ntfy** / **Copy topic** buttons.
- API: album results carry a new optional `artistForeignId` field.

### v0.4.1-beta
- **Live download progress no longer hammers slskd** — the transfers list is fetched once and shared
  (5 s cache) across all requests being resolved, instead of once per request row.
- **Backend INFO logs actually emit** — the root logger was left at WARNING, silently dropping
  operational logs (search give-up counter, slskd cleanup); httpx per-request noise is filtered out.

### v0.4.0-beta
- **Real-time updates** — request status changes now pushed instantly via Server-Sent Events; no more
  waiting for the next poll cycle to see a download complete.
- **Request stats bar** — available / downloading / pending / failed counts shown at a glance in both
  the web UI and Android app.
- **Per-request Search Now** — trigger a search for a single specific album rather than everything pending
  at once.
- **Clear fulfilled requests** — bulk-remove all "available" requests in one tap.
- **Password change** — any user can change their own password from Settings (web + Android).
- **Track request confirmation** — requesting a song now shows a dialog explaining the full album will be
  downloaded.
- **"In library" badges** — search results and Discover highlight albums already in your library.
- **Discover filter state in URL** — genre/decade filters survive navigation (browser back button restores
  the same filtered view).
- **APK SHA256 checksums** — each release now ships a `.sha256` file for APK verification.
- **Bug fix:** `TRUST_PROXY=true` now correctly reaches the login rate-limiter (previously the
  `X-Forwarded-For` header was ignored, so all logins appeared to come from the proxy IP).

### v0.3.0-beta
- **Multi-user accounts** (admin-managed) — add users in Settings → Users; requests are attributed
  per person; non-admins see only their own, admins see all. `APP_USER`/`APP_PASSWORD` now seed the
  first admin (existing single-user installs upgrade seamlessly). Web UI only this round; the Android
  app still works against any account (in-app user management is a follow-up).

### v0.2.0-beta
- **Built-in web UI** (React/Vite) served by the backend at `/` — full parity with the app (Discover,
  Search, artist detail, request pipeline with retry/remove, Settings). No extra container.

### v0.1.1-beta
- Backend image now published at `ghcr.io/ivorycobra-vc/lidseeker` (updated registry namespace).
- `MUSICBRAINZ_CONTACT` now defaults to the project repo (correct MusicBrainz User-Agent out of the box).
- README/docs polish.

### v0.1.0-beta
- First public beta.
- Search & request (artists / albums / songs), live 5-stage request pipeline, give-up → **Failed** with retry.
- Discover unowned releases by genre/decade; optional ntfy push notifications.
- Works with any Lidarr download client; optional Soularr + slskd (Soulseek) adapter.
- Prebuilt multi-arch (amd64 + arm64) Docker image + sideloadable Android APK.

## License

[MIT](LICENSE). Lidseeker is an independent project. It integrates with Lidarr, and optionally with
Soularr and slskd, **only over their HTTP APIs** (and, for the optional Soularr adapter, by reading/writing
Soularr's own config files) — it contains no code from those projects, which are separately licensed.
