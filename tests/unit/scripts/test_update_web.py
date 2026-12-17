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
