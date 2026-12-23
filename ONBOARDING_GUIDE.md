# Rekha AI — Complete Setup & Tenant Onboarding Guide

End-to-end guide for starting **RekhAIEdge** and **RekhaAIClient**, creating tenants on **RekhaAIServer**, configuring AWS S3 alert delivery, adding cameras, and managing `.env` configs.

---

## Architecture Overview

```mermaid
flowchart LR
  CAM["LAN / USB Cameras"] --> EDGE["RekhAIEdge\n(edge.main)"]
  EDGE -- "HTTPS: pair & heartbeat\n(https://api.rekhaai.com)" --> SRV["RekhaAIServer\n(Cloudflare Tunnel)"]
  EDGE -- "SRT ingest via Tailscale\n(srt://100.86.230.91:18890)" --> MTX["MediaMTX\n(Server)"]
  MTX --> SRV
  SRV -- "Write alerts (.jpg, .json)\nwrite-only IAM" --> S3["AWS S3 Bucket\n(prefix: <tenant_id>/)"]
  S3 -- "Read-only polling\n(list/get *.json)" --> CLI["RekhaAIClient\n(tenant_client.web :8080)"]
  CLI -- "HTTPS proxy: cameras,\nsnapshots, config, features" --> SRV
```

### Credential Separation (Important)

Never mix credentials across roles:

| Credential | Prefix / Header | Where it belongs | Permissions |
|---|---|---|---|
| **Admin Key** | `X-Admin-Key: <ADMIN_KEY>` | Operator / `https://api.rekhaai.com/admin/` | Tenant, storage, device, camera & token management (`401` on `/api/cameras`) |
| **Tenant API Token** | `Authorization: Bearer rkt_...` | `RekhaAIClient` (`SERVER_API_TOKEN`) | `/api/cameras`, `/api/cameras/{cam_id}/snapshot`, `/api/cameras/{cam_id}/config`, `/api/features`, `/api/alerts` |
| **Edge Device Token** | `Authorization: Bearer rkd_...` | `RekhAIEdge` (`data/state.json`, auto-saved on pairing) | `/api/edge/heartbeat`, MediaMTX stream publish (`<tenant_id>/<device_id>/<cam_id>`) |
| **AWS Write Key / Role** | Server storage config | `RekhaAIServer` only | Put objects + verify probe in tenant's bucket/prefix |
| **AWS Read-Only Key** | `AWS_ACCESS_KEY_ID` / `AWS_SECRET_ACCESS_KEY` | `RekhaAIClient` (`.env`) | `s3:ListBucket` + `s3:GetObject` on tenant prefix only |

> **Isolation rules:**
> - **RekhAIEdge** never holds S3 credentials, never exposes inbound ports, and never uploads local LAN camera passwords.
> - **RekhaAIClient** always talks to `RekhaAIServer` (never directly to an edge device).
> - Both repos stay isolated (separate directories, `.venv`s, `.env`s, and processes) even when run on the same machine.

---

## Prerequisites

1. **Server reachable over Cloudflare HTTPS** (no Tailscale needed on client or for edge control plane):
   ```bash
   curl -i https://api.rekhaai.com/health
   # Expect: HTTP/2 200 and {"ok":true,...}

   curl -i https://api.rekhaai.com/.well-known/rekha-client.json
   # Expect: HTTP/2 200 JSON manifest of client routes
   ```
2. **Edge machine requirements (`RekhAIEdge`):**
   - Python 3.11+ and `ffmpeg` / `ffprobe` installed.
   - System clock synced so Cloudflare TLS certificates validate cleanly:
     ```bash
     timedatectl status
     # Confirm systemd-timesyncd (or chrony) is active
     ```
   - **Tailscale connected** on the edge box for video streaming (`primary.ingest_url` is currently `srt://100.86.230.91:18890`, and `primary.rtsps_url` is disabled until `ingest.rekhaai.com` DNS/RTSPS is enabled).
3. **Client machine requirements (`RekhaAIClient`):**
   - Python 3.11+ (or Docker).
   - Any internet connection (no Tailscale required).
   - **No CORS setup needed** for `RekhaAIClient`'s built-in dashboard (`tenant_client/web.py` proxies all calls server-side). *(CORS on `RekhaAIServer` is only needed if a separate browser SPA calls `api.rekhaai.com` directly.)*
4. **Cloudflare client notes:**
   - Always use `https://api.rekhaai.com` (never `http://`, which can redirect and drop `POST` bodies).
   - Keep TLS verification enabled (`verify=True`).
   - Send a proper `User-Agent` header (already built into both repos: `rekha-edge/1.0` and `rekha-client/1.0`).

---

## Where to Get Every Key, Token, URL & Env Variable

Use this lookup table whenever filling out `.env`, `local_cameras.yaml`, or Admin API calls:

### 1. Server URLs & Admin Credentials

| Value / Env Var | Example | Where to Get It |
|---|---|---|
| `SERVER_API_URL` / `BOOTSTRAP_API_URL` | `https://api.rekhaai.com` | **Cloudflare Tunnel / DNS** configured in front of `RekhaAIServer` (always `https://`, no port). Verify with `curl -i https://api.rekhaai.com/health`. |
| `BOOTSTRAP_BACKUP_API_URL` | `http://100.86.230.91:18080` | **Tailscale Admin Console** (`Machines` → server's `100.x.y.z` Tailscale IP) + Caddy/API port (`:18080`, or `:15050` direct on loopback/LAN). Keep only as failover on edge. |
| `ingest_url` (SRT, auto-fetched) | `srt://100.86.230.91:18890` | Returned automatically by `RekhaAIServer` in `endpoints.primary.ingest_url` on pair/heartbeat (saved to `data/state.json`). Uses the server's Tailscale IP + MediaMTX SRT UDP port (`18890`). |
| `Admin UI URL` | `https://api.rekhaai.com/admin/` | Hosted directly on `RekhaAIServer` under `/admin/`. |
| `X-Admin-Key` (`ADMIN_KEY`) | *(secret string)* | **RekhaAIServer operator** (configured in the server's own `.env` / secrets manager). Never put this in `RekhaAIClient` or `RekhAIEdge`. |
| `SERVER_STREAM_URL_TEMPLATE` | *(usually blank)* | Optional HLS/WHEP live-stream URL template from MediaMTX (once exposed over HTTPS). Leave blank to use server-proxied snapshots and auto-discovery (`/.well-known/rekha-client.json`). |

### 2. Tenant, Device & Camera Credentials / IDs

| Value / Env Var | Example | Where to Get It |
|---|---|---|
| `EXPECTED_TENANT_ID` / `TENANT_ID` | `tenant_a`, `acme_hq` | Created in **Admin UI** (`https://api.rekhaai.com/admin/`) or returned by `POST /api/tenants` (`GET /api/tenants` lists existing IDs). |
| `SERVER_API_TOKEN` (`rkt_...`) | `rkt_xxxxxxxx...` | **Admin UI → Tenant → API Tokens**, or `POST /api/tenants/{tenant_id}/tokens`. Shown **once** on creation — copy immediately into `RekhaAIClient/.env`. |
| `PAIRING_CODE` | *(one-time code)* | **Admin UI → Tenant → Pairing Codes**, or `POST /api/tenants/{tenant_id}/pairing-codes`. Paste into `RekhAIEdge/.env` for first boot only, then remove after pairing succeeds. |
| `device_token` (`rkd_...`) | `rkd_xxxxxxxx...` | **Auto-generated by server** during `POST /api/edge/pair` and written automatically to `RekhAIEdge/data/state.json` (mode `0600`). Do not paste manually or reuse in `RekhaAIClient`. |
| `DEVICE_ID` | `dev_1ae506884ed07955` | After edge pairs, read from `curl -sS http://127.0.0.1:9108/healthz` (`device_id` field), `RekhAIEdge/data/state.json`, or `GET /api/tenants/{tenant_id}/devices` (with `X-Admin-Key`). |
| `CAM_ID` | `cam_a1`, `gate_front` | **You choose this slug** (letters/numbers/underscores). Use the **exact same string** as the key in `RekhAIEdge/config/local_cameras.yaml` and in `PUT /api/tenants/{tenant_id}/devices/{device_id}/cameras/{cam_id}`. |
| `enabled_features` values | `["intrusion"]` | Returned dynamically by `GET https://api.rekhaai.com/api/features` (with `rkt_...` token) or shown in the dashboard's **Zones & Features** panel. |

### 3. AWS S3 (or MinIO / GCS) Storage Values

| Value / Env Var | Example | Where to Get It |
|---|---|---|
| `BUCKET_NAME` | `esstest-bucket` *(or `<alias>-s3alias`)* | **AWS Console → S3 → Buckets** (bucket name). If IAM restricts access to an Access Point, copy the **Alias** from **S3 → Access Points → \<your access point\> → Alias** (ends in `-s3alias`). |
| `BUCKET_PREFIX` | `tenant_a` | **Must match the `prefix` configured on the server** (`GET /api/tenants/{tenant_id}` or `GET /api/alerts` → check `json_key` before the date folder, e.g. `tenant_a/2026-12-23/...` → prefix is `tenant_a`). Leave blank if alerts sit directly under `alerts/`. |
| `BUCKET_REGION` | `ap-southeast-2` | **AWS Console → S3 → Buckets → \<bucket\> → Properties → AWS Region** (use the exact region code like `ap-southeast-2`, `ap-south-1`, `us-east-1` — not the city name). |
| `S3_ENDPOINT_URL` | *(blank for AWS S3)* | Leave **empty** for standard AWS S3. For MinIO / R2 / GCS XML API, get it from your storage server / provider console (e.g. `https://storage.googleapis.com` or `http://<minio-host>:9000`). |
| `AWS_ACCESS_KEY_ID` & `AWS_SECRET_ACCESS_KEY` | `AKIA...` / *(secret)* | **AWS Console → IAM → Users → \<read-only-user\> → Security credentials → Create access key** (choose *Application running outside AWS*). Attach the **read-only** policy from Step 2.2. Secret is shown **only once** at creation. |
| `AWS_SESSION_TOKEN` | *(usually blank)* | Only needed for **temporary STS / assumed-role** credentials (leave blank for permanent IAM user keys). |
| `role_arn` & `external_id` *(server only)* | `arn:aws:iam::123456789012:role/...` | **AWS Console → IAM → Roles → \<server-write-role\> → ARN**. Only used in `PUT /api/tenants/{tenant_id}/storage` on `RekhaAIServer` when `auth_mode` is `aws_assume_role`. |

### 4. Camera, Transport & Local Service Settings

| Value / Env Var | Example | Where to Get It |
|---|---|---|
| Camera RTSP `url` (`local_cameras.yaml`) | `rtsp://user:pass@192.168.1.20:554/Streaming/Channels/102` | From your **IP camera / NVR web UI** (Network / Video / Sub-stream settings), or check the manufacturer's RTSP path (Hikvision: `/Streaming/Channels/102`, Dahua: `/cam/realmonitor?channel=1&subtype=1`). Run `python -m edge.main --discover-onvif` to find camera IPs on the LAN. |
| USB `device` (`local_cameras.yaml`) | `/dev/video0` | On Linux edge box, run `ls /dev/video*` (or `v4l2-ctl --list-devices`). |
| `SRT_PASSPHRASE` | *(secret or blank)* | From the **server's MediaMTX config (`mediamtx.yml` → `srtPassphrase`)** / server operator. Leave blank **only** if MediaMTX does not enforce an SRT passphrase. |
| `PREFERRED_PRIMARY_PROTOCOL` | `srt` | Use `srt` while `primary.rtsps_url` (`:8322`) is disabled on the server. Switch to `rtsps` only after DNS + TLS RTSPS are live for `ingest.rekhaai.com`. |
| `USE_SERVER_API_SHORTCUT` | `false` or `true` | Match the tenant's `server_access` setting on `RekhaAIServer`: `false` for `write_only` (read from S3), `true` for `read_write` (fetch pre-signed URLs via `GET /api/alerts?include_urls=true`). |
| `WEBHOOK_URL` / `WEBHOOK_SECRET` | *(optional)* | Only needed if `SINK_MODE=webhook` — from your downstream Slack/Teams/backend webhook receiver. |
| `WEB_HOST` / `WEB_PORT` | `127.0.0.1` / `8080` | Local address where `RekhaAIClient` dashboard binds (change port if `8080` is already in use on your machine). |
| `HEALTH_HOST` / `HEALTH_PORT` | `127.0.0.1` / `9108` | Localhost-only health endpoint for `RekhAIEdge` (`HealthServer` refuses non-loopback hosts for security; set `0` to disable). |

---

## Step 1: Create a Tenant & Issue a Tenant API Token

You can do Steps 1, 2 (server side), 3 (pairing code), and 4 (camera registration) either from the Admin UI at **`https://api.rekhaai.com/admin/`** or via the Admin API below.

Set shell variables first:

```bash
export REKHA_API="https://api.rekhaai.com"
export ADMIN_KEY="<YOUR_X_ADMIN_KEY>"
export TENANT_ID="tenant_b"   # lowercase slug, e.g. tenant_a, acme_hq
```

### 1.1 Create the tenant

```bash
curl -sS -X POST "$REKHA_API/api/tenants" \
  -H "X-Admin-Key: $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -H "User-Agent: rekha-admin-cli/1.0" \
  -d '{
    "tenant_id": "'"$TENANT_ID"'",
    "name": "Acme HQ"
  }' | python3 -m json.tool
```

### 1.2 Generate a Tenant API Token (`rkt_...`) for `RekhaAIClient`

```bash
curl -sS -X POST "$REKHA_API/api/tenants/$TENANT_ID/tokens" \
  -H "X-Admin-Key: $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -H "User-Agent: rekha-admin-cli/1.0" \
  -d '{
    "label": "client-dashboard-prod"
  }' | python3 -m json.tool
```

Save the returned `rkt_...` token securely — it goes into `RekhaAIClient`'s `SERVER_API_TOKEN`. (Optional: include `"ttl_sec": 2592000` for an expiring token.)

### 1.3 Useful tenant lifecycle commands

```bash
# List tenants / inspect one tenant
curl -sS -H "X-Admin-Key: $ADMIN_KEY" "$REKHA_API/api/tenants" | python3 -m json.tool
curl -sS -H "X-Admin-Key: $ADMIN_KEY" "$REKHA_API/api/tenants/$TENANT_ID" | python3 -m json.tool

# List / revoke tenant API tokens
curl -sS -H "X-Admin-Key: $ADMIN_KEY" "$REKHA_API/api/tenants/$TENANT_ID/tokens" | python3 -m json.tool
curl -sS -X POST -H "X-Admin-Key: $ADMIN_KEY" "$REKHA_API/api/tenants/$TENANT_ID/tokens/<TOKEN_ID>/revoke"

# Suspend or re-activate a tenant ("active" | "suspended")
curl -sS -X PATCH "$REKHA_API/api/tenants/$TENANT_ID/status" \
  -H "X-Admin-Key: $ADMIN_KEY" -H "Content-Type: application/json" \
  -d '{"status": "suspended"}'
```

---

## Step 2: AWS S3 Setup (Per Tenant)

### 2.1 Bucket, Prefix & Object Layout

`RekhaAIServer` uploads alerts using **commit-marker ordering** — media files are written first, then the `.json` marker last:

```text
s3://<bucket_name>/<tenant_id>/
├── _healthcheck/
│   └── verify-20261223T073651Z.json      # ignored by RekhaAIClient
└── 2026-12-23/
    └── cam_a1/
        ├── alt_20261223074001_0c0f68d2.jpg
        ├── alt_20261223074001_0c0f68d2.mp4   # optional clip
        └── alt_20261223074001_0c0f68d2.json  # commit marker (media_ready: true)
```

> **Tip:** Match the prefix on BOTH server and client (e.g. `tenant_b/` on the server and `BUCKET_PREFIX=tenant_b` in `RekhaAIClient/.env`). If you share one bucket across multiple tenants, always isolate each tenant to its own prefix and IAM policy.

### 2.2 IAM Policies (Least Privilege)

**Server IAM Policy (Write alerts + healthcheck probe):**

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::<BUCKET_NAME>",
      "Condition": {
        "StringLike": { "s3:prefix": ["<TENANT_ID>/*"] }
      }
    },
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject"],
      "Resource": "arn:aws:s3:::<BUCKET_NAME>/<TENANT_ID>/*"
    }
  ]
}
```

**Client IAM Policy (Strictly Read-Only for `RekhaAIClient`):**

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:ListBucket"],
      "Resource": "arn:aws:s3:::<BUCKET_NAME>",
      "Condition": {
        "StringLike": { "s3:prefix": ["<TENANT_ID>/*"] }
      }
    },
    {
      "Effect": "Allow",
      "Action": ["s3:GetObject"],
      "Resource": "arn:aws:s3:::<BUCKET_NAME>/<TENANT_ID>/*"
    }
  ]
}
```

*(If you use an S3 Access Point alias such as `<alias>-s3alias`, make sure the Access Point policy and IAM policy both permit access to that alias, and pass it as `BUCKET_NAME` if direct bucket access is blocked.)*

### 2.3 Register & Verify Storage on `RekhaAIServer`

Choose `server_access`:
- **`write_only` (recommended):** Server writes alerts to S3 only. `GET /api/alerts?include_urls=true` returns `403` by design. Client reads directly from S3 with its own read-only credentials (`USE_SERVER_API_SHORTCUT=false`).
- **`read_write`:** Server can also generate pre-signed media URLs via `GET /api/alerts?include_urls=true` (`USE_SERVER_API_SHORTCUT=true`). Requires granting `s3:GetObject` to the server role as well.

`auth_mode` supports `aws_assume_role`, `gcs_sa_iam`, or `secret_ref`. `provider` supports `s3`, `gcs`, `minio`, or `azure_blob`.

```bash
# Configure S3 storage for the tenant
curl -sS -X PUT "$REKHA_API/api/tenants/$TENANT_ID/storage" \
  -H "X-Admin-Key: $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -H "User-Agent: rekha-admin-cli/1.0" \
  -d '{
    "provider": "s3",
    "bucket_name": "<BUCKET_NAME>",
    "region": "ap-southeast-2",
    "prefix": "'"$TENANT_ID"'/",
    "auth_mode": "aws_assume_role",
    "role_arn": "arn:aws:iam::<ACCOUNT_ID>:role/<ROLE_NAME>",
    "server_access": "write_only"
  }' | python3 -m json.tool

# Run server storage verification probe (writes <prefix>_healthcheck/verify-*.json)
curl -sS -X POST "$REKHA_API/api/tenants/$TENANT_ID/storage/verify" \
  -H "X-Admin-Key: $ADMIN_KEY" \
  -H "User-Agent: rekha-admin-cli/1.0" | python3 -m json.tool
```

*(If using `auth_mode: "secret_ref"` or `credentials` for static keys / MinIO, supply `"endpoint_url"`, `"secret_ref"`, or `"credentials"` matching your server's storage configuration.)*

---

## Step 3: Set Up & Pair an Edge Device (`RekhAIEdge`)

### 3.1 Generate a One-Time Pairing Code

```bash
curl -sS -X POST "$REKHA_API/api/tenants/$TENANT_ID/pairing-codes" \
  -H "X-Admin-Key: $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -H "User-Agent: rekha-admin-cli/1.0" \
  -d '{
    "label": "site-b-nvr-01",
    "ttl_sec": 3600
  }' | python3 -m json.tool
```

Copy the returned pairing code into `PAIRING_CODE` in `RekhAIEdge/.env`.

### 3.2 Install `RekhAIEdge`

```bash
cd /path/to/RekhAIEdge
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
# Optional (only if using mode="motion_gate"):
# pip install -r requirements-motion.txt

cp .env.example .env
cp config/local_cameras.example.yaml config/local_cameras.yaml
chmod 600 .env config/local_cameras.yaml
```

*(For production installs, you can also use `docker compose up -d --build`, `sudo ./scripts/install_linux.sh`, or `scripts/install_windows.ps1`.)*

### 3.3 Configure `RekhAIEdge/.env`

```env
# --- Bootstrap (primary via Cloudflare HTTPS, backup via Tailscale failover only) ---
BOOTSTRAP_API_URL=https://api.rekhaai.com
BOOTSTRAP_BACKUP_API_URL=http://100.86.230.91:18080
PAIRING_CODE=<ONE_TIME_PAIRING_CODE>

# --- Persistent State (auto chmod 600; holds device_id, device_token, server endpoints) ---
STATE_FILE=/path/to/RekhAIEdge/data/state.json
LOCAL_CAMERAS_FILE=/path/to/RekhAIEdge/config/local_cameras.yaml

# --- Stream Transport ---
# Leave blank only if MediaMTX has no SRT passphrase configured;
# otherwise MUST match MediaMTX's srtPassphrase.
SRT_PASSPHRASE=
SRT_USERNAME=
SRT_LATENCY_MS=200
SRT_PKT_SIZE=1316
# Keep "srt" while primary.rtsps_url (:8322) is disabled on the server.
PREFERRED_PRIMARY_PROTOCOL=srt
FFMPEG_BIN=ffmpeg
FFPROBE_BIN=ffprobe
HW_ENCODER=auto

# --- Failover Timing ---
FAILOVER_FAILURE_THRESHOLD=3
PRIMARY_PROBE_INTERVAL_SEC=300
PRIMARY_RECOVERY_SUCCESSES=2
REQUEST_TIMEOUT_SEC=10

# --- Publisher & Watchdog ---
STALL_TIMEOUT_SEC=30
MOTION_TAIL_SEC=15
DEFAULT_HEARTBEAT_INTERVAL_SEC=15

# --- Localhost-Only Health Endpoint (0 to disable) ---
HEALTH_HOST=127.0.0.1
HEALTH_PORT=9108

# --- Logging / Device Metadata ---
LOG_LEVEL=INFO
LOG_FILE=
DEVICE_LABEL=site-b-nvr-01
AGENT_VERSION=1.0.0
```

### 3.4 Configure Local Cameras (`config/local_cameras.yaml`)

Each key under `cameras:` must match the `cam_id` you register on the server in Step 4. Credentials in RTSP URLs stay strictly on the edge box.

```yaml
cameras:
  cam_b1:
    source_type: rtsp
    url: rtsp://viewer:password@192.168.1.20:554/Streaming/Channels/102  # sub-stream recommended for AI
    transport: tcp
    prefer_copy: true          # zero-CPU passthrough when H.264/H.265 compatible

  cam_b2:
    source_type: usb
    device: /dev/video0
    width: 1280
    height: 720
    fps: 10

  cam_demo:
    source_type: file
    path: /media/sample_lobby.mp4
    loop: true
    prefer_copy: true
```

Discover ONVIF cameras on the LAN if needed:

```bash
python -m edge.main --discover-onvif
```

### 3.5 Validate & Start `RekhAIEdge`

```bash
# Validate .env, local_cameras.yaml, OS/arch, and FFmpeg encoders
python -m edge.main --env-file .env --check-config

# Start agent (pairs on first run, saves data/state.json mode 0600, clears PAIRING_CODE from memory)
python -m edge.main --env-file .env
```

Check local health and note the assigned `device_id`:

```bash
curl -sS http://127.0.0.1:9108/healthz | python3 -m json.tool
```

After pairing succeeds, `data/state.json` stores the server-returned `endpoints` (which override `BOOTSTRAP_*` afterward):

```json
{
  "primary": {
    "api_url": "https://api.rekhaai.com",
    "ingest_url": "srt://100.86.230.91:18890",
    "rtsps_url": "rtsps://ingest.rekhaai.com:8322"
  },
  "backup": {
    "api_url": "http://100.86.230.91:18080",
    "ingest_url": "rtsp://100.86.230.91:18554"
  }
}
```

> **Note:** Remove `PAIRING_CODE` from `.env` after pairing succeeds. To force a fresh pairing later, pass `--re-pair` with a new pairing code.

---

## Step 4: Register & Configure Cameras

**Edge devices do not auto-register cameras.** Every camera must be registered on `RekhaAIServer` so it appears in heartbeat responses, `GET /api/cameras`, MediaMTX auth, and the AI worker.

### 4.1 List available AI features

```bash
curl -sS https://api.rekhaai.com/api/features \
  -H "Authorization: Bearer <RKT_TOKEN>" \
  -H "User-Agent: rekha-client/1.0" | python3 -m json.tool
```

### 4.2 Register a camera (Admin API)

```bash
export DEVICE_ID="dev_xxxxxxxxxxxxxxxx"   # from /healthz or GET /api/tenants/$TENANT_ID/devices
export CAM_ID="cam_b1"                    # must match key in local_cameras.yaml

curl -sS -X PUT "$REKHA_API/api/tenants/$TENANT_ID/devices/$DEVICE_ID/cameras/$CAM_ID" \
  -H "X-Admin-Key: $ADMIN_KEY" \
  -H "Content-Type: application/json" \
  -H "User-Agent: rekha-admin-cli/1.0" \
  -d '{
    "source_type": "rtsp",
    "fps_target": 5,
    "mode": "relay",
    "enabled_features": ["intrusion"],
    "zones_json": { "zones": [] },
    "active": true
  }' | python3 -m json.tool
```

Valid values:
- `source_type`: `rtsp` | `usb` | `file` | `onvif`
- `mode`: `relay` | `motion_gate` | `hybrid_edge_ai`
- `fps_target`: integer `1`–`30`
- `active`: `true` to publish, `false` to stop (MediaMTX returns `403` cleanly without triggering failover)

On the next edge heartbeat (~15s), `RekhAIEdge` receives the camera assignment and starts publishing to `<tenant_id>/<device_id>/<cam_id>` (3 segments). Verify `streams.<cam_id>.state` shows `"publishing"` in `http://127.0.0.1:9108/healthz`.

### 4.3 Update zones, features, mode, or FPS (Tenant API or Dashboard)

Either edit visually in **`RekhaAIClient` → Zones & Features** (`http://127.0.0.1:8080`), or call:

```bash
curl -sS -X PATCH "$REKHA_API/api/cameras/$CAM_ID/config?device_id=$DEVICE_ID" \
  -H "Authorization: Bearer <RKT_TOKEN>" \
  -H "Content-Type: application/json" \
  -H "User-Agent: rekha-client/1.0" \
  -d '{
    "enabled_features": ["intrusion", "fire_smoke"],
    "mode": "relay",
    "fps_target": 5,
    "active": true,
    "zones_json": {
      "zones": [
        {
          "id": "z1",
          "name": "Main Gate",
          "type": "intrusion",
          "points": [
            { "x": 0.1, "y": 0.2 },
            { "x": 0.9, "y": 0.2 },
            { "x": 0.9, "y": 0.9 },
            { "x": 0.1, "y": 0.9 }
          ]
        }
      ]
    }
  }' | python3 -m json.tool
```

**PATCH rules:**
- Empty body `{}` and `null` field values return `422` — omit any fields you are not updating.
- Pass `?device_id=<DEVICE_ID>` if two devices under the same tenant share a `cam_id` (otherwise the server returns `409 Conflict`).
- Saving bumps `config_version`; `RekhAIEdge` picks it up on the next heartbeat (~15s) and reloads the stream automatically.

---

## Step 5: Set Up & Start `RekhaAIClient`

### 5.1 Install

```bash
cd /path/to/RekhaAIClient
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
chmod 600 .env
```

### 5.2 Configure `RekhaAIClient/.env`

```env
# --- Tenant Identity & AWS S3 (READ-ONLY credentials ONLY!) ---
EXPECTED_TENANT_ID=tenant_b
BUCKET_NAME=<BUCKET_NAME>                # or <access-point-alias>-s3alias
BUCKET_PREFIX=tenant_b                   # match server prefix (e.g. tenant_b)
BUCKET_REGION=ap-southeast-2
S3_ENDPOINT_URL=                         # leave blank for AWS S3; set for MinIO / GCS XML
AWS_ACCESS_KEY_ID=<READ_ONLY_KEY_ID>
AWS_SECRET_ACCESS_KEY=<READ_ONLY_SECRET>
AWS_SESSION_TOKEN=

# --- Polling & Local Cursor State ---
POLL_INTERVAL_SEC=10
STATE_FILE=./data/tenant_cursor.json
DOWNLOAD_DIR=./data/alerts
DOWNLOAD_MEDIA=true

# --- Output Sink: stdout | jsonl | webhook ---
SINK_MODE=jsonl
SINK_JSONL_PATH=./data/alerts.jsonl
WEBHOOK_URL=
WEBHOOK_SECRET=

# --- Server API (Cloudflare HTTPS, no port) ---
# false = read alerts from S3 (required for write_only tenants).
# true  = fetch alerts via GET /api/alerts?include_urls=true (read_write tenants only).
# Camera list, snapshots, features, and config updates ALWAYS use SERVER_API_URL.
USE_SERVER_API_SHORTCUT=false
SERVER_API_URL=https://api.rekhaai.com
SERVER_API_TOKEN=<RKT_TENANT_TOKEN>
SNAPSHOT_TIMEOUT_SEC=15                  # >= 10s (server ffmpeg fallback timeout is 8s)

# --- Auto-Discovery (manifest + /openapi.json fallback; explicit values override) ---
SERVER_AUTO_DISCOVER=true
SERVER_DISCOVERY_TTL_SEC=300
SERVER_CAMERAS_PATH=
SERVER_CAMERA_UPDATE_PATH_TEMPLATE=
SERVER_CAMERA_UPDATE_METHOD=
SERVER_SNAPSHOT_PATH_TEMPLATE=
SERVER_FEATURES_PATH=
SERVER_STREAM_URL_TEMPLATE=

# --- Local Client Web Dashboard ---
WEB_HOST=127.0.0.1
WEB_PORT=8080
WEB_BACKGROUND_POLL=true                 # auto-poll S3 every POLL_INTERVAL_SEC

LOG_LEVEL=INFO
```

### 5.3 Start the Dashboard, CLI Poller, or Docker

```bash
# Web dashboard (Alerts Viewer + Zones & Features Studio at http://127.0.0.1:8080)
python -m tenant_client.web --env-file .env

# Or headless CLI alert poller (one-shot or continuous)
python -m tenant_client.main --env-file .env --once
python -m tenant_client.main --env-file .env

# Or Docker Compose
docker compose up -d --build
```

---

## Quick Verification Checklist

Run these after onboarding any new tenant or camera:

```bash
# 1. Server reachable via Cloudflare
curl -sS https://api.rekhaai.com/health | python3 -m json.tool

# 2. Edge healthy, on primary endpoint, camera publishing
curl -sS http://127.0.0.1:9108/healthz | python3 -m json.tool

# 3. Client connected & routes discovered
curl -sS http://127.0.0.1:8080/api/ui/status | python3 -m json.tool

# 4. Cameras & features loaded from server
curl -sS http://127.0.0.1:8080/api/ui/cameras | python3 -m json.tool
curl -sS http://127.0.0.1:8080/api/ui/features | python3 -m json.tool

# 5. Manual S3 poll & alerts feed
curl -sS -X POST http://127.0.0.1:8080/api/ui/alerts/poll
curl -sS "http://127.0.0.1:8080/api/ui/alerts?limit=5" | python3 -m json.tool

# 6. Camera snapshot test (optional)
curl -o /tmp/snap.jpg -D - "http://127.0.0.1:8080/api/ui/cameras/<CAM_ID>/snapshot?device_id=<DEVICE_ID>"
```

Run automated tests in both repos after any code/config change:

```bash
(cd /path/to/RekhaAIClient && .venv/bin/pytest -v)
(cd /path/to/RekhAIEdge && .venv/bin/pytest -v)
```

---

## Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `401 Unauthorized` on `/api/cameras` | Wrong token type (`X-Admin-Key` or `rkd_...` instead of `rkt_...`) | Create a tenant token via `POST /api/tenants/{tenant_id}/tokens` and set `SERVER_API_TOKEN` |
| `403` on `/api/ui/alerts` (`write_only`) | `USE_SERVER_API_SHORTCUT=true` for a `write_only` tenant | Set `USE_SERVER_API_SHORTCUT=false`, configure S3 read-only keys, and set `WEB_BACKGROUND_POLL=true` |
| `403` from Cloudflare (`Python-urllib`) | Missing/blocked default `User-Agent` | Send a custom `User-Agent` header (`rekha-edge/1.0`, `rekha-client/1.0`) |
| `POST` body lost / unexpected redirect | Calling `http://api.rekhaai.com` instead of `https://` | Always use `https://api.rekhaai.com` (no port) |
| `409 Conflict` on snapshot or config update | Two devices under the same tenant share the same `cam_id` | Specify `Device ID` in the dashboard or pass `?device_id=<DEVICE_ID>` |
| `422 Unprocessable Entity` on `PATCH /config` | Empty `{}` body, `null` field, invalid `mode`, or `fps_target` outside `1..30` | Omit unset fields; use `relay` / `motion_gate` / `hybrid_edge_ai` and `fps_target` 1–30 |
| `503 waiting_for_stream` on snapshot | Camera offline or still connecting to MediaMTX | Confirm `streams.<cam_id>.state == "publishing"` in edge `/healthz` and Tailscale is up |
| Edge `ERROR:BADSECRET` on SRT | `SRT_PASSPHRASE` doesn't match MediaMTX's `srtPassphrase` | Match the passphrase on both sides (or leave blank only on non-passphrase dev MediaMTX) |
| S3 poll returns `processed: 0` | Prefix mismatch, empty bucket, or `media_ready != true` | Verify server writes to the same `BUCKET_NAME` + `BUCKET_PREFIX` via `GET /api/alerts` (`bucket_name`, `json_key`) |
| Alerts skipped with `tenant_id mismatch` | `EXPECTED_TENANT_ID` doesn't match the `.json` marker's `tenant_id` | Ensure `EXPECTED_TENANT_ID` and `BUCKET_PREFIX` match the target tenant |
| `state.json` or device compromised | Needs immediate lockout | Run `POST /api/edge/devices/{device_id}/revoke` with `X-Admin-Key`; edge stops all streams immediately |
