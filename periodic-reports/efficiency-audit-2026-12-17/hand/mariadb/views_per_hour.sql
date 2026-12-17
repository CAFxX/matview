CREATE TABLE mv_store (page VARCHAR(255) CHARACTER SET utf8mb4 COLLATE utf8mb4_nopad_bin NOT NULL, bucket DATETIME NOT NULL, views BIGINT NOT NULL, PRIMARY KEY (page, bucket)) ENGINE=InnoDB
$$
INSERT INTO mv_store SELECT page, CAST(DATE_FORMAT(viewed_at, '%Y-%m-%d %H:00:00') AS DATETIME), COUNT(*) FROM page_views GROUP BY 1, 2
$$
CREATE VIEW views_per_hour AS SELECT page, bucket, views FROM mv_store
$$
CREATE TRIGGER mv_ai AFTER INSERT ON page_views FOR EACH ROW BEGIN IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'mv_store' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary mv_store'; END IF;
  INSERT INTO mv_store VALUES (NEW.page, CAST(DATE_FORMAT(NEW.viewed_at, '%Y-%m-%d %H:00:00') AS DATETIME), 1)
  ON DUPLICATE KEY UPDATE views = views + 1;
END
$$
CREATE TRIGGER mv_ad AFTER DELETE ON page_views FOR EACH ROW BEGIN
  DECLARE b DATETIME DEFAULT CAST(DATE_FORMAT(OLD.viewed_at, '%Y-%m-%d %H:00:00') AS DATETIME);
  IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'mv_store' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary mv_store'; END IF;
  DELETE FROM mv_store WHERE page = OLD.page AND bucket = b AND views = 1;
  UPDATE mv_store SET views = views - 1 WHERE page = OLD.page AND bucket = b;
END
$$
CREATE TRIGGER mv_au AFTER UPDATE ON page_views FOR EACH ROW BEGIN
  DECLARE ob DATETIME DEFAULT CAST(DATE_FORMAT(OLD.viewed_at, '%Y-%m-%d %H:00:00') AS DATETIME);
  DECLARE nb DATETIME DEFAULT CAST(DATE_FORMAT(NEW.viewed_at, '%Y-%m-%d %H:00:00') AS DATETIME);
  IF NOT (OLD.page = NEW.page AND ob = nb) THEN
    IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'mv_store' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary mv_store'; END IF;
    DELETE FROM mv_store WHERE page = OLD.page AND bucket = ob AND views = 1;
    UPDATE mv_store SET views = views - 1 WHERE page = OLD.page AND bucket = ob;
    INSERT INTO mv_store VALUES (NEW.page, nb, 1) ON DUPLICATE KEY UPDATE views = views + 1;
  END IF;
END
