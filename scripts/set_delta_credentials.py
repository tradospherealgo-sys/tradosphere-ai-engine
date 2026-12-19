"""Local-only entry of Delta Exchange India API credentials into ``.env``.

Run in YOUR OWN terminal (never paste credentials into a chat):

    python scripts/set_delta_credentials.py

Values are read with hidden input, written atomically with 0600 permissions,
and never echoed. Other ``.env`` entries are preserved byte-for-byte. Existing
DELTA_API_KEY / DELTA_API_SECRET lines are only replaced after confirmation.
"""

from __future__ import annotations

import getpass
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ENV_PATH = Path(__file__).resolve().parent.parent / ".env"
NAMES = ("DELTA_API_KEY", "DELTA_API_SECRET")


def _is_ignored(path: Path) -> bool:
    try:
        r = subprocess.run(
            ["git", "check-ignore", "-q", str(path)],
            cwd=path.parent, capture_output=True,
        )
    except OSError:
        return False
    return r.returncode == 0


def _clean(value: str) -> str:
    value = value.strip()
    if not value or any(c in value for c in "\r\n\"' #"):
        raise ValueError("value is empty or contains whitespace/quote characters")
    return value


def merge_env(existing: str, values: dict[str, str]) -> str:
    """Return ``existing`` with ``values`` set; all other lines untouched."""
    lines = existing.splitlines(keepends=True)
    remaining = dict(values)
    out: list[str] = []
    for line in lines:
        name = line.split("=", 1)[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and name in remaining:
            out.append(f"{name}={remaining.pop(name)}\n")
        else:
            out.append(line)
    if out and not out[-1].endswith("\n"):
        out[-1] += "\n"
    for name, val in remaining.items():
        out.append(f"{name}={val}\n")
    return "".join(out)


def write_env_atomic(path: Path, content: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".env.tmp-")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
        os.replace(tmp, path)
        os.chmod(path, 0o600)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main() -> int:
    if not sys.stdin.isatty():
        print("Refusing: run this interactively in your own terminal.")
        return 2
    if not _is_ignored(ENV_PATH):
        print("Refusing: .env is not ignored by git. Fix .gitignore first.")
        return 2
    existing = ENV_PATH.read_text(encoding="utf-8") if ENV_PATH.exists() else ""
    present = [
        n for n in NAMES
        if any(l.split("=", 1)[0].strip() == n and l.split("=", 1)[1].strip()
               for l in existing.splitlines() if "=" in l and not l.lstrip().startswith("#"))
    ]
    if present:
        ans = input(f"{', '.join(present)} already set in .env. Replace? [y/N] ")
        if ans.strip().lower() != "y":
            print("Unchanged.")
            return 0
    try:
        key = _clean(getpass.getpass("Delta API key (hidden): "))
        secret = _clean(getpass.getpass("Delta API secret (hidden): "))
    except ValueError as exc:
        print(f"Invalid input: {exc}. Nothing written.")
        return 1
    write_env_atomic(ENV_PATH, merge_env(existing, {"DELTA_API_KEY": key, "DELTA_API_SECRET": secret}))
    print("Saved to .env (permissions 600). Values were not displayed.")
    print("Next: python scripts/verify_delta_auth.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
