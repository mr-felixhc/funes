"""resolve_backup_dir(): FUNES_BACKUP_DIR wins; an external disk only when FUNES_BACKUP_MOUNT names one."""
import logging
import os

import funes.archiver as archiver


def test_backup_dir_env_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("FUNES_BACKUP_DIR", str(tmp_path / "explicit"))
    monkeypatch.setenv("FUNES_BACKUP_MOUNT", str(tmp_path / "disk"))
    assert archiver.resolve_backup_dir() == tmp_path / "explicit"


def test_no_mount_configured_uses_the_fallback_without_a_warning(monkeypatch, caplog):
    monkeypatch.delenv("FUNES_BACKUP_DIR", raising=False)
    monkeypatch.delenv("FUNES_BACKUP_MOUNT", raising=False)
    with caplog.at_level(logging.WARNING):
        assert archiver.resolve_backup_dir() == archiver.FALLBACK_BACKUP_DIR
    assert caplog.text == "", "nobody who never configured a disk is warned about one"


def test_a_configured_mount_that_is_not_mounted_falls_back_with_a_warning(monkeypatch, tmp_path, caplog):
    monkeypatch.delenv("FUNES_BACKUP_DIR", raising=False)
    monkeypatch.setenv("FUNES_BACKUP_MOUNT", str(tmp_path / "not-a-mount"))
    with caplog.at_level(logging.WARNING):
        assert archiver.resolve_backup_dir() == archiver.FALLBACK_BACKUP_DIR
    assert "not mounted" in caplog.text


def test_a_configured_mount_that_is_mounted_is_used(monkeypatch, tmp_path):
    monkeypatch.delenv("FUNES_BACKUP_DIR", raising=False)
    monkeypatch.setenv("FUNES_BACKUP_MOUNT", str(tmp_path / "disk"))
    monkeypatch.setattr(os.path, "ismount", lambda p: str(p) == str(tmp_path / "disk"))
    assert archiver.resolve_backup_dir() == tmp_path / "disk" / "funes"


def test_the_default_archive_is_under_xdg_data_home(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    assert archiver.default_db() == tmp_path / "data" / "funes" / "funes.db"
    monkeypatch.delenv("XDG_DATA_HOME")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    assert archiver.default_db() == tmp_path / "home" / ".local" / "share" / "funes" / "funes.db"
