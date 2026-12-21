"""Back up, check and export the relay's SQLite state database.

    python state_db.py backup  <dest-file>   consistent copy; safe while the relay is running
    python state_db.py check                 integrity check, row counts, last daily copy and its error, if any
    python state_db.py export  <dest-dir>    write the old state-file layout (rollback to a pre-database relay); the exported
                                             auth/push_accounts.json holds the PLAIN account secrets (mode 0600 where supported)

    python state_db.py account list
    python state_db.py account add <name> [--severity 1-5]   secret read from a hidden prompt (or one line of stdin)
    python state_db.py account set-severity <name> <1-5>
    python state_db.py account set-secret <name>             devices and push window stay; old sessions stop working
    python state_db.py account remove <name> [--yes]         also removes its devices and push window

Account commands use plain sqlite3 (short transactions, busy timeout), never create or migrate the database, and the
running relay sees the change on its next request. Secrets are never printed.

The state dir is RELAY_STATE_DIR or relay/state. To restore, stop the relay, replace relay_state.db with the backup
(delete a leftover relay_state.db-journal), and start it.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from _push.accounts import account_key  # noqa: E402
from _state.database import BUSY_TIMEOUT_MS, DB_FILENAME, SCHEMA_VERSION, Database  # noqa: E402
from _state.backup import META_ERROR, META_ERROR_AT, META_FILE, META_OK_AT, list_copies, read_status  # noqa: E402
from _state.importer import export_state_files  # noqa: E402


def _state_dir() -> Path:
    return Path(os.environ.get("RELAY_STATE_DIR") or ROOT / "state")


def _open_existing() -> Database:
    path = _state_dir() / DB_FILENAME
    if not path.is_file():
        raise SystemExit(f"no state database at {path}")
    return Database.for_dir(_state_dir())


def _connect_for_accounts() -> sqlite3.Connection:
    path = _state_dir() / DB_FILENAME
    if not path.is_file():
        raise SystemExit(f"no state database at {path} (set RELAY_STATE_DIR to the relay's state dir)")
    conn = sqlite3.connect(str(path), timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
    try:
        conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
        conn.execute("PRAGMA foreign_keys=ON")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.Error as exc:
        conn.close()
        raise SystemExit(f"cannot read {path}: {exc}")
    if version != SCHEMA_VERSION:
        conn.close()
        raise SystemExit(f"{path} has schema version {version}, this tool expects {SCHEMA_VERSION}; "
                         "refusing to touch it (start the matching relay version first)")
    return conn


def _read_secret() -> str:
    if sys.stdin.isatty():
        first = getpass.getpass("Account secret: ")
        if getpass.getpass("Repeat account secret: ") != first:
            raise SystemExit("the two secrets differ; nothing changed")
    else:
        first = sys.stdin.readline().rstrip("\r\n")
    if not first:
        raise SystemExit("the secret must not be empty")
    if first != first.strip():
        raise SystemExit("the secret must not start or end with whitespace")
    return first


def _find(conn: sqlite3.Connection, name: str) -> str:
    rows = conn.execute("SELECT account_secret FROM user_accounts WHERE name = ?", (name,)).fetchall()
    if not rows:
        raise SystemExit(f"no account named {name!r}; nothing changed")
    if len(rows) > 1:
        raise SystemExit(f"{len(rows)} accounts are named {name!r}; nothing changed (rename one with SQL or remove by another means)")
    return rows[0][0]


def _counts(conn: sqlite3.Connection, secret: str) -> tuple[int, int, int]:
    devices = conn.execute("SELECT COUNT(*) FROM account_devices WHERE account_secret = ?", (secret,)).fetchone()[0]
    windows = conn.execute("SELECT COUNT(*) FROM account_push_windows WHERE account_secret = ?", (secret,)).fetchone()[0]
    sessions = conn.execute("SELECT COUNT(*) FROM sessions WHERE account_key = ?", (account_key(secret),)).fetchone()[0]
    return devices, windows, sessions


def _severity(text: str) -> int:
    if not text.isdigit() or not 1 <= int(text) <= 5:
        raise SystemExit("severity must be a whole number from 1 to 5")
    return int(text)


def _account_command(args) -> int:
    conn = _connect_for_accounts()
    try:
        return _run_account(conn, args)
    except sqlite3.Error as exc:
        # only the exception class and SQLite's message (which never carries row values) are shown
        raise SystemExit(f"database error ({type(exc).__name__}): {exc}") from None
    finally:
        conn.close()


def _run_account(conn: sqlite3.Connection, args) -> int:
    action = args.action
    if action == "list":
        rows = conn.execute(
            "SELECT name, min_severity, (SELECT COUNT(*) FROM account_devices d WHERE d.account_secret = u.account_secret)"
            " FROM user_accounts u ORDER BY rowid").fetchall()
        names = [r[0] for r in rows]
        print(f"{'NAME':<24} {'MIN_SEVERITY':<13} DEVICES")
        for name, severity, devices in rows:
            note = "  (duplicate name)" if names.count(name) > 1 else ""
            print(f"{name:<24} {severity:<13} {devices}{note}")
        print(f"{len(rows)} account(s)")
        return 0
    if action == "add":
        if not args.name or args.name != args.name.strip():
            raise SystemExit("the name must not be empty or start/end with whitespace")
        severity = _severity(args.severity)
        secret = _read_secret()
        conn.execute("BEGIN IMMEDIATE")
        try:
            if conn.execute("SELECT 1 FROM user_accounts WHERE account_secret = ?", (secret,)).fetchone():
                raise SystemExit("that secret is already used by another account; nothing changed")
            same = conn.execute("SELECT COUNT(*) FROM user_accounts WHERE name = ?", (args.name,)).fetchone()[0]
            conn.execute("INSERT INTO user_accounts (account_secret, name, min_severity) VALUES (?, ?, ?)", (secret, args.name, severity))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        print(f"added account {args.name!r} (min_severity {severity})")
        if same:
            print(f"warning: {same} other account(s) already use this name")
        return 0
    if action == "set-severity":
        severity = _severity(args.severity)
        conn.execute("BEGIN IMMEDIATE")
        try:
            secret = _find(conn, args.name)
            conn.execute("UPDATE user_accounts SET min_severity = ? WHERE account_secret = ?", (severity, secret))
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        print(f"account {args.name!r}: min_severity is now {severity}")
        return 0
    if action == "set-secret":
        new = _read_secret()
        conn.execute("BEGIN IMMEDIATE")
        try:
            old = _find(conn, args.name)
            if conn.execute("SELECT 1 FROM user_accounts WHERE account_secret = ?", (new,)).fetchone():
                raise SystemExit("that secret is already used by an account; nothing changed")
            # the schema trigger moves account_devices and account_push_windows to the new secret in this same statement
            conn.execute("UPDATE user_accounts SET account_secret = ? WHERE account_secret = ?", (new, old))
            devices, windows, sessions = _counts(conn, new)
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        print(f"account {args.name!r}: secret changed; kept {devices} device(s) and {windows} push window(s); "
              "sign-in sessions made with the old secret no longer work")
        return 0
    conn.execute("BEGIN IMMEDIATE")
    try:
        secret = _find(conn, args.name)
        devices, windows, sessions = _counts(conn, secret)
        print(f"will remove account {args.name!r}, its {devices} device(s) and {windows} push window(s); {sessions} session(s) stop working")
        if not args.yes:
            try:
                answer = input("Remove it? [y/N] ")
            except EOFError:
                answer = ""
            if answer.strip().lower() not in ("y", "yes"):
                raise SystemExit("not confirmed; nothing changed")
        conn.execute("DELETE FROM user_accounts WHERE account_secret = ?", (secret,))
        conn.execute("COMMIT")
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    print(f"removed account {args.name!r}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("backup").add_argument("dest")
    sub.add_parser("check")
    sub.add_parser("export").add_argument("dest")
    account = sub.add_parser("account").add_subparsers(dest="action", required=True)
    account.add_parser("list")
    add = account.add_parser("add")
    add.add_argument("name")
    add.add_argument("--severity", default="5")
    sev = account.add_parser("set-severity")
    sev.add_argument("name")
    sev.add_argument("severity")
    account.add_parser("set-secret").add_argument("name")
    rem = account.add_parser("remove")
    rem.add_argument("name")
    rem.add_argument("--yes", action="store_true")
    args = parser.parse_args(argv)

    if args.command == "account":
        return _account_command(args)
    db = _open_existing()
    if args.command == "backup":
        dest = Path(args.dest)
        if dest.exists():
            raise SystemExit(f"{dest} already exists; refusing to overwrite")
        db.backup_to(dest)
        check = sqlite3.connect(str(dest))
        try:
            result = check.execute("PRAGMA integrity_check").fetchone()[0]
        finally:
            check.close()
        print(f"backup written to {dest} (integrity: {result})")
        return 0 if result == "ok" else 1
    if args.command == "check":
        print("integrity:", db.integrity_check())
        for table in ("user_accounts", "account_devices", "schedules", "schedule_runs", "sessions", "docs"):
            print(f"{table}: {db.query(f'SELECT COUNT(*) FROM {table}')[0][0]}")
        status = read_status(db)
        print("last daily copy:", status.get(META_OK_AT, "never"), status.get(META_FILE, ""))
        if META_ERROR in status:
            print("last copy error:", status[META_ERROR_AT], status[META_ERROR])
        for day, path in list_copies(_state_dir() / "backups"):
            print(f"  copy {path.name}")
        return 0
    dest = Path(args.dest)
    if dest.exists() and any(dest.iterdir()):
        raise SystemExit(f"{dest} is not empty; refusing to export into it")
    with db.transaction() as conn:
        counts = export_state_files(conn, dest)
    print(f"exported to {dest}: {counts}")
    print("warning: auth/push_accounts.json in the export contains account secrets; keep it private")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
