"""P2-07 backup / verify / restore-drill against an isolated PostgreSQL (opt-in).

Runs only when BACKUP_TEST_DATABASE_URL points at a disposable database and the
PostgreSQL client tools are reachable (BACKUP_TEST_PG_BIN_DIR or PATH).
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path
import shutil

import pytest

_URL = os.environ.get("BACKUP_TEST_DATABASE_URL")
_BIN = os.environ.get("BACKUP_TEST_PG_BIN_DIR")
pytestmark = pytest.mark.skipif(
    not _URL or not (_BIN or shutil.which("pg_dump")),
    reason="needs BACKUP_TEST_DATABASE_URL and PostgreSQL client tools",
)

_SPEC = importlib.util.spec_from_file_location(
    "tradosphere_db_backup", Path(__file__).resolve().parent.parent / "scripts" / "db_backup.py"
)
assert _SPEC is not None and _SPEC.loader is not None
db_backup = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(db_backup)


def _common(tmp_path: Path) -> list[str]:
    args = ["--database-url", _URL, "--env-file", str(tmp_path / "none.env")]
    if _BIN:
        args += ["--pg-bin-dir", _BIN]
    return args


def test_backup_verify_drill_and_corruption_detection(tmp_path: Path, capsys) -> None:
    target = db_backup.PgTarget(_URL)
    with target.connect() as conn:
        conn.execute(
            "INSERT INTO runtime_settings (id, setting_key, value_json, updated_at) "
            "VALUES ('t22-1', 'backup_test_key', '{\"v\": 1}', now()) ON CONFLICT DO NOTHING"
        )
        conn.commit()
    source_counts = db_backup.table_row_counts(target)
    assert source_counts["runtime_settings"] >= 1

    backup_dir = tmp_path / "local"
    offdisk = tmp_path / "offdisk"
    assert db_backup.main(_common(tmp_path) + ["backup", "--backup-dir", str(backup_dir),
                                               "--copy-to", str(offdisk), "--keep", "2"]) == 0
    dumps = sorted(backup_dir.glob("*.dump"))
    assert len(dumps) == 1
    dump = dumps[0]
    assert (offdisk / dump.name).is_file()
    assert Path(str(dump) + ".sha256").is_file() and Path(str(dump) + ".manifest.json").is_file()

    assert db_backup.main(_common(tmp_path) + ["verify", str(dump)]) == 0
    assert db_backup.main(_common(tmp_path) + ["drill", str(dump)]) == 0
    out = capsys.readouterr().out
    assert "Restore drill OK" in out
    assert "bkpass" not in out  # password never printed

    # the drill database is dropped afterwards and the source is untouched
    assert db_backup.table_row_counts(target) == source_counts
    with target.connect("postgres") as conn:
        names = [r[0] for r in conn.execute("SELECT datname FROM pg_database").fetchall()]
    assert f"{target.dbname}_restore_drill" not in names

    corrupt = tmp_path / "corrupt.dump"
    data = bytearray(dump.read_bytes())
    data[len(data) // 2] ^= 0xFF
    corrupt.write_bytes(bytes(data))
    shutil.copy(str(dump) + ".sha256", str(corrupt) + ".sha256")
    assert db_backup.main(_common(tmp_path) + ["verify", str(corrupt)]) == 1
    assert "Checksum mismatch" in capsys.readouterr().err


def test_drill_refuses_to_target_the_source_database(tmp_path: Path, capsys) -> None:
    target = db_backup.PgTarget(_URL)
    dump = tmp_path / "x.dump"
    dump.write_bytes(b"PGDMP")
    rc = db_backup.main(_common(tmp_path) + ["drill", str(dump), "--target-db", target.dbname])
    assert rc == 1
    assert "different, valid database name" in capsys.readouterr().err
