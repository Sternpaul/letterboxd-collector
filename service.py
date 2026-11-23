#!/usr/bin/env python3
"""Jellyfin -> Letterboxd collection service.

Reads the movie library from Jellyfin (read-only), then collects Letterboxd
ratings and reviews for it using collector.py. Two schedules:

Weekly check (SCHEDULE_DAY / SCHEDULE_TIME):
  * movies new to the library get the full treatment (score, histogram, reviews);
  * known movies get their score refreshed every RATINGS_REFRESH_DAYS and their
    reviews every REVIEWS_REFRESH_DAYS;
  * movies that failed last time are retried on the next run;
  * movies removed from Jellyfin are kept in the store but flagged.

Review extension (every EXTEND_EVERY_HOURS, default 6): a batch of
EXTEND_PAGES_PER_RUN more most-liked review pages, until every movie has
REVIEW_PAGES_MAX pages. EXTEND_EVERY_HOURS=0 runs it at the end of the weekly
check instead. Both share one lock, so they never run at the same time.

Commands:
  service.py daemon     run on schedule forever (container default)
  service.py run-once   weekly check now (sync + collect), then exit
  service.py extend     one review extension batch now, then exit
  service.py sync       only refresh the Jellyfin movie list
  service.py status     print library / collection progress
  service.py export     rewrite exports/movies.csv + exports/reviews.csv now
  service.py api        serve only the JSON API (no collection)

The daemon also serves a read-only JSON API on API_PORT (default 8098), see api.py.

Nothing is ever written to Jellyfin.
"""

from __future__ import annotations

import argparse
import contextlib
import csv
import os
import signal
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

import collector as lb


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default).strip()


def env_int(name: str, default: int) -> int:
    try:
        return int(env(name, str(default)))
    except ValueError:
        return default


def env_bool(name: str, default: bool) -> bool:
    value = env(name, "").lower()
    if not value:
        return default
    return value in {"1", "true", "yes", "on"}


@dataclass
class Config:
    data_dir: Path
    jellyfin_url: str
    jellyfin_api_key: str
    jellyfin_user_id: str
    schedule_day: int          # 0=Mon .. 6=Sun
    schedule_time: str         # "HH:MM"
    tz: ZoneInfo
    run_on_start: bool
    ratings_refresh_days: int
    reviews_refresh_days: int
    retry_failed_days: int
    max_films_per_run: int
    pages: int
    review_pages_max: int
    extend_pages_per_run: int
    extend_every_hours: float   # 0 = extend only at the end of the weekly run
    max_reviews: int
    sort: str
    histogram: bool
    delay: float

    @classmethod
    def from_env(cls) -> "Config":
        days = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]
        day = env("SCHEDULE_DAY", "sun").lower()[:3]
        return cls(
            data_dir=Path(env("DATA_DIR", "/data")),
            jellyfin_url=env("JELLYFIN_URL", "http://host.docker.internal:8096").rstrip("/"),
            jellyfin_api_key=env("JELLYFIN_API_KEY"),
            jellyfin_user_id=env("JELLYFIN_USER_ID"),
            schedule_day=days.index(day) if day in days else 6,
            schedule_time=env("SCHEDULE_TIME", "03:00"),
            tz=ZoneInfo(env("TZ", "UTC") or "UTC"),
            run_on_start=env_bool("RUN_ON_START", True),
            ratings_refresh_days=env_int("RATINGS_REFRESH_DAYS", 7),
            reviews_refresh_days=env_int("REVIEWS_REFRESH_DAYS", 30),
            retry_failed_days=env_int("RETRY_FAILED_DAYS", 6),
            max_films_per_run=env_int("MAX_FILMS_PER_RUN", 0),
            pages=env_int("REVIEW_PAGES", 1),
            review_pages_max=env_int("REVIEW_PAGES_MAX", 5),
            extend_pages_per_run=env_int("EXTEND_PAGES_PER_RUN", 100),
            extend_every_hours=max(0.0, float(env("EXTEND_EVERY_HOURS", "6") or 0)),
            max_reviews=env_int("MAX_REVIEWS", 30),
            sort=env("REVIEW_SORT", "activity"),
            histogram=env_bool("HISTOGRAM", True),
            delay=float(env("REQUEST_DELAY", "3") or 3),
        )


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def log(msg: str) -> None:
    print(f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


# ---------------------------------------------------------------------------
# Store extension: library table + run log (same SQLite file as collector)
# ---------------------------------------------------------------------------

def init_schema(store: lb.Store) -> None:
    store.db.executescript(
        """
        CREATE TABLE IF NOT EXISTS library (
            jellyfin_id TEXT PRIMARY KEY,
            title TEXT, year TEXT, tmdb_id TEXT, imdb_id TEXT,
            date_added TEXT, first_seen TEXT, last_seen TEXT,
            in_library INTEGER DEFAULT 1,
            film_slug TEXT,
            last_attempt TEXT, last_ratings TEXT, last_reviews TEXT,
            status TEXT, error TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_library_slug ON library(film_slug);
        CREATE TABLE IF NOT EXISTS runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT, finished_at TEXT,
            library_size INTEGER, new_movies INTEGER,
            processed INTEGER, ok INTEGER, failed INTEGER, reviews_new INTEGER,
            note TEXT
        );
        CREATE TABLE IF NOT EXISTS extend_runs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            started_at TEXT, finished_at TEXT,
            planned INTEGER, pages INTEGER, reviews_new INTEGER,
            stopped_early INTEGER DEFAULT 0
        );
        """
    )
    cols = {r[1] for r in store.db.execute("PRAGMA table_info(library)")}
    if "review_pages" not in cols:
        store.db.execute("ALTER TABLE library ADD COLUMN review_pages INTEGER DEFAULT 0")
        # Films collected before this column existed already have page 1.
        store.db.execute("UPDATE library SET review_pages=1 WHERE last_reviews IS NOT NULL")
    store.db.commit()
    create_views(store.db)


SCHEMA_VERSION = 2

HIST_COLS = ",\n".join(
    f"""    CAST(json_extract(r.histogram, '$."{k}"') AS INTEGER) AS hist_{k.replace('.', '_')}"""
    for k in ("0.5", "1.0", "1.5", "2.0", "2.5", "3.0", "3.5", "4.0", "4.5", "5.0")
)

# Stable read contract for other projects. Column names here only ever get
# added to, never renamed or removed; bump SCHEMA_VERSION when they change.
VIEWS = {
    "v_movies": f"""
CREATE VIEW v_movies AS
SELECT
    l.jellyfin_id,
    l.title,
    CAST(NULLIF(l.year, '') AS INTEGER) AS year,
    NULLIF(l.tmdb_id, '') AS tmdb_id,
    NULLIF(l.imdb_id, '') AS imdb_id,
    l.film_slug AS letterboxd_slug,
    CASE WHEN l.film_slug IS NOT NULL
         THEN 'https://letterboxd.com/film/' || l.film_slug || '/' END AS letterboxd_url,
    l.in_library,
    l.status,
    r.average AS rating_avg,
    r.rating_count,
    r.review_count AS letterboxd_review_count,
{HIST_COLS},
    (SELECT COUNT(*) FROM reviews rv WHERE rv.film_slug = l.film_slug) AS reviews_stored,
    l.date_added AS jellyfin_date_added,
    r.collected_at AS rating_updated_at,
    l.last_reviews AS reviews_updated_at
FROM library l
LEFT JOIN ratings r ON r.film_slug = l.film_slug
""",
    "v_reviews": """
CREATE VIEW v_reviews AS
SELECT
    rv.film_slug AS letterboxd_slug,
    NULLIF(f.tmdb_id, '') AS tmdb_id,
    NULLIF(f.imdb_id, '') AS imdb_id,
    f.title,
    CAST(NULLIF(f.year, '') AS INTEGER) AS year,
    rv.review_id,
    rv.author,
    rv.author_url,
    rv.rating,
    rv.liked,
    rv.likes,
    rv.spoiler,
    rv.reviewed_on,
    rv.text,
    rv.source_url AS review_url,
    rv.fetched_at
FROM reviews rv
LEFT JOIN films f ON f.slug = rv.film_slug
""",
}


def create_views(db) -> None:
    db.execute("CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)")
    for name, sql in VIEWS.items():
        db.execute(f"DROP VIEW IF EXISTS {name}")
        db.execute(sql)
    db.execute("INSERT OR REPLACE INTO meta VALUES ('schema_version', ?)", (str(SCHEMA_VERSION),))
    db.commit()


def export_csv(cfg: "Config", store: lb.Store) -> None:
    """Write exports/movies.csv and exports/reviews.csv (atomic replace)."""
    out = cfg.data_dir / "exports"
    out.mkdir(parents=True, exist_ok=True)
    for name, query in (
        ("movies", "SELECT * FROM v_movies ORDER BY title, year"),
        ("reviews", "SELECT * FROM v_reviews ORDER BY letterboxd_slug, likes DESC"),
    ):
        cur = store.db.execute(query)
        tmp = out / f".{name}.csv.tmp"
        with open(tmp, "w", encoding="utf-8", newline="") as fh:
            writer = csv.writer(fh)
            writer.writerow([c[0] for c in cur.description])
            rows = 0
            for row in cur:
                writer.writerow(row)
                rows += 1
        os.replace(tmp, out / f"{name}.csv")
        log(f"Exported {rows} rows -> exports/{name}.csv")


# ---------------------------------------------------------------------------
# Jellyfin (read-only)
# ---------------------------------------------------------------------------

def fetch_jellyfin_movies(cfg: Config) -> list[dict]:
    if not cfg.jellyfin_api_key:
        raise SystemExit("JELLYFIN_API_KEY is not set (Jellyfin Dashboard -> API Keys)")
    headers = {
        "Authorization": f'MediaBrowser Token="{cfg.jellyfin_api_key}"',
        "Accept": "application/json",
    }
    base = f"{cfg.jellyfin_url}/Users/{cfg.jellyfin_user_id}/Items" if cfg.jellyfin_user_id \
        else f"{cfg.jellyfin_url}/Items"
    items: list[dict] = []
    start, page = 0, 500
    while True:
        resp = requests.get(
            base,
            headers=headers,
            params={
                "IncludeItemTypes": "Movie",
                "Recursive": "true",
                "Fields": "ProviderIds,DateCreated,ProductionYear",
                "StartIndex": start,
                "Limit": page,
                "SortBy": "DateCreated",
                "SortOrder": "Descending",
            },
            timeout=60,
        )
        resp.raise_for_status()
        data = resp.json()
        batch = data.get("Items", [])
        items.extend(batch)
        start += len(batch)
        if not batch or start >= data.get("TotalRecordCount", 0):
            break
    return items


def sync_library(cfg: Config, store: lb.Store) -> tuple[int, int]:
    """Mirror Jellyfin's movie list into the `library` table. Returns (size, new)."""
    items = fetch_jellyfin_movies(cfg)
    now = iso(now_utc())
    db = store.db
    known = {r[0] for r in db.execute("SELECT jellyfin_id FROM library")}
    new = 0
    seen_ids = set()
    for it in items:
        jid = it.get("Id")
        if not jid:
            continue
        seen_ids.add(jid)
        prov = {k.lower(): v for k, v in (it.get("ProviderIds") or {}).items()}
        row = (
            it.get("Name", ""), str(it.get("ProductionYear") or ""),
            str(prov.get("tmdb") or ""), str(prov.get("imdb") or ""),
            it.get("DateCreated", ""), now,
        )
        if jid in known:
            db.execute(
                """UPDATE library SET title=?, year=?, tmdb_id=?, imdb_id=?, date_added=?,
                       last_seen=?, in_library=1 WHERE jellyfin_id=?""",
                (*row, jid),
            )
        else:
            new += 1
            db.execute(
                """INSERT INTO library (title,year,tmdb_id,imdb_id,date_added,last_seen,
                       jellyfin_id,first_seen,in_library,status)
                   VALUES (?,?,?,?,?,?,?,?,1,'new')""",
                (*row, jid, now),
            )
    gone = known - seen_ids
    for jid in gone:
        db.execute("UPDATE library SET in_library=0 WHERE jellyfin_id=?", (jid,))
    db.commit()
    log(f"Jellyfin: {len(items)} movies ({new} new, {len(gone)} no longer in library)")
    return len(items), new


# ---------------------------------------------------------------------------
# Work queue
# ---------------------------------------------------------------------------

def older_than(value: str | None, days: int, ref: datetime) -> bool:
    if not value:
        return True
    try:
        return datetime.fromisoformat(value) < ref - timedelta(days=days)
    except ValueError:
        return True


def build_queue(cfg: Config, store: lb.Store) -> list[tuple[str, dict]]:
    """Return [(mode, row)] where mode is 'full' or 'ratings'. New movies first."""
    ref = now_utc()
    rows = store.db.execute(
        "SELECT * FROM library WHERE in_library=1 ORDER BY date_added DESC"
    ).fetchall()
    new, retry, reviews, ratings = [], [], [], []
    # Films can appear twice in Jellyfin (versions/editions); collect once per ID.
    seen_keys: set[str] = set()
    for r in rows:
        key = r["tmdb_id"] or r["imdb_id"] or r["jellyfin_id"]
        if key in seen_keys:
            continue
        seen_keys.add(key)
        row = dict(r)
        if not (r["tmdb_id"] or r["imdb_id"]):
            continue  # nothing to match on; shown as no_id in status
        if r["status"] == "new" or not r["last_attempt"]:
            new.append(("full", row))
        elif r["status"] != "ok":
            if older_than(r["last_attempt"], cfg.retry_failed_days, ref):
                retry.append(("full", row))
        elif older_than(r["last_reviews"], cfg.reviews_refresh_days, ref):
            reviews.append(("full", row))
        elif older_than(r["last_ratings"], cfg.ratings_refresh_days, ref):
            ratings.append(("ratings", row))
    # Oldest refreshes first so work spreads evenly if a run is capped.
    reviews.sort(key=lambda x: x[1]["last_reviews"] or "")
    ratings.sort(key=lambda x: x[1]["last_ratings"] or "")
    queue = new + retry + reviews + ratings
    log(f"Queue: {len(new)} new, {len(retry)} retry, {len(reviews)} review refresh, "
        f"{len(ratings)} score refresh")
    if cfg.max_films_per_run and len(queue) > cfg.max_films_per_run:
        queue = queue[: cfg.max_films_per_run]
        log(f"Capped to {len(queue)} films this run (MAX_FILMS_PER_RUN)")
    return queue


def mark_no_id(store: lb.Store) -> None:
    store.db.execute(
        """UPDATE library SET status='no_id', error='no TMDb/IMDb id in Jellyfin'
           WHERE in_library=1 AND COALESCE(tmdb_id,'')='' AND COALESCE(imdb_id,'')=''"""
    )
    store.db.commit()


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def run_lock(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    path = data_dir / ".collector.lock"
    handle = open(path, "w")
    try:
        import fcntl
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("another collection run is already in progress")
    except ImportError:  # Windows dev runs
        pass
    try:
        yield
    finally:
        handle.close()


def run_once(cfg: Config) -> None:
    with run_lock(cfg.data_dir):
        store = lb.Store(cfg.data_dir)
        init_schema(store)
        started = iso(now_utc())
        cur = store.db.execute("INSERT INTO runs (started_at) VALUES (?)", (started,))
        run_id = cur.lastrowid
        store.db.commit()

        size, new = sync_library(cfg, store)
        mark_no_id(store)
        queue = build_queue(cfg, store)
        fetcher = lb.Fetcher(delay=cfg.delay)
        ok = failed = reviews_new = 0

        try:
            for index, (mode, row) in enumerate(queue, 1):
                movie = lb.Movie(title=row["title"], year=row["year"],
                                 tmdb_id=row["tmdb_id"], imdb_id=row["imdb_id"])
                log(f"[{index}/{len(queue)}] {mode:<7} {movie.label()}")
                res = lb.process_film(
                    fetcher, store, movie, out_dir=cfg.data_dir,
                    ratings_only=(mode == "ratings"), histogram=cfg.histogram,
                    pages=cfg.pages, sort=cfg.sort, max_reviews=cfg.max_reviews,
                )
                ts = iso(now_utc())
                reviews_done = mode == "full" and not res.error
                status = "ok" if res.ok and (mode == "ratings" or reviews_done) else (
                    "partial" if res.ok else "failed")
                store.db.execute(
                    """UPDATE library SET film_slug=COALESCE(?,film_slug), last_attempt=?,
                           last_ratings=CASE WHEN ? THEN ? ELSE last_ratings END,
                           last_reviews=CASE WHEN ? THEN ? ELSE last_reviews END,
                           review_pages=CASE WHEN ? THEN MAX(COALESCE(review_pages,0),?)
                                        ELSE review_pages END,
                           status=?, error=?
                       WHERE (tmdb_id!='' AND tmdb_id=?) OR (imdb_id!='' AND imdb_id=?)
                          OR jellyfin_id=?""",
                    (res.film.slug if res.film else None, ts,
                     res.ok, ts, reviews_done, ts, reviews_done, cfg.pages, status, res.error,
                     row["tmdb_id"], row["imdb_id"], row["jellyfin_id"]),
                )
                store.db.commit()
                ok += res.ok
                failed += not res.ok
                reviews_new += res.reviews_new

            extended = 0
            if cfg.extend_every_hours <= 0:
                # No separate extension schedule: extend at the end of the weekly run.
                extended, ext_new, _, _ = extend_reviews(cfg, store, fetcher)
                reviews_new += ext_new
        finally:
            # One Chromium is kept open for the whole run; close it afterwards so
            # nothing sits in memory until next week (also on crash/stop).
            fetcher.close_flaresolverr_session()

        note = f"extended_pages={extended} backends={fetcher.backends_used}"
        store.db.execute(
            """UPDATE runs SET finished_at=?, library_size=?, new_movies=?, processed=?,
                   ok=?, failed=?, reviews_new=?, note=? WHERE id=?""",
            (iso(now_utc()), size, new, len(queue), ok, failed, reviews_new, note, run_id),
        )
        store.db.commit()
        log(f"Run done: {len(queue)} processed, {ok} ok, {failed} failed, "
            f"{reviews_new} new reviews; {note}")
        export_csv(cfg, store)


def extend_reviews(cfg: Config, store: lb.Store,
                   fetcher: lb.Fetcher) -> tuple[int, int, int, bool]:
    """Fetch one more most-liked review page for up to EXTEND_PAGES_PER_RUN films.

    Films with the fewest pages go first, so coverage grows evenly until every
    film has REVIEW_PAGES_MAX pages (12 reviews each).
    Returns (pages_done, new_reviews, pages_planned, stopped_early).
    """
    if cfg.extend_pages_per_run <= 0:
        return 0, 0, 0, False
    rows = store.db.execute(
        """SELECT film_slug, MAX(COALESCE(review_pages,0)) AS pages, MIN(title) AS title
           FROM library
           WHERE in_library=1 AND status='ok' AND film_slug IS NOT NULL
             AND COALESCE(review_pages,0) BETWEEN 1 AND ?
           GROUP BY film_slug
           ORDER BY pages ASC, MAX(date_added) DESC
           LIMIT ?""",
        (cfg.review_pages_max - 1, cfg.extend_pages_per_run),
    ).fetchall()
    if not rows:
        return 0, 0, 0, False
    log(f"Extending reviews: {len(rows)} films get one more page "
        f"(max {cfg.review_pages_max} pages = {cfg.review_pages_max * 12} reviews)")
    done = new_total = fails = 0
    stopped = False
    for index, r in enumerate(rows, 1):
        page = r["pages"] + 1
        log(f"[extend {index}/{len(rows)}] {r['title']} page {page}")
        try:
            found, new = lb.fetch_review_page(fetcher, store, r["film_slug"], page, cfg.sort)
            fails = 0
        except Exception as exc:
            fails += 1
            log(f"    extend failed: {exc}")
            if fails >= 5:
                log("    5 failures in a row; stopping until the next extension batch")
                stopped = True
                break
            continue
        # A short page means Letterboxd has no more reviews for this film.
        pages = page if found >= 12 else cfg.review_pages_max
        store.db.execute("UPDATE library SET review_pages=? WHERE film_slug=?",
                         (pages, r["film_slug"]))
        store.db.commit()
        done += 1
        new_total += new
    return done, new_total, len(rows), stopped


def extend_once(cfg: Config) -> None:
    """One extension batch on its own (EXTEND_EVERY_HOURS schedule or `extend`)."""
    with run_lock(cfg.data_dir):
        store = lb.Store(cfg.data_dir)
        init_schema(store)
        cur = store.db.execute("INSERT INTO extend_runs (started_at) VALUES (?)",
                               (iso(now_utc()),))
        run_id = cur.lastrowid
        store.db.commit()
        fetcher = lb.Fetcher(delay=cfg.delay)
        try:
            done, new, planned, stopped = extend_reviews(cfg, store, fetcher)
        finally:
            fetcher.close_flaresolverr_session()
        store.db.execute(
            """UPDATE extend_runs SET finished_at=?, planned=?, pages=?, reviews_new=?,
                   stopped_early=? WHERE id=?""",
            (iso(now_utc()), planned, done, new, int(stopped), run_id),
        )
        store.db.commit()
        if planned:
            log(f"Extension done: {done}/{planned} pages, {new} new reviews"
                + ("; stopped early (blocked), next batch retries" if stopped else ""))
            if done:
                export_csv(cfg, store)
        else:
            log("Extension: every movie already has all its review pages")


def last_extend_finished(cfg: Config) -> datetime | None:
    store = lb.Store(cfg.data_dir)
    init_schema(store)
    row = store.db.execute("SELECT MAX(finished_at) FROM extend_runs").fetchone()
    store.db.close()
    return datetime.fromisoformat(row[0]) if row and row[0] else None


def next_extend_at(cfg: Config) -> datetime | None:
    """When the next extension batch is due; None if it only runs weekly."""
    if cfg.extend_every_hours <= 0 or cfg.extend_pages_per_run <= 0:
        return None
    last = last_extend_finished(cfg)
    if last is None:
        return now_utc()
    return last + timedelta(hours=cfg.extend_every_hours)


def last_finished_run(cfg: Config) -> datetime | None:
    store = lb.Store(cfg.data_dir)
    init_schema(store)
    row = store.db.execute(
        "SELECT MAX(finished_at) FROM runs WHERE finished_at IS NOT NULL"
    ).fetchone()
    store.db.close()
    return datetime.fromisoformat(row[0]) if row and row[0] else None


def next_run_after(cfg: Config, ref: datetime) -> datetime:
    hh, mm = (int(x) for x in cfg.schedule_time.split(":"))
    local = ref.astimezone(cfg.tz)
    candidate = local.replace(hour=hh, minute=mm, second=0, microsecond=0)
    candidate += timedelta(days=(cfg.schedule_day - local.weekday()) % 7)
    if candidate <= local:
        candidate += timedelta(days=7)
    return candidate


def fmt_local(cfg: Config, dt: datetime) -> str:
    return dt.astimezone(cfg.tz).strftime("%a %Y-%m-%d %H:%M %Z")


def daemon(cfg: Config) -> None:
    day = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"][cfg.schedule_day]
    extend = (f"review extension every {cfg.extend_every_hours:g} h "
              f"({cfg.extend_pages_per_run} pages per batch)"
              if next_extend_at(cfg) is not None else "review extension with the weekly run")
    log(f"Service started; weekly check on {day} {cfg.schedule_time} {cfg.tz.key}; {extend}")
    last = last_finished_run(cfg)
    if cfg.run_on_start and (last is None or last < now_utc() - timedelta(days=7)):
        log("No completed run in the last 7 days -> running now")
        safe_run(cfg)
    # After an extension attempt, wait at least this long before the next one,
    # so a skipped or failing batch can't retry in a tight loop.
    ext_not_before = now_utc()
    while True:
        now = now_utc()
        next_main = next_run_after(cfg, now)
        next_ext = next_extend_at(cfg)
        if next_ext is not None:
            next_ext = max(next_ext, ext_not_before)
        if next_ext is not None and next_ext < next_main:
            target, job = next_ext, "extend"
        else:
            target, job = next_main, "main"
        log(f"Next weekly check: {fmt_local(cfg, next_main)}"
            + (f"; next review extension: {fmt_local(cfg, next_ext)}" if next_ext else ""))
        while (remaining := (target - now_utc()).total_seconds()) > 0:
            time.sleep(min(remaining, 3600))
        if job == "main":
            safe_run(cfg)
        else:
            safe_extend(cfg)
            ext_not_before = now_utc() + timedelta(minutes=10)


def safe_run(cfg: Config) -> None:
    try:
        run_once(cfg)
    except SystemExit as exc:
        log(f"Run skipped: {exc}")
    except Exception as exc:  # keep the daemon alive; next week retries
        log(f"Run FAILED: {exc!r}")


def safe_extend(cfg: Config) -> None:
    try:
        extend_once(cfg)
    except SystemExit as exc:
        log(f"Extension skipped: {exc}")
    except Exception as exc:  # keep the daemon alive; the next batch retries
        log(f"Extension FAILED: {exc!r}")


def status(cfg: Config) -> None:
    store = lb.Store(cfg.data_dir)
    init_schema(store)
    db = store.db
    print("Library:")
    for row in db.execute(
        """SELECT COALESCE(status,'?') s, COUNT(*) n FROM library WHERE in_library=1
           GROUP BY s ORDER BY n DESC"""
    ):
        print(f"  {row['s']:<10} {row['n']}")
    gone = db.execute("SELECT COUNT(*) FROM library WHERE in_library=0").fetchone()[0]
    if gone:
        print(f"  (removed from Jellyfin: {gone})")
    print()
    store.status()
    pages = db.execute(
        """SELECT COALESCE(review_pages,0) p, COUNT(DISTINCT film_slug) n FROM library
           WHERE in_library=1 AND film_slug IS NOT NULL GROUP BY p ORDER BY p"""
    ).fetchall()
    print("\nReview pages per film (12 reviews/page): "
          + ", ".join(f"{r['p']}p={r['n']}" for r in pages))
    print("\nRecent runs:")
    for r in db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 5"):
        print(f"  #{r['id']} {r['started_at']} -> {r['finished_at'] or 'running/aborted'} "
              f"processed={r['processed']} ok={r['ok']} failed={r['failed']} "
              f"new_reviews={r['reviews_new']}")
    print("\nRecent review extension batches:")
    for r in db.execute("SELECT * FROM extend_runs ORDER BY id DESC LIMIT 5"):
        print(f"  #{r['id']} {r['started_at']} -> {r['finished_at'] or 'running/aborted'} "
              f"pages={r['pages']}/{r['planned']} new_reviews={r['reviews_new']}"
              + (" (stopped early)" if r["stopped_early"] else ""))
    nxt = next_extend_at(cfg)
    if nxt is not None:
        print(f"  next batch due: {fmt_local(cfg, nxt)}")
    print("\nRecent failures:")
    for r in db.execute(
        """SELECT title, year, status, error FROM library
           WHERE in_library=1 AND status IN ('failed','partial') ORDER BY last_attempt DESC LIMIT 10"""
    ):
        print(f"  {r['title']} ({r['year']}) [{r['status']}] {r['error']}")


def start_api(cfg: Config) -> None:
    """Serve the read-only JSON API (api.py) in a background thread."""
    port = env_int("API_PORT", 8098)
    if port <= 0:
        return
    store = lb.Store(cfg.data_dir)  # make sure DB, tables and views exist first
    init_schema(store)
    store.db.close()
    import api
    api.start_in_background(cfg.data_dir / lb.DB_NAME, port, env("API_TOKEN"))
    log(f"API listening on :{port}{' (token required)' if env('API_TOKEN') else ''}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", default="daemon",
                        choices=["daemon", "run-once", "extend", "sync", "status", "export", "api"])
    args = parser.parse_args()
    # As PID 1 in a container, SIGTERM is ignored unless handled.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    cfg = Config.from_env()
    cfg.data_dir.mkdir(parents=True, exist_ok=True)
    if args.command == "daemon":
        start_api(cfg)
        daemon(cfg)
    elif args.command == "api":  # API only, no collection
        start_api(cfg)
        signal.pause()
    elif args.command == "run-once":
        run_once(cfg)
    elif args.command == "extend":
        extend_once(cfg)
    elif args.command == "sync":
        store = lb.Store(cfg.data_dir)
        init_schema(store)
        sync_library(cfg, store)
        mark_no_id(store)
    elif args.command == "export":
        store = lb.Store(cfg.data_dir)
        init_schema(store)
        export_csv(cfg, store)
    else:
        status(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
