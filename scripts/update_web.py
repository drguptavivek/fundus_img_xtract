"""Stage and roll a committed web release through the local HAProxy service."""

from __future__ import annotations

import argparse
import csv
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time


STANDBY = "fundus-web-next"
PREFLIGHT = "fundus-web-preflight"
PORT = 5002
ENV_FILES = ("deploy.config.env", "deploy.secrets.env", "develop.config.env")


def run(*command: str) -> str:
    return subprocess.check_output(command, text=True).strip()


def section(lines: list[str], header: str, spaces: int) -> tuple[int, int]:
    """Find one block in the repository's local Compose override."""
    marker = f"{' ' * spaces}{header}:"
    starts = [index for index, line in enumerate(lines) if line.strip() == header + ":" and line.startswith(marker)]
    if len(starts) != 1:
        raise ValueError(f"Expected one {header!r} block in the local Compose override.")
    start = starts[0]
    for index in range(start + 1, len(lines)):
        line = lines[index]
        if line.strip() and not line.lstrip().startswith("#") and len(line) - len(line.lstrip()) <= spaces:
            return start, index
    return start, len(lines)


def render_override(original: str, release: str, volume: str, env_files: tuple[str, ...]) -> str:
    """Update only the local web source, its env-file mounts, and its venv name."""
    lines = original.splitlines()
    start, end = section(lines, "web", 2)
    web = lines[start:end]
    root_mount = re.compile(r"^\s*-\s+.*:/app(?:[:][a-z,]+)?\"?$")
    matches = [index for index, line in enumerate(web) if root_mount.fullmatch(line)]
    if len(matches) != 1:
        raise ValueError("Expected one /app bind mount in the local web override.")
    mount_index = matches[0]
    indent = web[mount_index][: len(web[mount_index]) - len(web[mount_index].lstrip())]
    web[mount_index] = f"{indent}- {json.dumps(f'{release}:/app')}"
    for env_file in env_files:
        mount = f"./{env_file}:/app/{env_file}:ro"
        if not any(mount in line for line in web):
            if any(f":/app/{env_file}" in line for line in web):
                raise ValueError(f"The web override already mounts {env_file} differently.")
            web.insert(mount_index + 1, f"{indent}- {json.dumps(mount)}")
    lines[start:end] = web

    start, end = section(lines, "volumes", 0)
    volumes = lines[start:end]
    start, end = section(volumes, "web_venv", 2)
    block = volumes[start:end]
    if any(line.strip() and not line.lstrip().startswith(("#", "name:")) for line in block[1:]):
        raise ValueError("The local web_venv override has settings beyond its volume name.")
    volumes[start:end] = ["  web_venv:", f"    name: {volume}"]
    top, bottom = section(lines, "volumes", 0)
    lines[top:bottom] = volumes
    return "\n".join(lines) + "\n"


def wait_for(description, check, *, timeout: int = 90) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(2)
    raise RuntimeError(f"Timed out waiting for {description}.")


def healthy(url: str) -> bool:
    return subprocess.run(
        ["curl", "-fsS", "--max-time", "4", "-o", "/dev/null", url],
        stderr=subprocess.DEVNULL,
    ).returncode == 0


def compose_probe(compose: list[str], service: str) -> bool:
    return subprocess.run(
        [*compose, "exec", "-T", service, "curl", "-fsS", "--max-time", "4", "-o", "/dev/null",
         "http://127.0.0.1:5001/healthz"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def haproxy(compose: list[str], command: str) -> str:
    return run(*compose, "exec", "-T", "haproxy", "sh", "-c",
               'printf "%s\\n" "$1" | nc -w 3 127.0.0.1 9999', "haproxy", command)


def backend_status(compose: list[str]) -> dict[str, dict[str, str]]:
    data = haproxy(compose, "show stat").removeprefix("# ")
    return {
        row["svname"]: row for row in csv.DictReader(io.StringIO(data))
        if row["pxname"] == "fundus_web"
    }


def set_backend(compose: list[str], backend: str, state: str) -> None:
    reply = haproxy(compose, f"set server fundus_web/{backend} state {state}")
    if reply:
        raise RuntimeError(f"HAProxy rejected state {state}: {reply}")


def check_schema(candidate: str) -> None:
    def revisions(command: str) -> set[str]:
        output = run("docker", "exec", candidate, "uv", "run", "--no-sync", "alembic", command)
        return set(re.findall(r"(?m)^([a-f0-9]+)(?:\s|$)", output))

    heads = revisions("heads")
    if not heads or revisions("current") != heads:
        raise RuntimeError("The release does not match the live database revision. Plan the migration separately.")


def stage_release(root: Path, state: Path, revision: str) -> Path:
    releases = state / "releases"
    releases.mkdir(exist_ok=True)
    release = releases / revision
    if not release.is_dir():
        temporary = Path(tempfile.mkdtemp(dir=releases, prefix=".stage-"))
        try:
            with tempfile.TemporaryFile(dir=state) as archive:
                subprocess.run(["git", "archive", revision], stdout=archive, check=True, cwd=root)
                archive.seek(0)
                subprocess.run(["tar", "-xf", "-", "-C", str(temporary)], stdin=archive, check=True)
            temporary.rename(release)
        finally:
            if temporary.exists():
                shutil.rmtree(temporary)
    return release


def prepare_venv(compose: list[str], release: Path, volume: str, project: str) -> None:
    run("docker", "volume", "create", "--label", f"com.docker.compose.project={project}",
        "--label", "com.docker.compose.volume=web_venv", volume)
    subprocess.run(
        [*compose, "run", "--rm", "--no-deps", "-T", "-v", f"{release}:/app:ro",
         "-v", f"{volume}:/app/.venv", "web-venv-builder"],
        check=True,
    )


def stop_candidate(name: str) -> None:
    run("docker", "stop", "--timeout", "60", name)
    run("docker", "rm", name)


def remove_stopped_candidate(name: str, project: str) -> None:
    inspection = subprocess.run(
        ["docker", "inspect", "--type", "container", "--format",
         '{{.State.Running}} {{index .Config.Labels "com.docker.compose.project"}} '
         '{{index .Config.Labels "com.docker.compose.service"}} {{index .Config.Labels "com.docker.compose.oneoff"}}',
         name],
        text=True, capture_output=True,
    )
    if inspection.returncode:
        if "No such" in inspection.stderr:
            return
        raise RuntimeError(f"Cannot check whether {name} is available: {inspection.stderr.strip()}")
    fields = inspection.stdout.split()
    if len(fields) != 4 or fields[0] != "false" or fields[1:3] != [project, "web"] or fields[3].lower() != "true":
        raise RuntimeError(f"{name} already exists and is not an idle Compose web candidate.")
    run("docker", "rm", name)


def roll_web(root: Path, state: Path, compose: list[str], ref: str, *, check_only: bool) -> None:
    config = json.loads(run(*compose, "config", "--format", "json"))
    services = config["services"]
    web = services.get("web", {})
    if not services.get("haproxy") or web.get("ports"):
        raise RuntimeError("Expected HAProxy to own the published port and web to run on the Compose network.")
    if backend_status(compose).get("current", {}).get("status") != "UP":
        raise RuntimeError("HAProxy's current web backend must be healthy before staging an update.")
    public_url = f"http://127.0.0.1:{services['haproxy']['ports'][0]['published']}/healthz"

    revision = run("git", "rev-parse", "--verify", "--end-of-options", f"{ref}^{{commit}}")
    release = stage_release(root, state, revision)
    requirements_hash = hashlib.sha256((release / "requirements-web.txt").read_bytes()).hexdigest()
    volume = f"{config['name']}_web_venv_{requirements_hash[:16]}"
    env_files = tuple(name for name in ENV_FILES if (root / name).is_file())
    override = root / "docker-compose.override.yml"
    original = override.read_text()
    updated = render_override(original, "./" + release.relative_to(root).as_posix(), volume, env_files)
    ports_check = state / "proposed-override.yml"
    ports_check.write_text(updated)
    proposed = json.loads(run(
        *compose, "-f", "docker-compose.yml", "-f", str(ports_check), "config", "--format", "json",
    ))
    if proposed["services"]["web"].get("ports") or proposed["volumes"]["web_venv"]["name"] != volume:
        raise RuntimeError("The proposed Compose configuration does not isolate the web release.")

    candidate = PREFLIGHT if check_only else STANDBY
    remove_stopped_candidate(candidate, config["name"])
    prepare_venv(compose, release, volume, config["name"])
    candidate_env = state / "candidate.env"
    candidate_env.write_text("MATERIALIZED_VIEW_SCHEDULE_ENABLED=false\nTHUMBNAIL_MAINTENANCE_ENABLED=false\n")
    extra_env = web.get("environment", {}).get("FUNDUS_ENV_FILES")
    candidate_env_path = ":".join(filter(None, (extra_env, "/run/fundus-web-candidate.env")))
    mounts = [f"{release}:/app", f"{volume}:/app/.venv", f"{candidate_env}:/run/fundus-web-candidate.env:ro"]
    mounts.extend(f"{root / name}:/app/{name}:ro" for name in env_files)
    volume_args = [arg for mount in mounts for arg in ("--volume", mount)]
    print(f"Starting web release {revision[:12]} on loopback port {PORT}.", flush=True)
    drained = False
    replacing = False
    started = False
    try:
        if not check_only:
            set_backend(compose, "candidate", "maint")
        run(
            *compose, "run", "--detach", "--no-deps", "--name", candidate, "--publish", f"127.0.0.1:{PORT}:5001",
            "--env", "RUN_MIGRATIONS=false", "--env", f"FUNDUS_ENV_FILES={candidate_env_path}",
            *volume_args, "web", "uv", "run", "--no-sync", "gunicorn", "-c", "gunicorn_config.py",
            "--workers", "1", "wsgi:application",
        )
        started = True
        wait_for("candidate HTTP health", lambda: healthy(f"http://127.0.0.1:{PORT}/healthz"))
        check_schema(candidate)
        if check_only:
            print("Candidate verified. Public traffic stayed on the primary backend.", flush=True)
            return
        set_backend(compose, "candidate", "ready")
        wait_for("candidate health in HAProxy", lambda: backend_status(compose)["candidate"]["status"] == "UP")
        if override.read_text() != original:
            raise RuntimeError("The local Compose override changed during staging.")
        print("Switching new requests to the candidate and draining the primary.", flush=True)
        drained = True
        set_backend(compose, "current", "drain")
        wait_for("public endpoint through the candidate", lambda: healthy(public_url))
        wait_for("primary requests to finish", lambda: backend_status(compose)["current"]["scur"] == "0", timeout=180)

        backup = state / f"override.before-{time.time_ns()}.yml"
        shutil.copy2(override, backup)
        shutil.copymode(override, ports_check)
        replacing = True
        os.replace(ports_check, override)
        subprocess.run([*compose, "up", "-d", "--no-deps", "web"], check=True)
        wait_for("replacement web health", lambda: compose_probe(compose, "web"))
        set_backend(compose, "current", "ready")
        wait_for("new primary health in HAProxy", lambda: backend_status(compose)["current"]["status"] == "UP")
        wait_for("public endpoint through the new primary", lambda: healthy(public_url))
        wait_for("candidate requests to finish", lambda: backend_status(compose)["candidate"]["scur"] == "0", timeout=180)
        print(f"Web now serves {revision[:12]} through HAProxy. Previous settings: {backup}", flush=True)
        replacing = drained = False
    except (Exception, KeyboardInterrupt):
        if replacing:
            print(f"Candidate left serving. Previous Compose override: {backup}", file=sys.stderr)
            set_backend(compose, "current", "drain")
        elif drained:
            try:
                set_backend(compose, "current", "ready")
                wait_for("original primary health", lambda: backend_status(compose)["current"]["status"] == "UP")
            except (RuntimeError, OSError, subprocess.CalledProcessError):
                replacing = True  # Keep a healthy fallback online if the original primary cannot be restored.
                print("Candidate left running because the original primary could not be verified.", file=sys.stderr)
        raise
    finally:
        if started and not replacing:
            stop_candidate(candidate)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose", default="docker compose")
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--check", action="store_true", help="Verify an isolated candidate without shifting traffic.")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    os.chdir(root)
    state = root / "backups" / "web-deploy"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with (state / "update.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            roll_web(root, state, shlex.split(args.compose), args.ref, check_only=args.check)
    except (OSError, RuntimeError, ValueError, subprocess.CalledProcessError) as error:
        print(f"Web update failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
