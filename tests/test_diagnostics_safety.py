import pytest

from playlistsync.diagnostics import _validate_json_out, main
from playlistsync.errors import UnsafePath


@pytest.mark.parametrize("output", ["same", "child", "parent"])
def test_json_report_rejects_paths_overlapping_protected_root(tmp_path, output):
    protected = tmp_path / "backup"
    protected.mkdir()
    report = {
        "same": protected,
        "child": protected / "reports" / "scan.json",
        "parent": tmp_path,
    }[output]

    with pytest.raises(UnsafePath, match="overlaps protected location"):
        _validate_json_out(str(report), [protected])


def test_json_report_allows_path_outside_protected_roots(tmp_path):
    protected = tmp_path / "backup"
    reports = tmp_path / "reports"
    protected.mkdir()
    reports.mkdir()

    _validate_json_out(str(reports / "scan.json"), [protected])


def test_json_report_rejects_symlink_into_protected_root(tmp_path):
    protected = tmp_path / "backup"
    protected.mkdir()
    alias = tmp_path / "backup-alias"
    try:
        alias.symlink_to(protected, target_is_directory=True)
    except OSError:
        pytest.skip("directory symlinks unavailable")

    with pytest.raises(UnsafePath, match="overlaps protected location"):
        _validate_json_out(str(alias / "scan.json"), [protected])


def test_dest_scan_rejects_unsafe_report_before_scanning(tmp_path):
    protected = tmp_path / "backup"
    protected.mkdir()
    report = protected / "scan.json"

    assert main([
        "--json-out", str(report),
        "dest-scan", "--root", str(protected),
    ]) == 1
    assert not report.exists()


def test_adb_scan_rejects_report_inside_source_before_connecting(tmp_path):
    protected = tmp_path / "phone-source"
    protected.mkdir()
    report = protected / "scan.json"

    assert main([
        "--json-out", str(report),
        "adb-scan", "--serial", "not-contacted", "--root", str(protected),
    ]) == 1
    assert not report.exists()
