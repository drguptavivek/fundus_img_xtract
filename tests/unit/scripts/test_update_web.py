import json
import subprocess

import pytest

from scripts import update_web


OVERRIDE = """services:
  web:
    ports: !reset []
    volumes:
      - .:/app
      - ./files:/app/files
      - web_venv:/app/.venv
  celery-beat:
    volumes:
      - .:/app
volumes:
  web_venv:
    name: original_web
  beat_venv:
    name: original_beat
"""


def test_override_keeps_shared_mounts_and_worker_configuration():
    updated = update_web.render_override(OVERRIDE, "./release-a", "new_web", ("deploy.secrets.env",))
    assert '      - "./release-a:/app"' in updated
    assert '      - "./deploy.secrets.env:/app/deploy.secrets.env:ro"' in updated
    assert "      - ./files:/app/files" in updated
    assert "  celery-beat:\n    volumes:\n      - .:/app" in updated
    assert "  beat_venv:\n    name: original_beat" in updated
    again = update_web.render_override(updated, "./release-b", "next_web", ("deploy.secrets.env",))
    assert "./release-a" not in again
    assert again.count("deploy.secrets.env:ro") == 1
    assert "    name: next_web" in again


def test_reused_release_gets_venv_mount_point(tmp_path):
    state = tmp_path / "state"
    release = state / "releases" / "release-id"
    release.mkdir(parents=True)

    assert update_web.stage_release(tmp_path, state, release.name) == release
    assert (release / ".venv").is_dir()
    assert update_web.stage_release(tmp_path, state, release.name) == release


def test_pin_celery_override_adds_new_worker_and_keeps_existing_settings():
    lines = OVERRIDE.splitlines()
    update_web.pin_source(lines, "celery-s3-worker", "./r1", ("deploy.secrets.env",))
    update_web.pin_source(lines, "celery-beat", "./r1", ("deploy.secrets.env",))
    update_web.pin_venv(lines, "general_venv", "new_general")
    update_web.pin_source(lines, "celery-s3-worker", "./r2", ("deploy.secrets.env",))
    rendered = "\n".join(lines)

    assert rendered.count("  celery-s3-worker:") == 1
    assert rendered.count("deploy.secrets.env:ro") == 2
    assert rendered.count('UV_NO_SYNC: "true"') == 2
    assert '      - "./r2:/app"' in rendered
    assert "    name: original_web" in rendered
    assert "    name: new_general" in rendered


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--scope", "web"], [("web", False)]),
        (["--scope", "celery"], [("celery", False)]),
        (["--scope", "celery", "--check"], [("celery", True)]),
        (["--scope", "workers"], [("workers", False)]),
        (["--scope", "all"], [("web", True), ("celery", False), ("web", False)]),
        (["--scope", "all", "--check"], [("web", True), ("celery", True)]),
    ],
)
def test_cutover_scope(args, expected, tmp_path, monkeypatch):
    from pathlib import Path
    import sys

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(update_web, "__file__", str(tmp_path / "scripts" / "update_web.py"))
    monkeypatch.setattr(sys, "argv", ["update_web.py", *args])
    monkeypatch.setattr(update_web, "run", lambda *_: "release-id")
    calls = []

    def capture(scope, revision, check_only):
        assert revision == "release-id"
        calls.append((scope, check_only))

    monkeypatch.setattr(update_web, "roll_web", lambda *args, check_only: capture("web", args[-1], check_only))
    def capture_celery(*args, check_only, include_beat):
        capture("celery" if include_beat else "workers", args[-1], check_only)

    monkeypatch.setattr(update_web, "roll_celery", capture_celery)
    assert update_web.main() == 0
    assert calls == expected
    assert Path("backups/web-deploy/update.lock").exists()


@pytest.mark.parametrize("include_beat", [True, False])
def test_celery_stops_and_recreates_selected_services_together(monkeypatch, include_beat):
    commands = []
    checks = []
    compose = ["docker", "compose"]
    queues = {"celery-s3-worker": {"s3_sync"}, "celery-general-worker": {"default"}, "celery-ocr-worker": {"zip_ocr"}}
    services = [*queues, "celery-beat"] if include_beat else list(queues)
    monkeypatch.setattr(update_web.subprocess, "run", lambda args, *, check: commands.append(args))
    monkeypatch.setattr(update_web, "wait_for", lambda description, probe: checks.append(description))

    update_web.replace_celery(compose, queues, include_beat=include_beat)

    assert commands == [
        [*compose, "stop", "--timeout", "3900", *services],
        [*compose, "up", "-d", "--no-deps", "--no-build", "--force-recreate", *services],
    ]
    expected_checks = [f"{service} queues and task registration" for service in queues]
    if include_beat:
        expected_checks.append("Celery Beat startup")
    assert checks == expected_checks


@pytest.mark.parametrize("replacement_fails", [False, True])
def test_rolling_update_drains_and_keeps_candidate_if_replacement_fails(tmp_path, monkeypatch, replacement_fails):
    override = tmp_path / "docker-compose.override.yml"
    override.write_text(OVERRIDE)
    release = tmp_path / "release"
    release.mkdir()
    (release / "requirements-web.txt").write_text("example==1\n")
    state = tmp_path / "state"
    state.mkdir()
    commands = []
    config = {
        "name": "test",
        "services": {"web": {}, "haproxy": {"ports": [{"published": "5001"}]}},
        "volumes": {"web_venv": {"name": "original_web"}},
    }

    def fake_run(*args):
        if args[0] == "git":
            return "a" * 40
        if "config" in args:
            return json.dumps(config)
        if "run" in args:
            commands.append("stage")
        return ""

    def fake_replace(args, *, check):
        commands.append("replace")
        if replacement_fails:
            raise subprocess.CalledProcessError(1, args)

    def render(original, source, volume, env_files):
        config["volumes"]["web_venv"]["name"] = volume
        return "updated override"

    monkeypatch.setattr(update_web, "run", fake_run)
    monkeypatch.setattr(update_web.subprocess, "run", fake_replace)
    monkeypatch.setattr(update_web, "stage_release", lambda *_: release)
    monkeypatch.setattr(update_web, "render_override", render)
    monkeypatch.setattr(update_web, "prepare_venv", lambda *_: None)
    monkeypatch.setattr(update_web, "remove_stopped_candidate", lambda *_: None)
    monkeypatch.setattr(update_web, "check_schema", lambda *_: None)
    monkeypatch.setattr(update_web, "wait_for", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(update_web, "backend_status", lambda _: {"current": {"status": "UP"}})
    monkeypatch.setattr(update_web, "set_backend", lambda _, backend, status: commands.append((backend, status)))
    monkeypatch.setattr(update_web, "stop_candidate", lambda _: commands.append("retire"))

    if replacement_fails:
        with pytest.raises(subprocess.CalledProcessError):
            update_web.roll_web(tmp_path, state, ["docker", "compose"], "HEAD", check_only=False)
        assert commands[-2:] == ["replace", ("current", "drain")]
        assert "retire" not in commands
    else:
        update_web.roll_web(tmp_path, state, ["docker", "compose"], "HEAD", check_only=False)
        assert commands == [
            ("candidate", "maint"), "stage", ("candidate", "ready"),
            ("current", "drain"), "replace", ("current", "ready"), "retire",
        ]
    assert override.read_text() == "updated override"
    assert next(state.glob("override.before-*.yml")).read_text() == OVERRIDE
