#!/usr/bin/env python3
"""Letterboxd data collector: fetching, parsing and storage.

As a CLI it takes a movie list file (JSON/CSV/TXT), resolves each film on
Letterboxd and stores its rating, rating breakdown and public reviews in
SQLite. service.py uses the same functions to collect a whole Jellyfin library
on a schedule.

Fetching tries a direct request first, then FlareSolverr (if configured), then
a public reader proxy as a last fallback.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import random
import re
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

import requests
from bs4 import BeautifulSoup

VERSION = "0.2.0"
USER_AGENT = os.environ.get(
    "LBXD_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
)
LETTERBOXD = "https://letterboxd.com"
PROXY_TEMPLATE = os.environ.get(
    "LBXD_PROXY_TEMPLATE", "https://r.jina.ai/{url}"
)
JINA_API_KEY = os.environ.get("LBXD_JINA_API_KEY", "")

DEFAULT_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
    "image/avif,image/webp,image/apng,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}

COOKIE_HEADER = os.environ.get("LBXD_COOKIES", "").strip()
DB_NAME = os.environ.get("LBXD_DB_NAME", "letterboxd.db").strip() or "letterboxd.db"
# Per-film JSON files (data/reviews/<slug>.json). Off by default: everything is
# in the SQLite database and the CSV exports.
EXPORT_FILM_JSON = os.environ.get("LBXD_EXPORT_FILM_JSON", "0").strip().lower() in {"1", "true", "yes", "on"}
FLARESOLVERR_URL = os.environ.get("LBXD_FLARESOLVERR_URL", "").strip().rstrip("/")
FLARESOLVERR_SESSION = os.environ.get("LBXD_FLARESOLVERR_SESSION", "lbxd").strip()
FLARESOLVERR_TIMEOUT = int(os.environ.get("LBXD_FLARESOLVERR_TIMEOUT", "60000"))
# Requests per FlareSolverr browser session before it is replaced with a fresh
# one. A long-lived Chromium keeps growing and can get OOM-killed mid-run.
# 0 disables recycling.
FLARESOLVERR_RECYCLE = int(os.environ.get("LBXD_FLARESOLVERR_RECYCLE", "40"))
DIRECT_COOLDOWN = int(os.environ.get("LBXD_DIRECT_COOLDOWN", "900"))  # seconds


class FetchBlocked(Exception):
    """HTTP 403/429: Cloudflare or rate limit."""


class FetchError(Exception):
    """Other fetch failure."""


@dataclass
class Movie:
    title: str = ""
    year: str = ""
    tmdb_id: str = ""
    imdb_id: str = ""
    slug: str = ""

    def key(self) -> str:
        if self.slug:
            return normalize_slug(self.slug)
        if self.tmdb_id:
            return f"tmdb:{self.tmdb_id}"
        if self.imdb_id:
            return f"imdb:{self.imdb_id}"
        return f"title:{self.title.lower()}|{self.year}"

    def label(self) -> str:
        return f"{self.title or self.slug or self.tmdb_id or self.imdb_id} ({self.year})" if self.year else (
            self.title or self.slug or self.tmdb_id or self.imdb_id
        )


@dataclass
class Film:
    slug: str
    title: str = ""
    year: str = ""
    tmdb_id: str = ""
    imdb_id: str = ""
    film_id: str = ""
    ratings: Any = None


@dataclass
class Review:
    review_id: str
    author: str
    author_url: str
    rating: float | None
    liked: bool
    reviewed_on: str
    text: str
    likes: int
    spoiler: bool
    source_url: str
    fetched_at: str = ""
    sort: str = ""
    page: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.review_id,
            "author": self.author,
            "author_url": self.author_url,
            "rating": self.rating,
            "liked": self.liked,
            "reviewed_on": self.reviewed_on,
            "text": self.text,
            "likes": self.likes,
            "spoiler": self.spoiler,
            "source_url": self.source_url,
            "sort": self.sort,
            "page": self.page,
            "fetched_at": self.fetched_at,
        }


@dataclass
class RatingStats:
    average: float | None = None
    rating_count: int = 0
    review_count: int = 0
    histogram: dict[str, int] = field(default_factory=dict)
    histogram_source: str = ""
    collected_at: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "average": self.average,
            "rating_count": self.rating_count,
            "review_count": self.review_count,
            "histogram": self.histogram,
            "histogram_source": self.histogram_source,
            "collected_at": self.collected_at,
        }


@dataclass
class RunStats:
    films_ok: int = 0
    films_failed: int = 0
    films_skipped: int = 0
    reviews_found: int = 0
    reviews_new: int = 0
    errors: list[str] = field(default_factory=list)


def normalize_slug(value: str) -> str:
    if not value:
        return ""
    value = value.strip().strip("/")
    value = re.sub(r"^https?://(?:www\.)?letterboxd\.com", "", value).strip("/")
    value = re.sub(r"^film/", "", value)
    return value.lower()


def parse_rating(stars: str) -> float | None:
    """'★★★★½' -> 4.5, '★★' -> 2.0, '' -> None."""
    if not stars:
        return None
    return stars.count("★") + (0.5 if "½" in stars else 0.0)


def parse_date(value: str) -> str:
    """Normalize various Letterboxd date formats to ISO YYYY-MM-DD where possible."""
    value = (value or "").strip()
    if not value:
        return ""
    try:
        return datetime.strptime(value, "%d %b %Y").date().isoformat()
    except ValueError:
        pass
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).date().isoformat()
    except ValueError:
        return value


def parse_aggregate(html: str) -> RatingStats:
    """Read the weighted average + rating counts from the film page JSON-LD."""
    stats = RatingStats(collected_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    soup = BeautifulSoup(html, "html.parser")
    for script in soup.find_all("script", type="application/ld+json"):
        raw = re.sub(r"/\*.*?\*/", "", script.get_text(), flags=re.S).strip()
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            continue
        for obj in data if isinstance(data, list) else [data]:
            if not isinstance(obj, dict):
                continue
            agg = obj.get("aggregateRating")
            if isinstance(agg, dict):
                try:
                    stats.average = float(agg.get("ratingValue"))
                except (TypeError, ValueError):
                    pass
                for src, dst in (("ratingCount", "rating_count"), ("reviewCount", "review_count")):
                    try:
                        setattr(stats, dst, int(str(agg.get(src, "0")).replace(",", "")))
                    except (TypeError, ValueError):
                        pass
                if stats.average is not None:
                    return stats
    # Fallback: regex over raw HTML if the JSON-LD layout changes.
    match = re.search(r'"ratingValue"\s*:\s*([\d.]+)', html)
    if match:
        stats.average = float(match.group(1))
    for key, attr in (("ratingCount", "rating_count"), ("reviewCount", "review_count")):
        match = re.search(rf'"{key}"\s*:\s*"?([\d,]+)"?', html)
        if match:
            setattr(stats, attr, int(match.group(1).replace(",", "")))
    return stats


def parse_histogram(html: str) -> dict[str, int]:
    """Extract per-half-star counts from the rating-histogram CSI fragment.

    Letterboxd renders the histogram as bar rows with rating + count
    attributes; we accept several known attribute spellings and fall back to
    matching rendered star glyphs followed by a count.
    """
    soup = BeautifulSoup(html, "html.parser")
    counts: dict[str, int] = {}

    # Current markup (2026): <a class="barcolumn" title="5,739 half-★ ratings (0%)">
    for tag in soup.select("a.barcolumn[title], .rating-histogram [title]"):
        match = re.match(r"\s*([\d,]+)\s+(half-★|[★½]+)\s+ratings?", tag.get("title", ""))
        if not match:
            continue
        stars = 0.5 if match.group(2) == "half-★" else parse_rating(match.group(2))
        if stars and 0 < stars <= 5:
            counts[f"{stars:.1f}"] = int(match.group(1).replace(",", ""))
    if counts:
        return counts

    for tag in soup.find_all(True):
        attrs = {k.lower(): str(v) for k, v in tag.attrs.items()}
        rating = ""
        for key in ("data-rating", "data-stars", "data-score", "data-value", "data-rating-value"):
            if key in attrs:
                rating = attrs[key]
                break
        if not rating:
            continue
        stars = parse_rating(rating) if "★" in rating or "½" in rating else None
        try:
            stars = float(rating) if stars is None else stars
        except ValueError:
            continue
        if stars is None or not 0 < stars <= 5:
            continue
        count = None
        for key in ("data-count", "data-votes", "data-total", "data-ratings"):
            if key in attrs:
                count = attrs[key]
                break
        if count is None:
            count = tag.get_text(" ", strip=True)
        match = re.search(r"([\d,\.]+)", count)
        if not match:
            continue
        try:
            value = int(match.group(1).replace(",", "").replace(".", ""))
        except ValueError:
            continue
        key = f"{stars:.1f}"
        counts[key] = max(counts.get(key, 0), value)

    # Text fallback: "★★★★★ 1,234,567" / "4.5 ★★★★½ 12,345"
    text = soup.get_text(" ", strip=True)
    for match in re.finditer(r"([0-5](?:\.5)?)\s*[★½]+\s*([\d][\d,\.]*)", text):
        value = match.group(2)
        try:
            counts[match.group(1)] = max(
                counts.get(match.group(1), 0), int(value.replace(",", "").replace(".", ""))
            )
        except ValueError:
            pass

    return {k: v for k, v in counts.items() if 0 < float(k) <= 5}


RATING_STEPS = [f"{i / 2:.1f}" for i in range(1, 11)]  # 0.5 .. 5.0


# ---------------------------------------------------------------------------
# Input loading
# ---------------------------------------------------------------------------

def load_movies(path: Path) -> list[Movie]:
    text = path.read_text(encoding="utf-8-sig")
    suffix = path.suffix.lower()
    movies: list[Movie] = []

    if suffix == ".json":
        data = json.loads(text)
        if isinstance(data, dict):
            data = data.get("movies", data.get("films", []))
        if not isinstance(data, list):
            raise ValueError("JSON input must be a list of movie objects")
        for row in data:
            if isinstance(row, str):
                movies.append(_movie_from_token(row))
                continue
            if not isinstance(row, dict):
                continue
            movies.append(
                Movie(
                    title=str(row.get("title") or row.get("name") or ""),
                    year=str(row.get("year") or row.get("release_year") or ""),
                    tmdb_id=str(row.get("tmdb_id") or row.get("id") or ""),
                    imdb_id=str(row.get("imdb_id") or ""),
                    slug=str(row.get("slug") or row.get("clean_title") or ""),
                )
            )
    elif suffix in {".csv", ".tsv"}:
        reader = csv.DictReader(text.splitlines(), delimiter="\t" if suffix == ".tsv" else ",")
        for row in reader:
            normalized = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            movies.append(
                Movie(
                    title=normalized.get("title", ""),
                    year=normalized.get("year") or normalized.get("release_year", ""),
                    tmdb_id=normalized.get("tmdb_id") or normalized.get("id", ""),
                    imdb_id=normalized.get("imdb_id", ""),
                    slug=normalized.get("slug") or normalized.get("clean_title", ""),
                )
            )
    else:
        for line in text.splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                movies.append(_movie_from_token(line))

    # Deduplicate on the most robust key available.
    seen: set[str] = set()
    unique: list[Movie] = []
    for m in movies:
        key = m.key()
        if key and key not in seen:
            seen.add(key)
            unique.append(m)
    return unique


def _movie_from_token(token: str) -> Movie:
    token = token.strip()
    if token.isdigit():
        return Movie(tmdb_id=token)
    if re.fullmatch(r"tt\d+", token, re.I):
        return Movie(imdb_id=token)
    if token.startswith("http") or "/" in token:
        return Movie(slug=normalize_slug(token))
    match = re.match(r"^(.*?)\s*\((\d{4})\)$", token)
    if match:
        return Movie(title=match.group(1).strip(), year=match.group(2))
    return Movie(title=token)


# ---------------------------------------------------------------------------
# Fetching (direct first, then optional FlareSolverr, then reader proxy)
# ---------------------------------------------------------------------------

class HtmlResponse:
    """Small response shim for the FlareSolverr backend."""

    def __init__(self, html: str, status: int, url: str):
        self.text = html
        self.status_code = status
        self.url = url


class Fetcher:
    def __init__(self, delay: float, timeout: int = 25, retries: int = 3):
        self.delay = delay
        self.timeout = timeout
        self.retries = retries
        self.session = requests.Session()
        headers = dict(DEFAULT_HEADERS)
        if COOKIE_HEADER:
            headers["Cookie"] = COOKIE_HEADER
        self.session.headers.update(headers)
        self._last_request = 0.0
        self._flare_requests = 0  # requests on the current FlareSolverr session
        self.backends_used: dict[str, int] = {}
        # Per URL category ("page", "reviews", "csi"): monotonic time until
        # which the direct route is skipped after a Cloudflare block.
        self._direct_paused_until: dict[str, float] = {}

    def close_flaresolverr_session(self) -> None:
        """Close our FlareSolverr browser session (one Chromium kept open for
        the whole run). Called at the end of a run and after session errors,
        so no browser sits idle between weekly runs."""
        if not (FLARESOLVERR_URL and FLARESOLVERR_SESSION):
            return
        self._flare_requests = 0
        try:
            requests.post(FLARESOLVERR_URL, json={
                "cmd": "sessions.destroy", "session": FLARESOLVERR_SESSION}, timeout=30)
        except requests.RequestException:
            pass

    @staticmethod
    def _category(url: str) -> str:
        if "/csi/" in url:
            return "csi"
        if "/reviews/" in url:
            return "reviews"
        return "page"

    def _skip_direct(self, url: str) -> bool:
        """True while the direct route is paused for this kind of URL."""
        if not FLARESOLVERR_URL or COOKIE_HEADER:
            return False
        return time.monotonic() < self._direct_paused_until.get(self._category(url), 0.0)

    def _pause_direct(self, url: str, reason: str) -> None:
        cat = self._category(url)
        if not self._skip_direct(url):
            print(f"    direct paused {DIRECT_COOLDOWN // 60} min for {cat} URLs ({reason})",
                  file=sys.stderr)
        self._direct_paused_until[cat] = time.monotonic() + DIRECT_COOLDOWN

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_request
        if elapsed < self.delay:
            time.sleep(self.delay - elapsed)
        self._last_request = time.monotonic()

    def _get(self, url: str, backend: str) -> HtmlResponse | requests.Response:
        self._throttle()
        if backend == "flaresolverr":
            payload: dict[str, Any] = {
                "cmd": "request.get", "url": url,
                "maxTimeout": FLARESOLVERR_TIMEOUT,
            }
            if FLARESOLVERR_SESSION:
                if FLARESOLVERR_RECYCLE and self._flare_requests >= FLARESOLVERR_RECYCLE:
                    self.close_flaresolverr_session()  # fresh browser, bounded memory
                payload["session"] = FLARESOLVERR_SESSION
                self._flare_requests += 1
            try:
                api = requests.post(
                    FLARESOLVERR_URL, json=payload,
                    timeout=FLARESOLVERR_TIMEOUT / 1000 + 30,
                )
                api.raise_for_status()
                data = api.json()
            except (requests.RequestException, ValueError):
                # FlareSolverr answers HTTP 500 when the browser tab died (e.g.
                # OOM kill), which used to skip the cleanup below and leave
                # the dead session in place for the rest of the run.
                self.close_flaresolverr_session()
                raise
            if data.get("status") != "ok":
                # A broken session (e.g. crashed Chromium) is replaced on the next try.
                self.close_flaresolverr_session()
                raise FetchError(f"FlareSolverr: {data.get('message', 'unknown error')}")
            solution = data.get("solution") or {}
            response = HtmlResponse(
                solution.get("response", ""),
                int(solution.get("status", 200)),
                solution.get("url", url),
            )
        elif backend == "direct":
            response = self.session.get(url, timeout=self.timeout, allow_redirects=True)
        else:
            headers = {"x-return-format": "html"}
            if JINA_API_KEY:
                headers["Authorization"] = f"Bearer {JINA_API_KEY}"
            target = PROXY_TEMPLATE.format(url=url)
            response = requests.get(
                target, headers=headers, timeout=max(self.timeout, 60), allow_redirects=True
            )
        self.last_url = response.url
        if response.status_code == 403 and "Just a moment" in response.text[:4000]:
            raise FetchBlocked(f"Cloudflare challenge ({backend})")
        if response.status_code == 429:
            raise FetchBlocked(f"Rate limited ({backend})")
        if response.status_code >= 400:
            raise FetchError(f"HTTP {response.status_code} ({backend})")
        return response

    def get(self, url: str) -> tuple[str, str]:
        """Return (html, backend). Tries direct, then the reader proxy."""
        if COOKIE_HEADER:
            backends = ("direct",)
        elif FLARESOLVERR_URL:
            backends = ("flaresolverr", "proxy") if self._skip_direct(url) else (
                "direct", "flaresolverr", "proxy")
        else:
            backends = ("direct", "proxy")
        last: Exception | None = None
        for backend in backends:
            for attempt in range(1, self.retries + 1):
                try:
                    html = self._get(url, backend).text
                    self.backends_used[backend] = self.backends_used.get(backend, 0) + 1
                    return html, backend
                except (FetchBlocked, FetchError, requests.RequestException) as exc:
                    last = exc
                    if backend == "direct" and isinstance(exc, FetchBlocked) and FLARESOLVERR_URL:
                        # Challenge/rate limit won't clear by retrying: pause direct
                        # for this URL kind and go straight to FlareSolverr.
                        self._pause_direct(url, str(exc))
                        break
                    if attempt < self.retries:
                        wait = min(30, 2 ** attempt + random.uniform(0, 1))
                        print(
                            f"    retry {attempt}/{self.retries} in {wait:.0f}s "
                            f"({backend}: {exc})",
                            file=sys.stderr,
                        )
                        time.sleep(wait)
            print(f"    {backend} unavailable; trying next backend for {url}", file=sys.stderr)
        raise FetchError(f"failed to fetch {url}: {last}")


def resolve_film(fetcher: Fetcher, movie: Movie) -> Film:
    """Resolve a Movie to a canonical Letterboxd film slug and metadata."""
    slug = normalize_slug(movie.slug)
    if not slug and movie.tmdb_id:
        slug = f"tmdb/{movie.tmdb_id}"
    elif not slug and movie.imdb_id:
        slug = f"imdb/{movie.imdb_id}"
    elif not slug and movie.title:
        raise FetchError(
            f"no slug or ID for '{movie.title}' — add tmdb_id, imdb_id or slug to the input"
        )

    url = f"{LETTERBOXD}/{slug}/"
    if not slug.startswith(("tmdb/", "imdb/")):
        url = f"{LETTERBOXD}/film/{slug}/"
    html, _ = fetcher.get(url)
    soup = BeautifulSoup(html, "html.parser")
    if soup.title and "just a moment" in soup.title.get_text(strip=True).lower():
        raise FetchError("Cloudflare challenge page returned")

    canonical = soup.find("link", rel="canonical")
    if canonical and canonical.get("href"):
        resolved = normalize_slug(canonical["href"])
        if resolved:
            slug = resolved
    final_url = getattr(fetcher, "last_url", "")
    match = re.search(r"letterboxd\.com/film/([^/]+)/", final_url)
    if match:
        slug = match.group(1).lower()

    film = Film(slug=slug, title=movie.title, year=movie.year,
                tmdb_id=movie.tmdb_id, imdb_id=movie.imdb_id,
                ratings=parse_aggregate(html))
    headline = soup.select_one("h1.headline-1, .headline-1")
    if headline and not film.title:
        film.title = headline.get_text(" ", strip=True)
    year_link = soup.select_one('a[href^="/films/year/"]')
    if year_link and not film.year:
        film.year = year_link.get_text(strip=True)
    for link in soup.select("[data-track-action]"):
        href = link.get("href") or ""
        action = (link.get("data-track-action") or "").lower()
        if action == "tmdb" and not film.tmdb_id:
            match = re.search(r"themoviedb\.org/movie/(\d+)", href)
            if match:
                film.tmdb_id = match.group(1)
        elif action == "imdb" and not film.imdb_id:
            match = re.search(r"imdb\.com/title/(tt\d+)", href, re.I)
            if match:
                film.imdb_id = match.group(1)
    if not film.slug:
        raise FetchError(f"could not resolve slug for {movie.label()}")
    return film


def parse_reviews(html: str, film: Film, sort: str, page: int) -> list[Review]:
    soup = BeautifulSoup(html, "html.parser")
    if soup.title and "just a moment" in soup.title.get_text(strip=True).lower():
        raise FetchError("Cloudflare challenge page returned")

    articles = soup.select("article.production-viewing")
    if not articles:
        articles = soup.select(".viewing-list .listitem article")
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    reviews: list[Review] = []

    for article in articles:
        body_el = article.select_one(".js-review-body") or article.select_one(".body-text.-prose")
        text = ""
        full_text_url = ""
        spoiler = False
        if body_el:
            text = body_el.get_text("\n", strip=True).strip()
            full_text_url = body_el.get("data-full-text-url") or ""
            spoiler = bool(
                body_el.select_one(".spoiler-warning")
                or "spoiler" in " ".join(body_el.get("class", [])).lower()
            )
        if not text:
            continue

        rating_el = article.select_one(".inline-rating svg[aria-label]")
        stars = rating_el.get("aria-label", "") if rating_el else ""
        rating = parse_rating(stars)

        author_el = article.select_one(".owner .displayname") or article.select_one("strong.displayname")
        author = author_el.get_text(strip=True) if author_el else ""
        avatar = article.select_one("a.avatar[href]")
        author_url = ""
        if avatar and avatar.get("href"):
            author_url = f"{LETTERBOXD}{avatar['href']}"
        elif author:
            author_url = f"{LETTERBOXD}/{author.lower().replace(' ', '-')}/"

        time_el = article.select_one("time.timestamp")
        reviewed_on = ""
        if time_el:
            reviewed_on = parse_date(time_el.get("datetime") or time_el.get_text(strip=True))

        likes_el = article.select_one(".like-link-target[data-count]")
        likes = 0
        if likes_el:
            try:
                likes = int(likes_el.get("data-count", "0"))
            except ValueError:
                pass

        review_id = ""
        if full_text_url:
            match = re.search(r"viewing:(\d+)", full_text_url)
            if match:
                review_id = match.group(1)
        if not review_id:
            review_id = f"{normalize_slug(author)}:{reviewed_on}:{text[:30]}"

        context = article.select_one("a.context[href]")
        source_url = f"{LETTERBOXD}{context['href']}" if context and context.get("href") else ""

        reviews.append(
            Review(
                review_id=review_id,
                author=author,
                author_url=author_url,
                rating=rating,
                liked=bool(article.select_one("svg.inline-liked")),
                reviewed_on=reviewed_on,
                text=text,
                likes=likes,
                spoiler=spoiler,
                source_url=source_url,
                fetched_at=fetched_at,
                sort=sort,
                page=page,
            )
        )
    return reviews


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

class Store:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.review_dir = data_dir / "reviews"
        db_path = data_dir / DB_NAME
        legacy = data_dir / "reviews.sqlite3"
        if not db_path.exists() and legacy.exists():
            # pre-0.2 file name; move the WAL/SHM files too or recent writes are lost
            for suffix in ("-wal", "-shm"):
                side = Path(str(legacy) + suffix)
                if side.exists():
                    side.rename(Path(str(db_path) + suffix))
            legacy.rename(db_path)
        self.db = sqlite3.connect(db_path, timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(
            """
            CREATE TABLE IF NOT EXISTS films (
                slug TEXT PRIMARY KEY,
                title TEXT, year TEXT, tmdb_id TEXT, imdb_id TEXT,
                resolved_at TEXT, last_review_fetch TEXT, status TEXT, error TEXT
            );
            CREATE TABLE IF NOT EXISTS reviews (
                film_slug TEXT, review_id TEXT, author TEXT, author_url TEXT,
                rating REAL, liked INTEGER, reviewed_on TEXT, text TEXT,
                likes INTEGER, spoiler INTEGER, source_url TEXT,
                fetched_at TEXT, sort TEXT, page INTEGER,
                PRIMARY KEY (film_slug, review_id)
            );
            CREATE INDEX IF NOT EXISTS idx_reviews_film ON reviews(film_slug);
            CREATE TABLE IF NOT EXISTS ratings (
                film_slug TEXT PRIMARY KEY,
                average REAL, rating_count INTEGER, review_count INTEGER,
                histogram TEXT, histogram_source TEXT, collected_at TEXT
            );
            """
        )
        self.db.commit()

    def get_film(self, slug: str) -> sqlite3.Row | None:
        return self.db.execute("SELECT * FROM films WHERE slug=?", (slug,)).fetchone()

    def upsert_film(self, film: Film, status: str, error: str = "", reviews_fetched: bool = False) -> None:
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        existing = self.get_film(film.slug)
        last_fetch = now if reviews_fetched else (existing["last_review_fetch"] if existing else None)
        self.db.execute(
            """INSERT INTO films (slug,title,year,tmdb_id,imdb_id,resolved_at,last_review_fetch,status,error)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(slug) DO UPDATE SET
                 title=excluded.title, year=excluded.year,
                 tmdb_id=COALESCE(NULLIF(excluded.tmdb_id,''),films.tmdb_id),
                 imdb_id=COALESCE(NULLIF(excluded.imdb_id,''),films.imdb_id),
                 last_review_fetch=COALESCE(excluded.last_review_fetch,films.last_review_fetch),
                 status=excluded.status, error=excluded.error""",
            (film.slug, film.title, film.year, film.tmdb_id, film.imdb_id,
             now, last_fetch, status, error),
        )
        self.db.commit()

    def save_reviews(self, film: Film, reviews: list[Review]) -> int:
        count = "SELECT COUNT(*) FROM reviews WHERE film_slug=?"
        before = self.db.execute(count, (film.slug,)).fetchone()[0]
        for review in reviews:
            self.db.execute(
                """INSERT INTO reviews (film_slug,review_id,author,author_url,rating,liked,
                       reviewed_on,text,likes,spoiler,source_url,fetched_at,sort,page)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(film_slug,review_id) DO UPDATE SET
                     text=excluded.text, likes=excluded.likes,
                     rating=excluded.rating, fetched_at=excluded.fetched_at""",
                (film.slug, review.review_id, review.author, review.author_url,
                 review.rating, int(review.liked), review.reviewed_on, review.text,
                 review.likes, int(review.spoiler), review.source_url,
                 review.fetched_at, review.sort, review.page),
            )
        self.db.commit()
        return self.db.execute(count, (film.slug,)).fetchone()[0] - before

    def save_ratings(self, film: Film) -> None:
        r = film.ratings
        if not r:
            return
        self.db.execute(
            """INSERT INTO ratings (film_slug,average,rating_count,review_count,
                   histogram,histogram_source,collected_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(film_slug) DO UPDATE SET
                 average=COALESCE(excluded.average,ratings.average),
                 rating_count=COALESCE(NULLIF(excluded.rating_count,0),ratings.rating_count),
                 review_count=COALESCE(NULLIF(excluded.review_count,0),ratings.review_count),
                 histogram=CASE WHEN excluded.histogram != '{}' THEN excluded.histogram
                                ELSE ratings.histogram END,
                 histogram_source=excluded.histogram_source,
                 collected_at=excluded.collected_at""",
            (film.slug, r.average, r.rating_count, r.review_count,
             json.dumps(r.histogram), r.histogram_source, r.collected_at),
        )
        self.db.commit()

    def export_film(self, film: Film, reviews: list[Review]) -> Path | None:
        if not EXPORT_FILM_JSON:
            return None
        self.review_dir.mkdir(parents=True, exist_ok=True)
        payload = {
            "film": {
                "slug": film.slug,
                "title": film.title,
                "year": film.year,
                "tmdb_id": film.tmdb_id,
                "imdb_id": film.imdb_id,
                "letterboxd_url": f"{LETTERBOXD}/film/{film.slug}/",
            },
            "collected_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "aggregate_ratings": film.ratings.as_dict() if film.ratings else None,
            "review_count": len(reviews),
            "reviews": [r.as_dict() for r in reviews],
        }
        safe = re.sub(r"[^a-z0-9_-]+", "-", film.slug.lower()).strip("-") or "unknown"
        path = self.review_dir / f"{safe}.json"
        if not reviews and path.exists():
            try:
                previous = json.loads(path.read_text(encoding="utf-8"))
                reviews = [
                    Review(
                        review_id=r["id"], author=r.get("author", ""),
                        author_url=r.get("author_url", ""), rating=r.get("rating"),
                        liked=bool(r.get("liked")), reviewed_on=r.get("reviewed_on", ""),
                        text=r.get("text", ""), likes=int(r.get("likes") or 0),
                        spoiler=bool(r.get("spoiler")), source_url=r.get("source_url", ""),
                        fetched_at=r.get("fetched_at", ""), sort=r.get("sort", ""),
                        page=int(r.get("page") or 0),
                    )
                    for r in previous.get("reviews", [])
                ]
            except (ValueError, KeyError, TypeError):
                pass
        payload["review_count"] = len(reviews)
        payload["reviews"] = [r.as_dict() for r in reviews]
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    def load_film(self, slug: str) -> Film | None:
        """Rebuild a Film (with stored ratings) from the database."""
        row = self.get_film(slug)
        if not row:
            return None
        film = Film(slug=slug, title=row["title"] or "", year=row["year"] or "",
                    tmdb_id=row["tmdb_id"] or "", imdb_id=row["imdb_id"] or "")
        r = self.db.execute("SELECT * FROM ratings WHERE film_slug=?", (slug,)).fetchone()
        if r:
            film.ratings = RatingStats(
                average=r["average"], rating_count=r["rating_count"] or 0,
                review_count=r["review_count"] or 0,
                histogram=json.loads(r["histogram"] or "{}"),
                histogram_source=r["histogram_source"] or "",
                collected_at=r["collected_at"] or "",
            )
        return film

    def reviews_for(self, film_slug: str) -> list[Review]:
        rows = self.db.execute(
            "SELECT * FROM reviews WHERE film_slug=? ORDER BY likes DESC, reviewed_on DESC",
            (film_slug,),
        ).fetchall()
        return [
            Review(
                review_id=r["review_id"], author=r["author"], author_url=r["author_url"],
                rating=r["rating"], liked=bool(r["liked"]), reviewed_on=r["reviewed_on"],
                text=r["text"], likes=r["likes"], spoiler=bool(r["spoiler"]),
                source_url=r["source_url"], fetched_at=r["fetched_at"],
                sort=r["sort"], page=r["page"],
            )
            for r in rows
        ]

    def status(self) -> None:
        films = self.db.execute("SELECT COUNT(*) FROM films").fetchone()[0]
        reviews = self.db.execute("SELECT COUNT(*) FROM reviews").fetchone()[0]
        rated = self.db.execute(
            "SELECT COUNT(*), ROUND(AVG(average),2) FROM ratings WHERE average IS NOT NULL"
        ).fetchone()
        print(f"films in store: {films}\nreviews in store: {reviews}")
        print(f"films with aggregate score: {rated[0]} (mean of scores: {rated[1]})")
        for row in self.db.execute(
            """SELECT f.slug,f.title,f.status,r.average,r.rating_count,r.histogram
               FROM films f LEFT JOIN ratings r ON r.film_slug=f.slug
               ORDER BY f.slug LIMIT 20"""
        ):
            hist = json.loads(row["histogram"] or "{}")
            hist_summary = ",".join(f"{k}:{v:,}" for k, v in hist.items() if v) or "-"
            print(
                f"  {row['slug']:<32} {row['status']:<8} "
                f"avg={row['average']} n={row['rating_count'] or 0:,} | {hist_summary}"
            )


# ---------------------------------------------------------------------------
# Collection
# ---------------------------------------------------------------------------

@dataclass
class FilmResult:
    film: Film | None = None
    reviews_found: int = 0
    reviews_new: int = 0
    ok: bool = False
    error: str = ""


def fetch_review_page(
    fetcher: Fetcher, store: Store, slug: str, page: int, sort: str = "activity"
) -> tuple[int, int]:
    """Fetch one extra review page for an already-resolved film.

    Returns (reviews_on_page, newly_inserted). Raises on fetch failure.
    """
    film = store.load_film(slug) or Film(slug=slug)
    suffix = "reviews/" if sort == "default" else f"reviews/by/{sort}/"
    if page > 1:
        suffix += f"page/{page}/"
    html, backend = fetcher.get(f"{LETTERBOXD}/film/{slug}/{suffix}")
    reviews = parse_reviews(html, film, sort, page)
    inserted = store.save_reviews(film, reviews) if reviews else 0
    print(f"    page {page}: {len(reviews)} reviews via {backend} ({inserted} new)")
    if reviews:
        store.export_film(film, store.reviews_for(slug))
    return len(reviews), inserted


def process_film(
    fetcher: Fetcher,
    store: Store,
    movie: Movie,
    *,
    out_dir: Path,
    ratings_only: bool = False,
    histogram: bool = True,
    pages: int = 1,
    sort: str = "activity",
    max_reviews: int = 30,
) -> FilmResult:
    """Resolve one movie, store its aggregate rating (+histogram) and reviews."""
    result = FilmResult()
    try:
        film = resolve_film(fetcher, movie)
        if not film.slug:
            raise FetchError("empty slug after resolution")
    except Exception as exc:
        result.error = f"resolve failed: {exc}"
        print(f"    {result.error}", file=sys.stderr)
        return result
    result.film = film
    store.upsert_film(film, "resolved")

    # Aggregate score (from the film page's JSON-LD) is the primary data.
    ratings = film.ratings or RatingStats(
        collected_at=datetime.now(timezone.utc).isoformat(timespec="seconds")
    )
    if histogram:
        hist_url = f"{LETTERBOXD}/csi/film/{film.slug}/rating-histogram/"
        try:
            html, backend = fetcher.get(hist_url)
            hist = parse_histogram(html)
            cf_page = "Just a moment" in html[:3000]
            if hist:
                ratings.histogram = {step: hist.get(step, 0) for step in RATING_STEPS}
                ratings.histogram_source = f"csi:{backend}"
            elif cf_page:
                ratings.histogram_source = "blocked: Cloudflare challenge"
            else:
                ratings.histogram_source = "unparsed"
                debug_dir = out_dir / "debug"
                debug_dir.mkdir(parents=True, exist_ok=True)
                (debug_dir / f"{film.slug}-histogram.html").write_text(html, encoding="utf-8")
        except Exception as exc:
            ratings.histogram_source = f"blocked: {exc}"
    film.ratings = ratings
    store.save_ratings(film)
    print(
        f"    aggregate: {ratings.average}/5 from {ratings.rating_count:,} ratings "
        f"({ratings.review_count:,} reviews); histogram: {ratings.histogram_source or 'off'}"
    )

    all_reviews: list[Review] = []
    seen_ids: set[str] = set()
    fetch_error = ""
    for page in range(1, pages + 1) if not ratings_only else ():
        suffix = "reviews/" if sort == "default" else f"reviews/by/{sort}/"
        if page > 1:
            suffix += f"page/{page}/"
        url = f"{LETTERBOXD}/film/{film.slug}/{suffix}"
        try:
            html, backend = fetcher.get(url)
            reviews = parse_reviews(html, film, sort, page)
            print(f"    page {page}: {len(reviews)} reviews via {backend}")
            for review in reviews:
                if review.review_id not in seen_ids:
                    seen_ids.add(review.review_id)
                    all_reviews.append(review)
        except Exception as exc:
            fetch_error = str(exc)
            print(f"    page {page} FAILED: {fetch_error}", file=sys.stderr)
            break
        if len(all_reviews) >= max_reviews or len(reviews) < 12:
            break

    all_reviews = all_reviews[:max_reviews]
    inserted = store.save_reviews(film, all_reviews) if all_reviews else 0
    has_aggregate = ratings.average is not None
    status = "ok" if (all_reviews or has_aggregate) else ("blocked" if fetch_error else "empty")
    store.upsert_film(film, status, fetch_error, reviews_fetched=bool(all_reviews))
    if all_reviews or has_aggregate:
        # Export everything collected for this film so far (reviews accumulate
        # across refreshes); falls back to the previous JSON if none stored.
        path = store.export_film(film, store.reviews_for(film.slug))
        if path:
            print(f"    exported data -> {path}")
    if all_reviews:
        print(f"    stored {len(all_reviews)} reviews ({inserted} new)")
    elif not ratings_only:
        print("    no reviews collected; existing data left untouched")
    result.ok = has_aggregate or bool(all_reviews)
    result.reviews_found = len(all_reviews)
    result.reviews_new = inserted
    result.error = fetch_error
    return result


def collect(args: argparse.Namespace) -> RunStats:
    movies = load_movies(Path(args.input))
    if args.limit:
        movies = movies[: args.limit]
    print(f"Loaded {len(movies)} unique movies from {args.input}")
    store = Store(Path(args.out))
    fetcher = Fetcher(delay=args.delay, timeout=args.timeout, retries=args.retries)
    stats = RunStats()
    cutoff = datetime.now(timezone.utc) - timedelta(days=args.refresh_days)

    for index, movie in enumerate(movies, 1):
        print(f"[{index}/{len(movies)}] {movie.label()}")
        cached = store.get_film(normalize_slug(movie.slug)) if movie.slug else None
        last = cached["last_review_fetch"] if cached else None
        if last and not args.force:
            try:
                fetched = datetime.fromisoformat(last)
                if fetched > cutoff:
                    print(f"    skipped (fetched {last})")
                    stats.films_skipped += 1
                    continue
            except ValueError:
                pass

        res = process_film(
            fetcher, store, movie, out_dir=Path(args.out),
            ratings_only=args.ratings_only, histogram=args.histogram,
            pages=args.pages, sort=args.sort, max_reviews=args.max_reviews,
        )
        if res.ok:
            stats.films_ok += 1
        else:
            stats.films_failed += 1
        stats.reviews_found += res.reviews_found
        stats.reviews_new += res.reviews_new
        if res.error:
            label = res.film.slug if res.film else movie.label()
            stats.errors.append(f"{label}: {res.error}")

    print("\nSummary:")
    print(f"  films ok={stats.films_ok} failed={stats.films_failed} skipped={stats.films_skipped}")
    print(f"  reviews found={stats.reviews_found} new/updated={stats.reviews_new}")
    print(f"  fetch backends: {fetcher.backends_used}")
    fetcher.close_flaresolverr_session()
    if stats.errors:
        print(f"  errors ({len(stats.errors)}):")
        for err in stats.errors[:20]:
            print(f"    - {err}")
    return stats


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--input", help="JSON/CSV/TXT file with movies (tmdb_id, imdb_id or Letterboxd slug)")
    parser.add_argument("--out", default="data", help="data directory (default: data)")
    parser.add_argument("--sort", default="activity",
                        choices=["activity", "entry-rating", "entry-rating-lowest",
                                 "added-earliest", "default"],
                        help="review sort order (default: activity = most liked; default = newest)")
    parser.add_argument("--ratings-only", action="store_true",
                        help="collect only aggregate score and histogram (no review pages)")
    parser.add_argument("--histogram", dest="histogram", action="store_true", default=True,
                        help="fetch per-half-star rating histogram (default: on)")
    parser.add_argument("--no-histogram", dest="histogram", action="store_false",
                        help="skip the histogram endpoint")
    parser.add_argument("--pages", type=int, default=1, help="review pages per film (12 reviews/page)")
    parser.add_argument("--max-reviews", type=int, default=30, help="max reviews stored per film")
    parser.add_argument("--delay", type=float, default=3.0, help="seconds between HTTP requests")
    parser.add_argument("--timeout", type=int, default=25, help="HTTP timeout in seconds")
    parser.add_argument("--retries", type=int, default=2, help="retries per fetch backend")
    parser.add_argument("--refresh-days", type=int, default=7, help="skip films fetched more recently")
    parser.add_argument("--force", action="store_true", help="ignore refresh age and refetch")
    parser.add_argument("--limit", type=int, help="process only the first N movies")
    parser.add_argument("--status", action="store_true", help="print store contents and exit")
    parser.add_argument("--version", action="version", version=f"letterboxd-collector {VERSION}")
    return parser


def main() -> int:
    args = build_parser().parse_args()
    if args.status:
        Store(Path(args.out)).status()
        return 0
    if not args.input:
        print("error: --input is required (or use --status)", file=sys.stderr)
        return 2
    if not Path(args.input).is_file():
        print(f"error: input file not found: {args.input}", file=sys.stderr)
        return 2
    collect(args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
