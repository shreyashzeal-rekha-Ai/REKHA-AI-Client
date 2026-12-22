# RekhaAIClient

Standalone tenant client for **RekhaAIServer** and **RekhAIEdge**.

- Consumes alerts strictly from the tenant's own S3/MinIO/GCS bucket using `.json` commit-marker ordering (read-only credentials only), or via `GET /api/alerts?tenant_id=...&include_urls=true` for `read_write` tenants.
- Provides a local web dashboard (`127.0.0.1:8080`) with:
  1. **Alerts Viewer** — displays alert snapshots, clips, and metadata JSON, with camera filtering and on-demand bucket polling.
  2. **Zones & Features Editor** — interactive HTML5 canvas polygon drawer (`zones_json`), feature toggles (`enabled_features`), `mode`, and `fps_target` editor. Connects through **RekhaAIServer** / MediaMTX (never directly to an edge device's inbound ports), plus supports uploading a local camera snapshot so you can design & export zone configs before preview routes are live.

> **Companion Edge Repo:** The on-site CCTV publisher lives separately in `../RekhAIEdge`.
> Even when running both on the same machine for dev/testing, they stay strictly isolated (separate repos, `.venv`s, `.env`s, and processes).

## Quick Start

```bash
cd /home/admin2026/RekhaAIClient
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Edit .env with your tenant bucket credentials / optional RekhaAIServer routes

# Launch local dashboard (http://127.0.0.1:8080)
python -m tenant_client.web --env-file .env

# Or run the headless CLI alert poller
python -m tenant_client.main --env-file .env
```

## Connecting Zone Drawing & Feature Toggles to `RekhaAIServer`

Because `RekhAIEdge` only makes outbound connections to MediaMTX/`RekhaAIServer`, live previews and camera configuration always flow through `RekhaAIServer`:

1. Set `SERVER_API_URL` and `SERVER_API_TOKEN` in `.env`.
   - **Credential separation:** `SERVER_API_TOKEN` MUST be a tenant token (`rkt_...`). Do NOT use `X-Admin-Key` (`401` on `/api/cameras`) or an edge device token (`rkd_...`).
   - By default (`SERVER_AUTO_DISCOVER=true`), `RekhaAIClient` automatically checks `/.well-known/rekha-client.json`, `/api/client/config`, and `/openapi.json` to discover camera list, snapshot, config update, features (`GET /api/features`), and alerts routes.
   - Any explicit route in `.env` always overrides auto-discovery. Routes are cached for `SERVER_DISCOVERY_TTL_SEC` (`300s`), auto-refreshed on `404`/`405`, and refreshable via **Discover Routes** (`POST /api/ui/server/discover`).
   - **Duplicate `cam_id` across devices:** Pass/enter `Device ID` (`?device_id=...`) in the Camera Policy panel if two devices share a `cam_id` (otherwise the server returns `409 Conflict`).
   - **`PATCH` rules:** Omits `null`/unset fields (empty `{}` and `null`s return `422`), enforces `mode` in `relay | motion_gate | hybrid_edge_ai` and `fps_target` in `1..30`, and preserves extra top-level keys alongside `zones_json.zones`.
   - **Snapshots:** Timeout defaults to `15s` (≥ `10s`, above server's `8s` ffmpeg fallback). Displays `X-Snapshot-Source` (`ai_worker` vs `ffmpeg`) for debugging and treats HTTP `503` as a calm **"Waiting for stream…"** state while keeping auto-snapshot polling alive.
   - **Alerts:** With a `rkt_...` token, `RekhaAIServer` enforces `tenant_id` from the token automatically (so `?tenant_id=` is omitted to avoid accidental `403` mismatches). `write_only` tenants receive `403` on `?include_urls=true` by design — use S3/MinIO/GCS read-only keys instead.
   - **No CORS needed:** All API and snapshot calls are proxied server-side through `tenant_client/web.py`.
2. When you save zones/features to `RekhaAIServer`, the server bumps the camera's `config_version`. On the next heartbeat (~15s), `RekhAIEdge` receives the updated policy and reloads the stream automatically.
3. Because `stream_url_template` isn't advertised until HLS/WHEP is enabled behind HTTPS on MediaMTX, the UI defaults smoothly to snapshot polling (and still supports **Load Local Snapshot** offline).

## Running Tests
```bash
.venv/bin/pytest -v
```
