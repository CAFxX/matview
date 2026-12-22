-- expert set: (page, bucket) composite key (STRICT TEXT/INTEGER: one spelling per key, no re-read), no-op moves skipped
CREATE TABLE mv_store (page TEXT NOT NULL, bucket INTEGER NOT NULL, views INTEGER NOT NULL, PRIMARY KEY (page, bucket)) WITHOUT ROWID;
INSERT INTO mv_store SELECT page, viewed_at / 3600 * 3600, COUNT(*) FROM page_views GROUP BY 1, 2;
CREATE VIEW views_per_hour AS SELECT page, bucket, views FROM mv_store;
CREATE TABLE mv_wp (probe_key INTEGER PRIMARY KEY);
CREATE TRIGGER mv_bp BEFORE INSERT ON mv_wp FOR EACH ROW WHEN NEW.probe_key IN (0, 1) BEGIN
  INSERT INTO mv_wp (probe_key) SELECT 1 WHERE NEW.probe_key = 0;
  SELECT RAISE(ABORT, 'configure recursive_triggers') WHERE NEW.probe_key = 0 AND EXISTS (SELECT 1 FROM mv_wp WHERE probe_key = 1);
  SELECT RAISE(IGNORE);
END;

CREATE TRIGGER mv_bi BEFORE INSERT ON page_views BEGIN INSERT INTO mv_wp (probe_key) VALUES (0); END;
CREATE TRIGGER mv_bu BEFORE UPDATE OF id ON page_views BEGIN INSERT INTO mv_wp (probe_key) VALUES (0); END;
CREATE TRIGGER mv_ai AFTER INSERT ON page_views BEGIN
  INSERT INTO mv_store VALUES (NEW.page, NEW.viewed_at / 3600 * 3600, 1) ON CONFLICT (page, bucket) DO UPDATE SET views = views + 1;
END;
CREATE TRIGGER mv_ad AFTER DELETE ON page_views BEGIN
  DELETE FROM mv_store WHERE page = OLD.page AND bucket = OLD.viewed_at / 3600 * 3600 AND views = 1;
  UPDATE mv_store SET views = views - 1 WHERE page = OLD.page AND bucket = OLD.viewed_at / 3600 * 3600;
END;
CREATE TRIGGER mv_au AFTER UPDATE OF page, viewed_at ON page_views
WHEN OLD.page <> NEW.page OR OLD.viewed_at / 3600 <> NEW.viewed_at / 3600 BEGIN
  DELETE FROM mv_store WHERE page = OLD.page AND bucket = OLD.viewed_at / 3600 * 3600 AND views = 1;
  UPDATE mv_store SET views = views - 1 WHERE page = OLD.page AND bucket = OLD.viewed_at / 3600 * 3600;
  INSERT INTO mv_store VALUES (NEW.page, NEW.viewed_at / 3600 * 3600, 1) ON CONFLICT (page, bucket) DO UPDATE SET views = views + 1;
END;
