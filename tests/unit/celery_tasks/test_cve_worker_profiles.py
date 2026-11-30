from contextlib import contextmanager
import os
import subprocess
from types import SimpleNamespace


def test_ocr_profile_registers_cve_task():
    environment = {**os.environ, "CELERY_TASKS_PROFILE": "ocr", "UV_CACHE_DIR": "/tmp/.uv-cache"}
    result = subprocess.run(["uv", "run", "--no-sync", "python", "-c", "import celery_tasks.tasks; from celery_app import celery_app; celery_app.finalize(); assert 'celery_tasks.tasks.cve_tasks.run_cve_scan_task' in celery_app.tasks"], env=environment, capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stderr


def test_cve_dispatch_includes_expected_worker_profile(client, monkeypatch):
    from admin import cve_scanner
    calls = []
    monkeypatch.setattr(cve_scanner.run_cve_scan_task, "apply_async", lambda **kwargs: calls.append(kwargs) or SimpleNamespace(id="task"))
    @contextmanager
    def session():
        yield object()
    monkeypatch.setattr(cve_scanner, "get_db_session", session)
    monkeypatch.setattr(cve_scanner, "scan_vulnerabilities_and_save", lambda *args, **kwargs: {"scan_id": 1, "status": "completed"})
    results = cve_scanner._dispatch_cve_scans("on_demand", 1)
    assert len(results) == 3
    assert [(call["queue"], call["kwargs"]) for call in calls] == [("default", {"source_profile": "general", "expected_profile": "general"}), ("metadata", {"source_profile": "ocr", "expected_profile": "ocr"})]
