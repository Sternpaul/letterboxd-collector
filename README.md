# Letterboxd collector

A small self-hosted service that collects [Letterboxd](https://letterboxd.com)
data for every movie in a [Jellyfin](https://jellyfin.org) library: the average
rating, the per-half-star rating breakdown and the most-liked public reviews.
It refreshes itself on a weekly schedule and makes the data available to other
apps through a read-only JSON API, a SQLite database and CSV files.

Jellyfin is only ever **read** (the movie list); nothing is written to it.

- [Quick start](#quick-start)
- [API](#api)
- [How collection works](#how-collection-works)
- [Configuration](#configuration)
- [Data files](#data-files)
- [Using it without Jellyfin](#using-it-without-jellyfin)

---

## Quick start

Requirements: Docker with Compose, a Jellyfin server, and (strongly
recommended) a [FlareSolverr](https://github.com/FlareSolverr/FlareSolverr)
instance. Letterboxd's review pages are behind Cloudflare, and without
FlareSolverr you will mostly get ratings only.

A prebuilt image for amd64 and arm64 is published as
`ghcr.io/sternpaul/letterboxd-collector`, so you only need two files, not the
whole repository:

```bash
mkdir letterboxd-collector && cd letterboxd-collector
curl -fsSLO https://raw.githubusercontent.com/Sternpaul/letterboxd-collector/main/docker-compose.yml
curl -fsSL -o .env https://raw.githubusercontent.com/Sternpaul/letterboxd-collector/main/.env.example
# edit .env: at least JELLYFIN_API_KEY (Jellyfin Dashboard -> API Keys),
# and JELLYFIN_URL / LBXD_FLARESOLVERR_URL if they are not on this Docker host
docker compose up -d
docker logs -f letterboxd-collector
```

**Updating:** `docker compose pull && docker compose up -d`. Your data in
`./data` and your `.env` are kept. `:latest` is the newest build of `main`;
to pin a specific build, use the `:<commit sha>` tag instead.

**Building it yourself:** clone the repository and run
`docker build -t ghcr.io/sternpaul/letterboxd-collector:latest .` before
`docker compose up -d`.

The defaults expect Jellyfin on port 8096 and FlareSolverr on port 8191 of the
same Docker host (reached as `host.docker.internal`). Point `JELLYFIN_URL` and
`LBXD_FLARESOLVERR_URL` elsewhere if needed.

On first start it collects the whole library. Expect roughly 10 seconds per
movie, so a library of 2,000 movies takes about 5–6 hours. After that, the
weekly runs only handle new and due movies.

```bash
docker exec letterboxd-collector python service.py status    # progress summary
docker exec letterboxd-collector python service.py run-once  # run the weekly check now (refused if one is already running)
docker exec letterboxd-collector python service.py extend    # run one review-extension batch now
docker exec letterboxd-collector python service.py export    # rewrite the CSV files now
curl http://localhost:8098/status                            # same progress, as JSON
```

---

## API

The container serves JSON on port **8098** (host port configurable with
`API_HOST_PORT`). Every endpoint is `GET` and read-only. Calling the API never
triggers scraping; it returns what has been collected so far.

### Reaching it

| From | URL |
|---|---|
| The Docker host | `http://localhost:8098` |
| Another machine on your network | `http://<docker-host-ip>:8098` |
| Another container on the same host | `http://host.docker.internal:8098` (add `extra_hosts: ["host.docker.internal:host-gateway"]` to that container), or `http://172.17.0.1:8098` (default Docker bridge gateway) |

Containers whose traffic is routed through a VPN container (for example
gluetun) usually cannot reach other services on the host; the VPN's firewall
blocks it unless you allow your local subnet there.

### Endpoints

| Endpoint | Returns |
|---|---|
| `GET /health` | `{"ok": true, "schema_version": 2}` |
| `GET /status` | collection progress: movies per status, reviews stored, last runs, review pages per movie (`review_pages`), recent extension batches (`extension_runs`) |
| `GET /movies/{jellyfin_id}` | one movie |
| `GET /movies/tmdb/{tmdb_id}` | one movie by TMDb id |
| `GET /movies/imdb/{imdb_id}` | one movie by IMDb id (`tt…`) |
| `GET /movies/{…}/reviews` | reviews of that movie, most-liked first (any of the three forms above + `/reviews`) |
| `GET /movies` | list, search and batch lookup |
| `GET /` | short endpoint reference |

Query parameters:

- **One movie** (`/movies/{jellyfin_id}`, `/movies/tmdb/…`, `/movies/imdb/…`):
  - `reviews=N`: include the N most-liked reviews.
  - `spoilers=0`: leave out reviews marked as spoilers.
- **`/movies/{…}/reviews`**: `limit` (default 20, max 200), `offset`,
  `min_likes`, `spoilers=0`.
- **`/movies`**:
  - `tmdb_id`, `imdb_id`, `jellyfin_id`: comma-separated lists for batch
    lookups, e.g. `?tmdb_id=27205,496243`.
  - `status`: `ok`, `new`, `partial`, `failed`, `no_id` (comma list allowed).
  - `q`: title contains this text.
  - `min_rating`, `min_count`: minimum average and minimum number of ratings.
  - `sort`: `title` (default), `rating`, `count`, `added`; put `-` in front for
    descending, e.g. `sort=-rating`.
  - `limit` (default 100, max 1000), `offset`.
  - `reviews=N` (max 50) and `spoilers=0`, as above.
  - `include_removed=1`: also return movies that are no longer in Jellyfin.

A movie with several versions in Jellyfin appears once per Jellyfin item in
`/movies`; `/movies/tmdb/…` and `/movies/imdb/…` return one of them.

### Examples

```bash
curl "http://localhost:8098/movies/tmdb/27205?reviews=3"
curl "http://localhost:8098/movies?status=ok&sort=-rating&min_count=10000&limit=20"
curl "http://localhost:8098/movies?tmdb_id=27205,496243"
curl "http://localhost:8098/movies/imdb/tt1375666/reviews?limit=10&spoilers=0"
```

`GET /movies/tmdb/27205?reviews=1` (shortened):

```json
{
  "jellyfin_id": "0f1e2d3c4b5a69788796a5b4c3d2e1f0",
  "title": "Inception",
  "year": 2010,
  "tmdb_id": "27205",
  "imdb_id": "tt1375666",
  "in_library": true,
  "status": "ok",
  "letterboxd": {
    "slug": "inception",
    "url": "https://letterboxd.com/film/inception/",
    "rating_avg": 4.24,
    "rating_count": 4625276,
    "review_count": 458659,
    "histogram": {"0.5": 5739, "1.0": 16675, "1.5": 9478, "2.0": 66139, "2.5": 59697,
                  "3.0": 376108, "3.5": 410178, "4.0": 1379299, "4.5": 776691, "5.0": 1525278}
  },
  "reviews_stored": 12,
  "jellyfin_date_added": "2025-03-14T18:22:05.0000000Z",
  "rating_updated_at": "2026-01-04T03:12:40+00:00",
  "reviews_updated_at": "2026-01-04T03:12:51+00:00",
  "reviews": [
    {
      "id": "123456789",
      "author": "someone",
      "author_url": "https://letterboxd.com/someone/",
      "rating": 5.0,
      "liked": true,
      "likes": 12345,
      "spoiler": false,
      "reviewed_on": "2019-08-01",
      "text": "…",
      "url": "https://letterboxd.com/someone/film/inception/",
      "fetched_at": "2026-01-04T03:12:51+00:00"
    }
  ]
}
```

Field notes:

- `rating_avg` is Letterboxd's weighted average on a 0.5–5 scale.
  `rating_count` and `review_count` are Letterboxd's totals, and
  `reviews_stored` is how many reviews this service has saved.
- `histogram` maps each half star (`"0.5"` … `"5.0"`) to its number of ratings.
  It is `null` until the movie has been collected.
- A review's `rating` is the reviewer's own star rating (`null` if they gave
  none), and `likes` is the review's like count on Letterboxd.
- Timestamps are UTC, ISO 8601. `null` means "not collected yet".
- `status`:
  - `ok`: collected.
  - `new`: in Jellyfin but not collected yet; the `letterboxd` fields are `null`.
  - `partial`: the rating was saved but reviews failed; retried later.
  - `failed`: not found on Letterboxd, or listed there without any ratings or
    reviews yet; retried later.
  - `no_id`: Jellyfin has no TMDb or IMDb id for it, so it can't be matched.

Errors come back as JSON with an HTTP status code, e.g.
`{"error": "movie not in library"}` (404), invalid parameters (400) or
database not ready (503).

### Authentication

The API has no authentication by default. To require a token, set `API_TOKEN`
in `.env` and recreate the container. Clients then send
`Authorization: Bearer <token>` or `X-Api-Key: <token>`. `/health` stays open
for health checks. CORS is allowed from any origin.

### Stability

The response fields are a stable contract: new fields may be added, but
existing ones are never renamed or removed without increasing
`schema_version` (shown in `/health`).

---

## How collection works

There are two schedules: the **weekly check** keeps the library in sync, and a
separate, more frequent **review extension** slowly collects more reviews.

Each weekly check:

1. Reads all movies from Jellyfin (title, year, TMDb/IMDb ids, date added).
2. Processes them in this order:
   - **New movies**: rating, rating breakdown and the 12 most-liked reviews.
   - **Retries**: `partial` and `failed` movies, after `RETRY_FAILED_DAYS`.
   - **Review refresh**: movies whose reviews are older than
     `REVIEWS_REFRESH_DAYS` get page 1 again, and new reviews are added.
   - **Rating refresh**: movies whose rating is older than
     `RATINGS_REFRESH_DAYS`.
3. Rewrites the CSV exports.

**Review extension** (every `EXTEND_EVERY_HOURS`, default 6 hours): up to
`EXTEND_PAGES_PER_RUN` movies (default 100) get one more page of 12 most-liked
reviews, fewest pages first, until each has `REVIEW_PAGES_MAX` pages. A short
page means Letterboxd has no more reviews for that movie, and it is marked
complete. If Cloudflare blocks five pages in a row, the batch stops early and
the next one tries again later. Batches never overlap with the weekly check.
With `EXTEND_EVERY_HOURS=0` the extension runs as the last step of the weekly
check instead.

**When it runs:** every `SCHEDULE_DAY` at `SCHEDULE_TIME` (in `TZ`). If
`RUN_ON_START` is on, it also runs when the container starts and no run has
finished in the last 7 days. An interrupted run picks up where it stopped,
because movies that are already done are skipped.

**Matching:** by TMDb id (`letterboxd.com/tmdb/<id>/`), falling back to the
IMDb id. Several Jellyfin versions of one movie are collected once.

### Letterboxd, Cloudflare and FlareSolverr

- Film pages (rating, ids) usually load with plain HTTP requests.
- Review pages and the rating breakdown are usually Cloudflare-protected. Those
  go through FlareSolverr, which loads them in a real browser.
- When Cloudflare blocks a direct request, direct requests for that kind of
  page are skipped for `LBXD_DIRECT_COOLDOWN` seconds (default 15 minutes) and
  go straight to FlareSolverr.
- FlareSolverr keeps **one** browser session open for the whole run and closes
  it when the run ends, the container stops or the run crashes. A broken session
  is recreated automatically.
- If FlareSolverr fails too, the public reader proxy `r.jina.ai` is the last
  fallback.
- Requests are spaced `REQUEST_DELAY` seconds apart.

Please keep collection personal and low-volume. Scraping may violate
Letterboxd's terms of service, and this project is not affiliated with
Letterboxd.

### Resource use

The container is capped by `CPU_LIMIT` (0.5) and `MEM_LIMIT` (256 MB, no swap),
with 64 processes and 3 × 10 MB of logs. Normal use is around 50–70 MB RAM
with near-zero CPU, because it mostly waits for FlareSolverr. FlareSolverr's
browser typically needs 1–1.5 GB while a run is active; consider giving
FlareSolverr its own memory limit.

---

## Configuration

All settings are environment variables in `.env`. `.env.example` lists every
one with its default and a short explanation. The main ones:

| Variable | Default | Meaning |
|---|---|---|
| `JELLYFIN_API_KEY` | – | **required**, Jellyfin Dashboard → API Keys |
| `JELLYFIN_URL` | `http://host.docker.internal:8096` | Jellyfin base URL |
| `LBXD_FLARESOLVERR_URL` | `http://host.docker.internal:8191/v1` | FlareSolverr API; empty = don't use it |
| `LBXD_FLARESOLVERR_RECYCLE` | `40` | Requests per FlareSolverr browser session before it is replaced with a fresh one (bounds Chromium memory; `0` = never) |
| `SCHEDULE_DAY` / `SCHEDULE_TIME` | `sun` / `03:00` | weekly run |
| `TZ` | `UTC` | time zone for the schedule |
| `RUN_ON_START` | `true` | run on start if no run finished in 7 days |
| `RATINGS_REFRESH_DAYS` | `7` | re-fetch ratings after |
| `REVIEWS_REFRESH_DAYS` | `30` | re-fetch first review page after |
| `RETRY_FAILED_DAYS` | `6` | retry failed movies after |
| `REVIEW_PAGES` | `1` | pages (12 reviews each) for a new movie |
| `REVIEW_PAGES_MAX` | `5` | gradual extension stops at this many pages |
| `EXTEND_PAGES_PER_RUN` | `100` | extra review pages per extension batch (`0` = off) |
| `EXTEND_EVERY_HOURS` | `6` | hours between extension batches (`0` = part of the weekly check) |
| `MAX_FILMS_PER_RUN` | `0` | cap on movies per run (`0` = no cap) |
| `REQUEST_DELAY` | `3` | seconds between requests |
| `API_HOST_PORT` | `8098` | host port of the API |
| `API_PORT` | `8098` | `0` turns the API off |
| `API_TOKEN` | – | require a token for the API |
| `PUID` / `PGID` | `1000` | owner of the files in `./data` |
| `CPU_LIMIT` / `MEM_LIMIT` | `0.5` / `256m` | container caps |

---

## Data files

Everything is stored in `./data`:

- **`letterboxd.db`**: SQLite database, the source of truth. Other apps can
  read it directly: mount `./data` read-only and open
  `file:/path/letterboxd.db?mode=ro`. The database is in WAL mode, so reading
  while the collector writes is safe on the same machine (not over a network
  share). Use the views; their columns follow the same stability rule as the API:
  - `v_movies`, one row per Jellyfin item: `jellyfin_id, title, year, tmdb_id,
    imdb_id, letterboxd_slug, letterboxd_url, in_library, status, rating_avg,
    rating_count, letterboxd_review_count, hist_0_5 … hist_5_0,
    reviews_stored, jellyfin_date_added, rating_updated_at, reviews_updated_at`
  - `v_reviews`, one row per review: `letterboxd_slug, tmdb_id, imdb_id,
    title, year, review_id, author, author_url, rating, liked, likes, spoiler,
    reviewed_on, text, review_url, fetched_at`
  - `meta`: `schema_version`
  - The internal tables (`library`, `films`, `ratings`, `reviews`, `runs`) may
    change between versions.

  ```sql
  SELECT rating_avg, rating_count FROM v_movies WHERE jellyfin_id = ?;
  SELECT author, rating, likes, text FROM v_reviews WHERE tmdb_id = ? ORDER BY likes DESC LIMIT 5;
  ```

- **`exports/movies.csv`**, **`exports/reviews.csv`**: the two views as CSV,
  rewritten after every run. They are UTF-8 with standard quoting. Review text
  can contain line breaks, so read them with a real CSV parser.

---

## Using it without Jellyfin

`collector.py` also works on its own with a movie list file:

```bash
pip install -r requirements.txt
python collector.py --input movies.example.json --out data
python collector.py --out data --status
```

Options: `--ratings-only`, `--no-histogram`, `--pages N`,
`--sort activity|entry-rating|entry-rating-lowest|added-earliest|default`,
`--max-reviews N`, `--refresh-days N`, `--force`, `--limit N`, `--delay S`.
`activity` (the default) is Letterboxd's "popular" order, which means
most-liked reviews first; `default` is newest first.

Input files:

- `.json`: a list of objects with `title`, `year` or `release_year`,
  `tmdb_id` or `id`, `imdb_id`, `slug` or `clean_title`.
- `.csv` / `.tsv`: the same columns.
- `.txt`: one TMDb id, IMDb id or Letterboxd URL per line.

The `LBXD_*` variables from `.env.example` apply here too. In addition,
`LBXD_COOKIES` takes a Cookie header from a logged-in browser and then uses
direct requests only. `LBXD_PROXY_TEMPLATE`, `LBXD_JINA_API_KEY` and
`LBXD_USER_AGENT` tune the fallback proxy and the request headers.


---

## License

[MIT](LICENSE). This project is not affiliated with Letterboxd or Jellyfin.
