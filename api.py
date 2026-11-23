"""Read-only HTTP/JSON API over the Letterboxd collection.

Started by service.py in a background thread (port API_PORT, default 8098).
Reads letterboxd.db read-only; never triggers scraping.

  GET /                               endpoint list
  GET /health                         {"ok": true, "schema_version": 2, ...}
  GET /status                         collection progress + recent runs
  GET /movies                         list / batch lookup (see query params)
  GET /movies/{jellyfin_id}           one movie
  GET /movies/tmdb/{id}               one movie by TMDb id
  GET /movies/imdb/{id}               one movie by IMDb id (tt...)
  GET /movies/.../reviews             reviews for that movie

/movies query params (all optional):
  tmdb_id, imdb_id, jellyfin_id   comma-separated lists for batch lookup
  status                          ok | new | partial | failed | no_id
  q                               title substring
  min_rating, min_count           filter on rating_avg / rating_count
  sort                            title | rating | count | added   (prefix "-" = descending)
  limit (default 100, max 1000), offset
  reviews=N                       embed the N most-liked reviews per movie
  spoilers=0                      leave out reviews marked as spoilers

/reviews query params: limit (default 20, max 200), offset, spoilers=0, min_likes

If API_TOKEN is set, requests need "Authorization: Bearer <token>" or
"X-Api-Key: <token>" (except /health).
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

HIST_KEYS = ["0.5", "1.0", "1.5", "2.0", "2.5", "3.0", "3.5", "4.0", "4.5", "5.0"]
SORTS = {
    "title": "title COLLATE NOCASE",
    "rating": "rating_avg",
    "count": "rating_count",
    "added": "jellyfin_date_added",
}


class ApiError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _int(params: dict, name: str, default: int, lo: int, hi: int) -> int:
    raw = params.get(name, [str(default)])[-1]
    try:
        return max(lo, min(hi, int(raw)))
    except ValueError:
        raise ApiError(400, f"{name} must be an integer")


def _float(params: dict, name: str) -> float | None:
    raw = params.get(name, [""])[-1]
    if raw == "":
        return None
    try:
        return float(raw)
    except ValueError:
        raise ApiError(400, f"{name} must be a number")


def _list(params: dict, name: str) -> list[str]:
    out: list[str] = []
    for raw in params.get(name, []):
        out.extend(x.strip() for x in raw.split(",") if x.strip())
    return out


def _bool(params: dict, name: str, default: bool) -> bool:
    raw = params.get(name, [""])[-1].lower()
    if raw == "":
        return default
    return raw in {"1", "true", "yes", "on"}


class Api:
    def __init__(self, db_path: Path, token: str = ""):
        self.db_path = db_path
        self.token = token

    def connect(self) -> sqlite3.Connection:
        if not self.db_path.exists():
            raise ApiError(503, "database not created yet")
        db = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=10)
        db.row_factory = sqlite3.Row
        return db

    # -- shaping ------------------------------------------------------------

    @staticmethod
    def movie(row: sqlite3.Row) -> dict:
        hist = {k: row[f"hist_{k.replace('.', '_')}"] for k in HIST_KEYS}
        has_rating = row["rating_avg"] is not None
        return {
            "jellyfin_id": row["jellyfin_id"],
            "title": row["title"],
            "year": row["year"],
            "tmdb_id": row["tmdb_id"],
            "imdb_id": row["imdb_id"],
            "in_library": bool(row["in_library"]),
            "status": row["status"],
            "letterboxd": {
                "slug": row["letterboxd_slug"],
                "url": row["letterboxd_url"],
                "rating_avg": row["rating_avg"],
                "rating_count": row["rating_count"],
                "review_count": row["letterboxd_review_count"],
                "histogram": hist if has_rating and any(v is not None for v in hist.values()) else None,
            },
            "reviews_stored": row["reviews_stored"],
            "jellyfin_date_added": row["jellyfin_date_added"],
            "rating_updated_at": row["rating_updated_at"],
            "reviews_updated_at": row["reviews_updated_at"],
        }

    @staticmethod
    def review(row: sqlite3.Row) -> dict:
        return {
            "id": row["review_id"],
            "author": row["author"],
            "author_url": row["author_url"],
            "rating": row["rating"],
            "liked": bool(row["liked"]),
            "likes": row["likes"],
            "spoiler": bool(row["spoiler"]),
            "reviewed_on": row["reviewed_on"],
            "text": row["text"],
            "url": row["review_url"],
            "fetched_at": row["fetched_at"],
        }

    def reviews_for(self, db, slug: str | None, limit: int, offset: int = 0,
                    spoilers: bool = True, min_likes: int = 0) -> list[dict]:
        if not slug:
            return []
        sql = "SELECT * FROM v_reviews WHERE letterboxd_slug=? AND likes>=?"
        if not spoilers:
            sql += " AND spoiler=0"
        sql += " ORDER BY likes DESC LIMIT ? OFFSET ?"
        return [self.review(r) for r in db.execute(sql, (slug, min_likes, limit, offset))]

    # -- routes -------------------------------------------------------------

    def route(self, path: str, params: dict) -> dict | list:
        parts = [unquote(p) for p in path.strip("/").split("/") if p]
        if not parts:
            return {"endpoints": __doc__.strip().splitlines()}
        if parts == ["health"]:
            db = self.connect()
            version = db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            return {"ok": True, "schema_version": int(version[0]) if version else None}
        if parts == ["status"]:
            return self.status()
        if parts[0] != "movies":
            raise ApiError(404, "not found")
        if len(parts) == 1:
            return self.list_movies(params)

        want_reviews = parts[-1] == "reviews"
        key = parts[1:-1] if want_reviews else parts[1:]
        if len(key) == 1:
            where, value = "jellyfin_id=?", key[0]
        elif len(key) == 2 and key[0] == "tmdb":
            where, value = "tmdb_id=?", key[1]
        elif len(key) == 2 and key[0] == "imdb":
            where, value = "imdb_id=?", key[1]
        else:
            raise ApiError(404, "not found")
        db = self.connect()
        row = db.execute(
            f"SELECT * FROM v_movies WHERE {where} ORDER BY in_library DESC, "
            "rating_avg IS NULL LIMIT 1", (value,)
        ).fetchone()
        if not row:
            raise ApiError(404, "movie not in library")
        spoilers = _bool(params, "spoilers", True)
        if want_reviews:
            return {
                "movie": {"jellyfin_id": row["jellyfin_id"], "title": row["title"],
                          "year": row["year"], "tmdb_id": row["tmdb_id"]},
                "reviews": self.reviews_for(
                    db, row["letterboxd_slug"], _int(params, "limit", 20, 1, 200),
                    _int(params, "offset", 0, 0, 10**6), spoilers,
                    _int(params, "min_likes", 0, 0, 10**9)),
            }
        movie = self.movie(row)
        n = _int(params, "reviews", 0, 0, 200)
        if n:
            movie["reviews"] = self.reviews_for(db, row["letterboxd_slug"], n, 0, spoilers)
        return movie

    def list_movies(self, params: dict) -> dict:
        clauses, args = [], []
        for name in ("tmdb_id", "imdb_id", "jellyfin_id"):
            values = _list(params, name)
            if values:
                clauses.append(f"{name} IN ({','.join('?' * len(values))})")
                args.extend(values)
        if params.get("status"):
            statuses = _list(params, "status")
            clauses.append(f"status IN ({','.join('?' * len(statuses))})")
            args.extend(statuses)
        if params.get("q"):
            clauses.append("title LIKE ?")
            args.append(f"%{params['q'][-1]}%")
        min_rating = _float(params, "min_rating")
        if min_rating is not None:
            clauses.append("rating_avg >= ?")
            args.append(min_rating)
        min_count = _float(params, "min_count")
        if min_count is not None:
            clauses.append("rating_count >= ?")
            args.append(min_count)
        if not _bool(params, "include_removed", False):
            clauses.append("in_library = 1")
        where = " WHERE " + " AND ".join(clauses) if clauses else ""

        sort = params.get("sort", ["title"])[-1]
        desc = sort.startswith("-")
        column = SORTS.get(sort.lstrip("-"))
        if not column:
            raise ApiError(400, f"sort must be one of {', '.join(SORTS)} (prefix - for descending)")
        order = f" ORDER BY {column} IS NULL, {column} {'DESC' if desc else 'ASC'}"
        limit = _int(params, "limit", 100, 1, 1000)
        offset = _int(params, "offset", 0, 0, 10**6)

        db = self.connect()
        total = db.execute(f"SELECT COUNT(*) FROM v_movies{where}", args).fetchone()[0]
        rows = db.execute(f"SELECT * FROM v_movies{where}{order} LIMIT ? OFFSET ?",
                          (*args, limit, offset)).fetchall()
        n = _int(params, "reviews", 0, 0, 50)
        spoilers = _bool(params, "spoilers", True)
        items = []
        for row in rows:
            movie = self.movie(row)
            if n:
                movie["reviews"] = self.reviews_for(db, row["letterboxd_slug"], n, 0, spoilers)
            items.append(movie)
        return {"total": total, "limit": limit, "offset": offset, "items": items}

    def status(self) -> dict:
        db = self.connect()
        counts = {r[0] or "?": r[1] for r in db.execute(
            "SELECT status, COUNT(*) FROM library WHERE in_library=1 GROUP BY status")}
        runs = [dict(r) for r in db.execute(
            "SELECT id, started_at, finished_at, library_size, new_movies, processed, ok, "
            "failed, reviews_new FROM runs ORDER BY id DESC LIMIT 5")]
        try:
            extension_runs = [
                {**dict(r), "stopped_early": bool(r["stopped_early"])}
                for r in db.execute(
                    "SELECT id, started_at, finished_at, planned, pages, reviews_new, "
                    "stopped_early FROM extend_runs ORDER BY id DESC LIMIT 5")
            ]
        except sqlite3.OperationalError:  # database from before extension batches
            extension_runs = []
        review_pages = {
            str(r[0]): r[1] for r in db.execute(
                "SELECT COALESCE(review_pages,0), COUNT(DISTINCT film_slug) FROM library "
                "WHERE in_library=1 AND film_slug IS NOT NULL GROUP BY 1 ORDER BY 1")
        }
        return {
            "library": counts,
            "reviews_stored": db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0],
            "movies_with_rating": db.execute(
                "SELECT COUNT(*) FROM v_movies WHERE rating_avg IS NOT NULL AND in_library=1"
            ).fetchone()[0],
            "review_pages": review_pages,
            "runs": runs,
            "extension_runs": extension_runs,
        }


def make_handler(api: Api):
    class Handler(BaseHTTPRequestHandler):
        server_version = "letterboxd-collector-api"

        def _send(self, status: int, body: dict | list) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Access-Control-Allow-Origin", "*")
            self.end_headers()
            self.wfile.write(data)

        def _authorized(self, path: str) -> bool:
            if not api.token or path.rstrip("/") == "/health":
                return True
            auth = self.headers.get("Authorization", "")
            key = self.headers.get("X-Api-Key", "")
            return auth == f"Bearer {api.token}" or key == api.token

        def do_GET(self) -> None:  # noqa: N802
            url = urlparse(self.path)
            try:
                if not self._authorized(url.path):
                    raise ApiError(401, "missing or wrong API token")
                self._send(200, api.route(url.path, parse_qs(url.query)))
            except ApiError as exc:
                self._send(exc.status, {"error": str(exc)})
            except sqlite3.OperationalError as exc:
                self._send(503, {"error": f"database busy or not ready: {exc}"})
            except Exception as exc:  # never kill the server thread
                self._send(500, {"error": repr(exc)})

        def do_OPTIONS(self) -> None:  # noqa: N802
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "Authorization, X-Api-Key")
            self.end_headers()

        def log_message(self, fmt: str, *args) -> None:
            if os.environ.get("API_LOG", "0") in {"1", "true"}:
                super().log_message(fmt, *args)

    return Handler


def start_in_background(db_path: Path, port: int, token: str = "") -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", port), make_handler(Api(db_path, token)))
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, name="api", daemon=True).start()
    return server
