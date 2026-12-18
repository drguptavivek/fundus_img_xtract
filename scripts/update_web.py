"""Stage a committed release and cut over web through HAProxy and/or Celery."""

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
CELERY_PROFILES = {
    "celery-s3-worker": "general",
    "celery-general-worker": "general",
    "celery-screening-intake-worker": "general",
    "celery-screening-inference-worker": "general",
    "celery-ocr-worker": "ocr",
    "celery-beat": "beat",
}
CELERY_TASKS = {
    "celery-s3-worker": "celery_tasks.tasks.s3_tasks.sync_media_object_task",
    "celery-general-worker": "celery_tasks.tasks.maintenance_tasks.",
    "celery-screening-intake-worker": "celery_tasks.tasks.remidio_tasks.run_remidio_api_project_sync_task",
    "celery-screening-inference-worker": "celery_tasks.tasks.wadhwani_tasks.run_wadhwani_glaucoma_batch_task",
    "celery-ocr-worker": "celery_tasks.tasks.zip_tasks.",
}
DEDICATED_WORKERS = {
    "celery-s3-worker": ("s3", "s3_sync"),
    "celery-screening-intake-worker": ("screening-intake", "screening_intake"),
    "celery-screening-inference-worker": ("screening-inference", "screening_inference"),
}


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
    """Pin web and its venv builder to the selected release."""
    lines = original.splitlines()
    pin_source(lines, "web", release, env_files)
    pin_source(lines, "web-venv-builder", release, (), builder=True)
    pin_venv(lines, "web_venv", volume)
    return "\n".join(lines) + "\n"


def pin_source(lines: list[str], name: str, release: str, env_files: tuple[str, ...], *, builder=False) -> None:
    if f"  {name}:" not in lines:
        _, end = section(lines, "services", 0)
        lines[end:end] = [f"  {name}:", "    volumes:"]
    start, end = section(lines, name, 2)
    service = lines[start:end]
    if "    volumes:" not in service:
        service.append("    volumes:")
    volume_start, volume_end = section(service, "volumes", 4)
    root_mount = re.compile(r"^\s*-\s+.*:/app(?:[:][a-z,]+)?\"?$")
    mounts = service[volume_start + 1:volume_end]
    matches = [index for index, line in enumerate(mounts) if root_mount.fullmatch(line)]
    if len(matches) > 1:
        raise ValueError(f"Expected at most one /app bind mount for {name}.")
    mount = f"{release}:/app" + (":ro" if builder else "")
    index = matches[0] if matches else 0
    mounts[index:index + len(matches)] = [f"      - {json.dumps(mount)}"]
    for env_file in env_files:
        mount = f"./{env_file}:/app/{env_file}:ro"
        if not any(mount in line for line in mounts):
            if any(f":/app/{env_file}" in line for line in mounts):
                raise ValueError(f"The {name} override already mounts {env_file} differently.")
            mounts.append(f"      - {json.dumps(mount)}")
    service[volume_start + 1:volume_end] = mounts
    if name in CELERY_PROFILES:
        if "    environment:" not in service:
            service.append("    environment:")
        env_start, env_end = section(service, "environment", 4)
        env_lines = service[env_start + 1:env_end]
        env_lines = [line for line in env_lines if not line.strip().startswith("UV_NO_SYNC:")]
        service[env_start + 1:env_end] = ['      UV_NO_SYNC: "true"', *env_lines]
    lines[start:end] = service


def pin_venv(lines: list[str], key: str, volume: str) -> None:
    top, bottom = section(lines, "volumes", 0)
    volumes = lines[top:bottom]
    if f"  {key}:" not in volumes:
        volumes.append(f"  {key}:")
    start, end = section(volumes, key, 2)
    if any(line.strip() and not line.lstrip().startswith(("#", "name:")) for line in volumes[start + 1:end]):
        raise ValueError(f"The local {key} override has settings beyond its volume name.")
    volumes[start:end] = [f"  {key}:", f"    name: {volume}"]
    lines[top:bottom] = volumes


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
    (release / ".venv").mkdir(exist_ok=True)
    return release


def release_volume(release: Path, project: str, profile: str) -> str:
    checksum = hashlib.sha256((release / f"requirements-{profile}.txt").read_bytes()).hexdigest()
    return f"{project}_{profile}_venv_{checksum[:16]}"


def prepare_venv(compose: list[str], release: Path, volume: str, project: str, profile: str = "web") -> None:
    run("docker", "volume", "create", "--label", f"com.docker.compose.project={project}",
        "--label", f"com.docker.compose.volume={profile}_venv", volume)
    subprocess.run(
        [*compose, "run", "--rm", "--no-deps", "-T", "-v", f"{release}:/app:ro",
         "-v", f"{volume}:/app/.venv", f"{profile}-venv-builder"],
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
    volume = release_volume(release, config["name"], "web")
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


def worker_queues(command: list[str]) -> set[str]:
    for index, arg in enumerate(command):
        if arg in ("-Q", "--queues") and index + 1 < len(command):
            return set(command[index + 1].split(","))
        if arg.startswith("--queues="):
            return set(arg.partition("=")[2].split(","))
    raise ValueError("Expected explicit Celery worker queues in the Compose command.")


def worker_ready(compose: list[str], service: str, queues: set[str]) -> bool:
    code = """
import socket
import sys
from celery_worker import celery_app

prefix, expected_queues, task = sys.argv[1:]
node = f"{prefix}@{socket.gethostname()}"
inspect = celery_app.control.inspect(destination=[node], timeout=2)
queues = (inspect.active_queues() or {}).get(node, ())
registered = (inspect.registered() or {}).get(node, ())
sys.exit({queue["name"] for queue in queues} != set(expected_queues.split(","))
         or not any(name.startswith(task) for name in registered))
"""
    prefix = DEDICATED_WORKERS[service][0] if service in DEDICATED_WORKERS else "celery"
    return subprocess.run(
        [*compose, "exec", "-T", service, "uv", "run", "--no-sync", "python", "-c", code,
         prefix, ",".join(sorted(queues)), CELERY_TASKS[service]],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    ).returncode == 0


def replace_celery(compose: list[str], queues: dict[str, set[str]], *, include_beat: bool = True) -> None:
    services = [*queues, "celery-beat"] if include_beat else list(queues)
    subprocess.run([*compose, "stop", "--timeout", "3900", *services], check=True)
    subprocess.run([*compose, "up", "-d", "--no-deps", "--no-build", "--force-recreate", *services], check=True)
    for service, expected_queues in queues.items():
        wait_for(f"{service} queues and task registration", lambda: worker_ready(compose, service, expected_queues))
    if include_beat:
        wait_for("Celery Beat startup", lambda: "beat: Starting" in run(*compose, "logs", "--tail", "30", "celery-beat"))


def roll_celery(
    root: Path, state: Path, compose: list[str], revision: str, *, check_only: bool, include_beat: bool = True,
) -> None:
    config = json.loads(run(*compose, "config", "--format", "json"))
    project = config["name"]
    release = stage_release(root, state, revision)
    relative_release = "./" + release.relative_to(root).as_posix()
    env_files = tuple(name for name in ENV_FILES if (root / name).is_file())
    profiles = CELERY_PROFILES if include_beat else {service: CELERY_PROFILES[service] for service in CELERY_TASKS}
    volumes = {profile: release_volume(release, project, profile) for profile in dict.fromkeys(profiles.values())}
    override = root / "docker-compose.override.yml"
    original = override.read_text()
    lines = original.splitlines()
    for service in profiles:
        pin_source(lines, service, relative_release, env_files)
    for profile, volume in volumes.items():
        pin_source(lines, f"{profile}-venv-builder", relative_release, (), builder=True)
        pin_venv(lines, f"{profile}_venv", volume)
    proposed_path = state / "celery-proposed-override.yml"
    proposed_path.write_text("\n".join(lines) + "\n")
    proposed = [*compose, "-f", "docker-compose.yml", "-f", str(proposed_path)]
    candidate = json.loads(run(*proposed, "config", "--format", "json"))
    services = candidate["services"]
    for service, profile in profiles.items():
        mounts = {mount["target"]: mount for mount in services[service]["volumes"]}
        if (Path(mounts["/app"]["source"]) != release or mounts["/app/.venv"]["source"] != f"{profile}_venv"
                or candidate["volumes"][f"{profile}_venv"]["name"] != volumes[profile]):
            raise RuntimeError(f"The proposed Compose configuration does not isolate {service}.")
    queues = {service: worker_queues(services[service]["command"]) for service in CELERY_TASKS}
    for worker, (_, dedicated_queue) in DEDICATED_WORKERS.items():
        if queues[worker] != {dedicated_queue} or any(
            dedicated_queue in queue for service, queue in queues.items() if service != worker
        ):
            raise RuntimeError(f"The {dedicated_queue} queue must be assigned exclusively to {worker}.")

    for profile, volume in volumes.items():
        prepare_venv(proposed, release, volume, project, profile)
    if check_only:
        for service in profiles:
            if service == "celery-beat":
                code = "from celery_beat_app import celery_app; from celery_tasks.beat_scheduler import DatabaseScheduleScheduler"
                args = []
            else:
                code = ("import sys; from celery_worker import celery_app; "
                        "celery_app.loader.import_default_modules(); "
                        "assert any(name.startswith(sys.argv[1]) for name in celery_app.tasks)")
                args = [CELERY_TASKS[service]]
            subprocess.run(
                [*proposed, "run", "--rm", "--no-deps", "-T", "--entrypoint", "uv", service,
                 "run", "--no-sync", "python", "-c", code, *args], check=True,
            )
        print("Celery release verified. Running workers and Beat stayed in place.", flush=True)
        return

    if override.read_text() != original:
        raise RuntimeError("The local Compose override changed during Celery staging.")
    backup = state / f"override.before-celery-{time.time_ns()}.yml"
    shutil.copy2(override, backup)
    shutil.copymode(override, proposed_path)
    os.replace(proposed_path, override)
    print(f"Previous Celery settings: {backup}", flush=True)
    services_description = "Celery workers and Beat" if include_beat else "Celery workers"
    print(f"Replacing {services_description} on {revision[:12]}.", flush=True)
    replace_celery(compose, queues, include_beat=include_beat)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compose", default="docker compose")
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--scope", choices=("web", "workers", "celery", "all"), default="web")
    parser.add_argument("--check", action="store_true", help="Verify an isolated candidate without shifting traffic.")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent.parent
    os.chdir(root)
    state = root / "backups" / "web-deploy"
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    try:
        with (state / "update.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            compose = shlex.split(args.compose)
            revision = run("git", "rev-parse", "--verify", "--end-of-options", f"{args.ref}^{{commit}}")
            if args.scope == "all":
                roll_web(root, state, compose, revision, check_only=True)
            if args.scope in ("workers", "celery", "all"):
                roll_celery(root, state, compose, revision, check_only=args.check, include_beat=args.scope != "workers")
            if args.scope == "web" or (args.scope == "all" and not args.check):
                roll_web(root, state, compose, revision, check_only=args.check)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.CalledProcessError) as error:
        print(f"Release update failed: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
