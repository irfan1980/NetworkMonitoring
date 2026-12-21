import atexit
import os
import sys
import time

import pyodbc

_T0 = time.time()

def _took():
    t = time.time() - _T0
    print(f"took {t:.1f} s" if t < 60 else f"took {int(t // 60)}m {int(t % 60)}s", flush=True)

atexit.register(_took)  # runs on every exit path (success, failure, sys.exit codes, --check)

_ENV = os.environ.get("SCRIPT_ENV_FILE")
if _ENV is None:
    _ENV = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")
elif not os.path.isfile(_ENV):
    raise SystemExit(f"SCRIPT_ENV_FILE is empty or does not exist: {_ENV!r}")

def loadEnv():
    values = {}
    with open(_ENV, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip("'\"")
    return values

def dbSettings(values, prefix):
    out = []
    for k in ("SERVER", "DATABASE", "USER", "PASSWORD", "DRIVER"):
        if not values.get(f"{prefix}_{k}"):
            raise KeyError(f"Missing {prefix}_{k} in {_ENV} (copy .env.example to .env and fill it in)")
        out.append(values[f"{prefix}_{k}"])
    return out

def batchSize(values):
    raw = values.get("BATCH_SIZE", "")
    if raw == "":
        return 100
    if not raw.isdigit() or not 1 <= int(raw) <= 2000:  # IN lists use one parameter per row; SQL Server allows 2100
        raise ValueError(f"BATCH_SIZE in {_ENV} must be an integer from 1 to 2000, got {raw!r}")
    return int(raw)

SOURCE = 'MARS'
TARGET = 'ABAFAR'

# Live structure (_live_structure/*/raw.csv): only ABAFAR has the lookup tables and the foreign keys to them;
# MARS has no STORES/CUSTOMER_LEVELS/PAYMENT_TYPE/RULES/SERVICES/DOCUMENTS/DELIVERY_OPTIONS and no such FKs.
CHECK_EXTERNAL = TARGET == 'ABAFAR'

# (table, in-file parent, FK column to it, [(column, lookup table)] external FKs), parents first.
# External lookups are only checked, never copied. Every table has an IDENTITY [ID] primary key.
TABLES = [
    ("BUSINESS_CATEGORIES", None, None, []),
    ("BUSINESS_ASSISTANCE", None, None, []),
    ("BUSINESS_PROFILES", "BUSINESS_CATEGORIES", "BUSINESS_CATEGORY_ID", []),
    ("BUSINESS_AGENTS", "BUSINESS_PROFILES", "BUSINESS_PROFILE_ID", []),
    ("BUSINESS_DELIVERY_OPTIONS", "BUSINESS_PROFILES", "BUSINESS_PROFILE_ID", [("DELIVERY_OPTION_ID", "DELIVERY_OPTIONS")]),
    ("BUSINESS_DOCUMENTS", "BUSINESS_PROFILES", "BUSINESS_PROFILE_ID", [("DOC_ID", "DOCUMENTS")]),
    ("BUSINESS_SERVICES", "BUSINESS_PROFILES", "BUSINESS_PROFILE_ID", [("SERVICE_ID", "SERVICES")]),
    ("BUSINESS_STORE_MAPPING", "BUSINESS_PROFILES", "PROFILE_ID", [
        ("STORE_ID", "STORES"), ("CUSTOMER_LEVEL_ID", "CUSTOMER_LEVELS"), ("PAYMENT_ID", "PAYMENT_TYPE"), ("RULES_ID", "RULES"),
    ]),
]
if not CHECK_EXTERNAL:
    TABLES = [(t, p, f, []) for t, p, f, _ in TABLES]
LOOKUPS = sorted({lk for _, _, _, ext in TABLES for _, lk in ext})

def depsOf(parent, fk, ext):
    """[(column, referenced table, copied-by-this-script)]"""
    return ([(fk, parent, True)] if fk else []) + [(c, lk, False) for c, lk in ext]

def queryTimeout(values):
    raw = values.get("QUERY_TIMEOUT", "")
    if raw == "":
        return 120
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError(f"QUERY_TIMEOUT in {_ENV} must be a positive integer (seconds), got {raw!r}")
    return int(raw)

def connect(values, prefix):
    server, database = dbSettings(values, prefix)[:2]
    conn = pyodbc.connect(connectionString(values, prefix))
    conn.timeout = queryTimeout(values)  # a dead socket raises "Query timeout expired" instead of hanging
    print(f"connected to {prefix}: {server} / {database} (query timeout {conn.timeout} s)", flush=True)
    return conn

PHASE = {"v": ""}

def connectionString(values, prefix):
    server, database, username, password, driver = dbSettings(values, prefix)
    return (
        f"DRIVER={driver};SERVER={server};DATABASE={database};UID={username};PWD={password};"
        "Encrypt=yes;"
        "TrustServerCertificate=no;" # Keep 'no' for production to ensure SSL validation
        "Connection Timeout=30;"
    )

def insertSql(table, columns):
    cols = ", ".join(f"[{c}]" for c in columns)
    marks = ", ".join("?" for _ in columns)
    return f"INSERT INTO [dbo].[{table}] ({cols}) VALUES ({marks})"

def inList(n):
    return ", ".join("?" for _ in range(n))

def classify(page, target_rows, checks):
    """Split one source page. Key is column 0 (ID). checks = [(column index, label, ids present in target)].
    Returns (to_insert, present, differ, skipped) with skipped = {label: [count, up to 5 example row ids]}."""
    target = {r[0]: r for r in target_rows}
    to_insert, present, differ, skipped = [], 0, 0, {}
    for r in page:
        if r[0] in target:
            present += 1
            differ += target[r[0]] != r
            continue
        bad = next((label for i, label, ok in checks if r[i] is not None and r[i] not in ok), None)
        if bad is None:
            to_insert.append(r)
        else:
            entry = skipped.setdefault(bad, [0, []])
            entry[0] += 1
            if len(entry[1]) < 5:
                entry[1].append(r[0])
    return to_insert, present, differ, skipped

def mergeSkipped(total, part):
    for label, (n, ex) in part.items():
        entry = total.setdefault(label, [0, []])
        entry[0] += n
        entry[1] = (entry[1] + ex)[:5]

def existing(cursor, table, values):
    return {r[0] for r in fetch(cursor, f"SELECT [ID] FROM [dbo].[{table}] WHERE [ID] IN ({inList(len(values))})", values)} if values else set()

def addDeps(acc, key, page, index):
    """acc[key] = {value: [row count, up to 5 example row ids]} for the non-null values in one page column."""
    d = acc.setdefault(key, {})
    for r in page:
        if r[index] is not None:
            entry = d.setdefault(r[index], [0, []])
            entry[0] += 1
            if len(entry[1]) < 5:
                entry[1].append(r[0])

def schemaProblems(scols, tcols, tables, lookups):
    """Column dicts are {UPPER table: [columns in order]}. Returns a list of messages."""
    out = []
    for tb in tables:
        if tb not in scols:
            out.append(f"source is missing table {tb}")
        if tb not in tcols:
            out.append(f"target is missing table {tb}")
        if tb in scols and tb in tcols and scols[tb] != tcols[tb]:
            out.append(f"{tb}: columns differ (only in source: {sorted(set(scols[tb]) - set(tcols[tb]))}, "
                       f"only in target: {sorted(set(tcols[tb]) - set(scols[tb]))}, or order differs)")
    for lk in lookups:
        if lk not in tcols:
            out.append(f"target is missing lookup table {lk}")
        elif "ID" not in tcols[lk]:
            out.append(f"target lookup table {lk} has no ID column")
    return out

def fetch(cursor, sql, params=()):
    cursor.execute(sql, params)
    return [tuple(r) for r in cursor.fetchall()]

def tableColumns(cursor, names):
    cursor.execute(
        f"SELECT TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = 'dbo' "
        f"AND TABLE_NAME IN ({inList(len(names))}) ORDER BY TABLE_NAME, ORDINAL_POSITION", names)
    out = {}
    for tb, col in cursor.fetchall():
        out.setdefault(tb.upper(), []).append(col.upper())
    return out

def pages(cursor, table, size):
    last = -2147483648
    n = 0
    while True:
        t0 = time.time()
        # Keyset page: no OFFSET, never more than `size` source rows in memory.
        page = fetch(cursor, f"SELECT TOP ({size}) * FROM [dbo].[{table}] WHERE [ID] > ? ORDER BY [ID]", (last,))
        if not page:
            return
        last = page[-1][0]
        n += 1
        yield page
        if PHASE["v"] == "pre-flight":
            print(f"pre-flight {table} batch {n} ({time.time() - t0:.1f} s)", flush=True)

LOCK_TIMEOUT_MS = 60000
LOCK_NAME = "mars_abafar_profiles"  # one fixed application-lock name per script
# Tables that exist in only one database (scripts/_live_structure/{mars,abafar}/_raw.csv): MARS only has STORE,
# ABAFAR only has STORES. Used to detect a same-database or swapped SOURCE/TARGET setup.
MARS_ONLY = ["STORE"]
ABAFAR_ONLY = ["STORES"]  # STORES is read by this script anyway; STORE needs its own SELECT grant in MARS

MAX_REJECTED_STREAK = 3
MIN_STREAK_BAD = 10
RUN = {"streak": 0}

class Fatal(Exception):
    """The run cannot continue safely (lost connection, state of IDENTITY_INSERT unknown)."""

def isDataError(e):
    # Bad row content only. Deadlock (1205), lock timeout (1222) and 40xxx states are retryable, never a bad row.
    state = str(e.args[0]) if e.args else ""
    return isinstance(e, (pyodbc.IntegrityError, pyodbc.DataError)) and not state.startswith("40") and "(1205)" not in str(e) and "(1222)" not in str(e)

def setLockTimeout(conn):
    c = conn.cursor()
    c.execute(f"SET LOCK_TIMEOUT {LOCK_TIMEOUT_MS}")
    c.execute("SELECT @@LOCK_TIMEOUT")
    got = c.fetchone()[0]
    if got != LOCK_TIMEOUT_MS:
        raise Fatal(f"SET LOCK_TIMEOUT did not take effect (@@LOCK_TIMEOUT is {got}, expected {LOCK_TIMEOUT_MS})")

def dbIdentity(conn):
    c = conn.cursor()
    c.execute("SELECT CAST(SERVERPROPERTY('ServerName') AS nvarchar(256)), @@SERVERNAME, DB_NAME(), "
              "(SELECT create_date FROM sys.databases WHERE database_id = DB_ID())")
    return tuple(str(v) for v in c.fetchone())

def guard(src, dst):
    """Reads only. Returns an error text when SOURCE and TARGET are the same database or are swapped, else None."""
    if dbIdentity(src) == dbIdentity(dst):
        return "SOURCE and TARGET are the same database (same server, name and creation time as the servers report them)"
    names = MARS_ONLY + ABAFAR_ONLY
    found = []
    for conn in (src, dst):
        found.append({r[0].upper() for r in fetch(conn.cursor(), f"SELECT TABLE_NAME FROM INFORMATION_SCHEMA.TABLES WHERE TABLE_SCHEMA = 'dbo' AND TABLE_NAME IN ({inList(len(names))})", names)})
    s, t = found
    if set(MARS_ONLY) <= s and not s & set(ABAFAR_ONLY) and set(ABAFAR_ONLY) <= t and not t & set(MARS_ONLY):
        return None
    hint = " (they look swapped)" if set(ABAFAR_ONLY) <= s and set(MARS_ONLY) <= t else ""
    return (f"SOURCE must be MARS (has {MARS_ONLY}, lacks {ABAFAR_ONLY}) and TARGET must be ABAFAR (has {ABAFAR_ONLY}, lacks {MARS_ONLY}); "
            f"found in SOURCE {sorted(s)}, in TARGET {sorted(t)}{hint}. A marker also counts as missing when the login has no SELECT right on it")

def takeLock(dst):
    """Session-owned exclusive application lock on the target, no wait. Survives commit/rollback; dies with the connection."""
    c = dst.cursor()
    c.execute("SET NOCOUNT ON; DECLARE @r int; EXEC @r = sp_getapplock @Resource = ?, @LockMode = 'Exclusive', @LockOwner = 'Session', @LockTimeout = 0; SELECT @r", (LOCK_NAME,))
    return c.fetchone()[0]  # 0/1 granted, -1 held by another copy, other negatives are errors

def noteBatch(tried, inserted):
    """Stop when a mass rejection repeats: MAX_REJECTED_STREAK consecutive batches with nothing committed and at least
    MIN_STREAK_BAD records tried (something systematic is wrong). Anything else resets the streak, so a few permanently
    bad records never block the newer ones. With BATCH_SIZE below MIN_STREAK_BAD the stop never triggers."""
    RUN["streak"] = 0 if inserted > 0 or tried < MIN_STREAK_BAD else RUN["streak"] + 1
    if RUN["streak"] >= MAX_REJECTED_STREAK:
        raise Fatal(f"every record was rejected in {MAX_REJECTED_STREAK} consecutive batches; stopping, something systematic is wrong (see the rejected records above)")

def failBatch(dst, e, stats, first, last, table):
    stats["failed"].append((first, last, str(e)))
    print(f"{table}: batch {first}-{last} FAILED, rolled back: {e}")
    try:
        dst.rollback()
        dst.cursor().execute("SELECT 1").fetchone()
    except pyodbc.Error as e2:
        raise Fatal(f"connection to {TARGET} lost: {e2}") from e2

def insertRows(t, dst, table, columns, identity, rows, stats):
    """One transaction per call. On a data error: roll back, then retry in halves so only the bad rows fail (reported by ID).
    Any other error is raised after the rollback. IDENTITY_INSERT is always switched OFF before returning or recursing."""
    if not rows:
        return
    err = None
    try:
        if identity:
            t.execute(f"SET IDENTITY_INSERT [dbo].[{table}] ON")
        t.fast_executemany = True
        t.executemany(insertSql(table, columns), rows)
        dst.commit()
    except pyodbc.Error as e:
        err = e
    try:
        if err is not None:
            dst.rollback()
        if identity:
            t.execute(f"SET IDENTITY_INSERT [dbo].[{table}] OFF")
    except pyodbc.Error as e2:
        raise Fatal(f"connection to {TARGET} lost, IDENTITY_INSERT state unknown: {e2}") from e2
    if err is None:
        stats["inserted"] += len(rows)
    elif not isDataError(err):
        raise err
    elif len(rows) == 1:
        stats["bad"].append((rows[0][0], str(err)))
        print(f"{table}: record {rows[0][0]} rejected, skipped: {err}")
    else:
        half = len(rows) // 2
        insertRows(t, dst, table, columns, identity, rows[:half], stats)
        insertRows(t, dst, table, columns, identity, rows[half:], stats)

def preflight(src, dst, size):
    """Nothing is written. Returns True when the schema matches and every referenced id resolves."""
    PHASE["v"] = "pre-flight"
    print("pre-flight started", flush=True)
    s = src.cursor()
    t = dst.cursor()
    names = [x[0] for x in TABLES]
    problems = schemaProblems(tableColumns(s, names), tableColumns(t, names + LOOKUPS), names, LOOKUPS)
    if problems:
        print("Schema check FAILED:")
        for p in problems:
            print(f"  {p}")
        return False
    print("Schema check ok.")
    unresolved = []
    for table, parent, fk, ext in TABLES:
        deps = depsOf(parent, fk, ext)
        if not deps:
            continue
        acc = {}
        for page in pages(s, table, size):
            cols = [c[0] for c in s.description]
            have_ids = existing(t, table, [r[0] for r in page])
            page = [r for r in page if r[0] not in have_ids]  # only rows that will actually be moved
            for col, ref, _ in deps:
                addDeps(acc, (col, ref), page, cols.index(col))
        for col, ref, in_file in deps:
            values = sorted(acc.get((col, ref), {}))
            have = set()
            for i in range(0, len(values), size):
                chunk = values[i:i + size]
                have |= existing(t, ref, chunk)
                if in_file:  # the parent is copied by this script before the child, so source rows count
                    have |= existing(s, ref, chunk)
            for v in values:
                if v not in have:
                    n, ex = acc[(col, ref)][v]
                    unresolved.append((table, col, ref, v, n, ex))
    if unresolved:
        print("Dependency check FAILED. Referenced ids missing in the target (nothing was inserted):")
        groups = {}
        for table, col, ref, v, n, ex in unresolved:
            groups.setdefault((ref, table, col), []).append((v, n, ex))
        for (ref, table, col), items in sorted(groups.items()):
            rows = sum(n for _, n, _ in items)
            print(f"  {ref} (from {table}.{col}): {len(items)} missing ids, {rows} source rows affected")
            for v, n, ex in items[:20]:
                print(f"    id {v}: {n} rows, e.g. {table} ids {ex}")
            if len(items) > 20:
                print(f"    ... and {len(items) - 20} more ids")
        print("Hint: master/lookup tables (SERVICES, RULES, PAYMENT_TYPE, DOCUMENTS, CUSTOMER_LEVELS, STORES, ...) must exist in the target first; copy masters before profiles (scripts/mars_abafar_master).")
        return False
    print("Dependency check ok: every referenced id exists in the target.")
    return True

def syncTable(s, t, dst, table, parent, fk, ext, size):
    stats = {"inserted": 0, "present": 0, "differ": 0, "skipped": {}, "failed": [], "bad": []}
    deps = depsOf(parent, fk, ext)
    s.execute(f"SELECT TOP (0) * FROM [dbo].[{table}]")
    columns = [c[0] for c in s.description]
    n, t0 = 0, time.time()
    for page in pages(s, table, size):
        first, last = page[0][0], page[-1][0]
        try:
            ids = [r[0] for r in page]
            target_rows = fetch(t, f"SELECT * FROM [dbo].[{table}] WHERE [ID] IN ({inList(len(ids))})", ids)
            checks = []
            # Besides the safety net, this is what keeps children of a rejected parent out: the parent is not in the target.
            for col, ref, _ in deps:
                i = columns.index(col)
                checks.append((i, f"{ref} (from {table}.{col})", existing(t, ref, sorted({r[i] for r in page if r[i] is not None}))))
            to_insert, present, differ, skipped = classify(page, target_rows, checks)
            stats["present"] += present
            stats["differ"] += differ
            mergeSkipped(stats["skipped"], skipped)
            done = stats["inserted"]
            insertRows(t, dst, table, columns, True, to_insert, stats)
            noteBatch(len(to_insert), stats["inserted"] - done)
        except pyodbc.Error as e:
            failBatch(dst, e, stats, first, last, table)
        n += 1
        print(f"{table} batch {n}: {stats['inserted']} inserted so far ({time.time() - t0:.1f} s)", flush=True)
        t0 = time.time()
    return stats

def sync(src, dst, size):
    PHASE["v"] = "copy"
    s = src.cursor()
    t = dst.cursor()
    results = {}
    for table, parent, fk, ext in TABLES:
        results[table] = syncTable(s, t, dst, table, parent, fk, ext, size)
        print(f"{table}: done")
    return results

def selfTest():
    assert insertSql("T", ["ID", "NAME"]) == "INSERT INTO [dbo].[T] ([ID], [NAME]) VALUES (?, ?)"
    assert inList(3) == "?, ?, ?"
    names = [x[0] for x in TABLES]
    assert all(p is None or names.index(p) < names.index(n) for n, p, _, _ in TABLES)
    assert LOOKUPS == (["CUSTOMER_LEVELS", "DELIVERY_OPTIONS", "DOCUMENTS", "PAYMENT_TYPE", "RULES", "SERVICES", "STORES"] if CHECK_EXTERNAL else [])
    page = [(1, 10, "a"), (2, 10, "b"), (3, 99, "c"), (4, 10, "d"), (5, None, "e")]
    assert classify(page, [(1, 10, "a"), (4, 10, "x")], [(1, "P", {10})]) == ([(2, 10, "b"), (5, None, "e")], 2, 1, {"P": [1, [3]]})
    assert classify(page, [], []) == (page, 0, 0, {})
    total = {}
    mergeSkipped(total, {"P": [3, [1, 2, 3]]})
    mergeSkipped(total, {"P": [4, [4, 5, 6]]})
    assert total == {"P": [7, [1, 2, 3, 4, 5]]}
    acc = {}
    addDeps(acc, "k", [(1, 5), (2, 5), (3, None), (4, 6)], 1)
    assert acc == {"k": {5: [2, [1, 2]], 6: [1, [4]]}}
    scols = {"A": ["ID", "X"], "B": ["ID"]}
    assert schemaProblems(scols, {"A": ["ID", "X"], "B": ["ID"], "L": ["ID"]}, ["A", "B"], ["L"]) == []
    out = schemaProblems(scols, {"A": ["ID"], "L": ["X"]}, ["A", "B"], ["L", "M"])
    assert len(out) == 4, out
    assert batchSize({}) == 100 and batchSize({"BATCH_SIZE": ""}) == 100 and batchSize({"BATCH_SIZE": "25"}) == 25
    for bad in ("0", "-1", "abc", "2001"):
        try:
            batchSize({"BATCH_SIZE": bad})
            raise AssertionError(bad)
        except ValueError:
            pass
    assert isDataError(pyodbc.IntegrityError("23000", "fk")) and isDataError(pyodbc.DataError("22003", "overflow"))
    assert not isDataError(pyodbc.OperationalError("08S01", "link")) and not isDataError(pyodbc.IntegrityError("40002", "x"))
    assert not isDataError(pyodbc.IntegrityError("23000", "[x] (1205) deadlock")) and not isDataError(pyodbc.ProgrammingError("42000", "x"))
    class Fake:
        def __init__(self):
            self.pending, self.done, self.log = [], [], []
        def execute(self, sql):
            self.log.append(sql)
        def executemany(self, sql, rows):
            if any(r[0] == 37 for r in rows):
                raise pyodbc.DataError("22003", "overflow")
            self.pending = list(rows)
        def commit(self):
            self.done += self.pending
            self.pending = []
        def rollback(self):
            self.pending = []
    f, st = Fake(), {"inserted": 0, "bad": []}
    insertRows(f, f, "T", ["ID"], True, [(i,) for i in range(1, 101)], st)
    assert st["inserted"] == 99 and [b[0] for b in st["bad"]] == [37] and len(f.done) == 99 and f.log[-1].endswith("OFF")
    RUN["streak"] = 0
    for _ in range(3):  # lone bad rows in separate batches must not stop the run
        noteBatch(1, 0)
        noteBatch(0, 0)
    noteBatch(10, 0); noteBatch(10, 0); noteBatch(10, 2); noteBatch(10, 0); noteBatch(10, 0)  # mass failure, then a good batch resets
    try:
        noteBatch(10, 0)
        raise AssertionError("streak")
    except Fatal:
        pass
    RUN["streak"] = 0
    print("self-test ok")

def main():
    if "--selftest" in sys.argv:
        selfTest()
        return
    check_only = "--check" in sys.argv
    try:
        values = loadEnv()
        size = batchSize(values)
        src = connect(values, SOURCE)
        dst = connect(values, TARGET)
        setLockTimeout(src)
        setLockTimeout(dst)
    except Exception as e:
        print(f"Aborted: {e}")
        sys.exit(1)
    try:
        error = guard(src, dst)
        if error:
            print(f"Stopped, nothing was done: {error}")
            sys.exit(2)
        if not check_only:
            got = takeLock(dst)
            if got == -1:
                print("Stopped, nothing was done: another copy is running (application lock held on the target).")
                sys.exit(3)
            if got < 0:
                print(f"Stopped, nothing was done: could not take the application lock (sp_getapplock returned {got}).")
                sys.exit(1)
        if not preflight(src, dst, size):
            sys.exit(2)
        if check_only:
            return
        results = sync(src, dst, size)
    except (pyodbc.Error, Fatal) as e:
        print(f"Aborted: {e}")
        sys.exit(1)
    finally:
        src.close()
        dst.close()
    print(f"Restored {SOURCE} -> {TARGET} (batch size {size})")
    failed = False
    for table, st in results.items():
        print(f"{table}: {st['inserted']} inserted, {st['present']} already present, {st['differ']} differ (not changed), "
              f"{sum(n for n, _ in st['skipped'].values())} skipped, {len(st['bad'])} rejected records, {len(st['failed'])} failed batches")
        for label, (n, ex) in st["skipped"].items():
            failed = True  # a missing parent or lookup must not end as a green run
            print(f"    skipped {n} rows: missing in {TARGET} {label}, e.g. ids {ex}")
        for rid, err in st["bad"]:
            failed = True
            print(f"    rejected record id {rid}: {err}")
        for first, last, err in st["failed"]:
            failed = True
            print(f"    failed key range {first}-{last}: {err}")
    if failed:
        sys.exit(1)

main()
