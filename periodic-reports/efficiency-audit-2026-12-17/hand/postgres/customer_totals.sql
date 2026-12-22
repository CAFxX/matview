CREATE TABLE mv_store (customer_id integer NOT NULL PRIMARY KEY, order_count bigint NOT NULL, total bigint, n_amount bigint NOT NULL) WITH (fillfactor = 80)
$$
INSERT INTO mv_store SELECT c.id, count(o.id), sum(o.amount), count(o.amount) FROM customers c LEFT JOIN orders o ON o.customer_id = c.id GROUP BY c.id
$$
CREATE VIEW customer_totals AS SELECT customer_id, order_count, total FROM mv_store
$$
CREATE FUNCTION mv_o() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN
  -- single-writer exact algebraic delta (concurrency guards not included)
  UPDATE mv_store s SET order_count = s.order_count + d.n,
    total = CASE WHEN s.n_amount + d.na = 0 THEN NULL ELSE coalesce(s.total, 0) + coalesce(d.sm, 0) END,
    n_amount = s.n_amount + d.na
  FROM (SELECT customer_id, sum(sg) AS n, sum(sg * amount) AS sm, sum(sg * (amount IS NOT NULL)::int) AS na
        FROM (SELECT customer_id, amount, -1 AS sg FROM ot WHERE TG_OP <> 'INSERT'
              UNION ALL SELECT customer_id, amount, 1 FROM nt WHERE TG_OP <> 'DELETE') x
        GROUP BY customer_id HAVING sum(sg) <> 0 OR sum(sg * amount) <> 0 OR sum(sg * (amount IS NOT NULL)::int) <> 0
        ORDER BY customer_id) d
  WHERE s.customer_id = d.customer_id;
  RETURN NULL; END $f$
$$
CREATE FUNCTION mv_o_ins() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN
  UPDATE mv_store s SET order_count = s.order_count + d.n,
    total = CASE WHEN s.n_amount + d.na = 0 THEN NULL ELSE coalesce(s.total, 0) + coalesce(d.sm, 0) END,
    n_amount = s.n_amount + d.na
  FROM (SELECT customer_id, count(*) AS n, sum(amount) AS sm, count(amount) AS na FROM nt GROUP BY 1 ORDER BY 1) d
  WHERE s.customer_id = d.customer_id;
  RETURN NULL; END $f$
$$
CREATE FUNCTION mv_o_del() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN
  UPDATE mv_store s SET order_count = s.order_count - d.n,
    total = CASE WHEN s.n_amount - d.na = 0 THEN NULL ELSE s.total - coalesce(d.sm, 0) END,
    n_amount = s.n_amount - d.na
  FROM (SELECT customer_id, count(*) AS n, sum(amount) AS sm, count(amount) AS na FROM ot GROUP BY 1 ORDER BY 1) d
  WHERE s.customer_id = d.customer_id;
  RETURN NULL; END $f$
$$
CREATE TRIGGER mv_o_ai AFTER INSERT ON orders REFERENCING NEW TABLE AS nt FOR EACH STATEMENT EXECUTE FUNCTION mv_o_ins()
$$
CREATE TRIGGER mv_o_ad AFTER DELETE ON orders REFERENCING OLD TABLE AS ot FOR EACH STATEMENT EXECUTE FUNCTION mv_o_del()
$$
CREATE TRIGGER mv_o_au AFTER UPDATE ON orders REFERENCING OLD TABLE AS ot NEW TABLE AS nt FOR EACH STATEMENT EXECUTE FUNCTION mv_o()
