"""PostgreSQL backup, integrity verification and restore drill for Tradosphere (P2-07).

Subcommands
-----------
backup   pg_dump (custom format) into ``backups/``; writes ``<dump>.sha256`` and a
         ``<dump>.manifest.json`` (exact row counts per table); optional second copy
         (``--copy-to``, e.g. a OneDrive/USB folder) so a disk failure does not take
         the backups with it; prunes old local dumps (``--keep``).
verify   recomputes the SHA-256 and checks that ``pg_restore --list`` can read the archive.
drill    restores a dump into a *disposable* database ``<source>_restore_drill``,
         compares every table's row count with the manifest, then drops that database.
         The source database is only read, never modified.

Safety
------
* Reads only DATABASE_URL (from ``--database-url``, the environment, or that single key
  of ``.env``); the password is passed to pg tools through PGPASSWORD for the child
  process only and never printed or logged.
* ``drill`` refuses a target that equals the source database name.
* There is deliberately no in-place restore here; use scripts/restore_db.ps1 with its
  explicit -ForceLiveRestore switch (and a pre-restore backup) for that.

Examples
--------
    python scripts/db_backup.py backup --copy-to "D:/Backups/tradosphere" --keep 14
    python scripts/db_backup.py verify backups/tradosphere_20261218_090000Z.dump
    python scripts/db_backup.py drill  backups/tradosphere_20261218_090000Z.dump

Windows: pg_dump.exe / pg_restore.exe are found on PATH or in
``C:\\Program Files\\PostgreSQL\\<16|17>\\bin`` (override with ``--pg-bin-dir``).
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import glob
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from urllib.parse import unquote, urlparse

REPO_ROOT = Path(__file__).resolve().parent.parent
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class BackupError(RuntimeError):
    pass


# ----------------------------------------------------------------------------- config
def _read_env_key(path: Path, key: str) -> str | None:
    if not path.is_file():
        return None
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        if k.strip().upper() == key:
            return v.strip().strip('"').strip("'") or None
    return None


def resolve_database_url(explicit: str | None, env_file: Path) -> str:
    url = explicit or os.environ.get("DATABASE_URL") or _read_env_key(env_file, "DATABASE_URL")
    if not url:
        raise BackupError("DATABASE_URL not provided (flag, environment or .env)")
    return url


class PgTarget:
    def __init__(self, url: str) -> None:
        parsed = urlparse(re.sub(r"^postgresql\+\w+://", "postgresql://", url))
        if parsed.scheme not in {"postgresql", "postgres"}:
            raise BackupError("DATABASE_URL must be a PostgreSQL URL")
        self.host = parsed.hostname or "127.0.0.1"
        self.port = parsed.port or 5432
        self.user = unquote(parsed.username or "")
        self._password = unquote(parsed.password or "")
        self.dbname = parsed.path.lstrip("/")
        if not _IDENT.match(self.dbname):
            raise BackupError("Unsupported database name")

    def env(self) -> dict[str, str]:
        env = dict(os.environ)
        env["PGPASSWORD"] = self._password
        env["PGCONNECT_TIMEOUT"] = "10"
        return env

    def conn_args(self, dbname: str | None = None) -> list[str]:
        return ["-h", self.host, "-p", str(self.port), "-U", self.user, "-d", dbname or self.dbname]

    def psycopg_dsn(self, dbname: str | None = None) -> str:
        # keyword DSN; the password goes in via PGPASSWORD, never in a printed string
        return f"host={self.host} port={self.port} user={self.user} dbname={dbname or self.dbname} connect_timeout=10"

    def connect(self, dbname: str | None = None, autocommit: bool = False):
        import psycopg

        return psycopg.connect(self.psycopg_dsn(dbname), password=self._password, autocommit=autocommit)


def find_pg_tool(name: str, pg_bin_dir: str | None) -> str:
    exe = name + (".exe" if os.name == "nt" else "")
    candidates: list[str] = []
    if pg_bin_dir:
        candidates.append(str(Path(pg_bin_dir) / exe))
    found = shutil.which(name)
    if found:
        candidates.append(found)
    if os.name == "nt":
        candidates += sorted(glob.glob(r"C:\Program Files\PostgreSQL\*\bin\\" + exe), reverse=True)
    for c in candidates:
        if Path(c).is_file():
            return c
    raise BackupError(f"{name} not found (install PostgreSQL client tools or pass --pg-bin-dir)")


# ----------------------------------------------------------------------------- helpers
def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def table_row_counts(target: PgTarget, dbname: str | None = None) -> dict[str, int]:
    from psycopg import sql

    counts: dict[str, int] = {}
    with target.connect(dbname) as conn:
        tables = [r[0] for r in conn.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public' ORDER BY tablename"
        ).fetchall()]
        for t in tables:
            counts[t] = conn.execute(
                sql.SQL("SELECT count(*) FROM {}").format(sql.Identifier("public", t))
            ).fetchone()[0]
    return counts


def _run(cmd: list[str], env: dict[str, str], **kw) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, env=env, capture_output=True, **kw)
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", "replace") if isinstance(proc.stderr, bytes) else str(proc.stderr)
        # pg tools never echo the password; still trim to the first lines
        raise BackupError(f"{Path(cmd[0]).name} failed: {err.strip().splitlines()[:3]}")
    return proc


# ----------------------------------------------------------------------------- commands
def cmd_backup(args, target: PgTarget) -> Path:
    pg_dump = find_pg_tool("pg_dump", args.pg_bin_dir)
    out_dir = Path(args.backup_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%SZ")
    dump = out_dir / f"{target.dbname}_{stamp}.dump"
    tmp = dump.with_suffix(".dump.partial")
    counts_before = table_row_counts(target)
    with open(tmp, "wb") as fh:
        proc = subprocess.run(
            [pg_dump, *target.conn_args(), "-F", "c", "--no-owner", "--no-acl"],
            env=target.env(), stdout=fh, stderr=subprocess.PIPE,
        )
    if proc.returncode != 0 or tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise BackupError(f"pg_dump failed: {proc.stderr.decode('utf-8', 'replace').strip().splitlines()[:3]}")
    os.replace(tmp, dump)
    digest = sha256_file(dump)
    Path(str(dump) + ".sha256").write_text(f"{digest}  {dump.name}\n", encoding="utf-8")
    manifest = {
        "database": target.dbname,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "sha256": digest,
        "size_bytes": dump.stat().st_size,
        # counts taken just before the dump; rows written in between are tolerated by drill
        "row_counts": counts_before,
    }
    Path(str(dump) + ".manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(f"Backup written: {dump} ({manifest['size_bytes']} bytes, sha256 {digest[:12]}…)")

    if args.copy_to:
        dest = Path(args.copy_to)
        dest.mkdir(parents=True, exist_ok=True)
        for p in (dump, Path(str(dump) + ".sha256"), Path(str(dump) + ".manifest.json")):
            shutil.copy2(p, dest / p.name)
        if sha256_file(dest / dump.name) != digest:
            raise BackupError("Off-disk copy failed its checksum")
        print(f"Copied to {dest}")

    if args.keep and args.keep > 0:
        dumps = sorted(out_dir.glob(f"{target.dbname}_*.dump"))
        for old in dumps[: -args.keep]:
            for p in (old, Path(str(old) + ".sha256"), Path(str(old) + ".manifest.json")):
                p.unlink(missing_ok=True)
            print(f"Pruned {old.name}")
    return dump


def cmd_verify(args, target: PgTarget | None) -> None:
    dump = Path(args.dump)
    side = Path(str(dump) + ".sha256")
    if not dump.is_file():
        raise BackupError(f"Dump not found: {dump}")
    if side.is_file():
        expected = side.read_text(encoding="utf-8").split()[0]
        if sha256_file(dump) != expected:
            raise BackupError("Checksum mismatch: the dump is corrupt or was modified")
        print("Checksum OK")
    else:
        print("No .sha256 sidecar (older backup); skipping checksum")
    pg_restore = find_pg_tool("pg_restore", args.pg_bin_dir)
    with open(dump, "rb") as fh:
        proc = _run([pg_restore, "--list"], env=dict(os.environ), stdin=fh)
    entries = [ln for ln in proc.stdout.decode("utf-8", "replace").splitlines() if ln and not ln.startswith(";")]
    if not any(" TABLE DATA " in ln for ln in entries):
        raise BackupError("Archive lists no table data")
    print(f"Archive readable: {len(entries)} entries")


def cmd_drill(args, target: PgTarget) -> dict[str, int]:
    dump = Path(args.dump)
    drill_db = args.target_db or f"{target.dbname}_restore_drill"
    if not _IDENT.match(drill_db) or drill_db == target.dbname:
        raise BackupError("Drill target must be a different, valid database name")
    cmd_verify(args, target)
    from psycopg import sql

    with target.connect("postgres", autocommit=True) as admin:
        admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(drill_db)))
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(drill_db)))
    try:
        pg_restore = find_pg_tool("pg_restore", args.pg_bin_dir)
        with open(dump, "rb") as fh:
            _run([pg_restore, *target.conn_args(drill_db), "--no-owner", "--no-acl", "--exit-on-error"],
                 env=target.env(), stdin=fh)
        restored = table_row_counts(target, drill_db)
        manifest_path = Path(str(dump) + ".manifest.json")
        if manifest_path.is_file():
            expected = json.loads(manifest_path.read_text(encoding="utf-8"))["row_counts"]
            missing = sorted(set(expected) - set(restored))
            short = {t: (expected[t], restored.get(t, 0)) for t in expected if restored.get(t, 0) < expected[t]}
            if missing or short:
                raise BackupError(f"Restore drill mismatch: missing tables {missing}, short tables {short}")
            print(f"Restore drill OK: {len(restored)} tables, {sum(restored.values())} rows match the manifest")
        else:
            print(f"Restore drill OK (no manifest): {len(restored)} tables, {sum(restored.values())} rows")
        return restored
    finally:
        if not args.keep_drill_db:
            with target.connect("postgres", autocommit=True) as admin:
                admin.execute(sql.SQL("DROP DATABASE IF EXISTS {}").format(sql.Identifier(drill_db)))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Tradosphere PostgreSQL backup / verify / restore drill")
    parser.add_argument("--database-url", default=None, help="defaults to DATABASE_URL (env or .env)")
    parser.add_argument("--env-file", default=str(REPO_ROOT / ".env"))
    parser.add_argument("--pg-bin-dir", default=None)
    sub = parser.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("backup")
    b.add_argument("--backup-dir", default=str(REPO_ROOT / "backups"))
    b.add_argument("--copy-to", default=None, help="second location on another disk")
    b.add_argument("--keep", type=int, default=14, help="local dumps to keep (0 = keep all)")
    v = sub.add_parser("verify")
    v.add_argument("dump")
    d = sub.add_parser("drill")
    d.add_argument("dump")
    d.add_argument("--target-db", default=None)
    d.add_argument("--keep-drill-db", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "verify":
            cmd_verify(args, None)
            return 0
        target = PgTarget(resolve_database_url(args.database_url, Path(args.env_file)))
        if args.cmd == "backup":
            cmd_backup(args, target)
        else:
            cmd_drill(args, target)
        return 0
    except BackupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
