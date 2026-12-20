# Caddy Reverse Proxy Image

Builds an opinionated wrapper around the upstream [Caddy](https://caddyserver.com/) container image for homelab reverse proxy deployment.

This image uses the maintained upstream Caddy image and applies the local homelab contract around version pinning, non-root runtime, named volumes, and Makefile operations. The container listens on unprivileged ports internally and Compose maps host ports `80` and `443` to those ports.

## Runtime Contract

| Requirement | Value |
| --- | --- |
| Base image | `caddy:2.11.9-alpine` |
| Runtime UID/GID | `10005:10005` |
| Config directory | `/config` |
| Data directory | `/data` |
| HTTP port | `8080` in container, `80` on host |
| HTTPS port | `8443` in container, `443` on host |
| Config file | local `./Caddyfile` mounted to `/etc/caddy/Caddyfile` |
| Compose image | Pinned GHCR release in `docker-compose.yaml` |

## Operational Guide

Run these commands inside the `image-caddy` directory.

```bash
cp Caddyfile.example Caddyfile # First deployment only; edit routes before starting.
make config
make pull
make validate-config
make up
make status
make logs
make down
```

`make up` validates the local Caddyfile and launches the published image pinned in
`docker-compose.yaml`; it does not build an image. Compose mounts the local
untracked `Caddyfile` over `/etc/caddy/Caddyfile` and uses Docker named volumes
for `/config` and `/data`, preserving Caddy state and certificates across restarts.
`make validate-config` uses a temporary container with the same configuration
and volumes, without publishing ports. It may initialize persistent TLS state
and pulls the deployment image if it is missing.

After editing configuration, use `make restart`. It validates first, then
recreates only Caddy with the cached deployment image, applying Compose and
environment changes while preserving named volumes. There is a brief proxy
interruption; this is not a zero-downtime reload. The example disables Caddy's
admin API, so this workflow does not use API-based reloads.

For an image update, change the Compose pin, run `make pull`, then
`make restart`. `make build` remains available explicitly for image development.

The default Caddyfile exposes a simple health endpoint:

```bash
curl http://127.0.0.1/health
```

## NFS backup of Caddyfile and TLS state

The host-side backup script captures exactly the local `Caddyfile` and the two
named volumes mounted at `/data` and `/config`. The data volume contains the
internal CA, private keys and certificates; preserving it avoids generating a
new CA during recovery. Neither `.env` nor `.secrets` is included. Add support
explicitly before depending on either for a future deployment. Extra container
mounts are rejected rather than silently omitted.

Requirements: Linux, root, Python 3, Docker, GNU tar, Git, curl, util-linux
(`findmnt`, `flock` support through Python), coreutils, and an already running
Caddy deployment with the `/health` endpoint and `tls internal`. No extra Python
packages are required. Install `nfs-common` for the host's NFS mount.

First create a private, dedicated NAS export and mount it on the Docker host.
Give this host the required NFS export permissions. Use `nosuid,nodev,noexec`
and an appropriate network-aware mount/automount policy. A generic example,
to adapt to the actual NAS and export, is:

```bash
sudo mkdir -p /mnt/caddy-backups
sudo mount -t nfs -o rw,nosuid,nodev,noexec \
  nas.example.net:/caddy-backups /mnt/caddy-backups
findmnt /mnt/caddy-backups
```

`source` in the settings must match the mounted NFS source exactly, and
`destination` must be that mount's exact target. A local directory, wrong export,
autofs-only mount or a subdirectory beneath a broader mount is rejected.

Create the backup settings separately from application configuration:

```bash
cp backup.config.json.example backup.config.json
chmod 600 backup.config.json
```

Edit the JSON to match this deployment:

| Key | Meaning |
| --- | --- |
| `container` | Running Caddy container name |
| `data_volume` | Actual Docker volume mounted at `/data` |
| `config_volume` | Actual Docker volume mounted at `/config` |
| `source` | Exact NAS NFS export, such as `nas.example.net:/caddy-backups` |
| `destination` | Absolute NFS mount target |
| `staging` | Separate absolute path on a local persistent filesystem |
| `tls_host` | One hostname configured in Caddy with `tls internal`, without scheme/path/port |

The repository path is inferred from the local settings file's parent directory.
An explicit absolute `repo` may be supplied when settings live elsewhere.
The example volume names match this checkout directory's normal Compose project
name; verify them using `docker inspect caddy` rather than assuming a custom
project name produces the same names. No runtime settings are hardcoded to a
particular host or NAS in the script.

Run preflight without stopping the proxy:

```bash
sudo make backup-check
```

Preflight verifies the running container, expected mounts, exclusive use of
both volumes by that running container, configuration validity, local staging,
NAS mount/write access, free space and HTTP/HTTPS health. It creates private
staging and temporary write probes. HTTPS is checked against the current
internal root CA using a forced local address, without relying on LAN DNS,
system proxy settings or disabling certificate verification. A backend's
HTTP error does not fail that frontend TLS check; this is not validation of
every upstream application or of client-installed CA trust.

Install only after preflight passes:

```bash
sudo make backup-install
sudo /usr/local/sbin/caddy-backup --check
```

This writes a root-only settings snapshot to `/etc/caddy-backup.json`, installs
the script at `/usr/local/sbin/caddy-backup`, installs the service/timer and runs
daemon-reload. It does not enable the timer. Re-run installation after changing
script code, the checkout path or settings; scheduled jobs use the installed
snapshot, not the checkout's settings file.

For the first real run, choose a suitable brief proxy outage and execute the
same installed service the timer will use:

```bash
sudo systemctl start --no-block caddy-backup.service
sudo journalctl -fu caddy-backup.service
```

The service stops only the existing Caddy container, captures the file and
both volumes locally, and attempts to restart Caddy even if capture fails.
It refuses a recovery point after a forced kill. HTTP/HTTPS checks follow the
restart. Compression and NAS transfer occur only after those checks pass.
The manifest records elapsed time from stop through successful health checks.
Proxy connections can be interrupted; this is not a zero-downtime snapshot.
Do not change configuration, recreate the container, or run other volume writers
during capture. The script lock prevents overlapping backup jobs, not unrelated
deployment commands.

Successful recovery sets appear directly beneath the NAS mount, without a
hardcoded hostname directory:

```text
<UTC-timestamp>-<unique-suffix>/
  config.tar.gz           # Caddyfile only
  caddy-data.tar.gz       # /data, including CA and private keys
  caddy-config.tar.gz     # /config
  manifest.json
  SHA256SUMS
```

The manifest includes source hostname, settings, Git revision/status, image
reference/ID/digests and a SHA256 of the internal root certificate's PEM file.
It does not include private-key contents. Archives do contain private keys:
restrict NAS export access and verify QNAP ACLs, not just the Unix mode bits.
The job does not encrypt the archives. Decide on encryption and key recovery
separately if required.

Remote files are copied under a hidden `.partial` directory, fsynced and read
back for checksum verification before the directory is renamed complete. Local
staging is deleted only after successful publication; failed local sets and
partial transfers are retained for investigation. After publication the job
keeps the newest 30 recognized completed sets on this export for the configured
pair of volumes and deletes older recognized sets. A backup or publication
failure skips cleanup. Matching across source hostnames preserves history across
host replacement; use a dedicated export and a single writer for this backup
stream. Partial, malformed, foreign, unexpected and symlinked sets are excluded
and left untouched. Recognition checks names, expected files, manifest fields
and checksum-list format; it does not rehash historical backups. Verify archive
checksums and exercise restoration separately. A cleanup failure marks the job
failed even if the new backup has already been published.

Preview the recognized count and candidates without stopping Caddy or deleting
anything:

```bash
sudo make backup-retention-dry-run
```

An ensuing manual backup adds a set, so its actual deletion list can differ from
the preview by one. Counted sets are recovery points, not days; a manual backup
counts too. Notifications are not implemented. A hard-NFS stall can leave a job blocked while
Caddy is already running; the overlap lock prevents another backup from piling
up. Monitor stale jobs and storage consumption.

After confirming a manual backup and its checksums, enable the timer:

```bash
timedatectl show -p Timezone
sudo systemctl enable --now caddy-backup.timer
systemctl list-timers --all caddy-backup.timer --no-pager
```

The supplied timer runs at **03:15 in the host's local timezone**, with no random
delay and no catch-up run after missed events. Confirm or change the host timezone
before enabling it. For a different schedule, use a systemd timer override that
clears `OnCalendar=` before setting the replacement. Live retention testing and alerting remain operator deployment steps; isolated
tests do not verify the deployed NAS or recovery sets.

Inspect a chosen completed set with root permissions if its NAS directory is
restricted:

```bash
sudo sh -c 'cd "$1" && sha256sum -c SHA256SUMS && cat manifest.json' \
  sh /mnt/caddy-backups/CHOSEN-RECOVERY-SET
```

For a later restore drill: mount the NAS read-only on a separate target, verify
checksums, recover the deployment checkout, restore `Caddyfile` into it and
restore both volume archives into empty volumes with the correct Compose names.
Preserve numeric volume ownership (`10005:10005` for this image). Start only
after all three payloads are restored. Test using forced hostname resolution
before DNS cutover, check the recovered CA fingerprint and verify trusted HTTPS
without installing a replacement root on clients. The manifest's settings record
backup operations; it is not an additional application restore payload. No
automated restore tool or successful Caddy restore drill is claimed yet.

Run isolated safety tests with `make backup-test`. They never contact the NAS
or Docker. The real-archive smoke test requires GNU tar and skips on platforms
without it.

## Adding Homelab Routes

For the first deployment, create a local `Caddyfile` from the tracked example
and edit it for the target host. Preserve an existing Caddyfile on later updates:

```bash
cp Caddyfile.example Caddyfile
make up
```

For subsequent route edits, run `make restart`.

Example Proxmox route:

```caddyfile
proxmox.home.arpa {
	reverse_proxy https://192.168.1.10:8006 {
		transport http {
			tls_insecure_skip_verify
		}
	}
}
```

Use `home.arpa` or another local DNS zone instead of `.local` when possible. `.local` is reserved for mDNS and can conflict with normal DNS behavior.

For hosts-file testing, point each name at the Docker host running Caddy:

```text
192.168.1.20 proxmox.home.arpa
```

## Release

Publish a multi-platform release:

```bash
make build-multiarch
```

## Optional Pi-hole integration on the same Docker host

Add a local A record in Pi-hole: `pihole.home.arpa -> 192.168.1.202`.
When explicitly started with their `docker-compose.proxy.yaml` overlays,
both Compose projects join the external `homelab-proxy` bridge in addition to
their existing default networks. Caddy uses Docker DNS to reach `pihole-new:80`;
it does not connect to the host's loopback port 8080. Pi-hole's existing
loopback admin binding remains available for recovery through an SSH tunnel.

Add this block to the local `Caddyfile`, preserving existing routes:

```caddyfile
pihole.home.arpa {
    tls internal
    reverse_proxy pihole-new:80
}
```

`Caddyfile` is intentionally ignored by Git. The tracked `Caddyfile.example`
contains this route as a commented example; a Git pull on the Docker host does
not update its local Caddyfile. Do not copy the example over an existing config.

After updating both repositories and the host's local Caddyfile, run each step
on the Docker host. Recreating Pi-hole briefly interrupts DNS; named volumes
are retained. No image rebuild is needed for these Compose/config changes.

```bash
# Once per Docker host; reuse the network if it already exists.
docker network inspect homelab-proxy >/dev/null 2>&1 || docker network create homelab-proxy

# From ~/image-pihole (retain its existing .env and .secrets).
docker compose -f docker-compose.yaml -f docker-compose.proxy.yaml config --quiet
docker compose -f docker-compose.yaml -f docker-compose.proxy.yaml up -d --no-deps pihole

# From ~/image-caddy; validate before recreating Caddy to attach its network.
docker compose -f docker-compose.yaml -f docker-compose.proxy.yaml config --quiet
docker compose -f docker-compose.yaml -f docker-compose.proxy.yaml run --rm --no-deps --entrypoint caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
docker compose -f docker-compose.yaml -f docker-compose.proxy.yaml up -d --no-deps caddy
```

Visit `https://pihole.home.arpa/admin/`. `tls internal` uses Caddy's existing
local CA, separate from FreeIPA's CA. Client devices need to trust that CA to
avoid certificate warnings. If it is not already trusted, export only its public
root certificate from the running Caddy container:

```bash
docker compose cp caddy:/data/caddy/pki/authorities/local/root.crt ./caddy-root.crt
```

Transfer that public certificate securely and trust it on authorized home
devices. Do not copy the CA private key or change managed work-device policies.
The work Mac's managed DNS may still prevent browser resolution even when a
direct `dig @192.168.1.202 pihole.home.arpa A +short` succeeds.

Caddy can run without Pi-hole: other routes remain available, while this route
returns 502 if its backend is absent. The external network must exist at startup;
Compose does not create or delete it. Either project's `docker compose down`
leaves the shared network and named volumes intact. No `depends_on` links the
projects. Only trusted proxy backends should join this shared network.

References: [Docker cross-project networking](https://docs.docker.com/compose/how-tos/networking/),
[Caddy reverse proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy),
and [Caddy local HTTPS trust](https://caddyserver.com/docs/automatic-https#local-https).

### Why an optional shared network?

The base `docker-compose.yaml` runs this service independently. Ordinary
`docker compose up -d` or `make up` does not require `homelab-proxy`, a sibling
repository, or the other container. Image builds and image runtime defaults do
not depend on this network.

Each Compose project normally has its own private default bridge. A container
on one project's default bridge cannot discover the other project's service
through Docker DNS. Also, `127.0.0.1` inside Caddy refers to Caddy itself, not
the Docker host or Pi-hole. The optional shared bridge gives Caddy a stable
Docker name, `pihole-new`, through which it can reach Pi-hole's internal HTTP
port 80. No fixed container IP or additional LAN web port is needed.

This bridge exists only inside one Docker host. It is not a UniFi VLAN, a LAN
DNS zone, or a replacement for Pi-hole's DNS service. Browser requests still
resolve `pihole.home.arpa` to the host's LAN IP and connect to Caddy on 443.
Caddy then makes a separate HTTP request over the bridge to Pi-hole. DNS
queries from LAN clients still use Pi-hole's published host port 53. The
`.202` address and `pihole.home.arpa` name describe this homelab, not required
values for another developer.

The overlay is optional because another deployment may run only one service,
use another reverse proxy, or put the services on different machines. For
separate machines, configure a reachable, appropriately protected backend
address instead; this single-host bridge cannot connect them. A standalone
Pi-hole installation can use its published admin port, and standalone Caddy
can proxy any configured reachable backend.

When this integration is enabled, create `homelab-proxy` once on the Docker
host. `external: true` means the operator owns its lifecycle: neither Compose
project creates or deletes it. The services have no cross-project startup
ordering or `depends_on`. Caddy starts without Pi-hole, but requests to the
Pi-hole route return 502 while the backend is unavailable. Pi-hole continues
serving DNS without Caddy. Only trusted proxy backends should share this
network, since members can reach each other's container ports.

To keep the overlay enabled across ordinary Makefile operations, add this line
once to each project's local `.env` (preserving existing settings):

```dotenv
COMPOSE_FILE=docker-compose.yaml:docker-compose.proxy.yaml
```

Compose reads this setting itself; the Makefiles do not source `.env` as shell
code. Then `make config`, `make up`, `make down`, `make restart`, `make status`,
and `make logs` use the same selection. `make up` creates `homelab-proxy` if the
proxy overlay is selected and the network is missing. With no `COMPOSE_FILE`
setting, ordinary startup remains standalone and creates no shared network.
The colon separator applies on Linux/macOS.

After editing `.env`, use `make down` then `make up` to recreate containers with
the selected networks. These commands preserve named volumes. Pi-hole's port
preflight requires it to be stopped before `make up`, and its published port 53
may require `sudo make up`. Plan for a DNS interruption. If the Docker host
resolves through this same Pi-hole, run `make pull` in `image-pihole` before
stopping it. Pi-hole's `make up` uses `--pull missing`, so an already pulled
image can start without a registry lookup while DNS is down. The named volume
and password secret are retained.

To return to standalone operation, remove the Pi-hole route from Caddy's local
Caddyfile, remove the `COMPOSE_FILE` line in each `.env`, and recreate each
service with `make down` / `make up`. The external network remains on the host;
remove it separately only when no deployment uses it. Do not use `down -v`.

See [Docker's cross-project networking documentation](https://docs.docker.com/compose/how-tos/networking/#connecting-multiple-compose-projects).
