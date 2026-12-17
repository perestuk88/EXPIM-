"""Работа с базой SQLite: создание таблиц, загрузка тестовых данных, пересчёт FIFO."""
import json
import os
import sqlite3

from fifo import run_fifo

import sys  # noqa: E402


def resource_root():
    """Где лежат файлы программы (static, sql, тестовые данные).
    Обычно — папка проекта. В собранном EXPIM.exe PyInstaller распаковывает их
    во временную папку, её адрес лежит в sys._MEIPASS."""
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return sys._MEIPASS
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def writable_root():
    """Куда можно сохранять базу: рядом с EXPIM.exe (изменения не пропадут после закрытия),
    при обычном запуске — папка проекта."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


ROOT = resource_root()
SQL_DIR = os.path.join(ROOT, "sql")
DATA_DIR = os.path.join(ROOT, "data")
DEFAULT_DB = os.path.join(writable_root(), "data", "expim.db")
SEED_FILE = os.path.join(DATA_DIR, "seed.json")


def read_sql(name):
    with open(os.path.join(SQL_DIR, name), encoding="utf-8") as f:
        return f.read()


def rub_to_kop(value):
    """'1 500,50' / 1500 / '1500.5' -> 150050 копеек."""
    if isinstance(value, (int, float)):
        return int(round(float(value) * 100))
    text = str(value).replace(" ", "").replace("\u00a0", "").replace("₽", "").replace(",", ".")
    if not text:
        raise ValueError("пустая сумма")
    return int(round(float(text) * 100))


def connect(path=DEFAULT_DB, seed=True):
    """Открывает базу. Если она новая — создаёт таблицы и загружает тестовые данные."""
    if path != ":memory:":
        os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(read_sql("schema.sql"))
    empty = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0
    if empty and seed:
        load_seed(conn)
    return conn


def clear_all(conn):
    for table in ("calc_sale_allocation", "calc_return_allocation", "calc_warnings", "expenses",
                  "returns", "sales", "purchases", "product_marketplace_ids", "products",
                  "marketplaces", "import_log"):
        conn.execute(f"DELETE FROM {table}")


def load_seed(conn, seed_file=SEED_FILE):
    with open(seed_file, encoding="utf-8") as f:
        seed = json.load(f)
    with conn:
        clear_all(conn)
        mp = {}
        for m in seed["marketplaces"]:
            mp[m["code"]] = conn.execute("INSERT INTO marketplaces(code, name) VALUES (?, ?)",
                                         (m["code"], m["name"])).lastrowid
        prod = {}
        for p in seed["products"]:
            pid = conn.execute("INSERT INTO products(sku, name) VALUES (?, ?)", (p["sku"], p["name"])).lastrowid
            prod[p["sku"]] = pid
            for code, ext in p.get("ids", {}).items():
                conn.execute("INSERT INTO product_marketplace_ids(product_id, marketplace_id, external_id) "
                             "VALUES (?, ?, ?)", (pid, mp[code], ext))
        for p in seed["purchases"]:
            conn.execute("INSERT INTO purchases(op_date, product_id, qty, unit_cost_kop, source, external_id) "
                         "VALUES (?, ?, ?, ?, 'seed', ?)",
                         (p["date"], prod[p["product"]], p["qty"], rub_to_kop(p["price"]), p.get("external_id")))
        for s in seed["sales"]:
            source = s["marketplace"]  # продажи пришли «с площадки» — источник ozon / wb
            sid = conn.execute(
                "INSERT INTO sales(op_date, marketplace_id, product_id, qty, unit_price_kop, source, external_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (s["date"], mp[s["marketplace"]], prod[s["product"]], s["qty"], rub_to_kop(s["price"]),
                 source, s.get("external_id"))).lastrowid
            for cat, amount in s.get("expenses", {}).items():
                ext = f"{s['external_id']}-{cat}" if s.get("external_id") else None
                conn.execute(
                    "INSERT INTO expenses(op_date, category, amount_kop, marketplace_id, product_id, sale_id, "
                    "source, external_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (s["date"], cat, rub_to_kop(amount), mp[s["marketplace"]], prod[s["product"]], sid,
                     source, ext))
    recalculate(conn)


def load_operations(conn):
    purchases = [dict(r) for r in conn.execute(
        "SELECT id, op_date, product_id, qty, unit_cost_kop FROM purchases")]
    sales = [dict(r) for r in conn.execute("SELECT id, op_date, product_id, qty FROM sales")]
    returns = [dict(r) for r in conn.execute("SELECT id, op_date, sale_id, qty FROM returns")]
    return purchases, sales, returns


def recalculate(conn):
    """Полный пересчёт FIFO по всей истории. Вызывается после любого изменения операций,
    поэтому операция, добавленная задним числом, сразу правильно меняет себестоимость
    всех следующих продаж."""
    purchases, sales, returns = load_operations(conn)
    result = run_fifo(purchases, sales, returns)
    with conn:
        conn.execute("DELETE FROM calc_sale_allocation")
        conn.execute("DELETE FROM calc_return_allocation")
        conn.execute("DELETE FROM calc_warnings")
        for sale_id, allocs in result["sale_allocs"].items():
            for a in allocs:
                conn.execute(
                    "INSERT INTO calc_sale_allocation(sale_id, layer_type, layer_id, purchase_id, layer_date, "
                    "qty, unit_cost_kop) VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (sale_id, a["layer_type"], a["layer_id"], a["purchase_id"], a["layer_date"], a["qty"],
                     a["unit_cost_kop"]))
        for ret_id, allocs in result["return_allocs"].items():
            for a in allocs:
                conn.execute("INSERT INTO calc_return_allocation(return_id, purchase_id, qty, unit_cost_kop) "
                             "VALUES (?, ?, ?, ?)", (ret_id, a["purchase_id"], a["qty"], a["unit_cost_kop"]))
        for w in result["warnings"]:
            conn.execute("INSERT INTO calc_warnings(message) VALUES (?)", (w,))
    return result


# ---------- добавление / удаление операций (каждое заканчивается пересчётом) ----------

def add_product(conn, name, sku=None):
    name = name.strip()
    row = conn.execute("SELECT id FROM products WHERE name = ?", (name,)).fetchone()
    if row:
        return row["id"]
    if not sku:
        n = conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] + 1
        sku = f"NEW-{n:03d}"
    with conn:
        return conn.execute("INSERT INTO products(sku, name) VALUES (?, ?)", (sku, name)).lastrowid


def add_purchase(conn, op_date, product_id, qty, unit_cost_kop, supplier=None):
    with conn:
        pid = conn.execute("INSERT INTO purchases(op_date, product_id, qty, unit_cost_kop, supplier) "
                           "VALUES (?, ?, ?, ?, ?)", (op_date, product_id, qty, unit_cost_kop, supplier)).lastrowid
    recalculate(conn)
    return pid


def add_sale(conn, op_date, marketplace_id, product_id, qty, unit_price_kop, expenses=None):
    """expenses: {'commission': коп, 'logistics': коп, 'ads': коп} — расходы по этой продаже."""
    with conn:
        sid = conn.execute("INSERT INTO sales(op_date, marketplace_id, product_id, qty, unit_price_kop) "
                           "VALUES (?, ?, ?, ?, ?)",
                           (op_date, marketplace_id, product_id, qty, unit_price_kop)).lastrowid
        for cat, amount in (expenses or {}).items():
            if amount:
                conn.execute("INSERT INTO expenses(op_date, category, amount_kop, marketplace_id, product_id, "
                             "sale_id) VALUES (?, ?, ?, ?, ?, ?)",
                             (op_date, cat, amount, marketplace_id, product_id, sid))
    recalculate(conn)
    return sid


def add_return(conn, op_date, sale_id, qty):
    with conn:
        rid = conn.execute("INSERT INTO returns(op_date, sale_id, qty) VALUES (?, ?, ?)",
                           (op_date, sale_id, qty)).lastrowid
    recalculate(conn)
    return rid


def delete_operation(conn, kind, op_id):
    table = {"purchase": "purchases", "sale": "sales", "return": "returns"}[kind]
    with conn:
        conn.execute(f"DELETE FROM {table} WHERE id = ?", (op_id,))
    recalculate(conn)
