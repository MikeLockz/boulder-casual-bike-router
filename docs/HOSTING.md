# Colorado Bike Map hosting and recovery

Implementation in progress, **2026-11-22 America/Denver**. Production remains on
VM 100, source `cc02768d6f4739f173ad7e7416fcbe19e57e31e7`. VM 110 has a restricted signed staging deployment; neither real-client SSO nor
cutover is accepted. The shared apps-host plan records the current deployed
source and image checkpoint; the guest holds the exact image values in
`/etc/lockdev-apps/colorado-bike-map/release.env`. Keep the old
writers, route and database until the shared apps-host plan's cutover window.

## Placement and source

The new host is `lockdev-apps`, Proxmox VM 110, LAN `192.168.1.46`, Tailscale
`100.97.153.78`. `lockdev-infra/guests/apps-host/` owns provisioning, shared
Traefik, network policy, backup controller and host telemetry. This repository
owns the application code, immutable images, production Compose and Colorado Bike Map
route in `config/traefik/rules/colorado-bike-map.yml`. The service catalog explicitly
records both route locations during staging, keeping production DNS on VM 100.

`compose.production.yml` publishes no host ports. Only the static frontend joins
the ingress network; PocketBase and Flask remain on the per-app private network.
The backend also joins the internal collector network. Databases never use SMB.
No source checkout, Docker socket or writable host configuration is mounted in
an application. Frontend/backend run as UID 101/10001 with read-only root filesystems,
dropped capabilities, memory/CPU limits and bounded host Docker logs.

Production image bases are digest-pinned. `requirements.production.txt` is a
hash-pinned Python 3.11 lock generated from `requirements.in`; Flask 3.1.3,
NetworkX 3.6.1 and Requests 2.34.2 match the inspected live backend. Build contexts
are an explicit code-only allowlist; `.env`, databases, keys, PEM files, local
venvs and graph caches are excluded. Build and publish in CI, never on VM 110.
The public GHCR images and source attestations are verified by the root-owned
dispatcher before deployment. A real main-branch CI deployment succeeded at
[run 44996525186](https://github.com/MikeLockz/colorado-bike-map/actions/runs/44996525186).
Its federated runner reached only the new host’s forced deployment SSH account;
the checked HTTPS, metrics and other-host SSH destinations were denied.

## Household identity and linking

PocketBase remains **0.39.1**. Its native `oidc` provider uses Authelia backed by
LLDAP; no browser challenge is inserted in front of bearer-token APIs. Admission
must allow `family`, `kids` and `admins` explicitly as ordinary application users.
Directory administrators receive no PocketBase superuser session. `_superusers`
remains SSH-assisted recovery only, blocked at the application frontend.

Protected provider configuration is JSON at
`/etc/lockdev-apps/colorado-bike-map/oidc.json`, mounted read-only only into PocketBase as
`/run/secrets/colorado-bike-map-oidc.json`:

```json
{"client_id":"colorado-bike-map-lockdev","client_secret":"PROTECTED_RUNTIME_VALUE"}
```

Never commit that file. Register the confidential Authelia client with PKCE S256,
authorization code flow, scopes `openid profile email groups` and only these exact
redirects:

- Web: `https://bike.lockdev.com/pb/api/oauth2-redirect`
- Native: `com.lockdev.coloradobikemap:/oauth2redirect`

The web uses integrity-verified, vendored PocketBase SDK 0.29.0 for state/PKCE and
the realtime callback, then the existing `pocketbase_auth` session abstraction.
iOS uses `ASWebAuthenticationSession`, cryptographic per-attempt state/verifier,
S256, exact callback validation and a server-side code exchange through PocketBase.
The resulting token goes through the existing Keychain-backed `AuthSessionStore`.
The client secret is never sent to browser/iPhone code.

**Existing profile linking requires an authenticated Colorado Bike Map session.** Sign in
to the existing profile first, then choose **Link LockDev to this profile** in
Settings from that same session (web or iOS). The
hook rejects PocketBase's email-only fallback when no matching authenticated
profile is present. Once linked, a different OIDC subject cannot take over the
profile. Verify the unchanged profile ID, home setting, tuning profiles, routes
and ticks before removing household password access. Guest possession tokens
remain separate from directory identities.

The staged schema closes arbitrary password registration, leaves existing
password login available and adds hidden server-managed identity fields. Hidden
fields are filtered by PocketBase's normal record API; the hook also rejects
identity metadata when presented to it. Isolated tests showed a forged timestamp
cannot renew an expired household session. Recovery must use trusted SSH and
PocketBase administrative tools, never expose its admin endpoint publicly.

Initial staged token lifetime and maximum household renewal age are 15 minutes.
After that a new OIDC authorization is required; a removed group cannot acquire
a new session. The staged `COLORADO_BIKE_MAP_HOUSEHOLD_PASSWORD_RECOVERY=1` retains password recovery
until client acceptance. A successful password sign-in starts its own 15-minute
recovery window; an old SSO timestamp cannot make the retained password unusable.
This is a temporary admission/revocation exception: a removed directory member
who still knows the retained password can use that recovery path. After real
linking, recovery and mobile checks pass, an administrator sets the flag to `0`.
The hook disables password authentication and rotates the token secret once,
revoking retained sessions. Reruns never re-enable passwords. A schema migration
also revokes older long-lived tokens when first installed. This
short policy still needs real iPhone/background-navigation verification before
acceptance or disabling passwords; unit tests do not prove native lifecycle or
group-removal behavior against the live identity provider.

## Runtime and maintenance

Root-owned definitions: `/etc/lockdev-apps/colorado-bike-map/{compose.yml,release.env,oidc.json}`.
Data: `/srv/lockdev-apps/data/colorado-bike-map/pocketbase/` (entire PocketBase directory,
including uploads and SQLite files), and `/srv/lockdev-apps/data/colorado-bike-map/graphs/`
(regenerable caches). Release manifests/checkpoints belong under
`/srv/lockdev-apps/releases/colorado-bike-map/RELEASE/`. Only the reviewed fixed dispatcher
may execute a CI deployment; no Docker-group membership or arbitrary Compose uploads.
Provenance enforcement and the forced-command deployment are active on staging.
The GitHub environment accepts only main, and main requires policy, application,
image/runtime and native-auth checks.

`GET /api/health?region=boulder` and `?region=broomfield` must both become ready.
Flask runs one Gunicorn worker with eight threads; that worker owns both graphs.
`GET /internal/metrics` is private to the collector; nginx explicitly returns
404 for `/internal/`. Route metrics contain only known region/status/route-type labels,
never user IDs, coordinates or request tokens. `GET /internal/analytics-summary`
exposes PII-free aggregated route/search/navigation product analytics exclusively
for Grafana: frontend nginx returns 404 for `/internal/`, VM 110 Traefik restricts
the route to the Grafana host allowlist, and Flask enforces fail-closed Bearer
token authentication via `/run/secrets/colorado-bike-map-analytics-token`
(mounted read-only from `/etc/lockdev-apps/colorado-bike-map/analytics-summary-token`,
owned `10001:10001` mode `0400`). Production has no backend/PB ports.

The independent backup controller stops only Colorado Bike Map backend/PocketBase, cold
copies all PB files, restarts in a finally path, checks SQLite copies, verifies a
complete checksum-manifest archive, encrypts with the public recovery certificate,
then sends directly from VM 110 to Tower LAN SSH. Only a separate remote ciphertext
read-back permits success status/retention. One operations lock serializes backup,
migration and deployment. A failed predeploy backup must block schema changes.

Target: `/mnt/user/backup/Apps/LockDev-Apps/{scheduled,baseline,predeploy}/` on Tower.
Local: `/var/backups/lockdev-apps/`. Schedule: 00:30 America/Denver, seven completed
local scheduled archives and thirty completed Tower scheduled archives. Baselines
are not pruned. Predeploy checkpoints stay through at least the 14-day rollback
window and the last two releases. The timer remains disabled during preparation.
The VM 100 rehearsal cold copy was encrypted, decrypted on the Mac, verified
file by file, sent directly from VM 110 to Tower, and restored into staging.
All stable user/ownership fingerprints matched after PocketBase startup: one
user/config, 37 routes, 7,627 ticks and two tuning profiles. The cold pause was
22.074 seconds and the old writers resumed. A VM 110 baseline guest backup was
restored as network-isolated VM 111, checked and removed. The VM 110 predeploy archive
`boulder-20261122T061622Z-2f8cf3b0.tar.gz.cms` independently passed Mac decryption,
all 29 file checksums, isolated PocketBase startup without networking, and
post-stop SQLite/count checks. Encryption-failure and systemd SIGKILL probes
recovered writers without publishing an incomplete archive or erasing the last
successful backup timestamp. After the SSO migration, stable profile/ownership
fingerprints and all five counts matched again.

## Recovery and migration gates

Recreate/configure the guest from infra, recover secrets through the independently
held encrypted key kit, decrypt a compatible app archive on a recovery machine,
verify every manifest file/SQLite database, and restore the whole PB directory
with writers stopped. Use recorded compatible image digests. Do not boot cloned
Tailscale state on a recovery guest's network. Rehearse without production writes
or guest-network exposure before changing the canonical route.

At cutover pause the old deployment workflow and writers, take a final verified
cold copy, compare ownership/counts, restore to VM 110 and switch generated DNS
and routes. Enable only one production writer. Retain stopped VM 100 Boulder data
and its release for at least 14 days. Never restore an old database over newer
writes; preserve/export new writes and reconcile them before any database rollback.
Image rollback alone does not reverse schema migrations.

The confidential Authelia client is registered. Monitoring reaches the private
central ingestion endpoint; all five collection jobs report up, and all three
Colorado Bike Map containers have resource metrics. The restricted notification publisher
passed publish/read/other-topic boundaries; phone receipt remains pending.

Pending: real profile linking, browser/iPhone SSO, live denied-group/cross-user
checks, token revocation/recovery, the full client network matrix (home off/on,
away on/off), native transitions, phone receipt, the final cutover backup and full media-VM
outage verification. Labeled synthetic stale-backup/queue/delivery failure and
recovery notifications passed without duplicate failure posts. Full-stack reboot
passed in 51 seconds; both regions returned over HTTPS. The second full
configuration run reported 93 checks, zero changes and zero failures. Backup and external-check timers remain
disabled during preparation. Production DNS and old writers remain on VM 100.
The user requested preparation with unavailable human checks explicitly pending.
No migration-complete claim is justified yet. Eldorado Fly/Pages and stopped
LXC 902 remain unchanged.

The prior `fd6ac3b` recovery/reboot checkpoint is backed by
[publication 44996166255](https://github.com/MikeLockz/colorado-bike-map/actions/runs/44996166255).
Its image digests are backend `82e5b0a9ad3ae4c15eb2efab8669637e1946b780560579223ecf61e5b2dcf431`,
frontend `8adc52cf12d7239b394bf3100f2d3e51b33ce8175fc5fa01cc5287193f70e9a2`,
and PocketBase `8091beee8bc666e5d43f16d5d8df3830489783dd4d8bff600b7eae1c878806b2`.
The immutable `apps-fd6ac3baed6906fffe9f09496ab8a380a6a6b314` release holds
the manifest and attestations. Both regions calculated synthetic test routes;
private metrics/admin/direct data APIs returned 404, protected user APIs returned
401, and seven unintended HTTP/backend/collector ports were denied.

Do not apply the current Aspen DNS plan wholesale: its staging catalog snapshot
would remove concurrently created `iptvnator.lockdev.com` and
`podcasts.lockdev.com` overrides. Preserve and reconcile those owning changes
before any future cutover. Cloudflare's preview proposed zero changes.

First household admission requires migration `1795330000`: PocketBase 0.39
provisions OAuth profiles through its internal record creation API, so the rule
is `@request.context = "oauth2"` rather than locked/null. The group/email/subject
hook runs before that creation; ordinary HTTP callers cannot select this internal
context. All optional caller `createData` is discarded, preventing a caller from
preclaiming another email, choosing a local password or assigning identity/role
fields. The real isolated provider test covers first sign-in as an ordinary user,
rejected public signup/context spoofing and rejected caller password injection,
as well as existing-profile linking. Do not select an older authentication image
for production rollback without reviewing compatibility with this admission rule.

Image rollback/return was rehearsed on staging through
[runs 44997942532](https://github.com/MikeLockz/colorado-bike-map/actions/runs/44997942532)
and [44998241997](https://github.com/MikeLockz/colorado-bike-map/actions/runs/44998241997).
Stable profile ownership and all 247 staging analytics rows survived; no database
restore occurred. The guest receipt is `/var/lib/lockdev-apps/rollback-data-proof.json`.

## Public PocketBase API boundary

PocketBase accepts collection IDs as well as names. The frontend therefore
allowlists only the named user authentication/record, user-config and tuning-
profile APIs used by the clients, plus health, OAuth redirect and realtime.
All other PocketBase routes return 404, including raw navigation/analytics
collections by name **or ID**, batch, administrative and file APIs. Record/file
administration remains SSH-assisted; unused raw file APIs are not a supported
client integration. The private Flask API retains ownership/guest-token checks.

The web SDK needs only the `@oauth2` realtime callback. A PocketBase hook rejects
all collection subscriptions, including IDs and mixed OAuth/record subscriptions.
The integration fixture verifies that the real callback still arrives after
denied record subscriptions; production Compose CI checks both alias forms and
non-client APIs against the actual frontend. Do not roll back to an older
frontend/PocketBase-hook pair that predates these boundaries for production.

## Cloudflare Free-Tier Edge Offload

Static web assets (`frontend/`), canonical MapLibre styles (`/map-styles/{dark,daylight}.json`),
and immutable PMTiles v3 vector tiles (`/tiles/<version>/bike-routes/*`) can be served directly
from Cloudflare's free tier via the `colorado-bike-map-edge` Worker (`cloudflare/`) and the
`colorado-bike-map-tiles` R2 bucket (`lockdev-infra/cloudflare/bike-edge.tf`), while dynamic
routing, authentication, and telemetry continue straight to `VM 110` via explicit Worker bypass
routes.

```mermaid
flowchart LR
    Client["Web Browser or iOS App (bike.lockdev.com)"] --> CF["Cloudflare Edge (WAF + Cache Rules)"]

    CF -->|"Static assets (unmetered)"| Assets["Workers Static Assets (frontend/, 1.8 MB)"]
    CF -->|"/map-styles/*.json, /tiles/*, /edge-health"| Worker["colorado-bike-map-edge Worker + Cache API"]
    Worker -->|"Range reads"| R2["Cloudflare R2 WNAM (bike-routes.pmtiles, 1.5 MB)"]

    CF -->|"/api/*, /pb/*, /a/* (Worker bypass routes)"| Tunnel["Cloudflare Tunnel (DO VPS cloudflared)"]
    Tunnel --> VPST["DO VPS Traefik (Rate Limit + HSTS)"]
    VPST -->|"Tailscale TLS"| VM110["Home VM 110 lockdev-apps (nginx -> Flask/Rust + PB)"]

    CF -.->|"/internal/*, /pb/_*"| Block["Blocked 403/404 (Edge + VPS + nginx)"]
```

- **Zero home WAN exposure:** Home router `Aspen` keeps zero open WAN ports; only outbound
  Cloudflare Tunnel + Tailscale reach `VM 110`.
- **Same-origin PWA & iOS contract:** Mounted on `bike.lockdev.com/*` so `frontend/sw.js`
  same-origin tile caching and iOS `MapLibre` absolute URLs work without client changes.
- **Version lockstep:** `python3 cloudflare/build_styles.py --check` enforces parity between
  `backend/map_styles/*.json`, `cloudflare/src/styles.generated.js`, and the `br-<sha10>`
  version in `backend/data_bundle.json`.
- **Deployment & instant rollback:** Run `python3 tools/ship.py status` to inspect sync across
  git, data bundle, Cloudflare Edge, `lockdev-apps`, local Docker, and iOS builds. Run
  `python3 tools/ship.py deploy` (or `python3 cloudflare/deploy.py --apply` for Edge-only; works
  with `CLOUDFLARE_API_TOKEN` in CI or local Wrangler OAuth) to publish R2 tiles, the Worker, and
  the signed `lockdev-apps` release in lockstep, and verify all live endpoints. Run
  `lockdev-infra/cloudflare/sync-rules.py --with-bike-routes --apply` (or `tofu apply` in
  `lockdev-infra/cloudflare/`) only when changing edge cache rules or Worker routes.
  Removing the `bike.lockdev.com/*` Worker route immediately falls back to the VM 110 origin
  with zero downtime.

### Repeatable Release & Ship Checklist

Merging to `main` does **not** auto-deploy Cloudflare Edge or `lockdev-apps`. Use this repeatable
sequence for every release:

1. **If GIS data, PMTiles, or map styles changed** (before opening/merging the PR):
   - Rebuild `backend/bike-routes.pmtiles` (`backend/build_tiles.py`) and publish the SHA-256 verified
     bundle (`python3 tools/data_bundle.py publish --version <YYYY-MM-DD-vN> --manifest backend/data_bundle.json`).
   - Sync Cloudflare Worker styles and tile version (`python3 cloudflare/build_styles.py --write && python3 cloudflare/build_styles.py --check`).
2. **Merge to `main`** and confirm CI (`Application checks` + `Service access policy`) is green.
3. **Ship both production targets + verify live**:
   ```bash
   python3 tools/ship.py deploy               # Cloudflare Edge (clean origin/main worktree) + lockdev-apps + live checks
   python3 tools/ship.py deploy --local --sim # Also rebuild local Docker (:8081) and launch iPhone 17 Pro Simulator
   ```
4. **Verify zero drift**: `python3 tools/ship.py status` confirms `cloudflare edge` (`/edge-health`),
   `prod apps host` (`/api/config`), and GitHub releases all match `backend/data_bundle.json`.
5. **iOS clients**:
   - **Styles/tiles/backend-only deploys**: no iPhone rebuild required — iOS probes
     `HEAD /map-styles/{dark,daylight}.json` on launch, foreground, and theme switch, invalidates
     MapLibre's ambient cache (`?v=<etag>` + `invalidateAmbientCache`), flags downloaded offline
     packs in **Settings → Offline Maps**, and exposes a manual **Refresh Map Styles & Cache** button.
   - **Swift / `ios/` code changes**: rebuild once from Xcode (`⌘R`) onto the physical iPhone
     (`tools/ship.py status` flags when DerivedData is older than the latest `ios/` commit).
