"""Расчёт себестоимости по методу FIFO ("первым пришёл — первым ушёл").

Идея простая: товар лежит на складе партиями (каждое поступление — отдельная партия
со своей ценой закупки). Когда товар продают, списываем штуки из самой старой партии,
когда она кончится — из следующей, и так далее.

Функция run_fifo() ничего не знает про базу данных: на вход списки операций,
на выход — из каких партий списана каждая продажа и что осталось на складе.
Поэтому её легко проверять автотестами.

Порядок обработки: по дате; в один и тот же день сначала поступления,
потом возвраты, потом продажи (товар, пришедший утром, можно продать в тот же день).

Возврат: вернувшиеся штуки забираем из той же продажи в обратном порядке
(последнее списанное возвращается первым) по их исходной цене закупки
и кладём на склад новой партией с датой возврата.
"""
from collections import defaultdict, deque

KIND_ORDER = {"purchase": 0, "return": 1, "sale": 2}


def run_fifo(purchases, sales, returns=(), as_of=None):
    """purchases: [{id, op_date, product_id, qty, unit_cost_kop}]
    sales:     [{id, op_date, product_id, qty}]
    returns:   [{id, op_date, sale_id, qty}]
    as_of:     'ГГГГ-ММ-ДД' — считать только операции не позже этой даты (остаток на дату).
    """
    events = []
    for p in purchases:
        events.append((p["op_date"], KIND_ORDER["purchase"], p["id"], "purchase", p))
    for r in returns:
        events.append((r["op_date"], KIND_ORDER["return"], r["id"], "return", r))
    for s in sales:
        events.append((s["op_date"], KIND_ORDER["sale"], s["id"], "sale", s))
    events.sort(key=lambda e: e[:3])

    sales_by_id = {s["id"]: s for s in sales}
    queues = defaultdict(deque)            # product_id -> очередь партий
    sale_allocs = defaultdict(list)        # sale_id -> [{...}]
    returnable = {}                        # sale_id -> [[alloc, сколько штук ещё можно вернуть]]
    return_allocs = defaultdict(list)      # return_id -> [{...}]
    warnings = []

    for op_date, _, _, kind, op in events:
        if as_of and op_date > as_of:
            break
        if kind == "purchase":
            queues[op["product_id"]].append({
                "layer_type": "purchase", "layer_id": op["id"], "purchase_id": op["id"],
                "date": op_date, "qty": op["qty"], "unit_cost_kop": op["unit_cost_kop"],
            })
        elif kind == "sale":
            need = op["qty"]
            queue = queues[op["product_id"]]
            allocs = sale_allocs[op["id"]]
            while need > 0 and queue:
                layer = queue[0]
                take = min(need, layer["qty"])
                allocs.append({
                    "layer_type": layer["layer_type"], "layer_id": layer["layer_id"],
                    "purchase_id": layer["purchase_id"], "layer_date": layer["date"],
                    "qty": take, "unit_cost_kop": layer["unit_cost_kop"],
                })
                layer["qty"] -= take
                need -= take
                if layer["qty"] == 0:
                    queue.popleft()
            if need > 0:
                allocs.append({"layer_type": "shortage", "layer_id": None, "purchase_id": None,
                               "layer_date": None, "qty": need, "unit_cost_kop": 0})
                warnings.append(
                    f"Продажа #{op['id']} от {op_date}: на складе не хватило {need} шт. "
                    f"Себестоимость этих штук не известна (взята 0 ₽), прибыль завышена. "
                    f"Проверьте, внесены ли все поступления.")
            returnable[op["id"]] = [[a, a["qty"]] for a in allocs]
        elif kind == "return":
            sale = sales_by_id.get(op["sale_id"])
            if sale is None:
                warnings.append(f"Возврат #{op['id']}: продажа #{op['sale_id']} не найдена — возврат не учтён.")
                continue
            if op["sale_id"] not in returnable:
                warnings.append(f"Возврат #{op['id']} от {op_date} раньше продажи #{sale['id']} "
                                f"от {sale['op_date']} — возврат не учтён.")
                continue
            stack = returnable[op["sale_id"]]
            left = sum(x[1] for x in stack)
            if op["qty"] > left:
                warnings.append(f"Возврат #{op['id']}: вернули {op['qty']} шт., а по продаже "
                                f"#{sale['id']} можно вернуть только {left} шт. — возврат не учтён.")
                continue
            need = op["qty"]
            for item in reversed(stack):
                if need == 0:
                    break
                alloc, can = item
                take = min(need, can)
                if take == 0:
                    continue
                item[1] -= take
                need -= take
                return_allocs[op["id"]].append({"purchase_id": alloc["purchase_id"], "qty": take,
                                                "unit_cost_kop": alloc["unit_cost_kop"]})
                queues[sale["product_id"]].append({
                    "layer_type": "return", "layer_id": op["id"], "purchase_id": alloc["purchase_id"],
                    "date": op_date, "qty": take, "unit_cost_kop": alloc["unit_cost_kop"],
                })

    layers = {pid: [dict(l) for l in q if l["qty"] > 0] for pid, q in queues.items()}
    return {
        "sale_allocs": dict(sale_allocs),
        "return_allocs": dict(return_allocs),
        "layers": layers,
        "warnings": warnings,
    }


def cost_of(allocs):
    """Сумма себестоимости по списку списаний (в копейках)."""
    return sum(a["qty"] * a["unit_cost_kop"] for a in allocs)
