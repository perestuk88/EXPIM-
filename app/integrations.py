"""Загрузка данных маркетплейсов (здесь — из файла-имитации ответа API).

Главные правила:
* у каждой операции маркетплейса есть свой ID (operation_id) — по паре (источник, ID)
  запись в базе уникальна, поэтому повторная загрузка не создаёт дублей;
* если операция уже есть, но данные изменились (исправление задним числом) — обновляем
  запись и пересчитываем FIFO и отчёты;
* сырой ответ сохраняем в import_log — его всегда можно разобрать заново.
"""
import json

from db import recalculate, rub_to_kop

EXPENSE_FIELDS = ("commission", "logistics", "ads")


def _product_by_offer(conn, marketplace_id, offer_id):
    row = conn.execute("SELECT product_id FROM product_marketplace_ids WHERE marketplace_id = ? "
                       "AND external_id = ?", (marketplace_id, offer_id)).fetchone()
    if row is None:
        raise ValueError(f"Неизвестный товар площадки: {offer_id}. Добавьте соответствие ID товара.")
    return row["product_id"]


def import_payload(conn, payload):
    """Возвращает словарь: сколько операций добавлено / обновлено / без изменений."""
    source = payload["source"]
    mp = conn.execute("SELECT id FROM marketplaces WHERE code = ?", (source,)).fetchone()
    if mp is None:
        raise ValueError(f"Неизвестная площадка {source}")
    mp_id = mp["id"]
    stats = {"added": 0, "updated": 0, "unchanged": 0}
    with conn:
        for op in payload["operations"]:
            ext = op["operation_id"]
            if op["type"] == "sale":
                product_id = _product_by_offer(conn, mp_id, op["offer_id"])
                values = (op["date"], mp_id, product_id, int(op["qty"]), rub_to_kop(op["price"]))
                row = conn.execute("SELECT id, op_date, marketplace_id, product_id, qty, unit_price_kop "
                                   "FROM sales WHERE source = ? AND external_id = ?", (source, ext)).fetchone()
                changed = False
                if row is None:
                    sale_id = conn.execute(
                        "INSERT INTO sales(op_date, marketplace_id, product_id, qty, unit_price_kop, source, "
                        "external_id) VALUES (?, ?, ?, ?, ?, ?, ?)", values + (source, ext)).lastrowid
                    stats["added"] += 1
                else:
                    sale_id = row["id"]
                    if tuple(row)[1:] != values:
                        conn.execute("UPDATE sales SET op_date=?, marketplace_id=?, product_id=?, qty=?, "
                                     "unit_price_kop=?, updated_at=datetime('now') WHERE id=?", values + (sale_id,))
                        changed = True
                for cat in EXPENSE_FIELDS:
                    if cat not in op:
                        continue
                    amount = rub_to_kop(op[cat])
                    e_ext = f"{ext}-{cat}"
                    e = conn.execute("SELECT id, amount_kop, op_date FROM expenses WHERE source=? AND external_id=?",
                                     (source, e_ext)).fetchone()
                    if e is None:
                        conn.execute("INSERT INTO expenses(op_date, category, amount_kop, marketplace_id, product_id, "
                                     "sale_id, source, external_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                     (op["date"], cat, amount, mp_id, product_id, sale_id, source, e_ext))
                        changed = changed or row is not None
                    elif e["amount_kop"] != amount or e["op_date"] != op["date"]:
                        conn.execute("UPDATE expenses SET amount_kop=?, op_date=? WHERE id=?",
                                     (amount, op["date"], e["id"]))
                        changed = True
                if row is not None:
                    stats["updated" if changed else "unchanged"] += 1
            elif op["type"] == "return":
                sale = conn.execute("SELECT id FROM sales WHERE source=? AND external_id=?",
                                    (source, op["sale_operation_id"])).fetchone()
                if sale is None:
                    raise ValueError(f"Возврат {ext}: продажа {op['sale_operation_id']} не найдена")
                row = conn.execute("SELECT id, op_date, qty FROM returns WHERE source=? AND external_id=?",
                                   (source, ext)).fetchone()
                if row is None:
                    conn.execute("INSERT INTO returns(op_date, sale_id, qty, source, external_id) "
                                 "VALUES (?, ?, ?, ?, ?)", (op["date"], sale["id"], int(op["qty"]), source, ext))
                    stats["added"] += 1
                elif (row["op_date"], row["qty"]) != (op["date"], int(op["qty"])):
                    conn.execute("UPDATE returns SET op_date=?, qty=? WHERE id=?",
                                 (op["date"], int(op["qty"]), row["id"]))
                    stats["updated"] += 1
                else:
                    stats["unchanged"] += 1
            else:
                raise ValueError(f"Неизвестный тип операции: {op['type']}")
        conn.execute("INSERT INTO import_log(source, payload_json, added, updated, unchanged) "
                     "VALUES (?, ?, ?, ?, ?)",
                     (source, json.dumps(payload, ensure_ascii=False), stats["added"], stats["updated"],
                      stats["unchanged"]))
    recalculate(conn)
    return stats


def import_file(conn, path):
    with open(path, encoding="utf-8") as f:
        return import_payload(conn, json.load(f))
