from __future__ import annotations

import sqlite3

import pytest

import state_db
from _state import database as dbmod
from _state.database import Database


@pytest.fixture
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_STATE_DIR", str(tmp_path))
    Database.for_dir(tmp_path).put_doc("push/mutes", {"a": ["k"]})
    return tmp_path


def test_backup_is_a_consistent_copy_and_never_overwrites(state, tmp_path, capsys):
    dest = tmp_path / "out" / "b.db"
    dest.parent.mkdir()
    assert state_db.main(["backup", str(dest)]) == 0
    assert "integrity: ok" in capsys.readouterr().out
    assert sqlite3.connect(str(dest)).execute("SELECT COUNT(*) FROM docs").fetchone()[0] == 1
    with pytest.raises(SystemExit, match="refusing to overwrite"):
        state_db.main(["backup", str(dest)])


def test_check_reports_the_last_daily_copy_and_its_error(state, capsys):
    from _state import backup

    db = Database.for_dir(state)
    assert state_db.main(["check"]) == 0
    assert "last daily copy: never" in capsys.readouterr().out
    backup._set_meta(db, {backup.META_OK_AT: "2026-11-02T01:00:00Z", backup.META_FILE: "x.db",
                          backup.META_ERROR: "disk full", backup.META_ERROR_AT: "2026-11-03T01:00:00Z"})
    state_db.main(["check"])
    out = capsys.readouterr().out
    assert "2026-11-02T01:00:00Z" in out and "last copy error: 2026-11-03T01:00:00Z disk full" in out


def test_check_and_export(state, tmp_path, capsys):
    assert state_db.main(["check"]) == 0
    assert "integrity: ok" in capsys.readouterr().out
    out = tmp_path / "export"
    assert state_db.main(["export", str(out)]) == 0
    assert (out / "push" / "mutes.json").is_file()
    with pytest.raises(SystemExit, match="not empty"):
        state_db.main(["export", str(out)])


def test_missing_database_is_reported_without_creating_one(tmp_path, monkeypatch):
    empty = tmp_path / "nothing"
    empty.mkdir()
    monkeypatch.setenv("RELAY_STATE_DIR", str(empty))
    dbmod._registry.clear()
    with pytest.raises(SystemExit, match="no state database"):
        state_db.main(["check"])
    assert not (empty / dbmod.DB_FILENAME).exists()


SECRET = "s3cret-one"


@pytest.fixture
def acct(tmp_path, monkeypatch):
    monkeypatch.setenv("RELAY_STATE_DIR", str(tmp_path))
    db = Database.for_dir(tmp_path)
    return tmp_path, db


def _stdin(monkeypatch, text):
    import io

    monkeypatch.setattr("sys.stdin", io.StringIO(text))


def _run(capsys, *argv):
    try:
        code = state_db.main(["account", *argv])
    except SystemExit as exc:
        code = exc.code
    out = capsys.readouterr()
    text = out.out + out.err
    if isinstance(code, str):
        text, code = text + code, 1
    return code, text


def _add(monkeypatch, capsys, name, secret, *extra):
    _stdin(monkeypatch, secret + "\n")
    return _run(capsys, "add", name, *extra)


def test_account_add_list_set_severity_and_secrets_stay_hidden(acct, monkeypatch, capsys):
    code, _ = _add(monkeypatch, capsys, "Ops", SECRET, "--severity", "3")
    assert code == 0
    _add(monkeypatch, capsys, "Ops", "other-secret")
    code, out = _run(capsys, "list")
    assert code == 0 and "Ops" in out and out.count("(duplicate name)") == 2
    assert SECRET not in out and "other-secret" not in out
    assert _run(capsys, "set-severity", "Ops", "2")[0] != 0  # ambiguous
    _add(monkeypatch, capsys, "Solo", "third")
    code, out = _run(capsys, "set-severity", "Solo", "2")
    assert code == 0 and "third" not in out
    assert state_db.sqlite3.connect(str(acct[0] / dbmod.DB_FILENAME)).execute(
        "SELECT min_severity FROM user_accounts WHERE name='Solo'").fetchone()[0] == 2


@pytest.mark.parametrize("secret", ["", " padded", "padded "])
def test_account_add_rejects_bad_secrets(acct, monkeypatch, capsys, secret):
    code, out = _add(monkeypatch, capsys, "X", secret)
    assert code not in (0, None)
    assert acct[1].query("SELECT COUNT(*) FROM user_accounts")[0][0] == 0


def test_account_add_rejects_duplicate_secret_and_bad_severity(acct, monkeypatch, capsys):
    _add(monkeypatch, capsys, "A", SECRET)
    code, out = _add(monkeypatch, capsys, "B", SECRET)
    assert code not in (0, None) and SECRET not in out
    assert _add(monkeypatch, capsys, "C", "z", "--severity", "9")[0] not in (0, None)
    assert acct[1].query("SELECT COUNT(*) FROM user_accounts")[0][0] == 1


def test_account_unknown_name_changes_nothing(acct, monkeypatch, capsys):
    _add(monkeypatch, capsys, "A", SECRET)
    for argv in (("set-severity", "Nope", "1"), ("remove", "Nope", "--yes")):
        code, out = _run(capsys, *argv)
        assert code not in (0, None) and "no account named" in out
    _stdin(monkeypatch, "new\n")
    assert _run(capsys, "set-secret", "Nope")[0] not in (0, None)
    assert acct[1].query("SELECT COUNT(*) FROM user_accounts")[0][0] == 1


def test_set_secret_keeps_devices_and_window_and_accountstore_sees_it(acct, monkeypatch, capsys):
    from _push.accounts import AccountStore

    _, db = acct
    _add(monkeypatch, capsys, "A", SECRET)
    store = AccountStore(db)
    assert store.register(SECRET, "tok", "android", "phone") is not None
    db.write(lambda c: c.execute("INSERT INTO account_push_windows VALUES (?, '{}') ON CONFLICT DO NOTHING", (SECRET,)))
    _stdin(monkeypatch, "brand-new\n")
    code, out = _run(capsys, "set-secret", "A")
    assert code == 0 and "brand-new" not in out and SECRET not in out
    assert store.find_by_secret(SECRET) is None
    found = store.find_by_secret("brand-new")
    assert found and [d["token"] for d in found["device_codes"]] == ["tok"]
    assert db.query("SELECT COUNT(*) FROM account_push_windows WHERE account_secret='brand-new'")[0][0] == 1
    _add(monkeypatch, capsys, "B", "taken")
    _stdin(monkeypatch, "taken\n")
    assert _run(capsys, "set-secret", "A")[0] not in (0, None)


def test_remove_confirms_and_cascades(acct, monkeypatch, capsys):
    from _push.accounts import AccountStore

    _, db = acct
    _add(monkeypatch, capsys, "A", SECRET)
    store = AccountStore(db)
    store.register(SECRET, "tok", "android", "phone")
    _stdin(monkeypatch, "n\n")
    monkeypatch.setattr("builtins.input", lambda *_: "n")
    code, out = _run(capsys, "remove", "A")
    assert code not in (0, None) and "1 device" in out and SECRET not in out
    assert store.count() == 1
    code, _ = _run(capsys, "remove", "A", "--yes")
    assert code == 0 and store.count() == 0
    assert db.query("SELECT COUNT(*) FROM account_devices")[0][0] == 0


def test_account_commands_never_create_or_migrate(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("RELAY_STATE_DIR", str(tmp_path))
    code, out = _run(capsys, "list")
    assert code not in (0, None) and str(tmp_path / dbmod.DB_FILENAME) in out and "RELAY_STATE_DIR" in out
    assert not (tmp_path / dbmod.DB_FILENAME).exists()
    old = sqlite3.connect(str(tmp_path / dbmod.DB_FILENAME))
    old.execute("PRAGMA user_version=1")
    old.close()
    code, out = _run(capsys, "list")
    assert code not in (0, None) and "schema version 1" in out
    conn = sqlite3.connect(str(tmp_path / dbmod.DB_FILENAME))
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0
