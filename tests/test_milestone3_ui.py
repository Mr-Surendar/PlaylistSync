from __future__ import annotations

import os

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from playlistsync import app as app_module
from playlistsync.app import MainWindow, OperationTableModel
from playlistsync.dest import writable_fs


def _operation(operation_id, action, classification, **extra):
    return {
        "id": operation_id,
        "action": action,
        "classification": classification,
        "source_path": "Phone/song.mp3",
        "backup_path": "Backup/song.mp3",
        "size": 20,
        "verification": "CONTENT_UNVERIFIED",
        "reason": "Synthetic test proposal",
        "approved": False,
        "stale": False,
        "stale_reason": "",
        **extra,
    }


def test_default_and_select_all_exclude_deletions_and_review_items():
    model = OperationTableModel(confirm_update=lambda _operation: True)
    rows = [
        _operation("copy", "COPY_NEW", "NEW_FILE"),
        _operation("delete", "QUARANTINE_DELETE", "MISSING_FROM_SOURCE",
                   approved=True),
        _operation("review", "REQUIRES_REVIEW", "CONFLICT"),
        _operation("unverified", "REQUIRES_REVIEW", "UNVERIFIED"),
        _operation("update", "UPDATE_FILE", "MODIFIED_FILE"),
    ]
    model.load(rows, {}, {})

    assert model.selected_ids() == ["copy"]
    model.select_all_eligible()
    assert model.selected_ids() == ["copy"]
    model.setData(model.index(1, 0), Qt.CheckState.Checked,
                  Qt.ItemDataRole.CheckStateRole)
    assert model.selected_ids() == ["copy", "delete"]
    model.clear_selection()
    assert model.selected_ids() == []


class _UiService:
    def settings(self):
        return {
            "source_root": "/synthetic/phone",
            "backup_root": "S:\\synthetic-backup",
            "serial": "SYNTHETIC",
            "hashing_mode": "FAST",
            "max_deletion_fraction": 0.05,
            "max_deletions": 50,
            "report_folder": "C:\\Temp\\PlaylistSync",
            "theme": "system",
        }

    def latest_inventory_summary(self):
        return {"source": None, "backup": None}


def test_offscreen_window_builds_all_milestone_three_screens():
    app = QApplication.instance() or QApplication(["playlistsync-test"])
    window = MainWindow(_UiService(), None, startup_check=False)
    assert [window.tabs.tabText(i) for i in range(window.tabs.count())] == [
        "Dashboard", "Changes", "Adoption review", "Reports", "Settings",
        "Execution (demo only)",
    ]
    assert not window.tabs.isTabEnabled(window.tabs.count() - 1)
    assert "no operation is applied" in window.banner.text().lower()
    assert window.model.rowCount() == 0
    window.close()
    app.processEvents()


def test_execution_screen_is_enabled_only_for_synthetic_demo(monkeypatch):
    monkeypatch.setattr(app_module, "volume_identity", lambda _path: "DEMO-VOLUME")
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identity", lambda: "REAL-BACKUP")
    monkeypatch.setattr(
        writable_fs, "protected_backup_volume_identities",
        lambda: {"REAL-BACKUP"})
    monkeypatch.setattr(
        writable_fs, "volume_identity", lambda _path: "DEMO-VOLUME")
    app = QApplication.instance() or QApplication(["playlistsync-demo-test"])
    context = app_module._create_demo_context()
    window = MainWindow(
        context.service, context.plan_id, startup_check=False,
        demo_context=context)
    assert window.tabs.isTabEnabled(window.tabs.count() - 1)
    assert "temporary synthetic collection" in window.banner.text().lower()
    assert context.root.exists()
    window.close()
    app.processEvents()
    assert not context.root.exists()
