-- Структура базы данных EXPIM (SQLite).
-- Деньги храним в копейках (INTEGER), чтобы не было ошибок округления дробных чисел.
-- Даты храним как текст 'ГГГГ-ММ-ДД' — так их удобно сравнивать и сортировать.
PRAGMA foreign_keys = ON;

-- ===== Справочники =====
CREATE TABLE IF NOT EXISTS products (            -- товары (единая карточка внутри компании)
    id          INTEGER PRIMARY KEY,
    sku         TEXT NOT NULL UNIQUE,            -- внутренний артикул
    name        TEXT NOT NULL UNIQUE,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS marketplaces (        -- площадки: Ozon, Wildberries, потом другие
    id    INTEGER PRIMARY KEY,
    code  TEXT NOT NULL UNIQUE,                  -- 'ozon', 'wb'
    name  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS product_marketplace_ids ( -- у одного товара разные ID на разных площадках
    id              INTEGER PRIMARY KEY,
    product_id      INTEGER NOT NULL REFERENCES products(id) ON DELETE CASCADE,
    marketplace_id  INTEGER NOT NULL REFERENCES marketplaces(id),
    external_id     TEXT NOT NULL,               -- offer_id / SKU Ozon, nmID WB и т.п.
    UNIQUE (marketplace_id, external_id)
);

-- ===== Операции (исходные факты) =====
CREATE TABLE IF NOT EXISTS purchases (           -- поступления (закупки) — партии товара
    id             INTEGER PRIMARY KEY,
    op_date        TEXT NOT NULL,
    product_id     INTEGER NOT NULL REFERENCES products(id),
    qty            INTEGER NOT NULL CHECK (qty > 0),
    unit_cost_kop  INTEGER NOT NULL CHECK (unit_cost_kop >= 0),
    supplier       TEXT,
    source         TEXT NOT NULL DEFAULT 'manual',  -- откуда пришла запись: manual / ozon / wb / 1c ...
    external_id    TEXT,                            -- ID операции в источнике (для защиты от дублей)
    created_at     TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at     TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS sales (               -- продажи на маркетплейсах
    id              INTEGER PRIMARY KEY,
    op_date         TEXT NOT NULL,
    marketplace_id  INTEGER NOT NULL REFERENCES marketplaces(id),
    product_id      INTEGER NOT NULL REFERENCES products(id),
    qty             INTEGER NOT NULL CHECK (qty > 0),
    unit_price_kop  INTEGER NOT NULL CHECK (unit_price_kop >= 0),
    source          TEXT NOT NULL DEFAULT 'manual',
    external_id     TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS returns (             -- возвраты покупателей (ссылаются на продажу)
    id           INTEGER PRIMARY KEY,
    op_date      TEXT NOT NULL,
    sale_id      INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    qty          INTEGER NOT NULL CHECK (qty > 0),
    source       TEXT NOT NULL DEFAULT 'manual',
    external_id  TEXT,
    created_at   TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source, external_id)
);

CREATE TABLE IF NOT EXISTS expenses (            -- расходы: комиссия, логистика, реклама, хранение...
    id              INTEGER PRIMARY KEY,
    op_date         TEXT NOT NULL,
    category        TEXT NOT NULL CHECK (category IN ('commission','logistics','ads','storage','other')),
    amount_kop      INTEGER NOT NULL,
    marketplace_id  INTEGER REFERENCES marketplaces(id),
    product_id      INTEGER REFERENCES products(id),            -- может быть пустым (реклама магазина целиком)
    sale_id         INTEGER REFERENCES sales(id) ON DELETE CASCADE, -- если расход относится к конкретной продаже
    source          TEXT NOT NULL DEFAULT 'manual',
    external_id     TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE (source, external_id)
);

-- ===== Журнал интеграций =====
CREATE TABLE IF NOT EXISTS import_log (          -- каждый ответ API сохраняем как есть: можно разобрать заново
    id           INTEGER PRIMARY KEY,
    source       TEXT NOT NULL,
    received_at  TEXT NOT NULL DEFAULT (datetime('now')),
    payload_json TEXT NOT NULL,
    added        INTEGER NOT NULL DEFAULT 0,
    updated      INTEGER NOT NULL DEFAULT 0,
    unchanged    INTEGER NOT NULL DEFAULT 0
);

-- ===== Расчётные таблицы (пересчитываются из операций, руками не правятся) =====
CREATE TABLE IF NOT EXISTS calc_sale_allocation (   -- из каких партий FIFO списана каждая продажа
    id             INTEGER PRIMARY KEY,
    sale_id        INTEGER NOT NULL REFERENCES sales(id) ON DELETE CASCADE,
    layer_type     TEXT NOT NULL,     -- 'purchase' (партия закупки), 'return' (вернувшийся товар), 'shortage' (не хватило)
    layer_id       INTEGER,           -- id поступления или возврата
    purchase_id    INTEGER,           -- исходная закупка (для возврата — откуда товар пришёл изначально)
    layer_date     TEXT,
    qty            INTEGER NOT NULL,
    unit_cost_kop  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS calc_return_allocation ( -- себестоимость, которая вернулась на склад с возвратом
    id             INTEGER PRIMARY KEY,
    return_id      INTEGER NOT NULL REFERENCES returns(id) ON DELETE CASCADE,
    purchase_id    INTEGER,
    qty            INTEGER NOT NULL,
    unit_cost_kop  INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS calc_warnings (          -- предупреждения последнего пересчёта
    id       INTEGER PRIMARY KEY,
    message  TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS ix_purchases_product_date ON purchases(product_id, op_date);
CREATE INDEX IF NOT EXISTS ix_sales_date            ON sales(op_date);
CREATE INDEX IF NOT EXISTS ix_sales_product_date    ON sales(product_id, op_date);
CREATE INDEX IF NOT EXISTS ix_returns_date          ON returns(op_date);
CREATE INDEX IF NOT EXISTS ix_expenses_date         ON expenses(op_date);
CREATE INDEX IF NOT EXISTS ix_expenses_sale         ON expenses(sale_id);
CREATE INDEX IF NOT EXISTS ix_alloc_sale            ON calc_sale_allocation(sale_id);
