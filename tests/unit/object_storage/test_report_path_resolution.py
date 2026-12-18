from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from object_storage import sync_service as ss


@pytest.fixture
def dirs(tmp_path, monkeypatch):
    dr, gl, amd = tmp_path / "dr_pdfs", tmp_path / "glaucoma_pdfs", tmp_path / "amd_pdfs"
    for d in (dr, gl, amd):
        d.mkdir()
    monkeypatch.setattr(ss, "DR_PDF_DIR", dr)
    monkeypatch.setattr(ss, "GLAUCOMA_PDF_DIR", gl)
    monkeypatch.setattr(ss, "AMD_PDF_DIR", amd)
    monkeypatch.setattr(ss, "_encounter_upload_date_str", lambda db, row: "")
    return SimpleNamespace(dr=dr, gl=gl, amd=amd)


def _row(name):
    return SimpleNamespace(report_file_name=name, patient_encounter_id=1)


def test_dr_found_in_dated_subfolder_when_no_zip_date(dirs):
    f = dirs.dr / "2026_12_17" / "a.pdf"
    f.parent.mkdir()
    f.write_bytes(b"x")
    assert ss.resolve_local_path(None, "dr_report", _row("a.pdf")) == f


def test_glaucoma_found_in_dated_subfolder(dirs):
    f = dirs.gl / "2026_11_02" / "g.pdf"
    f.parent.mkdir()
    f.write_bytes(b"x")
    assert ss.resolve_local_path(None, "glaucoma_report", _row("g.pdf")) == f


def test_expected_date_folder_wins_over_other_folders(dirs, monkeypatch):
    monkeypatch.setattr(ss, "_encounter_upload_date_str", lambda db, row: "2026_01_01")
    right = dirs.dr / "2026_01_01" / "a.pdf"
    other = dirs.dr / "2026_12_17" / "a.pdf"
    for p in (right, other):
        p.parent.mkdir()
        p.write_bytes(b"x")
    assert ss.resolve_local_path(None, "dr_report", _row("a.pdf")) == right


def test_amd_falls_back_to_dr_file_same_path(dirs):
    f = dirs.dr / "2026_12_17" / "shared.pdf"
    f.parent.mkdir()
    f.write_bytes(b"x")
    assert ss.resolve_local_path(None, "amd_report", _row("shared.pdf")) == f
    assert ss.resolve_local_path(None, "dr_report", _row("shared.pdf")) == f


def test_amd_own_file_preferred_over_dr(dirs):
    own = dirs.amd / "own.pdf"
    own.write_bytes(b"x")
    (dirs.dr / "own.pdf").write_bytes(b"x")
    assert ss.resolve_local_path(None, "amd_report", _row("own.pdf")) == own


def test_missing_returns_expected_path_not_none(dirs):
    p = ss.resolve_local_path(None, "dr_report", _row("nope.pdf"))
    assert p == dirs.dr / "nope.pdf" and not p.exists()


def test_no_filename_returns_none(dirs):
    assert ss.resolve_local_path(None, "dr_report", _row(None)) is None


def test_shared_key_guard_true_when_a_report_row_references_key():
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.side_effect = [None, 7]
    assert ss._report_key_shared_with_live_row(db, "files/dr_pdfs/x.g1.pdf", 1) is True


def test_shared_key_guard_false_when_unreferenced():
    db = MagicMock()
    db.execute.return_value.scalar_one_or_none.return_value = None
    assert ss._report_key_shared_with_live_row(db, "files/dr_pdfs/x.g1.pdf", 1) is False
