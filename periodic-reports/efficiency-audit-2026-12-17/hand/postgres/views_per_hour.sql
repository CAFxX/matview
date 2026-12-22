CREATE TABLE mv_store (page text NOT NULL, bucket timestamp NOT NULL, views bigint NOT NULL, PRIMARY KEY (page, bucket)) WITH (fillfactor = 80)
$$
INSERT INTO mv_store SELECT page, date_trunc('hour', viewed_at), count(*) FROM page_views GROUP BY 1, 2
$$
CREATE VIEW views_per_hour AS SELECT page, bucket, views FROM mv_store
$$
CREATE FUNCTION mv_ins() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN
  INSERT INTO mv_store SELECT page, date_trunc('hour', viewed_at), count(*) FROM nt GROUP BY 1, 2 ORDER BY 1, 2
  ON CONFLICT (page, bucket) DO UPDATE SET views = mv_store.views + EXCLUDED.views;
  RETURN NULL; END $f$
$$
CREATE TRIGGER mv_ai AFTER INSERT ON page_views REFERENCING NEW TABLE AS nt FOR EACH STATEMENT EXECUTE FUNCTION mv_ins()
$$
CREATE FUNCTION mv_del() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN
  UPDATE mv_store s SET views = s.views - d.n
  FROM (SELECT page, date_trunc('hour', viewed_at) AS b, count(*) AS n FROM ot GROUP BY 1, 2 ORDER BY 1, 2) d
  WHERE s.page = d.page AND s.bucket = d.b;
  DELETE FROM mv_store s USING (SELECT DISTINCT page, date_trunc('hour', viewed_at) AS b FROM ot) d
  WHERE s.page = d.page AND s.bucket = d.b AND s.views <= 0;
  RETURN NULL; END $f$
$$
CREATE TRIGGER mv_ad AFTER DELETE ON page_views REFERENCING OLD TABLE AS ot FOR EACH STATEMENT EXECUTE FUNCTION mv_del()
$$
CREATE FUNCTION mv_upd() RETURNS trigger LANGUAGE plpgsql AS $f$ BEGIN
  -- a COUNT-only view over a deterministic text key and a timestamp key: a zero net count is no change
  INSERT INTO mv_store
  SELECT page, b, sum(s) FROM (SELECT page, date_trunc('hour', viewed_at) AS b, -1 AS s FROM ot
                              UNION ALL SELECT page, date_trunc('hour', viewed_at), 1 FROM nt) x
  GROUP BY 1, 2 HAVING sum(s) <> 0 ORDER BY 1, 2
  ON CONFLICT (page, bucket) DO UPDATE SET views = mv_store.views + EXCLUDED.views;
  IF FOUND THEN
    DELETE FROM mv_store s USING (SELECT DISTINCT page, date_trunc('hour', viewed_at) AS b FROM ot) d
    WHERE s.page = d.page AND s.bucket = d.b AND s.views <= 0;
  END IF;
  RETURN NULL; END $f$
$$
CREATE TRIGGER mv_au AFTER UPDATE ON page_views REFERENCING OLD TABLE AS ot NEW TABLE AS nt FOR EACH STATEMENT EXECUTE FUNCTION mv_upd()
