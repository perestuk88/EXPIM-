"""Веб-сервер прототипа EXPIM. Только стандартная библиотека Python — ничего ставить не нужно.

Запуск: python app/server.py  (или двойной клик по start.bat / EXPIM.exe в Windows)
"""
import html
import os
import socket
import sys
import threading
import webbrowser
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlencode, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import db  # noqa: E402
import integrations  # noqa: E402
import reports  # noqa: E402
from reports import CATEGORY_NAMES  # noqa: E402

ROOT = db.ROOT
STATIC = os.path.join(ROOT, "static")
MOCK_FILE = os.path.join(ROOT, "data", "mock_api", "ozon_update.json")
DB_PATH = os.environ.get("EXPIM_DB", db.DEFAULT_DB)
LOCK = threading.Lock()   # SQLite + один пользователь: обрабатываем запросы по очереди
CONN = None

e = html.escape


# ---------------- форматирование ----------------

def money(kop):
    if kop is None:
        return "—"
    sign = "−" if kop < 0 else ""
    kop = abs(int(kop))
    rub, k = divmod(kop, 100)
    s = f"{rub:,}".replace(",", "\u00a0")
    if k:
        s += f",{k:02d}"
    return f"{sign}{s}\u00a0₽"


def pct(v):
    return "—" if v is None else f"{v:.1f}".replace(".", ",") + "\u00a0%"


def dmy(iso):
    if not iso:
        return "—"
    try:
        return datetime.strptime(iso, "%Y-%m-%d").strftime("%d.%m.%Y")
    except ValueError:
        return iso


def parse_date(value):
    value = (value or "").strip()
    if not value:
        return None
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(value, fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    raise ValueError(f"Не понял дату «{value}». Формат: ДД.ММ.ГГГГ")


# ---------------- шаблон страницы ----------------

NAV = [("/", "Сводка"), ("/sales", "Продажи"), ("/purchases", "Поступления"), ("/stock", "Остатки"),
       ("/add", "Добавить операцию"), ("/how", "Как считается")]


def qs(period, **extra):
    data = {k: v for k, v in {"from": period.get("from"), "to": period.get("to")}.items() if v}
    data.update({k: v for k, v in extra.items() if v not in (None, "")})
    return ("?" + urlencode(data)) if data else ""


def period_form(path, period):
    month_from, month_to = "2026-12-01", "2026-12-31"
    links = [
        ("Всё время", path),
        ("Декабрь 2026", path + qs({"from": month_from, "to": month_to})),
        ("1–5 декабря", path + qs({"from": "2026-12-01", "to": "2026-12-05"})),
    ]
    quick = " ".join(f'<a class="chip" href="{e(h)}">{t}</a>' for t, h in links)
    return f"""
<form class="period" method="get" action="{e(path)}">
  <span class="label">Период:</span>
  с <input type="date" name="from" value="{e(period.get('from') or '')}">
  по <input type="date" name="to" value="{e(period.get('to') or '')}">
  <button type="submit">Показать</button>
  {quick}
</form>"""


def page(title, body, path="/", period=None, message=None, error=None):
    period = period or {}
    nav = "".join(
        f'<a class="{"active" if path == href else ""}" href="{href}{qs(period) if href not in ("/add", "/how") else ""}">{name}</a>'
        for href, name in NAV)
    period_txt = "всё время"
    if period.get("from") or period.get("to"):
        period_txt = f"{dmy(period.get('from')) if period.get('from') else 'начала'} — " \
                     f"{dmy(period.get('to')) if period.get('to') else 'сегодня'}"
    flash = ""
    if message:
        flash += f'<div class="flash ok">{e(message)}</div>'
    if error:
        flash += f'<div class="flash err">{e(error)}</div>'
    show_period = path in ("/", "/sales", "/purchases", "/stock", "/detail")
    return f"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)} — EXPIM</title>
<link rel="stylesheet" href="/static/style.css">
</head><body>
<header><div class="wrap"><div class="logo">EXPIM <span>управленческая аналитика</span></div>
<nav>{nav}</nav></div></header>
<main class="wrap">
{flash}
{period_form(path, period) if show_period else ''}
<h1>{e(title)}{f' <small>за {e(period_txt)}</small>' if show_period else ''}</h1>
{body}
</main>
<footer class="wrap">Прототип для тестового задания. Данные хранятся локально в data/expim.db.</footer>
</body></html>"""


def table(headers, rows, cls="", foot=None):
    th = "".join(f"<th>{h}</th>" for h in headers)
    tr = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    tf = ("<tfoot><tr>" + "".join(f"<td>{c}</td>" for c in foot) + "</tr></tfoot>") if foot else ""
    if not rows:
        tr = f'<tr><td colspan="{len(headers)}" class="muted">Нет данных за этот период</td></tr>'
    return f'<table class="{cls}"><thead><tr>{th}</tr></thead><tbody>{tr}</tbody>{tf}</table>'


def bar(value, max_value, cls="pos"):
    if not max_value or value is None:
        return ""
    w = max(0, min(100, abs(value) * 100 / max_value))
    cls = "neg" if value < 0 else cls
    return f'<div class="bar"><div class="{cls}" style="width:{w:.0f}%"></div></div>'


def alloc_text(a):
    if a["layer_type"] == "shortage":
        return f'<span class="err-text">{a["qty"]} шт. — не хватило товара на складе (0 ₽)</span>'
    if a["layer_type"] == "return":
        src = f'вернувшийся товар (возврат #{a["layer_id"]} от {dmy(a["layer_date"])}, закупка #{a["purchase_id"]})'
    else:
        src = f'партия от {dmy(a["layer_date"])} (поступление #{a["layer_id"]})'
    return f'{a["qty"]} шт. × {money(a["unit_cost_kop"])} = <b>{money(a["qty"] * a["unit_cost_kop"])}</b> — {src}'


# ---------------- страницы ----------------

def dashboard(period):
    s = reports.summary(CONN, period.get("from"), period.get("to"))
    t, st = s["total"], s["stock"]
    d = lambda m, **kw: "/detail" + qs(period, m=m, **kw)  # noqa: E731
    cards = [
        ("Выручка", money(t["revenue"]), "revenue", f'продано {t["qty_net"]} шт.'),
        ("Себестоимость (FIFO)", money(t["cogs"]), "cogs", "по ценам закупки партий"),
        ("Расходы площадок", money(t["expenses"]), "expenses", f'{pct(t["expense_share"])} от выручки'),
        ("Прибыль", money(t["profit"]), "profit", "выручка − себестоимость − расходы"),
        ("Маржинальность", pct(t["margin"]), "margin", "прибыль / выручка"),
        ("Деньги в остатках", money(st["value"]), "stock",
         f'{st["qty"]} шт. на {dmy(period.get("to")) if period.get("to") else "сегодня"}'),
    ]
    cards_html = "".join(
        f'<a class="card {"accent" if key == "profit" else ""}" href="{e(d(key))}"><div class="t">{title}</div>'
        f'<div class="v">{val}</div><div class="h">{hint}</div><div class="more">из чего сложилось →</div></a>'
        for title, val, key, hint in cards)

    # короткий вывод «для собственника»
    lines = []
    if t["revenue"]:
        lines.append(f'Заработали <b>{money(t["profit"])}</b> прибыли с выручки {money(t["revenue"])} '
                     f'(маржинальность {pct(t["margin"])}).')
        prods = [p for p in s["by_product"] if p["id"] is not None]
        if prods:
            best = prods[0]
            lines.append(f'Самый прибыльный товар — <b>{e(best["name"])}</b>: {money(best["profit"])} '
                         f'(маржа {pct(best["margin"])}).')
            worst = prods[-1]
            if worst is not best:
                lines.append(f'Меньше всего приносит — {e(worst["name"])}: {money(worst["profit"])}.')
        mps = [m for m in s["by_marketplace"] if m["id"] is not None and m["revenue"]]
        if mps:
            big = max(mps, key=lambda m: m["expenses"])
            cats = sorted(((big[c], n) for c, n in (("commission", "комиссия"), ("logistics", "логистика"),
                                                       ("ads", "реклама"), ("other", "прочее"))), reverse=True)
            lines.append(f'Больше всего расходов в рублях — <b>{e(big["name"])}</b>: {money(big["expenses"])}, '
                         f'из них больше всего — {cats[0][1]} ({money(cats[0][0])}).')
            hi = max(mps, key=lambda m: m["expense_share"] or 0)
            lines.append(f'Самая высокая доля расходов — <b>{e(hi["name"])}</b>: {pct(hi["expense_share"])} '
                         f'от выручки ({money(hi["expenses"])}).')
    else:
        lines.append("За выбранный период продаж нет.")
    lines.append(f'В товарных остатках лежит <b>{money(st["value"])}</b> ({st["qty"]} шт.).')
    insight = "<ul class='insight'>" + "".join(f"<li>{l}</li>" for l in lines) + "</ul>"

    warn = ""
    if s["warnings"]:
        warn = '<div class="flash err"><b>Внимание, расчёт может быть неточным:</b><ul>' + \
               "".join(f"<li>{e(w)}</li>" for w in s["warnings"]) + "</ul></div>"

    maxp = max([abs(p["profit"]) for p in s["by_product"]] or [0])
    prod_rows = [[
        f'<a href="{e(d("profit", product=p["id"]))}">{e(p["name"])}</a>', p["qty_net"], money(p["revenue"]),
        money(p["cogs"]), money(p["expenses"]), f'<b>{money(p["profit"])}</b>{bar(p["profit"], maxp)}',
        pct(p["margin"])] for p in s["by_product"]]
    maxr = max([m["revenue"] for m in s["by_marketplace"]] or [0])
    mp_rows = [[
        f'<a href="{e(d("profit", mp=m["id"]))}">{e(m["name"])}</a>', m["qty_net"],
        f'{money(m["revenue"])}{bar(m["revenue"], maxr, "blue")}', money(m["cogs"]), money(m["expenses"]),
        f'<b>{money(m["profit"])}</b>', pct(m["margin"])] for m in s["by_marketplace"]]
    tot = ["Итого", t["qty_net"], money(t["revenue"]), money(t["cogs"]), money(t["expenses"]),
           f'<b>{money(t["profit"])}</b>', pct(t["margin"])]

    # структура расходов: площадка × вид
    maxe = max([m["expenses"] for m in s["by_marketplace"]] or [0])
    exp_rows = [[
        f'<a href="{e(d("expenses", mp=m["id"]))}">{e(m["name"])}</a>', money(m["commission"]), money(m["logistics"]),
        money(m["ads"]), money(m["other"]), f'<b>{money(m["expenses"])}</b>{bar(m["expenses"], maxe, "warn")}',
        pct(m["expense_share"])] for m in s["by_marketplace"]]
    exp_foot = ["Итого", money(t["commission"]), money(t["logistics"]), money(t["ads"]), money(t["other"]),
                f'<b>{money(t["expenses"])}</b>', pct(t["expense_share"])]

    stock_rows = [[e(i["product_name"]), i["qty"], money(i["value"]),
                   ", ".join(f'{l["qty"]} шт. по {money(l["unit_cost_kop"])}' for l in i["layers"]) or "—"]
                  for i in st["items"]]
    body = f"""
{warn}
<div class="cards">{cards_html}</div>
<section class="box"><h2>Коротко</h2>{insight}</section>
<div class="grid2">
<section class="box"><h2>Какие товары приносят прибыль</h2>
{table(["Товар", "Шт.", "Выручка", "Себестоимость", "Расходы", "Прибыль", "Маржа"], prod_rows, foot=tot)}
</section>
<section class="box"><h2>По площадкам</h2>
{table(["Площадка", "Шт.", "Выручка", "Себестоимость", "Расходы", "Прибыль", "Маржа"], mp_rows, foot=tot)}
</section>
</div>
<div class="grid2">
<section class="box"><h2>Где самые высокие расходы</h2>
{table(["Площадка", "Комиссия", "Логистика", "Реклама", "Прочее", "Всего", "% от выручки"], exp_rows, foot=exp_foot)}
</section>
<section class="box"><h2>Сколько денег в остатках</h2>
{table(["Товар", "Шт.", "Стоимость", "Партии (FIFO)"], stock_rows, foot=["Итого", st["qty"], money(st["value"]), ""])}
<p class="muted">Остаток считается на конец последнего дня периода по ценам закупки оставшихся партий.</p>
</section>
</div>
<p class="muted">Цифры сводки и таблиц считает SQL-запрос <code>sql/report_by_product_marketplace.sql</code>.
Нажмите на любую карточку или название, чтобы увидеть операции, из которых сложился показатель.</p>
"""
    return page("Сводка", body, "/", period)


def detail(period, q):
    m = q.get("m", "profit")
    pid, mid = q.get("product") or None, q.get("mp") or None
    df, dt = period.get("from"), period.get("to")
    names = {r["id"]: r["name"] for r in CONN.execute("SELECT id, name FROM products")}
    mps = {r["id"]: r["name"] for r in CONN.execute("SELECT id, name FROM marketplaces")}
    scope = []
    if pid:
        scope.append(f'товар «{e(names.get(int(pid), "?"))}»')
    if mid:
        scope.append(f'площадка {e(mps.get(int(mid), "?"))}')
    scope_html = (f'<p>Отбор: {", ".join(scope)}. <a href="/detail{qs(period, m=m)}">Показать всё</a></p>'
                  if scope else "")
    tabs = "".join(
        f'<a class="chip {"on" if key == m else ""}" href="/detail{e(qs(period, m=key, product=pid, mp=mid))}">{t}</a>'
        for key, t in [("revenue", "Выручка"), ("cogs", "Себестоимость"), ("expenses", "Расходы"),
                       ("profit", "Прибыль"), ("margin", "Маржинальность"), ("stock", "Остатки")])
    sales = reports.sales_detail(CONN, df, dt, pid, mid)
    rets = reports.returns_detail(CONN, df, dt, pid, mid)
    exps = reports.expenses_detail(CONN, df, dt, pid, mid)
    revenue = sum(s["revenue"] for s in sales) - sum(r["refund"] for r in rets)
    cogs = sum(s["cogs"] for s in sales) - sum(r["cogs_back"] for r in rets)
    expenses = sum(x["amount_kop"] for x in exps)
    profit = revenue - cogs - expenses
    title_map = {"revenue": "Из чего сложилась выручка", "cogs": "Из чего сложилась себестоимость (FIFO)",
                 "expenses": "Из чего сложились расходы", "profit": "Из чего сложилась прибыль",
                 "margin": "Как посчитана маржинальность", "stock": "Из чего сложились остатки"}
    parts = [f'<div class="chips">{tabs}</div>', scope_html]

    if m == "revenue":
        rows = [[dmy(s["op_date"]), f'#{s["id"]}', e(s["marketplace_name"]), e(s["product_name"]), s["qty"],
                 money(s["unit_price_kop"]), f'<b>{money(s["revenue"])}</b>'] for s in sales]
        rows += [[dmy(r["op_date"]), f'возврат #{r["id"]} к продаже #{r["sale_id"]}', e(r["marketplace_name"]),
                  e(r["product_name"]), -r["qty"], money(r["unit_price_kop"]), f'<b>{money(-r["refund"])}</b>'] for r in rets]
        parts.append(f'<p class="formula">Выручка = Σ (количество × цена продажи) − возвраты = <b>{money(revenue)}</b></p>')
        parts.append(table(["Дата", "Операция", "Площадка", "Товар", "Шт.", "Цена", "Сумма"], rows,
                           foot=["Итого", "", "", "", "", "", f"<b>{money(revenue)}</b>"]))
    elif m == "cogs":
        rows = []
        for s in sales:
            lines = "<br>".join(alloc_text(a) for a in s["allocs"])
            rows.append([dmy(s["op_date"]), f'продажа #{s["id"]}', e(s["marketplace_name"]), e(s["product_name"]),
                         s["qty"], lines, f'<b>{money(s["cogs"])}</b>'])
        for r in rets:
            lines = "<br>".join(f'{a["qty"]} шт. × {money(a["unit_cost_kop"])} вернулись на склад (закупка #{a["purchase_id"]})'
                                for a in r["allocs"])
            rows.append([dmy(r["op_date"]), f'возврат #{r["id"]}', e(r["marketplace_name"]), e(r["product_name"]),
                         -r["qty"], lines, f'<b>{money(-r["cogs_back"])}</b>'])
        parts.append('<p class="formula">Себестоимость продажи = сумма по партиям, из которых списан товар. '
                     f'Списываем из самой старой партии (FIFO). Итого <b>{money(cogs)}</b></p>')
        parts.append(table(["Дата", "Операция", "Площадка", "Товар", "Шт.", "Списанные партии", "Себестоимость"], rows,
                           foot=["Итого", "", "", "", "", "", f"<b>{money(cogs)}</b>"]))
    elif m == "expenses":
        rows = [[dmy(x["op_date"]), CATEGORY_NAMES.get(x["category"], x["category"]), e(x["marketplace_name"] or "—"),
                 e(x["product_name"] or "—"), f'продажа #{x["sale_id"]}' if x["sale_id"] else "—",
                 f'<b>{money(x["amount_kop"])}</b>'] for x in exps]
        parts.append(f'<p class="formula">Расходы = все расходы с датой в периоде = <b>{money(expenses)}</b></p>')
        parts.append(table(["Дата", "Вид", "Площадка", "Товар", "К операции", "Сумма"], rows,
                           foot=["Итого", "", "", "", "", f"<b>{money(expenses)}</b>"]))
    elif m in ("profit", "margin"):
        sale_ids = {s["id"] for s in sales}
        rows = []
        for s in sales:
            ex = sum(x["amount_kop"] for x in exps if x["sale_id"] == s["id"])
            rows.append([dmy(s["op_date"]), f'продажа #{s["id"]}', e(s["marketplace_name"]), e(s["product_name"]),
                         money(s["revenue"]), money(s["cogs"]), money(ex), f'<b>{money(s["revenue"] - s["cogs"] - ex)}</b>',
                         pct(reports.margin(s["revenue"] - s["cogs"] - ex, s["revenue"]))])
        for r in rets:
            rows.append([dmy(r["op_date"]), f'возврат #{r["id"]}', e(r["marketplace_name"]), e(r["product_name"]),
                         money(-r["refund"]), money(-r["cogs_back"]), money(0),
                         f'<b>{money(-r["refund"] + r["cogs_back"])}</b>', ""])
        for x in exps:
            if x["sale_id"] not in sale_ids:
                rows.append([dmy(x["op_date"]), "расход: " + CATEGORY_NAMES.get(x["category"], x["category"]),
                             e(x["marketplace_name"] or "—"), e(x["product_name"] or "—"), "", "",
                             money(x["amount_kop"]), f'<b>{money(-x["amount_kop"])}</b>', ""])
        mg = reports.margin(profit, revenue)
        parts.append(f'<p class="formula">Прибыль = выручка {money(revenue)} − себестоимость {money(cogs)} − расходы '
                     f'{money(expenses)} = <b>{money(profit)}</b><br>Маржинальность = прибыль / выручка = '
                     f'{money(profit)} / {money(revenue)} = <b>{pct(mg)}</b></p>')
        parts.append(table(["Дата", "Операция", "Площадка", "Товар", "Выручка", "Себестоимость", "Расходы", "Прибыль",
                            "Маржа"], rows,
                           foot=["Итого", "", "", "", money(revenue), money(cogs), money(expenses),
                                 f"<b>{money(profit)}</b>", pct(mg)]))
    elif m == "stock":
        st = reports.stock(CONN, dt)
        rows = []
        for i in st["items"]:
            if pid and i["product_id"] != int(pid):
                continue
            for l in i["layers"]:
                what = (f'поступление #{l["layer_id"]}' if l["layer_type"] == "purchase"
                        else f'возврат #{l["layer_id"]} (закупка #{l["purchase_id"]})')
                rows.append([e(i["product_name"]), dmy(l["date"]), what, l["qty"], money(l["unit_cost_kop"]),
                             f'<b>{money(l["qty"] * l["unit_cost_kop"])}</b>'])
        value = sum(i["value"] for i in st["items"] if not pid or i["product_id"] == int(pid))
        parts.append(f'<p class="formula">Остаток на конец {dmy(dt) if dt else "сегодняшнего дня"} = '
                     f'нераспроданные штуки каждой партии × цена закупки партии = <b>{money(value)}</b></p>')
        parts.append(table(["Товар", "Дата партии", "Откуда", "Осталось шт.", "Цена закупки", "Стоимость"], rows,
                           foot=["Итого", "", "", sum(i["qty"] for i in st["items"] if not pid or i["product_id"] == int(pid)),
                                 "", f"<b>{money(value)}</b>"]))
    return page(title_map.get(m, "Детализация"), "".join(parts), "/detail", period)


def sales_page(period):
    sales = reports.sales_detail(CONN, period.get("from"), period.get("to"))
    rows = [[dmy(s["op_date"]), f'#{s["id"]}', e(s["marketplace_name"]), e(s["product_name"]), s["qty"],
             money(s["unit_price_kop"]), money(s["revenue"]),
             "<br>".join(alloc_text(a) for a in s["allocs"]), money(s["expenses"]),
             f'<b>{money(s["profit"])}</b>', (f'{s["returned_qty"]} шт.' if s["returned_qty"] else ""),
             f'<span class="src">{e(s["source"])}{(" · " + e(s["external_id"])) if s["external_id"] else ""}</span>',
             del_button("sale", s["id"])] for s in sales]
    rets = reports.returns_detail(CONN, period.get("from"), period.get("to"))
    ret_rows = [[dmy(r["op_date"]), f'#{r["id"]}', f'#{r["sale_id"]} от {dmy(r["sale_date"])}', e(r["marketplace_name"]),
                 e(r["product_name"]), r["qty"], money(-r["refund"]), money(r["cogs_back"]),
                 del_button("return", r["id"])] for r in rets]
    body = table(["Дата", "№", "Площадка", "Товар", "Шт.", "Цена", "Выручка", "Себестоимость по партиям FIFO",
                  "Расходы", "Прибыль", "Возвращено", "Источник", ""], rows, cls="small")
    body += "<h2>Возвраты</h2>" + table(["Дата", "№", "Продажа", "Площадка", "Товар", "Шт.", "Минус выручка",
                                          "Себестоимость вернулась на склад", ""], ret_rows, cls="small")
    body += '<p><a class="btn" href="/add">+ Добавить продажу или возврат</a></p>'
    return page("Продажи", body, "/sales", period)


def del_button(kind, op_id):
    return (f'<form method="post" action="/delete" class="inline" onsubmit="return confirm(\'Удалить операцию?\')">'
            f'<input type="hidden" name="kind" value="{kind}"><input type="hidden" name="id" value="{op_id}">'
            f'<button class="link" title="Удалить">✕</button></form>')


def purchases_page(period):
    rows = [[dmy(p["op_date"]), f'#{p["id"]}', e(p["product_name"]), p["qty"], money(p["unit_cost_kop"]),
             money(p["sum"]), p["sold"], p["left"], e(p["supplier"] or ""), del_button("purchase", p["id"])]
            for p in reports.purchases_list(CONN, period.get("from"), period.get("to"))]
    body = table(["Дата", "№", "Товар", "Шт.", "Цена закупки", "Сумма", "Уже продано", "Осталось", "Поставщик", ""],
                 rows)
    body += ('<p class="muted">«Уже продано» и «Осталось» — по всей истории на сегодня (сколько штук этой партии '
             'списано на продажи по FIFO).</p><p><a class="btn" href="/add">+ Добавить поступление</a></p>')
    return page("Поступления", body, "/purchases", period)


def stock_page(period):
    st = reports.stock(CONN, period.get("to"))
    rows = []
    for i in st["items"]:
        layers = "<br>".join(f'{l["qty"]} шт. × {money(l["unit_cost_kop"])} — '
                             f'{"партия" if l["layer_type"] == "purchase" else "возврат"} от {dmy(l["date"])}'
                             for l in i["layers"]) or "—"
        rows.append([e(i["product_name"]), i["qty"], f'<b>{money(i["value"])}</b>', layers])
    body = table(["Товар", "Шт.", "Стоимость", "Какие партии лежат на складе"], rows,
                 foot=["Итого", st["qty"], f'<b>{money(st["value"])}</b>', ""])
    body += ('<p class="muted">Остаток на конец дня «по» из фильтра периода (если не задан — на сегодня). '
             'Дата «с» на остаток не влияет: остаток — это всё, что пришло и не продано к этому дню.</p>')
    return page("Остатки", body, "/stock", period)


def options(rows, selected=None):
    return "".join(f'<option value="{r["id"]}" {"selected" if str(r["id"]) == str(selected) else ""}>{e(r["name"])}</option>'
                   for r in rows)


def add_page(message=None, error=None):
    products = CONN.execute("SELECT id, name FROM products ORDER BY name").fetchall()
    mps = CONN.execute("SELECT id, name FROM marketplaces ORDER BY id").fetchall()
    sales = CONN.execute("SELECT s.id, s.op_date, s.qty, p.name AS pn, m.name AS mn FROM sales s "
                         "JOIN products p ON p.id=s.product_id JOIN marketplaces m ON m.id=s.marketplace_id "
                         "ORDER BY s.op_date, s.id").fetchall()
    sale_opts = "".join(f'<option value="{s["id"]}">#{s["id"]} · {dmy(s["op_date"])} · {e(s["mn"])} · {e(s["pn"])} · {s["qty"]} шт.</option>'
                        for s in sales)
    today = date.today().strftime("%Y-%m-%d")
    body = f"""
<p>После сохранения себестоимость FIFO, прибыль и остатки пересчитываются автоматически.
Можно вносить операции «задним числом» — например, поступление от 02.12 изменит себестоимость продаж 05.12.</p>
<div class="grid3">
<form class="box form" method="post" action="/add/purchase">
  <h2>Поступление</h2>
  <label>Дата <input type="date" name="date" value="{today}" required></label>
  <label>Товар <select name="product_id"><option value="">— выберите —</option>{options(products)}</select></label>
  <label>или новый товар <input name="new_product" placeholder="Название нового товара"></label>
  <label>Количество, шт. <input type="number" name="qty" min="1" step="1" required></label>
  <label>Цена закупки за 1 шт., ₽ <input name="price" inputmode="decimal" required placeholder="1000"></label>
  <label>Поставщик (необязательно) <input name="supplier"></label>
  <button type="submit">Сохранить поступление</button>
</form>
<form class="box form" method="post" action="/add/sale">
  <h2>Продажа</h2>
  <label>Дата <input type="date" name="date" value="{today}" required></label>
  <label>Площадка <select name="marketplace_id">{options(mps)}</select></label>
  <label>Товар <select name="product_id" required>{options(products)}</select></label>
  <label>Количество, шт. <input type="number" name="qty" min="1" step="1" required></label>
  <label>Цена продажи за 1 шт., ₽ <input name="price" inputmode="decimal" required placeholder="1500"></label>
  <fieldset><legend>Расходы по этой продаже, ₽</legend>
  <label>Комиссия <input name="commission" inputmode="decimal" placeholder="0"></label>
  <label>Логистика <input name="logistics" inputmode="decimal" placeholder="0"></label>
  <label>Реклама <input name="ads" inputmode="decimal" placeholder="0"></label></fieldset>
  <button type="submit">Сохранить продажу</button>
</form>
<div>
<form class="box form" method="post" action="/add/return">
  <h2>Возврат покупателя</h2>
  <label>Дата <input type="date" name="date" value="{today}" required></label>
  <label>Продажа <select name="sale_id" required>{sale_opts}</select></label>
  <label>Количество, шт. <input type="number" name="qty" min="1" step="1" required></label>
  <button type="submit">Сохранить возврат</button>
</form>
<div class="box">
  <h2>Данные и интеграции</h2>
  <form method="post" action="/import/mock"><button type="submit">Загрузить имитацию ответа API Ozon</button></form>
  <p class="muted">Файл <code>data/mock_api/ozon_update.json</code>: повтор уже загруженной продажи (дубля не будет),
  исправление логистики задним числом (120 → 130 ₽) и возврат 1 шт. Повторное нажатие ничего не задвоит.</p>
  <form method="post" action="/reset" onsubmit="return confirm('Удалить все изменения и вернуть тестовые данные?')">
  <button type="submit" class="danger">Сбросить к тестовым данным</button></form>
</div>
</div>
</div>"""
    return page("Добавить операцию", body, "/add", message=message, error=error)


def how_page():
    body = """
<section class="box text">
<h2>Как считаются показатели</h2>
<ul>
<li><b>Выручка</b> = количество × цена продажи по всем продажам с датой в периоде, минус возвраты с датой в периоде.</li>
<li><b>Себестоимость (FIFO)</b> — товар лежит на складе партиями, каждая со своей ценой закупки. Продажа списывает штуки
из самой старой партии, потом из следующей. Пример: продажа 05.12 двух штук Товара А = 1 шт. из партии 01.12 по 800 ₽
+ 1 шт. из партии 03.12 по 1 000 ₽ = 1 800 ₽.</li>
<li><b>Расходы</b> — комиссия, логистика, реклама с датой в периоде (по тестовым данным они привязаны к продажам).</li>
<li><b>Прибыль</b> = выручка − себестоимость − расходы. Налоги и общехозяйственные расходы не учитываются (так в задании).</li>
<li><b>Маржинальность</b> = прибыль / выручка × 100 %.</li>
<li><b>Остатки</b> — на конец последнего дня периода: сколько штук каждой партии ещё не продано × цена закупки этой партии.</li>
</ul>
<h2>Как работает фильтр периода</h2>
<p>Выручка, себестоимость, расходы и прибыль — только по операциям с датой внутри периода. Себестоимость продажи при этом
всегда считается по всей истории партий (товар, купленный в ноябре, может быть продан в декабре). Остаток — на конец дня «по».</p>
<h2>Операции задним числом и возвраты</h2>
<p>После любого изменения FIFO пересчитывается заново по всей истории в порядке дат (в один день: сначала поступления,
потом возвраты, потом продажи). Поэтому новое поступление или продажа с ранней датой сразу правильно меняет себестоимость
всех следующих продаж. Возврат возвращает на склад те же штуки по их исходной цене закупки (последние списанные — первыми),
и они встают в очередь FIFO новой партией с датой возврата.</p>
<p>Если продали больше, чем было на складе, система не прячет ошибку: показывает предупреждение на сводке.</p>
</section>"""
    return page("Как считается", body, "/how")


# ---------------- HTTP ----------------

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # тихий лог
        pass

    def send_html(self, text, status=200):
        data = text.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to):
        self.send_response(303)
        self.send_header("Location", to)
        self.end_headers()

    def do_GET(self):
        url = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(url.query).items()}
        try:
            period = {"from": parse_date(q.get("from")), "to": parse_date(q.get("to"))}
        except ValueError as ex:
            period, q["error"] = {}, str(ex)
        if url.path == "/__expim__":
            # метка «здесь работает EXPIM» — для проверки повторного запуска
            data = b"EXPIM"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        if url.path.startswith("/static/"):
            name = os.path.basename(url.path)
            path = os.path.join(STATIC, name)
            if not os.path.isfile(path):
                return self.send_html("Не найдено", 404)
            with open(path, "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/css; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            return self.wfile.write(data)
        with LOCK:
            try:
                if url.path == "/":
                    out = dashboard(period)
                elif url.path == "/detail":
                    out = detail(period, q)
                elif url.path == "/sales":
                    out = sales_page(period)
                elif url.path == "/purchases":
                    out = purchases_page(period)
                elif url.path == "/stock":
                    out = stock_page(period)
                elif url.path == "/add":
                    out = add_page(q.get("msg"), q.get("error"))
                elif url.path == "/how":
                    out = how_page()
                else:
                    return self.send_html(page("Страница не найдена", "<p><a href='/'>На сводку</a></p>"), 404)
            except Exception as ex:  # показываем понятную ошибку вместо пустой страницы
                return self.send_html(page("Ошибка", f"<pre>{e(repr(ex))}</pre>"), 500)
        self.send_html(out)

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        form = {k: v[0].strip() for k, v in parse_qs(self.rfile.read(length).decode("utf-8")).items()}
        path = urlparse(self.path).path
        with LOCK:
            try:
                msg = handle_post(path, form)
            except (ValueError, KeyError) as ex:
                return self.redirect("/add?" + urlencode({"error": f"Не сохранено: {ex}"}))
        self.redirect(("/sales" if path == "/delete" else "/add") + "?" + urlencode({"msg": msg}))


def positive_int(value, what):
    try:
        n = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"{what}: нужно целое число")
    if n <= 0:
        raise ValueError(f"{what}: должно быть больше нуля")
    return n


def money_field(value, what, required=True):
    if not value:
        if required:
            raise ValueError(f"{what}: не заполнено")
        return 0
    try:
        kop = db.rub_to_kop(value)
    except ValueError:
        raise ValueError(f"{what}: не понял сумму «{value}»")
    if kop < 0:
        raise ValueError(f"{what}: не может быть отрицательной")
    return kop


def handle_post(path, f):
    if path == "/add/purchase":
        d = parse_date(f.get("date"))
        if not d:
            raise ValueError("укажите дату")
        if f.get("new_product"):
            pid = db.add_product(CONN, f["new_product"])
        elif f.get("product_id"):
            pid = int(f["product_id"])
        else:
            raise ValueError("выберите товар или впишите новый")
        qty = positive_int(f.get("qty"), "Количество")
        price = money_field(f.get("price"), "Цена закупки")
        new_id = db.add_purchase(CONN, d, pid, qty, price, f.get("supplier") or None)
        return f"Поступление #{new_id} сохранено, показатели пересчитаны."
    if path == "/add/sale":
        d = parse_date(f.get("date"))
        if not d:
            raise ValueError("укажите дату")
        qty = positive_int(f.get("qty"), "Количество")
        price = money_field(f.get("price"), "Цена продажи")
        exp = {c: money_field(f.get(c), CATEGORY_NAMES[c], required=False) for c in ("commission", "logistics", "ads")}
        new_id = db.add_sale(CONN, d, int(f["marketplace_id"]), int(f["product_id"]), qty, price, exp)
        warn = CONN.execute("SELECT COUNT(*) FROM calc_warnings").fetchone()[0]
        extra = " Внимание: есть предупреждения на сводке (не хватает товара)." if warn else ""
        return f"Продажа #{new_id} сохранена, показатели пересчитаны.{extra}"
    if path == "/add/return":
        d = parse_date(f.get("date"))
        if not d:
            raise ValueError("укажите дату")
        qty = positive_int(f.get("qty"), "Количество")
        sale = CONN.execute("SELECT op_date, qty FROM sales WHERE id=?", (int(f["sale_id"]),)).fetchone()
        if sale is None:
            raise ValueError("продажа не найдена")
        if d < sale["op_date"]:
            raise ValueError("дата возврата раньше даты продажи")
        already = CONN.execute("SELECT COALESCE(SUM(qty),0) FROM returns WHERE sale_id=?", (int(f["sale_id"]),)).fetchone()[0]
        if qty > sale["qty"] - already:
            raise ValueError(f"по этой продаже можно вернуть не больше {sale['qty'] - already} шт.")
        new_id = db.add_return(CONN, d, int(f["sale_id"]), qty)
        return f"Возврат #{new_id} сохранён, показатели пересчитаны."
    if path == "/import/mock":
        st = integrations.import_file(CONN, MOCK_FILE)
        return (f"Имитация API Ozon загружена: добавлено {st['added']}, обновлено {st['updated']}, "
                f"без изменений {st['unchanged']}.")
    if path == "/reset":
        db.load_seed(CONN)
        return "Данные сброшены к тестовым из задания."
    if path == "/delete":
        db.delete_operation(CONN, f["kind"], int(f["id"]))
        return "Операция удалена, показатели пересчитаны."
    raise ValueError("неизвестное действие")


def setup_console():
    """Русский текст в консоли Windows не должен ронять программу из-за кодировки."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass


def pause_if_frozen():
    """В exe окно не должно закрыться мгновенно, чтобы человек успел прочитать сообщение."""
    if getattr(sys, "frozen", False) and not os.environ.get("EXPIM_NO_PAUSE"):
        try:
            input("Нажмите Enter, чтобы закрыть окно...")
        except Exception:
            pass


def port_busy(port):
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", port)) == 0


def is_expim(port):
    """Отвечает ли на этом порту уже запущенный EXPIM."""
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/__expim__", timeout=1.5) as r:
            return r.read(20) == b"EXPIM"
    except Exception:
        return False


def open_browser(url):
    if not os.environ.get("EXPIM_NO_BROWSER"):
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()


def free_port(start=8000):
    for port in range(start, start + 20):
        if not port_busy(port):
            return port
    raise RuntimeError("Не нашёл свободный порт")


def main():
    global CONN
    setup_console()
    fixed_port = os.environ.get("EXPIM_PORT")
    start = int(fixed_port) if fixed_port else 8000
    # Повторный клик: если EXPIM уже запущен — просто открываем его в браузере
    if not fixed_port:
        for p in range(start, start + 20):
            if port_busy(p) and is_expim(p):
                url = f"http://127.0.0.1:{p}/"
                print("EXPIM уже запущен (в другом окне). Открываю его в браузере:", url)
                if not os.environ.get("EXPIM_NO_BROWSER"):
                    webbrowser.open(url)
                pause_if_frozen()
                return 0
    try:
        CONN = db.connect(DB_PATH)
        port = start if fixed_port else free_port(start)
        url = f"http://127.0.0.1:{port}/"
        server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    except Exception as ex:
        print("Не удалось запустить EXPIM:", repr(ex))
        print("База данных должна лежать в папке:", os.path.dirname(DB_PATH))
        pause_if_frozen()
        return 1
    print("=" * 60)
    print(" EXPIM запущен. Откройте в браузере:", url)
    print(" База данных:", DB_PATH)
    print(" Чтобы остановить — закройте это окно (или Ctrl+C).")
    print("=" * 60)
    open_browser(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("Остановлено.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
