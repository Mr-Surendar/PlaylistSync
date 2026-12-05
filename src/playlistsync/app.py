"""PySide6 review UI with execution restricted to a temporary synthetic demo."""
from __future__ import annotations

import argparse
import logging
import sys
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path
from threading import Event
from typing import Callable

from PySide6.QtCore import (QAbstractTableModel, QModelIndex, QObject, QRunnable,
                            QSortFilterProxyModel, Qt, QThreadPool, QTimer, Signal,
                            Slot)
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import (QAbstractItemView, QApplication, QComboBox,
                               QDoubleSpinBox, QFileDialog, QFormLayout, QHBoxLayout,
                               QLabel, QLineEdit, QMainWindow, QMessageBox, QPushButton,
                               QPlainTextEdit, QProgressBar, QSpinBox, QTabWidget,
                               QTableView, QVBoxLayout, QWidget)

from .compare import Action, HashingMode
from .compare import compare_inventories
from .dest.readonly_fs import ReadOnlyDestination, volume_identity
from .dest.writable_fs import WritableDestination
from .execution import ExecutionEngine, ExecutionProgress, ExecutionResult
from .errors import PlaylistSyncError
from .models import FileEntry, Inventory, InventoryStatus
from .services import (FreshnessResult, IdentityStatus, PlaylistSyncService)
from .source.fake import FakeFile, FakeSource
from .store import InventoryStore, default_database_path

LOG = logging.getLogger("playlistsync")


class DemoContext:
    def __init__(self, temporary: tempfile.TemporaryDirectory[str],
                 store: InventoryStore, engine: ExecutionEngine,
                 service: PlaylistSyncService, plan_id: str,
                 plan_version: int, approval_id: str,
                 root: Path) -> None:
        self.temporary = temporary
        self.store = store
        self.engine = engine
        self.service = service
        self.plan_id = plan_id
        self.plan_version = plan_version
        self.approval_id = approval_id
        self.root = root

    def close(self) -> None:
        self.store.close()
        self.temporary.cleanup()


def _create_demo_context() -> DemoContext:
    temporary = tempfile.TemporaryDirectory(prefix="PlaylistSync-demo-")
    root = Path(temporary.name)
    backup_root = root / "synthetic-collection"
    backup_root.mkdir()
    database_path = root / "synthetic-appdata" / "playlistsync.sqlite3"
    report_folder = root / "synthetic-reports"
    source_root = "/synthetic/My Playlist"
    source = FakeSource(files={
        "Demo/approved-new-track.mp3": FakeFile(
            b"PlaylistSync synthetic demo audio only", 1_700_000_100),
    })
    source_inventory = source.enumerate()
    backup_inventory = Inventory(status=InventoryStatus.COMPLETE)
    identity = volume_identity(backup_root)
    if identity is None:
        temporary.cleanup()
        raise PlaylistSyncError(
            "cannot identify the temporary demo volume; the execution demo is disabled")
    store = InventoryStore(database_path)
    try:
        session_id = store.new_session()
        source_id = store.save_inventory(
            "source", source_inventory, source_root, session_id,
            serial="FAKE0001", model="Synthetic demo source")
        backup_id = store.save_inventory(
            "backup", backup_inventory, str(backup_root), session_id,
            volume_identity=identity)
        plan = compare_inventories(
            source_inventory, backup_inventory, source_id, backup_id,
            source_root=source_root, backup_root=str(backup_root),
            session_id=session_id)
        store.save_plan(plan)
        operation_ids = [
            operation.id for operation in plan.operations
            if operation.action == Action.COPY_NEW.value
        ]
        approval_id = store.record_approval(
            plan.id, plan.version, operation_ids, "FAKE0001", identity)
        writer = WritableDestination(
            backup_root, allowed_roots=[backup_root],
            expected_volume_identity=identity,
            denied_roots=[database_path.parent, report_folder])
        engine = ExecutionEngine(store, source, writer)

        def source_factory(_serial: str, _root: str, _adb: str) -> FakeSource:
            return source

        def destination_factory(selected_root: str, **kwargs) -> ReadOnlyDestination:
            return ReadOnlyDestination(selected_root, **kwargs)

        identity_status = IdentityStatus(
            "device", "FAKE0001", True, identity)
        service = PlaylistSyncService(
            source_root=source_root, backup_root=str(backup_root),
            serial="FAKE0001", database_path=database_path,
            source_factory=source_factory,
            destination_factory=destination_factory,
            identity_provider=lambda _plan_id: identity_status)
        return DemoContext(
            temporary, store, engine, service, plan.id, plan.version,
            approval_id, root)
    except BaseException:
        store.close()
        temporary.cleanup()
        raise

_REVIEW_CLASSES = {"CONFLICT", "ERROR", "UNVERIFIED"}
_ALWAYS_UNCHECKED_ACTIONS = {
    Action.QUARANTINE_DELETE.value,
    Action.UPDATE_FILE.value,
    Action.REQUIRES_REVIEW.value,
    Action.SKIP.value,
}


def configure_logging() -> Path:
    log_dir = default_database_path().parent / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log_path = log_dir / "playlistsync.log"
    root = logging.getLogger()
    if not any(getattr(handler, "baseFilename", None) == str(log_path)
               for handler in root.handlers):
        handler = RotatingFileHandler(
            log_path, maxBytes=2_000_000, backupCount=4, encoding="utf-8")
        handler.setFormatter(logging.Formatter(
            "%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
        root.setLevel(logging.INFO)
    return log_path


class WorkerSignals(QObject):
    succeeded = Signal(object)
    failed = Signal(str)
    progress = Signal(str)
    finished = Signal()


class Worker(QRunnable):
    def __init__(self, cancel: Event,
                 task: Callable[[Event, Callable[[str], None]], object]) -> None:
        super().__init__()
        self.cancel = cancel
        self.task = task
        self.signals = WorkerSignals()

    def run(self) -> None:
        try:
            result = self.task(self.cancel, self.signals.progress.emit)
            self.signals.succeeded.emit(result)
        except Exception as exc:
            LOG.exception("background task failed")
            self.signals.failed.emit(f"{type(exc).__name__}: {exc}")
        finally:
            self.signals.finished.emit()


class TaskBridge(QObject):
    """Delivers worker callbacks on the GUI thread."""

    def __init__(self, succeeded: Callable[[object], None],
                 failed: Callable[[str], None],
                 progress: Callable[[str], None],
                 finished: Callable[[], None], parent: QObject) -> None:
        super().__init__(parent)
        self._succeeded = succeeded
        self._failed = failed
        self._progress = progress
        self._finished = finished

    @Slot(object)
    def on_succeeded(self, result: object) -> None:
        self._succeeded(result)

    @Slot(str)
    def on_failed(self, message: str) -> None:
        self._failed(message)

    @Slot(str)
    def on_progress(self, message: str) -> None:
        self._progress(message)

    @Slot()
    def on_finished(self) -> None:
        self._finished()


def _format_bytes(value: int | None) -> str:
    if value is None:
        return "—"
    return f"{value:,} B"


def _default_selected(operation: dict) -> bool:
    if operation.get("stale"):
        return False
    if (operation.get("classification") in _REVIEW_CLASSES
            or operation.get("action") in _ALWAYS_UNCHECKED_ACTIONS):
        return False
    if operation.get("approved"):
        return True
    return operation.get("action") in {
        Action.COPY_NEW.value, Action.RENAME_FILE.value, Action.MOVE_FILE.value,
    }


class OperationTableModel(QAbstractTableModel):
    HEADERS = ("Select", "Path", "Action", "Source size", "Destination size",
               "Reason", "Verification", "Warnings")

    def __init__(self, confirm_update: Callable[[dict], bool] | None = None,
                 parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.operations: list[dict] = []
        self.source_entries: dict = {}
        self.backup_entries: dict = {}
        self.plan_warnings: list[str] = []
        self.confirm_update = confirm_update

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.operations)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.HEADERS)

    def headerData(self, section: int, orientation: Qt.Orientation,
                   role: int = Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.HEADERS[section]
        return None

    def _entry(self, operation: dict, side: str):
        path_key = "source_path" if side == "source" else "backup_path"
        path = operation.get(path_key)
        entries = self.source_entries if side == "source" else self.backup_entries
        return entries.get(path) if path else None

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        operation = self.operations[index.row()]
        column = index.column()
        if column == 0 and role == Qt.ItemDataRole.CheckStateRole:
            return (Qt.CheckState.Checked if operation.get("_selected")
                    else Qt.CheckState.Unchecked)
        if role == Qt.ItemDataRole.DisplayRole:
            if column == 0:
                return ""
            if column == 1:
                return operation.get("source_path") or operation.get("backup_path") or "—"
            if column == 2:
                return operation.get("action", "")
            if column == 3:
                entry = self._entry(operation, "source")
                return _format_bytes(entry.size if entry else None)
            if column == 4:
                entry = self._entry(operation, "backup")
                return _format_bytes(entry.size if entry else None)
            if column == 5:
                return operation.get("reason", "")
            if column == 6:
                return operation.get("verification", "")
            if column == 7:
                warnings = []
                if operation.get("stale_reason"):
                    warnings.append(operation["stale_reason"])
                elif operation.get("stale"):
                    warnings.append("STALE")
                if operation.get("approved"):
                    warnings.append("approval recorded only")
                warnings.extend(self.plan_warnings)
                return "; ".join(warnings)
        if role == Qt.ItemDataRole.ToolTipRole:
            return (f"Classification: {operation.get('classification')}\n"
                    f"Operation ID: {operation.get('id')}\n"
                    f"Action: proposal only; PlaylistSync does not execute it.")
        return None

    def flags(self, index: QModelIndex) -> Qt.ItemFlag:
        flags = super().flags(index)
        if index.column() == 0 and not self.operations[index.row()].get("stale"):
            flags |= Qt.ItemFlag.ItemIsUserCheckable
        return flags

    def setData(self, index: QModelIndex, value, role: int = Qt.ItemDataRole.EditRole) -> bool:
        if (not index.isValid() or index.column() != 0
                or role != Qt.ItemDataRole.CheckStateRole):
            return False
        operation = self.operations[index.row()]
        if operation.get("stale"):
            return False
        checked = value == Qt.CheckState.Checked or value == int(Qt.CheckState.Checked)
        if (checked and operation.get("action") == Action.UPDATE_FILE.value
                and self.confirm_update is not None
                and not self.confirm_update(operation)):
            return False
        operation["_selected"] = checked
        self.dataChanged.emit(index, index, [Qt.ItemDataRole.CheckStateRole])
        return True

    def load(self, operations: list[dict], source_entries: dict,
             backup_entries: dict, plan_warnings: list[str] | None = None) -> None:
        self.beginResetModel()
        self.operations = []
        for original in operations:
            row = dict(original)
            row["_selected"] = _default_selected(row)
            self.operations.append(row)
        self.source_entries = source_entries
        self.backup_entries = backup_entries
        self.plan_warnings = list(plan_warnings or [])
        self.endResetModel()

    def selected_ids(self) -> list[str]:
        return [row["id"] for row in self.operations if row.get("_selected")]

    def select_all_eligible(self) -> None:
        for row_number, row in enumerate(self.operations):
            row["_selected"] = _default_selected(row)
        if self.operations:
            self.dataChanged.emit(
                self.index(0, 0), self.index(len(self.operations) - 1, 0),
                [Qt.ItemDataRole.CheckStateRole])

    def clear_selection(self) -> None:
        for row in self.operations:
            row["_selected"] = False
        if self.operations:
            self.dataChanged.emit(
                self.index(0, 0), self.index(len(self.operations) - 1, 0),
                [Qt.ItemDataRole.CheckStateRole])

    def operation_for_index(self, index: QModelIndex) -> dict | None:
        return self.operations[index.row()] if index.isValid() else None

    def entries_for(self, operation: dict) -> tuple[FileEntry | None, FileEntry | None]:
        source = self._entry(operation, "source")
        backup = self._entry(operation, "backup")
        return source, backup


class MainWindow(QMainWindow):
    def __init__(self, service: PlaylistSyncService, plan_id: str | None,
                 smoke_check: bool = False, startup_check: bool = True,
                 demo_context: DemoContext | None = None) -> None:
        super().__init__()
        self.service = service
        self.plan_id = plan_id
        self.smoke_check = smoke_check
        self.demo_context = demo_context
        self._active_cancel: Event | None = None
        self._workers: set[Worker] = set()
        self._bridges: set[TaskBridge] = set()
        self.pool = QThreadPool(self)
        self.settings = service.settings()
        self.service.source_root = str(self.settings["source_root"])
        self.service.backup_root = str(self.settings["backup_root"])
        self.service.serial = str(self.settings["serial"])
        self.setWindowTitle("PlaylistSync — review only")
        self.resize(1280, 800)
        self._build_ui()
        self._apply_theme(str(self.settings["theme"]))
        self.refresh_dashboard()
        self.refresh_plan()
        if startup_check:
            if self.plan_id:
                self._check_freshness(show_dialog=True)
            else:
                self._check_identity(show_dialog=True)

    def _build_ui(self) -> None:
        root = QWidget(self)
        layout = QVBoxLayout(root)
        banner_text = (
            "MILESTONE 4 DEMO: execution changes only a temporary synthetic "
            "collection. The phone and real backup are not writable from this UI."
            if self.demo_context is not None else
            "Approval is recorded in SQLite only. No operation is applied to "
            "the phone or real backup.")
        self.banner = QLabel(banner_text)
        self.banner.setWordWrap(True)
        self.banner.setStyleSheet(
            "QLabel { padding: 10px; background: #fff3cd; color: #5c4500; "
            "font-weight: bold; }")
        layout.addWidget(self.banner)

        self.tabs = QTabWidget()
        layout.addWidget(self.tabs)
        self._build_dashboard_tab()
        self._build_changes_tab()
        self._build_adoption_tab()
        self._build_reports_tab()
        self._build_settings_tab()
        self._build_execution_tab()

        footer = QHBoxLayout()
        self.progress_label = QLabel("Idle")
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 0)
        self.progress_bar.hide()
        self.cancel_button = QPushButton("Cancel current task")
        self.cancel_button.setEnabled(False)
        self.cancel_button.clicked.connect(self.cancel_current_task)
        footer.addWidget(self.progress_label, 1)
        footer.addWidget(self.progress_bar)
        footer.addWidget(self.cancel_button)
        layout.addLayout(footer)
        self.setCentralWidget(root)

    def _build_dashboard_tab(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.dashboard_status = QLabel()
        self.dashboard_status.setWordWrap(True)
        layout.addWidget(self.dashboard_status)
        actions = QHBoxLayout()
        for text, callback in (
            ("Scan phone (read-only)", self.scan_source),
            ("Scan backup (read-only)", self.scan_backup),
            ("Compare inventories", self.compare),
            ("Refresh status", self.refresh_dashboard),
        ):
            button = QPushButton(text)
            button.clicked.connect(callback)
            actions.addWidget(button)
        layout.addLayout(actions)
        self.tabs.addTab(page, "Dashboard")

    def _build_changes_tab(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        controls = QHBoxLayout()
        self.filter_edit = QLineEdit()
        self.filter_edit.setPlaceholderText("Filter paths, actions, reasons, status…")
        self.model = OperationTableModel(self._confirm_update, self)
        self.proxy = QSortFilterProxyModel(self)
        self.proxy.setSourceModel(self.model)
        self.proxy.setFilterCaseSensitivity(Qt.CaseSensitivity.CaseInsensitive)
        self.proxy.setFilterKeyColumn(-1)
        self.filter_edit.textChanged.connect(self.proxy.setFilterFixedString)
        self.table = QTableView()
        self.table.setModel(self.proxy)
        self.table.setSortingEnabled(True)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.clicked.connect(self._show_operation_details)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setColumnWidth(0, 60)
        self.table.setColumnWidth(1, 300)
        self.table.setColumnWidth(5, 360)
        controls.addWidget(self.filter_edit, 1)
        for text, callback in (
            ("Select all eligible", self.model.select_all_eligible),
            ("Clear selection", self.model.clear_selection),
            ("Review approval", self.review_approval),
        ):
            button = QPushButton(text)
            button.clicked.connect(callback)
            controls.addWidget(button)
        layout.addLayout(controls)
        layout.addWidget(self.table, 3)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setPlaceholderText("Select a row to inspect its proposal details.")
        self.details.setMaximumBlockCount(200)
        layout.addWidget(self.details, 1)
        self.plan_warning = QLabel()
        self.plan_warning.setWordWrap(True)
        layout.addWidget(self.plan_warning)
        self.tabs.addTab(page, "Changes")

    def _build_adoption_tab(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.adoption_info = QLabel(
            "Backup-only adoption groups are held by default. Release/hold changes "
            "review state in SQLite only.")
        self.adoption_info.setWordWrap(True)
        layout.addWidget(self.adoption_info)
        self.adoption_table = QTableView()
        self.adoption_model = SimpleTableModel(
            ("Top-level folder", "Files", "Bytes", "Decision"), self)
        self.adoption_table.setModel(self.adoption_model)
        self.adoption_table.setSelectionBehavior(
            QAbstractItemView.SelectionBehavior.SelectRows)
        layout.addWidget(self.adoption_table)
        actions = QHBoxLayout()
        release = QPushButton("Release selected group")
        hold = QPushButton("Keep selected group held")
        release.clicked.connect(lambda: self.review_group("released"))
        hold.clicked.connect(lambda: self.review_group("held"))
        actions.addWidget(release)
        actions.addWidget(hold)
        layout.addLayout(actions)
        self.tabs.addTab(page, "Adoption review")

    def _build_reports_tab(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        self.report_info = QLabel(
            "Export JSON and CSV summaries to the configured report folder. "
            "Output-path protection rejects paths inside either music root or app data.")
        self.report_info.setWordWrap(True)
        layout.addWidget(self.report_info)
        export = QPushButton("Export current plan reports")
        export.clicked.connect(self.export_reports)
        layout.addWidget(export)
        self.tabs.addTab(page, "Reports")

    def _build_settings_tab(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        form = QFormLayout()
        self.source_root_edit = QLineEdit(str(self.settings["source_root"]))
        self.backup_root_edit = QLineEdit(str(self.settings["backup_root"]))
        self.serial_edit = QLineEdit(str(self.settings["serial"]))
        self.hash_mode_combo = QComboBox()
        self.hash_mode_combo.addItems([mode.value for mode in HashingMode])
        self.hash_mode_combo.setCurrentText(str(self.settings["hashing_mode"]))
        self.deletion_fraction = QDoubleSpinBox()
        self.deletion_fraction.setRange(0.0, 1.0)
        self.deletion_fraction.setDecimals(3)
        self.deletion_fraction.setSingleStep(0.01)
        self.deletion_fraction.setValue(float(self.settings["max_deletion_fraction"]))
        self.deletion_count = QSpinBox()
        self.deletion_count.setRange(0, 1_000_000)
        self.deletion_count.setValue(int(self.settings["max_deletions"]))
        self.report_folder_edit = QLineEdit(str(self.settings["report_folder"]))
        browse = QPushButton("Browse…")
        browse.clicked.connect(self._browse_report_folder)
        report_row = QWidget()
        report_layout = QHBoxLayout(report_row)
        report_layout.setContentsMargins(0, 0, 0, 0)
        report_layout.addWidget(self.report_folder_edit, 1)
        report_layout.addWidget(browse)
        self.theme_combo = QComboBox()
        self.theme_combo.addItems(("system", "light", "dark"))
        self.theme_combo.setCurrentText(str(self.settings["theme"]))
        form.addRow("Phone folder (Android path)", self.source_root_edit)
        form.addRow("Backup folder (read-only)", self.backup_root_edit)
        form.addRow("ADB serial", self.serial_edit)
        form.addRow("Hashing mode", self.hash_mode_combo)
        form.addRow("Deletion fraction threshold", self.deletion_fraction)
        form.addRow("Deletion count threshold", self.deletion_count)
        form.addRow("Report folder", report_row)
        form.addRow("Theme", self.theme_combo)
        layout.addLayout(form)
        layout.addWidget(QLabel(
            "Protected-folder exclusion: inactive and empty by the accepted M2.1 decision."))
        save = QPushButton("Save settings")
        save.clicked.connect(self.save_settings)
        if self.demo_context is not None:
            for editor in (self.source_root_edit, self.backup_root_edit, self.serial_edit):
                editor.setReadOnly(True)
            save.setEnabled(False)
        layout.addWidget(save)
        layout.addStretch(1)
        self.tabs.addTab(page, "Settings")

    def _build_execution_tab(self) -> None:
        page = QWidget()
        layout = QVBoxLayout(page)
        explanation = QLabel(
            "Execution records durable stages and changes only the destination. "
            "This Milestone 4 UI screen is enabled only for the synthetic demo; "
            "applying a plan to the real backup is not available.")
        explanation.setWordWrap(True)
        layout.addWidget(explanation)
        self.execution_status = QLabel("Execution is disabled outside demo mode.")
        self.execution_status.setWordWrap(True)
        layout.addWidget(self.execution_status)
        self.execution_progress = QLabel("No execution in progress.")
        self.execution_progress.setWordWrap(True)
        layout.addWidget(self.execution_progress)
        self.execution_failures = QPlainTextEdit()
        self.execution_failures.setReadOnly(True)
        self.execution_failures.setPlaceholderText("Execution failures will appear here.")
        layout.addWidget(self.execution_failures)
        self.demo_run_button = QPushButton("Run approved synthetic demo")
        self.demo_run_button.setEnabled(self.demo_context is not None)
        self.demo_run_button.clicked.connect(self.run_demo_execution)
        layout.addWidget(self.demo_run_button)
        layout.addStretch(1)
        index = self.tabs.addTab(page, "Execution (demo only)")
        self.tabs.setTabEnabled(index, self.demo_context is not None)
        if self.demo_context is not None:
            recovery = self.demo_context.engine.recover()
            self.execution_status.setText(
                "DEMO MODE: only the temporary synthetic collection can be changed.\n"
                f"Recovery: removed {len(recovery['temporary_files_removed'])} "
                "journal-owned temporary file(s); "
                f"{len(recovery['inspection_required'])} operation(s) need inspection; "
                "nothing was replayed.")

    def run_demo_execution(self) -> None:
        context = self.demo_context
        if context is None:
            return

        def task(cancel: Event, progress: Callable[[str], None]) -> ExecutionResult:
            def update(value: ExecutionProgress) -> None:
                progress(
                    f"{value.files_completed}/{value.total_files} files; "
                    f"{value.bytes_completed:,}/{value.total_bytes:,} bytes; "
                    f"current file: {value.current_file}")
            return context.engine.execute(
                context.plan_id, context.plan_version, context.approval_id,
                cancel=cancel, progress=update,
                report_folder=context.root / "synthetic-reports")

        def completed(value: object) -> None:
            if not isinstance(value, ExecutionResult):
                raise TypeError("demo execution returned an invalid result")
            self.execution_status.setText(
                f"Synthetic demo result: {value.state}; "
                f"{sum(item.state == 'COMMITTED' for item in value.operations)} "
                f"operation(s) committed; baseline advanced: {value.baseline_advanced}.")
            self.execution_failures.setPlainText(
                "\n".join(value.failures) or "No failures.")
            if value.json_report and value.csv_report:
                self.execution_failures.appendPlainText(
                    f"\nJSON report: {value.json_report}\nCSV report: {value.csv_report}")
            self.demo_run_button.setEnabled(False)

        self._start_task(
            "Preparing synthetic execution…", task, completed,
            progress_handler=self.execution_progress.setText)

    def _start_task(self, label: str,
                    task: Callable[[Event, Callable[[str], None]], object],
                    succeeded: Callable[[object], None],
                    failed: Callable[[str], None] | None = None,
                    progress_handler: Callable[[str], None] | None = None) -> None:
        if self._active_cancel is not None:
            QMessageBox.information(self, "Task in progress",
                                    "Wait for or cancel the current background task.")
            return
        cancel = Event()
        worker = Worker(cancel, task)
        self._active_cancel = cancel
        self._workers.add(worker)
        self.progress_label.setText(label)
        self.progress_bar.show()
        self.cancel_button.setEnabled(True)
        def on_error(message: str) -> None:
            if failed:
                failed(message)
            else:
                self._show_task_error(message)

        worker.signals.failed.connect(on_error)

        def done() -> None:
            self._workers.discard(worker)
            self._bridges.discard(bridge)
            bridge.deleteLater()
            self._active_cancel = None
            self.progress_bar.hide()
            self.cancel_button.setEnabled(False)
            if self.progress_label.text() != "Cancelled":
                self.progress_label.setText("Idle")

        bridge = TaskBridge(
            succeeded, on_error, progress_handler or self.progress_label.setText,
            done, self)
        self._bridges.add(bridge)
        worker.signals.progress.connect(bridge.on_progress)
        worker.signals.succeeded.connect(bridge.on_succeeded)
        worker.signals.failed.connect(bridge.on_failed)
        worker.signals.finished.connect(bridge.on_finished)
        self.pool.start(worker)

    def cancel_current_task(self) -> None:
        if self._active_cancel is not None:
            self._active_cancel.set()
            self.progress_label.setText("Cancelling… waiting for the current read to stop")

    def _show_task_error(self, message: str) -> None:
        self.refresh_dashboard()
        low = message.lower()
        if "adb executable not found" in low:
            title = "ADB is missing or not installed"
        elif "unauthorized" in low:
            title = "ADB device is unauthorized"
        elif "offline" in low:
            title = "ADB device is offline"
        elif "device" in low or "adb" in low:
            title = "Phone unavailable"
        elif "backup drive" in low or "destination" in low or "volume" in low:
            title = "Backup drive unavailable or changed"
        elif "incomplete" in low or "cancelled" in low or "disconnected" in low:
            title = "Inventory incomplete"
        elif "stale" in low or "identity" in low or "inventory changed" in low:
            title = "Plan is stale or identity changed"
        else:
            title = "PlaylistSync task failed"
        if "interruptederror" in low or "cancelled" in low:
            self.progress_label.setText("Cancelled; no approval was recorded.")
            return
        QMessageBox.warning(self, title, message)

    def scan_source(self) -> None:
        self._start_task(
            "Preparing read-only phone scan…",
            lambda cancel, progress: self.service.scan_source(cancel, progress),
            lambda inventory_id: self._scan_succeeded("Phone", inventory_id))

    def scan_backup(self) -> None:
        self._start_task(
            "Preparing read-only backup scan…",
            lambda cancel, progress: self.service.scan_backup(cancel, progress),
            lambda inventory_id: self._scan_succeeded("Backup", inventory_id))

    def _scan_succeeded(self, label: str, inventory_id: object) -> None:
        QMessageBox.information(
            self, f"{label} scan complete",
            f"Saved COMPLETE inventory {inventory_id}.\n"
            "The scan only reads metadata and does not change music files.")
        self.refresh_dashboard()
        self._check_freshness(show_dialog=False)

    def compare(self) -> None:
        mode = self.hash_mode_combo.currentText()
        if mode != HashingMode.FAST.value:
            answer = QMessageBox.warning(
                self, "Content hashing requested",
                f"{mode} reads file contents and may take a long time. "
                "The phone hash uses device-side sha256sum; backup hashing reads "
                "the selected files locally. Continue?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if answer != QMessageBox.StandardButton.Yes:
                return

        def completed(plan_id: object) -> None:
            self.plan_id = str(plan_id)
            self.refresh_plan()
            self._check_freshness(show_dialog=False)
            QMessageBox.information(
                self, "Comparison saved",
                f"Plan {plan_id} was saved. It contains proposals only; no file "
                "operation was executed.")

        self._start_task(
            "Preparing comparison…",
            lambda cancel, progress: self.service.compare_latest(mode, cancel, progress),
            completed)

    def refresh_dashboard(self) -> None:
        try:
            summaries = self.service.latest_inventory_summary()
            lines = [
                f"Phone: {self.settings['serial']} — configured root "
                f"{self.settings['source_root']}",
                f"Backup: {self.settings['backup_root']}",
            ]
            for kind, label in (("source", "Last phone scan"),
                                ("backup", "Last backup scan")):
                summary = summaries[kind]
                if summary is None:
                    lines.append(f"{label}: not scanned")
                else:
                    lines.append(
                        f"{label}: {summary['status']} — {summary['file_count']:,} files, "
                        f"{summary['directory_count']:,} directories, "
                        f"{summary['total_bytes']:,} bytes at {summary['created_at']}")
                    if summary["errors"]:
                        lines.append(f"  Errors: {'; '.join(summary['errors'][:3])}")
            self.dashboard_status.setText("\n".join(lines))
        except (PlaylistSyncError, OSError) as exc:
            LOG.exception("could not refresh dashboard")
            self.dashboard_status.setText(f"Dashboard data unavailable: {exc}")

    def refresh_plan(self) -> None:
        if not self.plan_id:
            self.model.load([], {}, {})
            self.plan_warning.setText("No saved plan selected. Run a comparison first.")
            self.adoption_model.set_rows([])
            return
        try:
            plan = self.service.get_plan(self.plan_id)
            source_entries, backup_entries = self.service.plan_file_entries(self.plan_id)
            self.model.load(
                plan["operations"], source_entries, backup_entries, plan["warnings"])
            self.adoption_model.set_rows(self.service.adoption_groups(self.plan_id))
            warning = (
                f"Plan {plan['id']} v{plan['version']} · {plan['status']} · "
                f"{len(plan['operations']):,} proposals. Approval stores decisions only; "
                "nothing executes.")
            if plan["circuit_breaker_tripped"]:
                warning += " MASS-DELETION CIRCUIT BREAKER: whole plan requires review."
            self.plan_warning.setText(warning)
            if plan["circuit_breaker_tripped"]:
                self.adoption_info.setText(
                    "Backup-only adoption groups are held by default. Release/hold changes "
                    "review state in SQLite only. MASS-DELETION CIRCUIT BREAKER is TRIPPED: "
                    "the whole plan requires review.")
            else:
                self.adoption_info.setText(
                    "Backup-only adoption groups are held by default. Release/hold changes "
                    "review state in SQLite only. Circuit breaker: not tripped.")
        except (PlaylistSyncError, OSError) as exc:
            LOG.exception("could not load saved plan")
            self.plan_warning.setText(f"Plan could not be loaded: {exc}")

    def _check_freshness(self, show_dialog: bool) -> None:
        if not self.plan_id:
            return
        plan_id = self.plan_id

        def check(_cancel: Event, progress: Callable[[str], None]):
            progress("Checking saved plan and current device/drive identity…")
            identity = self.service.identity_status(plan_id)
            freshness = self.service.validate_freshness(plan_id, identity)
            return identity, freshness

        def completed(result: object) -> None:
            identity, freshness = result
            self._display_identity(identity, freshness)
            self.refresh_plan()
            if show_dialog and not freshness.fresh:
                reason_text = "\n".join(freshness.reasons)
                QMessageBox.warning(
                    self, self._freshness_dialog_title(reason_text),
                    "Approval is blocked. Do not treat a disconnected device or "
                    "missing drive as deletions.\n\n" + reason_text)
            if self.smoke_check:
                print(
                    f"UI_CHECK plan={plan_id} "
                    f"freshness={'FRESH' if freshness.fresh else 'BLOCKED'} "
                    f"stale_operations={len(freshness.stale_operation_ids)}")
            if self.smoke_check:
                QTimer.singleShot(100, self.close)

        self._start_task(
            "Checking saved plan…", check, completed,
            failed=lambda message: self._freshness_failed(message, show_dialog))

    def _check_identity(self, show_dialog: bool) -> None:
        def check(_cancel: Event, progress: Callable[[str], None]):
            progress("Checking read-only phone and backup connection status…")
            return self.service.identity_status()

        def completed(identity: object) -> None:
            self._display_identity(identity, None)
            if show_dialog and (identity.source_state != "device"
                                or not identity.backup_available):
                QMessageBox.warning(
                    self, self._freshness_dialog_title("\n".join(identity.messages)),
                    "The phone or backup is unavailable. No missing files are inferred.\n\n"
                    + ("\n".join(identity.messages) or "Identity is not available."))
            if self.smoke_check:
                QTimer.singleShot(100, self.close)

        self._start_task(
            "Checking device/drive status…", check, completed,
            failed=lambda message: self._freshness_failed(message, show_dialog))

    def _freshness_failed(self, message: str, show_dialog: bool) -> None:
        self._show_task_error(message)
        if self.smoke_check:
            print(f"UI_CHECK freshness=ERROR detail={message}")
        if show_dialog:
            QMessageBox.warning(
                self, "Plan freshness could not be verified",
                "Approval is blocked until the saved plan can be checked.\n\n" + message)
        if self.smoke_check:
            QTimer.singleShot(100, self.close)

    @staticmethod
    def _freshness_dialog_title(reason_text: str) -> str:
        low = reason_text.lower()
        if "adb executable not found" in low:
            return "ADB is missing or not installed"
        if "unauthorized" in low:
            return "ADB device is unauthorized"
        if "offline" in low or "not connected" in low:
            return "ADB device is offline or disconnected"
        if "backup drive is unavailable" in low or "destination does not exist" in low:
            return "Backup drive is missing or unreadable"
        if "volume identity changed" in low:
            return "Backup drive identity changed"
        return "Plan is stale or identity is unverified"

    def _display_identity(self, identity: IdentityStatus,
                          freshness: FreshnessResult | None) -> None:
        status = (
            f"Current phone status: {identity.source_state}; "
            f"serial: {identity.source_serial or 'unavailable'}\n"
            f"Current backup: {'available' if identity.backup_available else 'missing/unreadable'}; "
            f"volume identity: {identity.backup_identity or 'unknown'}")
        if freshness is not None:
            status += (
                f"\nPlan freshness: {'FRESH' if freshness.fresh else 'STALE / BLOCKED'}")
            if freshness.reasons:
                status += "\n" + "\n".join(freshness.reasons)
        elif identity.messages:
            status += "\n" + "\n".join(identity.messages)
        self.dashboard_status.setText(self.dashboard_status.text() + "\n\n" + status)
        if freshness is not None and not freshness.fresh:
            self.plan_warning.setText(
                self.plan_warning.text() + "\nSTALE: approval is blocked. "
                "Create a new comparison explicitly; PlaylistSync will not re-plan silently.")

    def _show_operation_details(self, proxy_index: QModelIndex) -> None:
        source_index = self.proxy.mapToSource(proxy_index)
        operation = self.model.operation_for_index(source_index)
        if not operation:
            return
        source, backup = self.model.entries_for(operation)
        text = (
            f"Operation: {operation['id']}\n"
            f"Classification: {operation['classification']}\n"
            f"Action: {operation['action']} (proposal only)\n"
            f"Source path: {operation.get('source_path') or '—'}\n"
            f"Backup path: {operation.get('backup_path') or '—'}\n"
            f"Source size: {_format_bytes(source.size if source else None)}\n"
            f"Destination size: {_format_bytes(backup.size if backup else None)}\n"
            f"Source SHA-256: {source.sha256 if source and source.sha256 else 'not cached'}\n"
            f"Destination SHA-256: {backup.sha256 if backup and backup.sha256 else 'not cached'}\n"
            f"Verification: {operation['verification']}\n"
            f"Reason: {operation['reason']}\n"
            f"Plan warnings: {'; '.join(self.model.plan_warnings) or 'none'}\n"
            f"Stale: {operation.get('stale_reason') or 'no'}")
        self.details.setPlainText(text)

    def _confirm_update(self, operation: dict) -> bool:
        source, backup = self.model.entries_for(operation)
        source_hash = source.sha256 if source and source.sha256 else "not verified"
        backup_hash = backup.sha256 if backup and backup.sha256 else "not verified"
        message = (
            "This UPDATE_FILE proposal requires individual confirmation.\n\n"
            f"Source size: {_format_bytes(source.size if source else None)}\n"
            f"Destination size: {_format_bytes(backup.size if backup else None)}\n"
            f"Source SHA-256: {source_hash}\n"
            f"Destination SHA-256: {backup_hash}\n\n"
            "Checking this box records a review selection only. No file is changed.")
        return QMessageBox.question(
            self, "Confirm individual update proposal", message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No) == QMessageBox.StandardButton.Yes

    def review_approval(self) -> None:
        if not self.plan_id:
            return
        selected = self.model.selected_ids()
        if not selected:
            QMessageBox.information(self, "Nothing selected",
                                    "Select one or more eligible proposals to review.")
            return
        summary = self.service.approval_summary(self.plan_id, selected)
        lines = [
            f"{action}: {value['count']:,} operation(s), "
            f"{value['bytes']:,} bytes"
            for action, value in sorted(summary.items())
        ]
        plan = self.service.get_plan(self.plan_id)
        confirm = QMessageBox.question(
            self, "Approval summary",
            f"Plan {self.plan_id} v{plan['version']}\n\n"
            + "\n".join(lines)
            + "\n\nThis records approval in SQLite only. Nothing will execute.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No)
        if confirm != QMessageBox.StandardButton.Yes:
            return
        deleting = any(
            operation["id"] in selected
            and operation["action"] == Action.QUARANTINE_DELETE.value
            for operation in plan["operations"])
        if deleting:
            delete_confirm = QMessageBox.warning(
                self, "Separate deletion approval",
                "The selected plan includes deletion proposals. Confirm explicitly "
                "that you reviewed the exact deletion count and bytes. This still "
                "records approval only and does not delete or quarantine anything.",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No)
            if delete_confirm != QMessageBox.StandardButton.Yes:
                return
        version = int(plan["version"])

        def completed(approval_id: object) -> None:
            self.refresh_plan()
            QMessageBox.information(
                self, "Approval recorded",
                f"Approval record {approval_id} saved for plan version {version} "
                f"and {len(selected):,} operation(s).\n\nNo file operation was executed.")

        self._start_task(
            "Revalidating plan before recording approval…",
            lambda _cancel, progress: (
                progress("Checking current inventory and device/drive identity…"),
                self.service.approve(
                    self.plan_id, version, selected, confirm_deletions=deleting))[1],
            completed)

    def review_group(self, decision: str) -> None:
        if not self.plan_id:
            return
        selected = self.adoption_table.selectionModel().selectedRows()
        if not selected:
            QMessageBox.information(self, "Select a group",
                                    "Select one held backup-only folder group first.")
            return
        group = str(self.adoption_model.rows[selected[0].row()][0])
        try:
            self.service.review_adoption(self.plan_id, group, decision)
            self.refresh_plan()
            QMessageBox.information(
                self, "Adoption review recorded",
                f"{group!r} is now {decision}. This changes review state in SQLite "
                "only; no backup files were changed.")
        except (PlaylistSyncError, OSError) as exc:
            self._show_task_error(f"{type(exc).__name__}: {exc}")

    def export_reports(self) -> None:
        if not self.plan_id:
            return
        try:
            json_path, csv_path = self.service.export_reports(
                self.plan_id, str(self.settings["report_folder"]))
            QMessageBox.information(
                self, "Reports exported",
                f"JSON: {json_path}\nCSV: {csv_path}\n\n"
                "Reports contain metadata/proposals only, not audio content.")
        except (PlaylistSyncError, OSError, ValueError) as exc:
            self._show_task_error(f"{type(exc).__name__}: {exc}")

    def _browse_report_folder(self) -> None:
        selected = QFileDialog.getExistingDirectory(
            self, "Choose report folder", self.report_folder_edit.text())
        if selected:
            self.report_folder_edit.setText(selected)

    def save_settings(self) -> None:
        values = {
            "source_root": self.source_root_edit.text(),
            "backup_root": self.backup_root_edit.text(),
            "serial": self.serial_edit.text(),
            "hashing_mode": self.hash_mode_combo.currentText(),
            "max_deletion_fraction": self.deletion_fraction.value(),
            "max_deletions": self.deletion_count.value(),
            "report_folder": self.report_folder_edit.text(),
            "theme": self.theme_combo.currentText(),
        }
        try:
            self.service.save_settings(values)
            self.settings = self.service.settings()
            self._apply_theme(str(self.settings["theme"]))
            self.refresh_dashboard()
            if self.plan_id:
                self._check_freshness(show_dialog=False)
            else:
                self._check_identity(show_dialog=False)
            QMessageBox.information(
                self, "Settings saved",
                "Settings were saved under PlaylistSync app data. "
                "Music folders were not modified.")
        except (PlaylistSyncError, OSError, ValueError) as exc:
            QMessageBox.warning(self, "Settings were not saved", str(exc))

    def closeEvent(self, event) -> None:
        if self._active_cancel is not None:
            self._active_cancel.set()
            self.pool.waitForDone()
        if self.demo_context is not None:
            self.demo_context.close()
            self.demo_context = None
        super().closeEvent(event)

    def _apply_theme(self, theme: str) -> None:
        app = QApplication.instance()
        if app is None:
            return
        if theme == "system":
            app.setPalette(self.style().standardPalette())
            return
        palette = QPalette()
        if theme == "dark":
            palette.setColor(QPalette.ColorRole.Window, Qt.GlobalColor.darkGray)
            palette.setColor(QPalette.ColorRole.WindowText, Qt.GlobalColor.white)
            palette.setColor(QPalette.ColorRole.Base, Qt.GlobalColor.black)
            palette.setColor(QPalette.ColorRole.AlternateBase, Qt.GlobalColor.darkGray)
            palette.setColor(QPalette.ColorRole.Text, Qt.GlobalColor.white)
            palette.setColor(QPalette.ColorRole.Button, Qt.GlobalColor.darkGray)
            palette.setColor(QPalette.ColorRole.ButtonText, Qt.GlobalColor.white)
        else:
            palette = self.style().standardPalette()
        app.setPalette(palette)


class SimpleTableModel(QAbstractTableModel):
    def __init__(self, headers: tuple[str, ...], parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.headers = headers
        self.rows: list[tuple] = []

    def rowCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent: QModelIndex = QModelIndex()) -> int:
        return 0 if parent.isValid() else len(self.headers)

    def data(self, index: QModelIndex, role: int = Qt.ItemDataRole.DisplayRole):
        if index.isValid() and role == Qt.ItemDataRole.DisplayRole:
            return self.rows[index.row()][index.column()]
        return None

    def headerData(self, section: int, orientation: Qt.Orientation,
                   role: int = Qt.ItemDataRole.DisplayRole):
        if role == Qt.ItemDataRole.DisplayRole and orientation == Qt.Orientation.Horizontal:
            return self.headers[section]
        return None

    def set_rows(self, rows: list[dict]) -> None:
        self.beginResetModel()
        self.rows = [
            (row["group"], row["files"], _format_bytes(row["bytes"]), row["decision"])
            for row in rows
        ]
        self.endResetModel()


def _open_window(plan_id: str | None, smoke_check: bool,
                 demo_mode: bool = False) -> tuple[QApplication, MainWindow]:
    app = QApplication.instance() or QApplication(sys.argv[:1])
    app.setApplicationName("PlaylistSync")
    app.setOrganizationName("PlaylistSync")
    demo_context = _create_demo_context() if demo_mode else None
    service = demo_context.service if demo_context else PlaylistSyncService()
    if demo_context is not None:
        plan_id = demo_context.plan_id
    elif plan_id is None:
        plan_id = service.latest_plan_id()
    window = MainWindow(
        service, plan_id, smoke_check, demo_context=demo_context)
    window.show()
    return app, window


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="playlistsync-ui")
    parser.add_argument("--plan-id", help="open a specific saved plan")
    parser.add_argument(
        "--demo", action="store_true",
        help="create a temporary synthetic collection and enable demo execution")
    parser.add_argument(
        "--smoke-check", action="store_true",
        help="open and close after plan freshness checking (for offscreen validation)")
    args = parser.parse_args(argv)
    if args.demo and args.plan_id:
        parser.error("--demo creates its own synthetic plan; do not pass --plan-id")
    try:
        log_path = configure_logging()
        LOG.info("starting UI; log file=%s", log_path)
        app, window = _open_window(args.plan_id, args.smoke_check, args.demo)
        if args.smoke_check:
            print(f"UI_READY plan={window.plan_id or 'none'}")
            QTimer.singleShot(5000, window.close)
        return app.exec()
    except (PlaylistSyncError, OSError) as exc:
        print(f"PlaylistSync could not start: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
