"""Отчёты: сводка, разрезы, остатки на дату, детализация показателей."""
from collections import OrderedDict

from db import load_operations, read_sql
from fifo import cost_of, run_fifo

MIN_DATE, MAX_DATE = "0000-01-01", "9999-12-31"
REPORT_SQL_FILE = "report_by_product_marketplace.sql"
CATEGORY_NAMES = {"commission": "Комиссия", "logistics": "Логистика", "ads": "Реклама",
                  "storage": "Хранение", "other": "Прочее"}


def period_bounds(date_from, date_to):
    return (date_from or MIN_DATE, date_to or MAX_DATE)


def report_rows(conn, date_from=None, date_to=None):
    """Выполняет SQL-запрос отчётности из файла sql/report_by_product_marketplace.sql."""
    df, dt = period_bounds(date_from, date_to)
    return [dict(r) for r in conn.execute(read_sql(REPORT_SQL_FILE), {"date_from": df, "date_to": dt})]


def _empty():
    return {"qty_net": 0, "revenue": 0, "cogs": 0, "expenses": 0, "commission": 0, "logistics": 0,
            "ads": 0, "other": 0, "profit": 0}


NUM_KEYS = tuple(_empty())


def _add(acc, row):
    for k in NUM_KEYS:
        acc[k] += row[k] or 0


def margin(profit, revenue):
    return round(profit * 100.0 / revenue, 1) if revenue else None


def stock(conn, as_of=None):
    """Остатки на конец дня as_of (или на сейчас): какие партии и по какой цене лежат на складе."""
    purchases, sales, returns = load_operations(conn)
    result = run_fifo(purchases, sales, returns, as_of=as_of)
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM products")}
    items = []
    for pid in sorted(names, key=lambda i: names[i]):
        layers = result["layers"].get(pid, [])
        qty = sum(l["qty"] for l in layers)
        value = sum(l["qty"] * l["unit_cost_kop"] for l in layers)
        items.append({"product_id": pid, "product_name": names[pid], "qty": qty, "value": value,
                      "layers": layers})
    return {"items": items, "qty": sum(i["qty"] for i in items), "value": sum(i["value"] for i in items),
            "warnings": result["warnings"]}


def summary(conn, date_from=None, date_to=None):
    rows = report_rows(conn, date_from, date_to)
    total, by_product, by_mp = _empty(), OrderedDict(), OrderedDict()
    for r in rows:
        _add(total, r)
        p = by_product.setdefault(r["product_id"], dict(_empty(), name=r["product_name"], id=r["product_id"]))
        _add(p, r)
        m = by_mp.setdefault(r["marketplace_id"], dict(_empty(), name=r["marketplace_name"], id=r["marketplace_id"]))
        _add(m, r)
    for d in [total, *by_product.values(), *by_mp.values()]:
        d["margin"] = margin(d["profit"], d["revenue"])
        d["expense_share"] = margin(d["expenses"], d["revenue"])
    st = stock(conn, date_to or None)
    warnings = [r["message"] for r in conn.execute("SELECT message FROM calc_warnings ORDER BY id")]
    return {"rows": rows, "total": total,
            "by_product": sorted(by_product.values(), key=lambda x: -x["profit"]),
            "by_marketplace": sorted(by_mp.values(), key=lambda x: -x["revenue"]),
            "stock": st, "warnings": warnings}


# ---------------- детализация ----------------

def _filters(date_field, date_from, date_to, product_id, marketplace_id, prefix="s"):
    df, dt = period_bounds(date_from, date_to)
    where = [f"{date_field} BETWEEN :df AND :dt"]
    params = {"df": df, "dt": dt}
    if product_id:
        where.append(f"{prefix}.product_id = :pid")
        params["pid"] = int(product_id)
    if marketplace_id:
        where.append(f"{prefix}.marketplace_id = :mid")
        params["mid"] = int(marketplace_id)
    return " AND ".join(where), params


def sales_detail(conn, date_from=None, date_to=None, product_id=None, marketplace_id=None):
    """Каждая продажа периода: выручка, партии FIFO, расходы, прибыль."""
    where, params = _filters("s.op_date", date_from, date_to, product_id, marketplace_id)
    sales = [dict(r) for r in conn.execute(
        f"SELECT s.*, p.name AS product_name, m.name AS marketplace_name FROM sales s "
        f"JOIN products p ON p.id = s.product_id JOIN marketplaces m ON m.id = s.marketplace_id "
        f"WHERE {where} ORDER BY s.op_date, s.id", params)]
    for s in sales:
        s["revenue"] = s["qty"] * s["unit_price_kop"]
        s["allocs"] = [dict(a) for a in conn.execute(
            "SELECT * FROM calc_sale_allocation WHERE sale_id = ? ORDER BY id", (s["id"],))]
        s["cogs"] = cost_of(s["allocs"])
        s["expense_items"] = [dict(e) for e in conn.execute(
            "SELECT * FROM expenses WHERE sale_id = ? ORDER BY id", (s["id"],))]
        s["expenses_in_period"] = sum(e["amount_kop"] for e in s["expense_items"]
                                      if period_bounds(date_from, date_to)[0] <= e["op_date"]
                                      <= period_bounds(date_from, date_to)[1])
        s["expenses"] = sum(e["amount_kop"] for e in s["expense_items"])
        s["profit"] = s["revenue"] - s["cogs"] - s["expenses"]
        s["returned_qty"] = conn.execute("SELECT COALESCE(SUM(qty),0) FROM returns WHERE sale_id=?",
                                         (s["id"],)).fetchone()[0]
    return sales


def returns_detail(conn, date_from=None, date_to=None, product_id=None, marketplace_id=None):
    where, params = _filters("r.op_date", date_from, date_to, product_id, marketplace_id)
    rets = [dict(r) for r in conn.execute(
        f"SELECT r.*, s.op_date AS sale_date, s.unit_price_kop, s.product_id, s.marketplace_id, "
        f"p.name AS product_name, m.name AS marketplace_name FROM returns r JOIN sales s ON s.id = r.sale_id "
        f"JOIN products p ON p.id = s.product_id JOIN marketplaces m ON m.id = s.marketplace_id "
        f"WHERE {where} ORDER BY r.op_date, r.id", params)]
    for r in rets:
        r["refund"] = r["qty"] * r["unit_price_kop"]
        r["allocs"] = [dict(a) for a in conn.execute(
            "SELECT * FROM calc_return_allocation WHERE return_id = ? ORDER BY id", (r["id"],))]
        r["cogs_back"] = cost_of(r["allocs"])
    return rets


def expenses_detail(conn, date_from=None, date_to=None, product_id=None, marketplace_id=None):
    where, params = _filters("e.op_date", date_from, date_to, product_id, marketplace_id, prefix="e")
    return [dict(r) for r in conn.execute(
        f"SELECT e.*, p.name AS product_name, m.name AS marketplace_name, s.op_date AS sale_date "
        f"FROM expenses e LEFT JOIN products p ON p.id = e.product_id "
        f"LEFT JOIN marketplaces m ON m.id = e.marketplace_id LEFT JOIN sales s ON s.id = e.sale_id "
        f"WHERE {where} ORDER BY e.op_date, e.id", params)]


def purchases_list(conn, date_from=None, date_to=None, product_id=None):
    where, params = _filters("pu.op_date", date_from, date_to, product_id, None, prefix="pu")
    rows = [dict(r) for r in conn.execute(
        f"SELECT pu.*, p.name AS product_name FROM purchases pu JOIN products p ON p.id = pu.product_id "
        f"WHERE {where} ORDER BY pu.op_date, pu.id", params)]
    # сколько из каждой партии уже продано (по всей истории)
    for r in rows:
        sold = conn.execute("SELECT COALESCE(SUM(qty),0) FROM calc_sale_allocation "
                            "WHERE layer_type='purchase' AND layer_id=?", (r["id"],)).fetchone()[0]
        r["sold"] = sold
        r["left"] = r["qty"] - sold
        r["sum"] = r["qty"] * r["unit_cost_kop"]
    return rows
