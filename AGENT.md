# Agent guide: letterboxd-collector

Collects Letterboxd ratings, rating breakdowns and reviews for a Jellyfin movie
library, and serves them read-only. Jellyfin is only read, never written.

## Files

- `collector.py`: fetching (direct → FlareSolverr → reader proxy), parsing,
  SQLite storage, one-shot CLI. `process_film()` handles one movie and
  `fetch_review_page()` adds one extra review page.
- `service.py`: Jellyfin sync, work queue, weekly scheduler, CSV export,
  review-extension scheduler, views/schema (`init_schema`, `create_views`). This is the Docker entrypoint.
- `api.py`: read-only JSON API (stdlib `http.server`), started by `service.py`.
- `.env.example`: every setting with its default.
- `.github/workflows/image.yaml`: builds and pushes the multi-arch image
  `ghcr.io/<owner>/letterboxd-collector` (`:latest` + `:<sha>`) on pushes to
  `main` that touch the code or Dockerfile; also runnable manually.
- Data: `data/letterboxd.db`, `data/exports/{movies,reviews}.csv`.

## Contracts (don't break)

- The views `v_movies`, `v_reviews` and the API response fields may only gain
  columns/fields. Renaming or removing one requires bumping `SCHEMA_VERSION`
  in `service.py` and documenting it in the README.
- The database is WAL mode; readers open it read-only (`?mode=ro`).

## Checks after changes (no network needed)

```bash
python -m py_compile collector.py service.py api.py
python collector.py --out /tmp/lbxd-test --status
```

With network: `python collector.py --input movies.example.json --out /tmp/lbxd-test
--ratings-only --no-histogram --force` should report Inception ≈ 4.2 and
Parasite ≈ 4.5.

## Pitfalls

- Slugs may carry a year suffix (`parasite-2019`); take the slug from the
  canonical/final URL, not from the title.
- Review pages and `/csi/film/<slug>/rating-histogram/` are usually
  Cloudflare-protected; film pages usually aren't.
- A failed refresh never deletes stored reviews.
- Keep request volume low (`REQUEST_DELAY` ≥ 3).
