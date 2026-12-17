"""Автотесты ключевой бизнес-логики. Запуск: run_tests.bat  или  python -m unittest discover -s tests -v"""
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app"))

import db  # noqa: E402
import integrations  # noqa: E402
import reports  # noqa: E402
from fifo import cost_of, run_fifo  # noqa: E402

RUB = 100  # 1 рубль = 100 копеек


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = db.connect(os.path.join(self.tmp.name, "test.db"))  # база с тестовыми данными из задания
        self.ids = {r["name"]: r["id"] for r in self.conn.execute("SELECT id, name FROM products")}
        self.mp = {r["code"]: r["id"] for r in self.conn.execute("SELECT id, code FROM marketplaces")}

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def sale_cogs(self):
        """{(дата продажи, площадка): себестоимость в рублях}"""
        return {(s["op_date"], s["marketplace_name"]): s["cogs"] / RUB for s in reports.sales_detail(self.conn)}


class TestFifoEngine(unittest.TestCase):
    def test_fifo_takes_oldest_batch_first(self):
        purchases = [{"id": 1, "op_date": "2026-12-01", "product_id": 1, "qty": 1, "unit_cost_kop": 800},
                     {"id": 2, "op_date": "2026-12-03", "product_id": 1, "qty": 3, "unit_cost_kop": 1000}]
        sales = [{"id": 10, "op_date": "2026-12-05", "product_id": 1, "qty": 2}]
        res = run_fifo(purchases, sales)
        self.assertEqual([(a["layer_id"], a["qty"]) for a in res["sale_allocs"][10]], [(1, 1), (2, 1)])
        self.assertEqual(cost_of(res["sale_allocs"][10]), 1800)
        self.assertEqual([(l["layer_id"], l["qty"]) for l in res["layers"][1]], [(2, 2)])

    def test_shortage_is_reported(self):
        res = run_fifo([{"id": 1, "op_date": "2026-12-01", "product_id": 1, "qty": 1, "unit_cost_kop": 500}],
                       [{"id": 5, "op_date": "2026-12-02", "product_id": 1, "qty": 3}])
        self.assertEqual(res["sale_allocs"][5][-1]["layer_type"], "shortage")
        self.assertEqual(len(res["warnings"]), 1)


class TestTestDataFromTask(Base):
    def test_control_figures(self):
        """Контрольные цифры по данным из задания."""
        t = reports.summary(self.conn)["total"]
        self.assertEqual(t["revenue"], 6900 * RUB)
        self.assertEqual(t["cogs"], 4000 * RUB)
        self.assertEqual(t["expenses"], 1290 * RUB)
        self.assertEqual(t["profit"], 1610 * RUB)
        self.assertAlmostEqual(t["margin"], 23.3, places=1)

    def test_cogs_per_sale(self):
        self.assertEqual(self.sale_cogs(), {("2026-12-05", "Ozon"): 1800, ("2026-12-06", "Wildberries"): 1000,
                                            ("2026-12-07", "Ozon"): 1200})

    def test_stock(self):
        st = reports.stock(self.conn)
        by_name = {i["product_name"]: i for i in st["items"]}
        self.assertEqual(st["value"], 2800 * RUB)
        self.assertEqual((by_name["Товар А"]["qty"], by_name["Товар А"]["value"]), (1, 1000 * RUB))
        self.assertEqual((by_name["Товар Б"]["qty"], by_name["Товар Б"]["value"]), (3, 1800 * RUB))

    def test_by_product_and_marketplace(self):
        s = reports.summary(self.conn)
        prod = {p["name"]: p["profit"] / RUB for p in s["by_product"]}
        mp = {m["name"]: m["profit"] / RUB for m in s["by_marketplace"]}
        self.assertEqual(prod, {"Товар А": 850, "Товар Б": 760})
        self.assertEqual(mp, {"Ozon": 1410, "Wildberries": 200})

    def test_period_filter_and_stock_at_end_of_period(self):
        s = reports.summary(self.conn, "2026-12-01", "2026-12-05")
        self.assertEqual(s["total"]["revenue"], 3000 * RUB)
        self.assertEqual(s["total"]["profit"], (3000 - 1800 - 550) * RUB)
        # на конец 05.12: Товар А 2 шт. по 1000 + Товар Б 5 шт. по 600
        self.assertEqual(s["stock"]["value"], 5000 * RUB)

    def test_sql_report_equals_python_detail(self):
        """SQL-запрос отчётности и пооперационная детализация дают одну и ту же прибыль."""
        total_sql = sum(r["profit"] for r in reports.report_rows(self.conn))
        detail = sum(s["profit"] for s in reports.sales_detail(self.conn))
        self.assertEqual(total_sql, detail)


class TestChanges(Base):
    def test_backdated_purchase_recalculates_fifo(self):
        """Поступление задним числом (02.12, 1 шт. по 500) меняет себестоимость уже прошедших продаж."""
        db.add_purchase(self.conn, "2026-12-02", self.ids["Товар А"], 1, 500 * RUB)
        cogs = self.sale_cogs()
        self.assertEqual(cogs[("2026-12-05", "Ozon")], 800 + 500)
        self.assertEqual(cogs[("2026-12-06", "Wildberries")], 1000)
        t = reports.summary(self.conn)
        self.assertEqual(t["total"]["cogs"], 3500 * RUB)
        self.assertEqual(t["stock"]["value"], (2 * 1000 + 3 * 600) * RUB)

    def test_backdated_sale_shifts_batches(self):
        """Продажа задним числом (02.12) забирает партию за 800, следующие продажи дорожают."""
        db.add_sale(self.conn, "2026-12-02", self.mp["wb"], self.ids["Товар А"], 1, 1500 * RUB)
        cogs = self.sale_cogs()
        self.assertEqual(cogs[("2026-12-02", "Wildberries")], 800)
        self.assertEqual(cogs[("2026-12-05", "Ozon")], 2000)
        self.assertEqual(cogs[("2026-12-06", "Wildberries")], 1000)
        self.assertEqual(reports.stock(self.conn)["value"], 3 * 600 * RUB)

    def test_return_puts_goods_back(self):
        sale = self.conn.execute("SELECT id FROM sales WHERE external_id='OZ-1001'").fetchone()["id"]
        db.add_return(self.conn, "2026-12-08", sale, 1)
        t = reports.summary(self.conn)
        self.assertEqual(t["total"]["revenue"], (6900 - 1500) * RUB)
        self.assertEqual(t["total"]["cogs"], (4000 - 1000) * RUB)   # вернулась последняя списанная штука (1000)
        self.assertEqual(t["stock"]["value"], (2800 + 1000) * RUB)

    def test_api_import_is_idempotent_and_applies_corrections(self):
        mock = os.path.join(db.DATA_DIR, "mock_api", "ozon_update.json")
        first = integrations.import_file(self.conn, mock)
        self.assertEqual(first, {"added": 1, "updated": 1, "unchanged": 1})
        second = integrations.import_file(self.conn, mock)
        self.assertEqual(second, {"added": 0, "updated": 0, "unchanged": 3})
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM sales").fetchone()[0], 3)
        t = reports.summary(self.conn)["total"]
        self.assertEqual(t["expenses"], 1300 * RUB)                  # логистика 120 -> 130
        self.assertEqual(t["revenue"], (6900 - 1500) * RUB)         # возврат 1 шт. Товара А


if __name__ == "__main__":
    unittest.main(verbosity=2)
