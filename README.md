# Movie Post-Credits & Easter Eggs

**Live app:** [https://movies.thewalawalas.com](https://movies.thewalawalas.com)

Search a movie, see whether it has a mid- or post-credits scene, and read easter eggs grounded in source articles. The site is a small same-origin frontend. The API, extract worker, and theater batch job live in this repo.

What is deployed can lag this branch. A production parity check is still in progress and is not a claim that the public site is running this commit.

## What it does

- Search with `GET /search?q=` or `GET /search?query=`, and open `GET /movie/{id}`.
- Collect universal movie metadata from TMDB (`keywords`, `credits`, `alternative_titles`, `external_ids`, `release_dates`) plus free Wikidata/Wikipedia APIs (plot, full cameo cast, production/costume/music sections).
- Merge authoritative post-credits verdicts from RunPee, AfterCredits, MediaStinger, TMDB keywords, and press articles (distinguishing confirmed yes, confirmed no, pre-release, and unverified).
- Discover articles via self-hosted `$0` SearXNG (with DDG/Brave HTML fallback), strip boilerplate cleanly with `trafilatura`, and extract structured post-credits + easter eggs via Ollama JSON Schema (`qwen3.6:35b-a3b` / `qwen4:35b-a3b` recommended on 64 GB CPU Linux).
- Verify every egg with verbatim evidence-quote grounding, multi-role cast checks, and cross-source deduplication.
- Queue extracts in Postgres (`FOR UPDATE SKIP LOCKED`), auto-refresh newly released or stale 0-egg titles, and export theater, trending, popular, recent, and on-demand lists for the frontend. `POST /movie/{id}/refresh` re-runs one title.

Reddit scraping and OpenAI are not on this path. `openai` remains a dependency, but extraction uses `OLLAMA_HOST` and `OLLAMA_MODEL`.

## Stack

- API: FastAPI, served by uvicorn (`src.api:app`, port 8000).
- Worker: `python -m src.extract_worker`.
- Batch: `python -m src.run_batch --mode theaters --export --upload` (also supports `--mode trending` for streaming/breakout hits).
- Search: self-hosted SearXNG (`kubernetes/searxng.yaml`, `$0`) or automatic DDG/Brave HTML fallback.
- Data: Postgres (`asyncpg`). Object storage: S3-compatible (MinIO or S3) via boto3.
- Frontend: static HTML and JavaScript. `frontend/config.js` uses the page origin. `frontend/nginx.conf` proxies API and object-storage paths.
- Telemetry: OpenTelemetry to Honeycomb when `HONEYCOMB_API_KEY` is set. Traces and logs mask credential-shaped values before they leave the process.

## Configure

Copy `.env.example` to `.env` and set values there or in the process environment. Do not commit `.env`.

Required for the API process:

- `TMDB_API_KEY` (or `TMDB_READ_ACCESS_TOKEN` for TMDB v4 reads)
- `DATABASE_URL`

Required for extract and batch, when you run those:

- `OLLAMA_HOST` and `OLLAMA_MODEL` (recommended for 64 GB CPU Linux: `qwen3.6:35b-a3b` or `qwen4:35b-a3b`; see `kubernetes/ollama-64gb-cpu.example.yaml`)
- `S3_ENDPOINT`, `S3_BUCKET` (default `movies`), `S3_ACCESS_KEY`, `S3_SECRET_KEY`

Optional:

- `SEARXNG_URL` (e.g. `http://searxng.movie-api.svc.cluster.local:8080` from `kubernetes/searxng.yaml`) and `SEARCH_PROVIDER` (`auto|searxng|serper|brave|html`)
- `OLLAMA_NUM_CTX` (default `24576`), `OLLAMA_NUM_PREDICT` (default `3072`), `OLLAMA_THINK` (default `false`)
- `PIPELINE_VERSION` (default `2`; bumping automatically re-queues legacy 0-egg rows on search)
- `CORS_ORIGINS` for browsers that are not same-origin
- `HONEYCOMB_API_KEY`, `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_SERVICE_NAME`
- `EXPORT_DIR` (default `./exports`)

Empty defaults do not point at a private host. If `OLLAMA_HOST` or `S3_ENDPOINT` is missing, extract and upload fail instead of using a built-in address.

## Run

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn src.api:app --host 0.0.0.0 --port 8000
```

Health check: `GET /health`.

In other terminals, with the same environment:

```bash
python -m src.extract_worker
python -m src.run_batch --mode theaters --export --upload
```

Tests use a local Postgres only when `TEST_DATABASE_URL` points at `127.0.0.1` or `localhost`. They do not call TMDB, Ollama, or a real object store.

```bash
pip install pytest
python3 -m pytest tests -q
```

## Images

The screenshots in `images/` are from an earlier UI. The current page is the static app under `frontend/`.
