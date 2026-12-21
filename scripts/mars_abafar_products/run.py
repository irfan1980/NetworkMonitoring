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


def _env():
    values = {}
    with open(_ENV, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                values[k.strip()] = v.strip().strip("'\"")
    return values


def _settings(prefix):
    values = _env()
    out = []
    for k in ("SERVER", "DATABASE", "USER", "PASSWORD", "DRIVER"):
        if not values.get(f"{prefix}_{k}"):
            raise KeyError(f"Missing {prefix}_{k} in {_ENV} (copy .env.example to .env and fill it in)")
        out.append(values[f"{prefix}_{k}"])
    return out


def _batch_size():
    raw = _env().get("BATCH_SIZE", "").strip()
    if not raw:
        return 100
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError(f"BATCH_SIZE in {_ENV} must be a positive integer, got {raw!r}")
    return int(raw)


BATCH_SIZE = _batch_size()


def _query_timeout():
    raw = _env().get("QUERY_TIMEOUT", "").strip()
    if not raw:
        return 120
    if not raw.isdigit() or int(raw) < 1:
        raise ValueError(f"QUERY_TIMEOUT in {_ENV} must be a positive integer (seconds), got {raw!r}")
    return int(raw)


QUERY_TIMEOUT = _query_timeout()


# Restore, mars -> abafar: inserts the mars products with an id above the last product id in abafar (like the live manual script) and their child rows (rows whose key is already there are skipped), parents first,
# Works in batches of BATCH_SIZE products (keyset paging by PRODUCT_INFO.ID), one abafar transaction per batch;
# a batch that fails on a data error is rolled back and retried in halves, so only the bad products are reported (by ID) and the rest go in; a re-run fills any gap. Insert-only: never updates or deletes.
# Pre-flight (schemas + all lookup values) runs before any insert; `python run.py --check` runs only the pre-flight.
# Shared key: mars PRODUCT_INFO.ID = abafar PRODUCTS.ID (= PRODUCT_ID in the child tables).
# Live structures: scripts/_live_structure/{mars,abafar}/product_tables.sql

STORE_ID = 1
LOCK_TIMEOUT_MS = 60000
LOCK_NAME = "mars_abafar_products"  # one fixed application-lock name per script
# Tables that exist in only one database (scripts/_live_structure/{mars,abafar}/_raw.csv) and that this script reads or
# writes anyway, so the guard needs no extra grant: MARS only has PRODUCT_INFO and SHELF, ABAFAR only has PRODUCTS,
# PRODUCT_LOCATIONS and STORES. Detects same-database or swapped setups.
MARS_ONLY = ["PRODUCT_INFO", "SHELF"]
ABAFAR_ONLY = ["PRODUCTS", "PRODUCT_LOCATIONS", "STORES"]
MAX_REJECTED_STREAK = 3
MIN_STREAK_BAD = 10  # with BATCH_SIZE below this the stop never triggers
MIN_METADATA_ID = 1001
IMAGE_URL = "https://webifytexasjasmineblob.blob.core.windows.net/product-images/W/"


def connection_string(prefix):
    server, database, username, password, driver = _settings(prefix)
    return (
        f"DRIVER={driver};SERVER={server};DATABASE={database};UID={username};PWD={password};"
        "Encrypt=yes;"
        "TrustServerCertificate=no;"  # Keep 'no' for production to ensure SSL validation
        "Connection Timeout=30;"
    )


def connect(prefix):
    server, database = _settings(prefix)[:2]
    conn = pyodbc.connect(connection_string(prefix))
    conn.timeout = QUERY_TIMEOUT  # a dead socket raises "Query timeout expired" instead of hanging
    print(f"connected to {prefix}: {server} / {database} (query timeout {QUERY_TIMEOUT} s)", flush=True)
    return conn


PRODUCTS_SQL = f"""
SELECT
    I.ID AS ID,
    LEFT(COALESCE(NULLIF(LTRIM(RTRIM(I.POS_TITLE)), ''),
        LTRIM(REPLACE(ISNULL(B.NAME, ''), '''', '')) + ' ' + LTRIM(REPLACE(ISNULL(I.TITLE, ''), '''', '')) + ' ' + ISNULL(I.SIZE, '')), 100) AS PRODUCT_DESCRIPTION,
    ISNULL(I.SIZE, '') AS SIZE,
    I.CATEGORY_ID AS CATEGORY_ID,
    I.BRAND_ID AS BRAND_ID,
    CASE WHEN D.DEPARTMENT_ID = 20 AND I.SUB_DEPARTMENT_ID = 320 THEN 3 WHEN D.DEPARTMENT_ID = 20 THEN 2 ELSE 1 END AS PRODUCT_GROUP_ID,
    '{IMAGE_URL}' + CONVERT(VARCHAR(20), I.ID) + '.jpg' AS PRODUCT_IMAGE,
    NULL AS KEYWORDS,
    1 AS IS_ACTIVE,
    'sysadmin' AS CREATED_BY,
    GETDATE() AS CREATED_DATETIME,
    'sysadmin' AS MODIFIED_BY,
    GETDATE() AS MODIFIED_DATETIME,
    '1.1.1.1' AS IP_ADDRESS,
    CONVERT(VARCHAR(36), I.RECORD_ID) AS RECORD_ID,
    ISNULL(CST.UIC, 1) AS UIC,
    ISNULL(CST.TI, 1) AS PALLET_TI,
    ISNULL(CST.HI, 1) AS PALLET_HI,
    ISNULL(CST.TI, 1) * ISNULL(CST.HI, 1) AS PALLET_SIZE,
    ISNULL(S.TAX1, 1) AS TAXABLE,
    I.SELL_PACK AS SELL_PACK
FROM PRODUCT_INFO AS I
    INNER JOIN PRODUCT_SETTING AS S ON S.PRODUCT_ID = I.ID
    INNER JOIN SUB_DEPARTMENT AS D ON D.ID = I.SUB_DEPARTMENT_ID
    INNER JOIN BRAND AS B ON B.ID = I.BRAND_ID
    LEFT JOIN (
        SELECT PRODUCT_ID,
            MAX(ISNULL(UNITS_IN_CASE, 1)) AS UIC,
            MAX(ISNULL(CASES_PER_PALLET, 0)) AS TI,
            MAX(ISNULL(LAYER_PER_PALLET, 0)) AS HI
        FROM PRODUCT_COST
        WHERE AUTHORIZED = 1
        GROUP BY PRODUCT_ID
    ) AS CST ON CST.PRODUCT_ID = I.ID
WHERE I.ID BETWEEN ? AND ?
ORDER BY I.ID
"""
PRODUCTS_COLS = [
    "ID", "PRODUCT_DESCRIPTION", "SIZE", "CATEGORY_ID", "BRAND_ID", "PRODUCT_GROUP_ID", "PRODUCT_IMAGE", "KEYWORDS",
    "IS_ACTIVE", "CREATED_BY", "CREATED_DATETIME", "MODIFIED_BY", "MODIFIED_DATETIME", "IP_ADDRESS", "RECORD_ID",
    "UIC", "PALLET_TI", "PALLET_HI", "PALLET_SIZE", "TAXABLE", "SELL_PACK",
]

# Sale/stock logic of the manual update script (rows end up like that after the manual insert + update). Mars STATUS_ID -> abafar STOCK_STATUS_ID: 0 -> 1, 4 -> 2, 3/7 -> 3, other -> 4.
PRICES_SQL = f"""
SELECT
    P.PRODUCT_ID AS PRODUCT_ID,
    ISNULL(P.REG_PRICE, 0) AS REGULAR_PRICE,
    CASE WHEN P.TPR_END >= CAST(GETDATE() AS DATE) THEN ISNULL(P.TPR_PRICE, 0)
         WHEN P.CASH_CARRY_END >= CAST(GETDATE() AS DATE) THEN ISNULL(P.REG_PRICE, 0) - ISNULL(P.CASH_CARRY_DISCOUNT, 0)
         ELSE 0 END AS SALE_PRICE,
    CASE WHEN P.TPR_END >= CAST(GETDATE() AS DATE) THEN ISNULL(P.TPR_PKG_PRICE, 0) ELSE ISNULL(P.REG_PKG_PRICE, 0) END AS PKG_PRICE,
    ISNULL(P.REG_PKG_QTY, 0) AS PKG_QTY,
    CASE WHEN P.TPR_END >= CAST(GETDATE() AS DATE) THEN CAST(P.TPR_END AS DATE)
         WHEN P.CASH_CARRY_END >= CAST(GETDATE() AS DATE) THEN CAST(P.CASH_CARRY_END AS DATE)
         ELSE NULL END AS SALE_END,
    {STORE_ID} AS STORE_ID,
    TRY_CONVERT(INT, I.SUBSTITUE_PRODUCT_ID) AS HAS_SUBSTITUTE,
    CASE WHEN ISNULL(S.STATUS_ID, 0) = 0 THEN 1 WHEN S.STATUS_ID = 4 THEN 2 WHEN S.STATUS_ID IN (3, 7) THEN 3 ELSE 4 END AS STOCK_STATUS_ID,
    1 AS PRICE_LEVEL_ID,
    ISNULL(L.CODE, 'Aisle 00A Bay 0') AS PRODUCT_LOCATION,
    1 AS IS_ACTIVE,
    'sysadmin' AS CREATED_BY,
    GETDATE() AS CREATED_DATETIME,
    'sysadmin' AS MODIFIED_BY,
    GETDATE() AS MODIFIED_DATETIME,
    '1.1.1.1' AS IP_ADDRESS,
    P.RECORD_ID AS RECORD_ID,
    CASE WHEN P.TPR_END >= CAST(GETDATE() AS DATE) THEN 0 WHEN P.CASH_CARRY_END >= CAST(GETDATE() AS DATE) THEN 1 ELSE 0 END AS IN_STORE_ONLY,
    ISNULL(MA.Inv, 0) AS INVENTORY,
    0 AS FORCE_CASE_LIST,
    ISNULL(P.SRP, 0) AS SUG_PRICE,
    ISNULL(MA.AWM, 0) AS AWM
FROM (
    SELECT PRODUCT_ID,
        MAX(REG_PRICE) AS REG_PRICE, MAX(TPR_PRICE) AS TPR_PRICE, MAX(TPR_END) AS TPR_END,
        MAX(TPR_PKG_PRICE) AS TPR_PKG_PRICE, MAX(REG_PKG_PRICE) AS REG_PKG_PRICE, MAX(REG_PKG_QTY) AS REG_PKG_QTY,
        MAX(CASH_CARRY_DISCOUNT) AS CASH_CARRY_DISCOUNT, MAX(CASH_CARRY_END) AS CASH_CARRY_END, MAX(SRP) AS SRP,
        MAX(CONVERT(VARCHAR(36), RECORD_ID)) AS RECORD_ID, MAX(MODIFIED_DATETIME) AS MODIFIED_DATETIME
    FROM PRODUCT_PRICE
    WHERE PRODUCT_ID BETWEEN ? AND ?
    GROUP BY PRODUCT_ID
) AS P
    INNER JOIN PRODUCT_SETTING AS S ON S.PRODUCT_ID = P.PRODUCT_ID
    INNER JOIN PRODUCT_INFO AS I ON I.ID = P.PRODUCT_ID
    LEFT JOIN (
        SELECT LO.PRODUCT_ID,
            LEFT('Aisle ' + ISNULL(MAX(SH.AISLE), '00') + ISNULL(MAX(SH.SIDE), 'A') + ' Bay ' + ISNULL(MAX(SH.SECTION), '0'), 50) AS CODE
        FROM PRODUCT_LOCATION AS LO INNER JOIN SHELF AS SH ON SH.ID = LO.SHELF_ID
        WHERE LO.IS_PRIMARY = 1 AND LO.PRODUCT_ID BETWEEN ? AND ?
        GROUP BY LO.PRODUCT_ID
    ) AS L ON L.PRODUCT_ID = P.PRODUCT_ID
    LEFT JOIN (
        SELECT F01 AS PRODUCT_ID, MAX(ISNULL(CURRENT_INV, 0)) AS Inv, MAX(ISNULL(MON0, 0)) AS AWM
        FROM MARS_ANALYSIS WHERE F01 BETWEEN ? AND ? GROUP BY F01
    ) AS MA ON MA.PRODUCT_ID = P.PRODUCT_ID
ORDER BY P.PRODUCT_ID
"""
PRICES_COLS = [
    "PRODUCT_ID", "REGULAR_PRICE", "SALE_PRICE", "PKG_PRICE", "PKG_QTY", "SALE_END", "STORE_ID", "HAS_SUBSTITUTE",
    "STOCK_STATUS_ID", "PRICE_LEVEL_ID", "PRODUCT_LOCATION", "IS_ACTIVE", "CREATED_BY", "CREATED_DATETIME", "MODIFIED_BY",
    "MODIFIED_DATETIME", "IP_ADDRESS", "RECORD_ID", "IN_STORE_ONLY", "INVENTORY", "FORCE_CASE_LIST", "SUG_PRICE", "AWM",
]
# abafar PRODUCT_UPCS is keyed by UPC (primary key), so one row per UPC; numeric 4-20 digit UPCs only.
UPCS_SQL = """
SELECT
    MAX(U.PRODUCT_ID) AS PRODUCT_ID,
    U.UPC AS UPC,
    CASE WHEN MAX(U.TYPE) = 'RETAIL' THEN 1 ELSE 0 END AS IS_PRIMARY,
    MAX(ISNULL(U.TYPE, 'POS')) AS UPC_TYPE,
    1 AS UPC_QTY
FROM PRODUCT_UPC AS U
WHERE U.PRODUCT_ID BETWEEN ? AND ?
    AND U.TYPE NOT IN ('MASTERCASE', 'CUSTOM')
    AND ISNUMERIC(U.UPC) = 1 AND LEN(U.UPC) BETWEEN 4 AND 20
    AND TRY_CONVERT(BIGINT, CASE WHEN ISNUMERIC(U.UPC) = 1 THEN U.UPC END) <> 0
GROUP BY U.UPC
"""
UPCS_COLS = ["PRODUCT_ID", "UPC", "IS_PRIMARY", "UPC_TYPE", "UPC_QTY"]

METADATA_SQL = f"""
SELECT
    I.ID AS PRODUCT_ID,
    REPLACE(CAST(ISNULL(C.NAME, '') + ' ' + ISNULL(B.NAME, '') + ' ' + ISNULL(I.TITLE, '') + ' ' + ISNULL(I.SIZE, '') AS VARCHAR(300)), '''', '') AS METADATA
FROM PRODUCT_INFO AS I
    INNER JOIN BRAND AS B ON B.ID = I.BRAND_ID
    INNER JOIN CATEGORY AS C ON C.ID = I.CATEGORY_ID
WHERE I.ID >= {MIN_METADATA_ID} AND I.ID BETWEEN ? AND ?
ORDER BY I.ID
"""
METADATA_COLS = ["PRODUCT_ID", "METADATA"]

LOCATIONS_SQL = f"""
SELECT PRODUCT_ID, SHELF_ID, ISNULL(IS_PRIMARY, 0) AS IS_PRIMARY, IS_ACTIVE, {STORE_ID} AS STORE_ID
FROM PRODUCT_LOCATION
WHERE PRODUCT_ID BETWEEN ? AND ?
"""
LOCATIONS_COLS = ["PRODUCT_ID", "SHELF_ID", "IS_PRIMARY", "IS_ACTIVE", "STORE_ID"]


CHUNK = 1000  # parameters per IN (...) list, below the 2100 limit


def fetch(cursor, sql, params=()):
    cursor.execute(sql, params)
    columns = [c[0] for c in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def norm(values):
    return tuple(str(v).strip().upper() for v in values)


def keys_in_range(cursor, table, key_cols, lo, hi, range_col="PRODUCT_ID"):
    cursor.execute(f"SELECT {', '.join(f'[{c}]' for c in key_cols)} FROM [dbo].[{table}] WHERE [{range_col}] BETWEEN ? AND ?", (lo, hi))
    return {norm(r) for r in cursor.fetchall()}


def keys_in_list(cursor, table, col, values):
    found = set()
    for i in range(0, len(values), CHUNK):
        part = values[i:i + CHUNK]
        cursor.execute(f"SELECT [{col}] FROM [dbo].[{table}] WHERE [{col}] IN ({', '.join('?' for _ in part)})", part)
        found.update(norm(r) for r in cursor.fetchall())
    return found


def insert_missing(cursor, table, rows, key_cols, cols, have, stats, parent_ids=None):
    """Insert source rows whose key is not in `have`; children without a parent in `parent_ids` are skipped. Returns inserted rows."""
    seen, todo, skipped, present = set(), [], 0, 0
    for r in rows:
        k = norm(r[c] for c in key_cols)
        if k in have or k in seen:
            present += 1
            continue
        if parent_ids is not None and norm([r["PRODUCT_ID"]]) not in parent_ids:
            skipped += 1
            continue
        seen.add(k)
        todo.append(r)
    if todo:
        sql = f"INSERT INTO [dbo].[{table}] ({', '.join(f'[{c}]' for c in cols)}) VALUES ({', '.join('?' for _ in cols)})"
        cursor.fast_executemany = True
        cursor.executemany(sql, [[r[c] for c in cols] for r in todo])
    st = stats.setdefault(table, {"inserted": 0, "present": 0, "skipped": 0})
    st["inserted"] += len(todo)
    st["present"] += present
    st["skipped"] += skipped
    return todo


STOCK_STATUS_NAMES = {1: "Active", 2: "Temporary Out", 3: "To Be Discontinued", 4: "Discontinued"}  # from the manual script's mapping comment
# Prerequisites whose NOT NULL values have no source anywhere; the script stops instead of inventing them.
UNDERIVABLE = [
    ("PRODUCT_GROUPS", [1, 2, 3], "GROUP_NAME"),
    ("PRODUCT_PRICE_LEVEL", [1], "ALLOW_TPR, ALLOW_CNC and audit values"),
    ("STORES", [STORE_ID], "its columns (not in the live structure files)"),
]


def missing_ids(cursor, table, ids):
    cursor.execute(f"SELECT [ID] FROM [dbo].[{table}]")
    have = {r[0] for r in cursor.fetchall()}
    return [i for i in ids if i not in have]


def ensure_prerequisites(cursor):
    problems = [f"{table} ID {i} ({what} cannot be derived)" for table, ids, what in UNDERIVABLE for i in missing_ids(cursor, table, ids)]
    if problems:
        raise ValueError("Abafar is missing prerequisite rows; create them in abafar, then re-run (nothing was inserted): " + "; ".join(problems))
    added = missing_ids(cursor, "PRODUCT_STOCK_STATUS", list(STOCK_STATUS_NAMES))
    for i in added:
        cursor.execute("INSERT INTO [dbo].[PRODUCT_STOCK_STATUS] ([ID], [STOCK_NAME], [IS_ACTIVE]) VALUES (?, ?, 1)", (i, STOCK_STATUS_NAMES[i]))
    return len(added)


class PreflightFailed(Exception):
    pass


class AnotherCopy(Exception):
    pass


SOURCE_SCHEMA = {  # mars tables/columns read
    "PRODUCT_INFO": ["ID", "TITLE", "POS_TITLE", "SIZE", "CATEGORY_ID", "BRAND_ID", "SUB_DEPARTMENT_ID", "SELL_PACK", "SUBSTITUE_PRODUCT_ID", "RECORD_ID", "MODIFIED_DATETIME"],
    "PRODUCT_SETTING": ["PRODUCT_ID", "TAX1", "STATUS_ID"],
    "SUB_DEPARTMENT": ["ID", "DEPARTMENT_ID"],
    "BRAND": ["ID", "NAME"],
    "CATEGORY": ["ID", "NAME"],
    "PRODUCT_COST": ["PRODUCT_ID", "UNITS_IN_CASE", "CASES_PER_PALLET", "LAYER_PER_PALLET", "AUTHORIZED"],
    "PRODUCT_PRICE": ["PRODUCT_ID", "REG_PRICE", "TPR_PRICE", "TPR_END", "TPR_PKG_PRICE", "REG_PKG_PRICE", "REG_PKG_QTY",
                      "CASH_CARRY_DISCOUNT", "CASH_CARRY_END", "SRP", "RECORD_ID", "MODIFIED_DATETIME"],
    "PRODUCT_LOCATION": ["PRODUCT_ID", "SHELF_ID", "IS_PRIMARY", "IS_ACTIVE"],
    "SHELF": ["ID", "AISLE", "SIDE", "SECTION"],
    "MARS_ANALYSIS": ["F01", "CURRENT_INV", "MON0"],
    "PRODUCT_UPC": ["PRODUCT_ID", "UPC", "TYPE"],
}
TARGET_SCHEMA = {  # abafar tables/columns written or looked up
    "PRODUCTS": PRODUCTS_COLS, "PRODUCT_PRICES": PRICES_COLS, "PRODUCT_UPCS": UPCS_COLS,
    "PRODUCT_METADATA": METADATA_COLS, "PRODUCT_LOCATIONS": LOCATIONS_COLS,
    "PRODUCT_GROUPS": ["ID"], "PRODUCT_PRICE_LEVEL": ["ID"], "PRODUCT_STOCK_STATUS": ["ID", "STOCK_NAME", "IS_ACTIVE"],
    "STORES": ["ID"],
}


def schema_problems(cursor, label, required):
    cursor.execute("SELECT TABLE_NAME, COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS WHERE TABLE_SCHEMA = 'dbo'")
    have = {}
    for t, c in cursor.fetchall():
        have.setdefault(t.upper(), set()).add(c.upper())
    out = []
    for table, cols in required.items():
        if table.upper() not in have:
            out.append(f"{label}: table {table} not found (needs {', '.join(cols)})")
        else:
            miss = [c for c in cols if c.upper() not in have[table.upper()]]
            if miss:
                out.append(f"{label}: table {table} is missing columns {', '.join(miss)}")
    return out


def add_need(needs, lookup, value, pid):
    if value is None:
        return
    e = needs.setdefault(lookup, {}).setdefault(value, {"count": 0, "examples": []})
    e["count"] += 1
    if len(e["examples"]) < 5:
        e["examples"].append(pid)


def present_ids(cursor, table, ids):
    found = set()
    for i in range(0, len(ids), CHUNK):
        part = ids[i:i + CHUNK]
        cursor.execute(f"SELECT [ID] FROM [dbo].[{table}] WHERE [ID] IN ({', '.join('?' for _ in part)})", part)
        found.update(norm(r) for r in cursor.fetchall())
    return found


def unresolved(cursor, table, wanted):
    """Lines for wanted ids (value -> {count, examples}) missing in target table `table`."""
    ids = sorted(wanted)
    have = present_ids(cursor, table, ids)
    return [(v, wanted[v]) for v in ids if norm([v]) not in have]


def work_batches(m, a):
    """Like the live manual script: only MARS products with an id above the target's last id (max PRODUCT_PRICES.PRODUCT_ID, as
    in queries.sql line 1), in id chunks of BATCH_SIZE. Child rows of products at or below it are out of scope."""
    a.execute("SELECT max([PRODUCT_ID]) FROM [dbo].[PRODUCT_PRICES]")
    last = a.fetchone()[0]
    last = -2 ** 31 if last is None else last
    m.execute("SELECT ID FROM PRODUCT_INFO WHERE ID > ? ORDER BY ID", (last,))
    ids = [r[0] for r in m.fetchall()]
    print(f"abafar last priced product id: {last}; {len(ids)} MARS products above it", flush=True)
    return [ids[i:i + BATCH_SIZE] for i in range(0, len(ids), BATCH_SIZE)]


def preflight(m, a):
    """Checks schemas and every lookup value the move will need, before anything is inserted. Returns (problems, notes, batches to copy)."""
    problems = schema_problems(m, "MARS", SOURCE_SCHEMA) + schema_problems(a, "ABAFAR", TARGET_SCHEMA)
    if problems:
        return problems, [], []
    needs = {}
    for table, ids, _ in UNDERIVABLE:  # always required, even if no row uses them yet
        for i in ids:
            needs.setdefault(table, {}).setdefault(i, {"count": 0, "examples": []})
    for i in STOCK_STATUS_NAMES:
        needs.setdefault("PRODUCT_STOCK_STATUS", {}).setdefault(i, {"count": 0, "examples": []})
    batches = work_batches(m, a)
    total = len(batches)
    print(f"pre-flight: {total} batches of up to {BATCH_SIZE} products are above the last id", flush=True)
    for n, ids in enumerate(batches, 1):
        t0 = time.time()
        lo, hi = ids[0], ids[-1]
        # only rows missing in abafar will be moved, so only those can block the move
        have_p = keys_in_range(a, "PRODUCTS", ["ID"], lo, hi, "ID")
        have_pr = keys_in_range(a, "PRODUCT_PRICES", ["PRODUCT_ID", "STORE_ID"], lo, hi)
        has_loc = keys_in_range(a, "PRODUCT_LOCATIONS", ["PRODUCT_ID", "STORE_ID"], lo, hi)
        for p in fetch(m, PRODUCTS_SQL, (lo, hi)):
            if norm([p["ID"]]) not in have_p:
                add_need(needs, "PRODUCT_GROUPS", p["PRODUCT_GROUP_ID"], p["ID"])
        for r in fetch(m, PRICES_SQL, (lo, hi) * 3):
            if norm([r["PRODUCT_ID"], r["STORE_ID"]]) in have_pr:
                continue
            add_need(needs, "PRODUCT_PRICE_LEVEL", r["PRICE_LEVEL_ID"], r["PRODUCT_ID"])
            add_need(needs, "PRODUCT_STOCK_STATUS", r["STOCK_STATUS_ID"], r["PRODUCT_ID"])
            add_need(needs, "STORES", r["STORE_ID"], r["PRODUCT_ID"])
        for r in fetch(m, LOCATIONS_SQL, (lo, hi)):
            if norm([r["PRODUCT_ID"], r["STORE_ID"]]) in has_loc:
                continue
            add_need(needs, "STORES", r["STORE_ID"], r["PRODUCT_ID"])
        print(f"pre-flight batch {n}/{total} ({time.time() - t0:.1f} s)", flush=True)
    notes = []
    for table, wanted in needs.items():
        for value, e in unresolved(a, table, wanted):
            line = f"abafar {table}: id {value} missing, {e['count']} rows affected, e.g. product ids {e['examples']}"
            if table == "PRODUCT_STOCK_STATUS":
                notes.append(line + " (will be created from the manual-script names)")
            else:
                problems.append(line + " (values for it cannot be derived; create it in abafar)")
    return problems, notes, batches


def process_batch(m, a, lo, hi, stats):
    rng = (lo, hi)
    products = fetch(m, PRODUCTS_SQL, rng)
    have = keys_in_range(a, "PRODUCTS", ["ID"], lo, hi, "ID")
    new_products = insert_missing(a, "PRODUCTS", products, ["ID"], PRODUCTS_COLS, have, stats)
    product_ids = have | {norm([r["ID"]]) for r in new_products}

    prices = fetch(m, PRICES_SQL, rng * 3)
    insert_missing(a, "PRODUCT_PRICES", prices, ["PRODUCT_ID", "STORE_ID"], PRICES_COLS,
                   keys_in_range(a, "PRODUCT_PRICES", ["PRODUCT_ID", "STORE_ID"], lo, hi), stats, product_ids)

    upcs = fetch(m, UPCS_SQL, rng)
    insert_missing(a, "PRODUCT_UPCS", upcs, ["UPC"], UPCS_COLS,
                   keys_in_list(a, "PRODUCT_UPCS", "UPC", [r["UPC"] for r in upcs]), stats, product_ids)

    metadata = fetch(m, METADATA_SQL, rng)
    insert_missing(a, "PRODUCT_METADATA", metadata, ["PRODUCT_ID"], METADATA_COLS,
                   keys_in_range(a, "PRODUCT_METADATA", ["PRODUCT_ID"], lo, hi), stats, product_ids)

    # Forward-only: a product that already has any location row for the store (in any shelf) is left alone.
    has_loc = keys_in_range(a, "PRODUCT_LOCATIONS", ["PRODUCT_ID", "STORE_ID"], lo, hi)
    locations = [r for r in fetch(m, LOCATIONS_SQL, rng) if norm([r["PRODUCT_ID"], r["STORE_ID"]]) not in has_loc]
    insert_missing(a, "PRODUCT_LOCATIONS", locations, ["PRODUCT_ID", "SHELF_ID", "STORE_ID"], LOCATIONS_COLS, set(), stats, product_ids)


class Fatal(Exception):
    """The run cannot continue safely (lost connection)."""


def is_data_error(e):
    # Bad row content only. Deadlock (1205), lock timeout (1222) and 40xxx states are retryable, never a bad row.
    state = str(e.args[0]) if e.args else ""
    return isinstance(e, (pyodbc.IntegrityError, pyodbc.DataError)) and not state.startswith("40") and "(1205)" not in str(e) and "(1222)" not in str(e)


def set_lock_timeout(conn):
    c = conn.cursor()
    c.execute(f"SET LOCK_TIMEOUT {LOCK_TIMEOUT_MS}")
    c.execute("SELECT @@LOCK_TIMEOUT")
    got = c.fetchone()[0]
    if got != LOCK_TIMEOUT_MS:
        raise Fatal(f"SET LOCK_TIMEOUT did not take effect (@@LOCK_TIMEOUT is {got}, expected {LOCK_TIMEOUT_MS})")


def db_identity(conn):
    c = conn.cursor()
    c.execute("SELECT CAST(SERVERPROPERTY('ServerName') AS nvarchar(256)), @@SERVERNAME, DB_NAME(), "
              "(SELECT create_date FROM sys.databases WHERE database_id = DB_ID())")
    return tuple(str(v) for v in c.fetchone())


def guard(mars, abafar):
    """Reads only. Returns an error text when SOURCE (MARS) and TARGET (ABAFAR) are the same database or swapped, else None."""
    if db_identity(mars) == db_identity(abafar):
        return "MARS and ABAFAR are the same database (same server, name and creation time as the servers report them)"
    names = MARS_ONLY + ABAFAR_ONLY
    found = []
    for conn in (mars, abafar):
        c = conn.cursor()
        have = set()
        for n in names:
            try:  # a direct probe: works with plain SELECT rights, unlike INFORMATION_SCHEMA
                c.execute(f"SELECT TOP (0) 1 FROM [dbo].[{n}]")
                have.add(n)
            except pyodbc.ProgrammingError:  # missing table or no SELECT right; other errors (lock timeout, lost connection) propagate
                pass
        found.append(have)
    s, t = found
    if set(MARS_ONLY) <= s and not s & set(ABAFAR_ONLY) and set(ABAFAR_ONLY) <= t and not t & set(MARS_ONLY):
        return None
    hint = " (they look swapped)" if set(ABAFAR_ONLY) <= s and set(MARS_ONLY) <= t else ""
    return (f"MARS connection must have {MARS_ONLY} and lack {ABAFAR_ONLY}; ABAFAR connection must have {ABAFAR_ONLY} and lack {MARS_ONLY}; "
            f"found on MARS {sorted(s)}, on ABAFAR {sorted(t)}{hint}. A table also counts as missing when the login has no SELECT right on it")


def take_lock(abafar):
    """Session-owned exclusive application lock on the target, no wait. Survives commit/rollback; dies with the connection."""
    c = abafar.cursor()
    c.execute("SET NOCOUNT ON; DECLARE @r int; EXEC @r = sp_getapplock @Resource = ?, @LockMode = 'Exclusive', @LockOwner = 'Session', @LockTimeout = 0; SELECT @r", (LOCK_NAME,))
    return c.fetchone()[0]  # 0/1 granted, -1 held by another copy, other negatives are errors


def alive(conn):
    try:
        conn.cursor().execute("SELECT 1").fetchone()
        return True
    except pyodbc.Error:
        return False


def merge_stats(total, part):
    for table, st in part.items():
        t = total.setdefault(table, {"inserted": 0, "present": 0, "skipped": 0})
        for k in t:
            t[k] += st[k]


def run_batch(m, a, abafar, ids, stats, bad):
    """One transaction per call (a product and all its child rows). A data error rolls back and retries both halves of the
    id list; a single product that still fails is reported in `bad`. Any other error is raised after the rollback."""
    attempt = {}
    try:
        process_batch(m, a, ids[0], ids[-1], attempt)
        abafar.commit()
    except pyodbc.Error as e:
        try:
            abafar.rollback()
        except pyodbc.Error as e2:
            raise Fatal(f"connection to ABAFAR lost: {e2}") from e2
        if not is_data_error(e):
            raise
        if len(ids) == 1:
            bad.append((ids[0], str(e)))
            print(f"Product {ids[0]} rejected, skipped: {e}")
        else:
            half = len(ids) // 2
            run_batch(m, a, abafar, ids[:half], stats, bad)
            run_batch(m, a, abafar, ids[half:], stats, bad)
        return
    except Exception:
        abafar.rollback()
        raise
    merge_stats(stats, attempt)


def restore(check_only=False):
    mars = connect("MARS")
    abafar = connect("ABAFAR")
    stats, failed, bad = {}, [], []
    batches = 0
    try:
        set_lock_timeout(mars)
        set_lock_timeout(abafar)
        m, a = mars.cursor(), abafar.cursor()
        error = guard(mars, abafar)
        if error:
            raise PreflightFailed(error)
        if not check_only:
            got = take_lock(abafar)
            if got == -1:
                raise AnotherCopy("another copy is running (application lock held on ABAFAR)")
            if got < 0:
                raise RuntimeError(f"could not take the application lock (sp_getapplock returned {got}), nothing was done")
        print("pre-flight started", flush=True)
        problems, notes, work = preflight(m, a)
        for n in notes:
            print(f"note: {n}")
        if problems:
            raise PreflightFailed("pre-flight found missing dependencies, nothing was inserted:\n  " + "\n  ".join(problems))
        if check_only:
            print("Pre-flight OK: schemas and all lookup values are present.")
            return stats, failed, bad, 0
        if not work:
            print("nothing to copy: ABAFAR already has the highest MARS product id")
            return stats, failed, bad, 0
        abafar.rollback()
        try:
            added = ensure_prerequisites(a)
            abafar.commit()
        except Exception:
            abafar.rollback()
            raise
        if added:
            print(f"PRODUCT_STOCK_STATUS (prerequisite) inserted: {added}")
        streak = 0
        total = len(work)
        for ids in work:
            t0 = time.time()
            lo, hi = ids[0], ids[-1]
            batches += 1
            done = sum(st["inserted"] for st in stats.values())
            rejected = len(bad)
            try:
                run_batch(m, a, abafar, ids, stats, bad)
            except Fatal:
                raise
            except Exception as e:
                failed.append((lo, hi, str(e)))
                print(f"Batch {lo}-{hi} FAILED, rolled back: {e}")
                if not alive(abafar):
                    raise Fatal("connection to ABAFAR lost")
            else:
                # only a mass rejection counts; a few permanently bad products never block newer ones
                if sum(st["inserted"] for st in stats.values()) > done or len(bad) - rejected < MIN_STREAK_BAD:
                    streak = 0
                else:
                    streak += 1
                    if streak >= MAX_REJECTED_STREAK:
                        raise Fatal(f"{MIN_STREAK_BAD}+ products were rejected and none committed in {MAX_REJECTED_STREAK} consecutive batches; stopping, something systematic is wrong (see the rejected products above)")
            print(f"batch {batches}/{total}: inserted {sum(st['inserted'] for st in stats.values()) - done}, rejected {len(bad) - rejected} ({time.time() - t0:.1f} s)", flush=True)
    finally:
        mars.close()
        abafar.close()
    return stats, failed, bad, batches


if __name__ == "__main__":
    try:
        stats, failed, bad, batches = restore("--check" in sys.argv)
    except PreflightFailed as e:
        print(f"Restore stopped: {e}")
        sys.exit(2)
    except AnotherCopy as e:
        print(f"Restore stopped, nothing was done: {e}")
        sys.exit(3)
    except Exception as e:
        print(f"Restore stopped: {e}")
        sys.exit(1)
    if "--check" in sys.argv:
        sys.exit(0)
    print(f"{batches} batches of up to {BATCH_SIZE} products.")
    for table, st in stats.items():
        print(f"{table}: inserted {st['inserted']}, already present {st['present']}, skipped (product not in abafar) {st['skipped']}")
    for pid, err in bad:
        print(f"rejected product id {pid}: {err}")
    if bad or failed:
        print(f"{len(bad)} products rejected, {len(failed)} batches failed (re-run to fill the gaps):")
        for lo, hi, err in failed:
            print(f"  ids {lo}-{hi}: {err}")
        sys.exit(1)
