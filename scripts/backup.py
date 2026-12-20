#!/usr/bin/python3
"""Back up Caddyfile and Caddy's two named volumes to a verified NFS export."""

import argparse
import datetime
import fcntl
import gzip
import hashlib
import json
import os
import re
from pathlib import Path
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time


def load_config(path):
    values = json.loads(path.read_text())
    required = {"container", "data_volume", "config_volume", "source",
                "destination", "staging", "tls_host"}
    if not isinstance(values, dict) or not required <= values.keys() or values.keys() - required - {"repo"}:
        raise ValueError("Config requires exactly: " + ", ".join(sorted(required)) + "; repo is optional")
    values.setdefault("repo", str(path.resolve().parent))
    if any(not isinstance(v, str) or not v.strip() for v in values.values()):
        raise ValueError("All backup settings must be nonempty strings")
    for key in ("repo", "destination", "staging"):
        values[key] = Path(values[key])
        if not values[key].is_absolute() or values[key].resolve() == Path("/"):
            raise ValueError(f"{key} must be an absolute non-root path")
    if values["data_volume"] == values["config_volume"]:
        raise ValueError("Data and config volumes must be different")
    host = values["tls_host"]
    if any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-" for c in host):
        raise ValueError("tls_host must be a DNS hostname without a scheme, path or port")
    paths = [values[k].resolve() for k in ("repo", "destination", "staging")]
    for i, first in enumerate(paths):
        for second in paths[i + 1:]:
            if first == second or first in second.parents or second in first.parents:
                raise ValueError("Repository, staging and destination must be separate, non-nested paths")
    return argparse.Namespace(**values)


def write_config(path, config):
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as stream:
            temporary = Path(stream.name)
            json.dump({k: str(v) for k, v in vars(config).items()}, stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def run(*args, timeout=60):
    return subprocess.check_output(args, text=True, timeout=timeout).strip()


def inspect(container):
    return json.loads(run("docker", "inspect", container))[0]


def git(repo, *args):
    return run("git", "--no-optional-locks", "-c", f"safe.directory={repo}",
               "-C", str(repo), *args)


def check_mount(destination, expected_source):
    # Trigger an automount, then reject autofs, the wrong share or local fallback.
    run("timeout", "30", "stat", str(destination / "."), timeout=35)
    entries = json.loads(run("findmnt", "-J", "-T", str(destination),
                             "-o", "SOURCE,FSTYPE,TARGET"))["filesystems"]
    if not any(e["source"] == expected_source and e["fstype"] in ("nfs", "nfs4")
               and e["target"] == str(destination) for e in entries):
        raise RuntimeError("Expected NFS export is not mounted; refusing local fallback")


def volume_paths(config, state):
    expected = {"/data": config.data_volume, "/config": config.config_volume}
    volumes = {}
    files = []
    for mount in state["Mounts"]:
        target = mount["Destination"]
        if target in expected and mount["Type"] == "volume" and mount["Name"] == expected[target]:
            volumes[target] = Path(mount["Source"])
        elif (target == "/etc/caddy/Caddyfile" and mount["Type"] == "bind"
              and Path(mount["Source"]).resolve() == (config.repo / "Caddyfile").resolve()):
            files.append(mount)
        else:
            raise RuntimeError(f"Unsupported mount at {target}; backup covers only Caddyfile, /data and /config")
    if set(volumes) != set(expected) or len(files) != 1:
        raise RuntimeError("Container must mount the configured named volumes and repository Caddyfile")
    for path in volumes.values():
        if path.resolve() == Path("/") or not path.is_dir():
            raise RuntimeError("Invalid Docker volume source")
    return volumes


def preflight(config):
    for tool in ("docker", "tar", "git", "curl", "findmnt", "timeout", "stat", "du"):
        if not shutil.which(tool):
            raise RuntimeError(f"Missing command: {tool}")
    caddyfile = config.repo / "Caddyfile"
    if caddyfile.is_symlink() or not caddyfile.is_file() or not caddyfile.stat().st_size:
        raise RuntimeError("Repository Caddyfile must be a nonempty regular file, not a symlink")
    git(config.repo, "rev-parse", "HEAD")
    state = inspect(config.container)
    if not state["State"]["Running"]:
        raise RuntimeError("Caddy must already be running; refusing backup during maintenance")
    volumes = volume_paths(config, state)
    for name in (config.data_volume, config.config_volume):
        users = run("docker", "ps", "--filter", f"volume={name}", "--format", "{{.Names}}")
        if set(users.splitlines()) != {config.container}:
            raise RuntimeError(f"Volume {name} must be used only by the selected running Caddy container")
    ca = volumes["/data"] / "caddy/pki/authorities/local/root.crt"
    if not ca.is_file():
        raise RuntimeError("Internal root CA not found; this backup workflow expects tls internal")
    # Staging must be local so the NAS is never part of the stopped capture path.
    staging_fs = json.loads(run("findmnt", "-J", "-T", str(config.staging),
                                "-o", "FSTYPE"))["filesystems"][0]["fstype"]
    if staging_fs not in ("ext2", "ext3", "ext4", "xfs", "btrfs", "zfs"):
        raise RuntimeError("Use a local persistent filesystem for staging")
    check_mount(config.destination, config.source)
    for directory in (config.staging, config.destination):
        with tempfile.TemporaryFile(dir=directory) as probe:
            probe.write(b"Caddy backup write test\n")
            probe.flush()
            os.fsync(probe.fileno())
    size = sum(int(run("du", "-sb", str(p)).split()[0])
               for p in (*volumes.values(), caddyfile))
    required = size * 3 + 256 * 1024 * 1024
    for directory in (config.staging, config.destination):
        if shutil.disk_usage(directory).free < required:
            raise RuntimeError(f"Insufficient free space in {directory}: need {required} bytes")
    run("docker", "exec", config.container, "caddy", "validate",
        "--config", "/etc/caddy/Caddyfile", "--adapter", "caddyfile")
    return state, volumes, ca


def endpoint(state, port):
    bindings = state["HostConfig"]["PortBindings"].get(port) or []
    if not bindings:
        raise RuntimeError(f"Missing published port {port}")
    # Current stack publishes IPv4; do not depend on DNS to reach the proxy.
    for binding in bindings:
        address = binding["HostIp"] or "127.0.0.1"
        if ":" not in address:
            return ("127.0.0.1" if address == "0.0.0.0" else address), binding["HostPort"]
    raise RuntimeError("Health checks require an IPv4 published binding")


def check_proxy(config, state, ca):
    address, port = endpoint(state, "8080/tcp")
    tls_address, tls_port = endpoint(state, "8443/tcp")
    common = ("curl", "--silent", "--show-error", "--noproxy", "*",
              "--connect-timeout", "3", "--max-time", "5")
    for attempt in range(15):
        try:
            if run(*common, "--fail", f"http://{address}:{port}/health", timeout=8) != "ok":
                raise RuntimeError("Unexpected HTTP health response")
            # Check trusted frontend TLS, independent of LAN DNS and backend availability.
            # A backend 4xx/5xx still proves Caddy answered after a verified handshake.
            status = run(*common, "--cacert", str(ca), "--resolve",
                         f"{config.tls_host}:{tls_port}:{tls_address}",
                         "--output", "/dev/null", "--write-out", "%{http_code}",
                         f"https://{config.tls_host}:{tls_port}/", timeout=8)
            if len(status) == 3 and status.isdigit() and 100 <= int(status) <= 599:
                print("HTTP health and internal-CA HTTPS checks passed", flush=True)
                return
        except (OSError, RuntimeError, subprocess.SubprocessError):
            pass
        if attempt < 14:
            time.sleep(2)
    raise RuntimeError("Caddy HTTP/HTTPS health checks failed")


def capture(config, volumes, local):
    # Guard before stop: timeout/termination during stop must still attempt restart.
    try:
        print("Stopping Caddy for local capture", flush=True)
        run("docker", "stop", "--time", "30", config.container)
        stopped = inspect(config.container)["State"]
        if stopped["Running"] or stopped.get("ExitCode") == 137:
            raise RuntimeError("Caddy did not stop gracefully; refusing recovery point")
        run("tar", "--numeric-owner", "--acls", "--xattrs", "-cpf",
            str(local / "config.tar"), "-C", str(config.repo), "Caddyfile", timeout=300)
        for target, name in (("/data", "caddy-data"), ("/config", "caddy-config")):
            run("tar", "--numeric-owner", "--acls", "--xattrs", "-cpf",
                str(local / f"{name}.tar"), "-C", str(volumes[target]), ".", timeout=300)
    finally:
        print("Starting Caddy", flush=True)
        run("docker", "start", config.container)


def digest(path):
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def publish(local, destination, expected_source):
    check_mount(destination, expected_source)
    partial = destination / ("." + local.name + ".partial")
    partial.mkdir(mode=0o700)
    for path in sorted(local.iterdir()):
        target = partial / path.name
        with path.open("rb") as source, target.open("xb") as output:
            shutil.copyfileobj(source, output)
            output.flush()
            os.fsync(output.fileno())
        if digest(path) != digest(target):
            raise RuntimeError(f"NAS checksum mismatch: {path.name}")
    final = destination / local.name
    partial.rename(final)
    return final


# Restrict retention to completed Caddy recovery sets on this export for the
# configured pair of volumes. Hostnames may change when a host is rebuilt.
KEEP_COMPLETED = 30
SET_NAME = re.compile(r"^(\d{8}T\d{6}Z)-[a-z0-9_]{8}$")
RECOVERY_FILES = {"config.tar.gz", "caddy-data.tar.gz", "caddy-config.tar.gz", "manifest.json", "SHA256SUMS"}
CHECKED_FILES = RECOVERY_FILES - {"SHA256SUMS"}


def is_completed_set(path, config):
    match = SET_NAME.fullmatch(path.name)
    if not match or path.is_symlink() or not path.is_dir():
        return False
    try:
        datetime.datetime.strptime(match.group(1), "%Y%m%dT%H%M%SZ")
        entries = list(path.iterdir())
        if {entry.name for entry in entries} != RECOVERY_FILES:
            return False
        if any(entry.is_symlink() or not entry.is_file() for entry in entries):
            return False
        manifest = json.loads((path / "manifest.json").read_text())
        if not isinstance(manifest, dict):
            return False
        source = manifest.get("backup_config")
        if (not isinstance(source, dict) or manifest.get("schema_version") != 1
                or manifest.get("created_utc") != match.group(1)
                or not isinstance(manifest.get("hostname"), str) or not manifest["hostname"].strip()
                or source.get("data_volume") != config.data_volume
                or source.get("config_volume") != config.config_volume
                or source.get("source") != config.source):
            return False
        lines = (path / "SHA256SUMS").read_text().splitlines()
        checks = [re.fullmatch(r"[0-9a-f]{64}  ([a-zA-Z0-9.-]+)", line) for line in lines]
        return (all(checks) and len(checks) == len(CHECKED_FILES)
                and {check.group(1) for check in checks} == CHECKED_FILES)
    except (OSError, ValueError, TypeError, UnicodeError):
        return False


def retention(config, *, published=None, dry_run=False):
    destination = config.destination
    check_mount(destination, config.source)
    candidates = sorted((p for p in destination.iterdir() if is_completed_set(p, config)),
                        key=lambda p: p.name, reverse=True)
    print(f"Retention: {len(candidates)} recognized completed sets; keep {KEEP_COMPLETED}", flush=True)
    if published is not None:
        if published not in candidates:
            raise RuntimeError("Published backup is not a recognized retention candidate")
        if candidates[0].name[:16] > published.name[:16]:
            raise RuntimeError("A backup is newer than the just-published set; refusing cleanup")
        candidates.remove(published)
        candidates.insert(0, published)
    expired = candidates[KEEP_COMPLETED:]
    for path in expired:
        if dry_run:
            print(f"Would delete: {path.name}", flush=True)
            continue
        check_mount(destination, config.source)
        if not is_completed_set(path, config):
            raise RuntimeError(f"Retention candidate changed; refusing deletion: {path.name}")
        shutil.rmtree(path)
        print(f"Deleted backup: {path.name}", flush=True)
    if not expired:
        print("Retention: no completed sets to delete", flush=True)
    return len(candidates), len(expired)


def backup(config, state, volumes, ca):
    stamp = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    local = Path(tempfile.mkdtemp(prefix=stamp + "-", dir=config.staging))
    print(f"Local recovery set: {local}", flush=True)
    manifest = {
        "schema_version": 1, "created_utc": stamp, "hostname": socket.gethostname(),
        "backup_config": {k: str(v) for k, v in vars(config).items()},
        "git_commit": git(config.repo, "rev-parse", "HEAD"),
        "git_status": git(config.repo, "status", "--porcelain"),
        "image_reference": state["Config"]["Image"], "image_id": state["Image"],
        "image_digests": json.loads(run("docker", "image", "inspect", state["Image"],
                                         "--format", "{{json .RepoDigests}}")),
        "internal_root_ca_pem_sha256": digest(ca),
        "archives": {"config.tar.gz": "repository Caddyfile only",
                     "caddy-data.tar.gz": "/data", "caddy-config.tar.gz": "/config"},
    }
    manifest_path = local / "manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    started = time.monotonic()
    capture(config, volumes, local)
    check_proxy(config, state, ca)
    manifest["stop_through_health_validation_seconds"] = round(time.monotonic() - started, 2)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n")
    # Caddy is back before compression or any archive transfer to NFS.
    for raw in sorted(local.glob("*.tar")):
        archive = raw.with_suffix(".tar.gz")
        with raw.open("rb") as source, gzip.open(archive, "wb", compresslevel=1) as target:
            shutil.copyfileobj(source, target)
        run("tar", "-tzf", str(archive), timeout=300)
        raw.unlink()
    (local / "SHA256SUMS").write_text("".join(
        f"{digest(p)}  {p.name}\n" for p in sorted(local.iterdir())))
    final = publish(local, config.destination, config.source)
    shutil.rmtree(local)
    print(f"Backup complete and NAS checksums verified: {final}", flush=True)
    retention(config, published=final)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--check", action="store_true", help="Preflight without stopping Caddy")
    modes.add_argument("--retention-dry-run", action="store_true", help="List completed sets that exceed the retention count without deleting or stopping Caddy")
    parser.add_argument("--config", type=Path, default=Path("/etc/caddy-backup.json"))
    parser.add_argument("--write-config", type=Path, help="Install settings snapshot only")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Run with sudo")
    if args.write_config and (args.check or args.retention_dry_run):
        parser.error("--write-config cannot be combined with a check mode")
    os.umask(0o077)
    config = load_config(args.config)
    if args.write_config:
        write_config(args.write_config, config)
        print(f"Installed backup settings: {args.write_config}", flush=True)
        return
    config.staging.mkdir(mode=0o700, parents=True, exist_ok=True)
    config.staging.chmod(0o700)
    with (config.staging / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if args.retention_dry_run:
            retention(config, dry_run=True)
            return
        state, volumes, ca = preflight(config)
        check_proxy(config, state, ca)
        print("Preflight passed; Caddy is still running", flush=True)
        if not args.check:
            backup(config, state, volumes, ca)


def interrupted(signum, frame):
    raise RuntimeError(f"Interrupted by signal {signum}")


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    try:
        main()
    except (OSError, RuntimeError, subprocess.SubprocessError, KeyError, ValueError) as error:
        print(f"Backup failed: {error}", file=sys.stderr, flush=True)
        sys.exit(1)
