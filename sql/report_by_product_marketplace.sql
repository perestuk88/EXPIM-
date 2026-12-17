-- Финансовый отчёт за период в разрезе «товар × площадка».
-- Этот запрос использует приложение для сводки, таблиц по товарам и площадкам.
-- Параметры: :date_from, :date_to (даты 'ГГГГ-ММ-ДД', включительно).
-- Все суммы — в копейках.
--   выручка        = продажи за период − возвраты за период (по цене продажи)
--   себестоимость  = партии FIFO, списанные на продажи за период − себестоимость вернувшегося товара
--   расходы        = расходы с датой в периоде (комиссия, логистика, реклама, ...)
--   прибыль        = выручка − себестоимость − расходы
WITH
sale_rev AS (
    SELECT s.product_id, s.marketplace_id,
           SUM(s.qty)                    AS qty_sold,
           SUM(s.qty * s.unit_price_kop) AS revenue
    FROM sales s
    WHERE s.op_date BETWEEN :date_from AND :date_to
    GROUP BY s.product_id, s.marketplace_id
),
sale_cogs AS (
    SELECT s.product_id, s.marketplace_id,
           SUM(a.qty * a.unit_cost_kop) AS cogs
    FROM calc_sale_allocation a
    JOIN sales s ON s.id = a.sale_id
    WHERE s.op_date BETWEEN :date_from AND :date_to
    GROUP BY s.product_id, s.marketplace_id
),
ret AS (
    SELECT s.product_id, s.marketplace_id,
           SUM(r.qty)                    AS qty_returned,
           SUM(r.qty * s.unit_price_kop) AS refund
    FROM returns r
    JOIN sales s ON s.id = r.sale_id
    WHERE r.op_date BETWEEN :date_from AND :date_to
    GROUP BY s.product_id, s.marketplace_id
),
ret_cogs AS (
    SELECT s.product_id, s.marketplace_id,
           SUM(ra.qty * ra.unit_cost_kop) AS cogs_back
    FROM calc_return_allocation ra
    JOIN returns r ON r.id = ra.return_id
    JOIN sales s   ON s.id = r.sale_id
    WHERE r.op_date BETWEEN :date_from AND :date_to
    GROUP BY s.product_id, s.marketplace_id
),
exp AS (
    SELECT COALESCE(e.product_id, s.product_id)         AS product_id,
           COALESCE(e.marketplace_id, s.marketplace_id) AS marketplace_id,
           SUM(e.amount_kop)                                                AS expenses,
           SUM(CASE WHEN e.category = 'commission' THEN e.amount_kop ELSE 0 END) AS commission,
           SUM(CASE WHEN e.category = 'logistics'  THEN e.amount_kop ELSE 0 END) AS logistics,
           SUM(CASE WHEN e.category = 'ads'        THEN e.amount_kop ELSE 0 END) AS ads,
           SUM(CASE WHEN e.category NOT IN ('commission','logistics','ads') THEN e.amount_kop ELSE 0 END) AS other
    FROM expenses e
    LEFT JOIN sales s ON s.id = e.sale_id
    WHERE e.op_date BETWEEN :date_from AND :date_to
    GROUP BY 1, 2
),
keys AS (
    SELECT product_id, marketplace_id FROM sale_rev
    UNION SELECT product_id, marketplace_id FROM ret
    UNION SELECT product_id, marketplace_id FROM exp
)
SELECT
    k.product_id,
    k.marketplace_id,
    COALESCE(p.name, 'Без привязки к товару')           AS product_name,
    COALESCE(m.name, 'Без площадки')                     AS marketplace_name,
    COALESCE(sr.qty_sold, 0) - COALESCE(r.qty_returned, 0) AS qty_net,
    COALESCE(sr.revenue, 0)  - COALESCE(r.refund, 0)       AS revenue,
    COALESCE(sc.cogs, 0)     - COALESCE(rc.cogs_back, 0)   AS cogs,
    COALESCE(e.expenses, 0)                              AS expenses,
    COALESCE(e.commission, 0)                            AS commission,
    COALESCE(e.logistics, 0)                             AS logistics,
    COALESCE(e.ads, 0)                                   AS ads,
    COALESCE(e.other, 0)                                 AS other,
    (COALESCE(sr.revenue, 0) - COALESCE(r.refund, 0))
      - (COALESCE(sc.cogs, 0) - COALESCE(rc.cogs_back, 0))
      - COALESCE(e.expenses, 0)                          AS profit
FROM keys k
LEFT JOIN products p      ON p.id = k.product_id
LEFT JOIN marketplaces m  ON m.id = k.marketplace_id
LEFT JOIN sale_rev sr  ON sr.product_id IS k.product_id AND sr.marketplace_id IS k.marketplace_id
LEFT JOIN sale_cogs sc ON sc.product_id IS k.product_id AND sc.marketplace_id IS k.marketplace_id
LEFT JOIN ret r        ON r.product_id  IS k.product_id AND r.marketplace_id  IS k.marketplace_id
LEFT JOIN ret_cogs rc  ON rc.product_id IS k.product_id AND rc.marketplace_id IS k.marketplace_id
LEFT JOIN exp e        ON e.product_id  IS k.product_id AND e.marketplace_id  IS k.marketplace_id
ORDER BY product_name, marketplace_name;
