CREATE TABLE mv_store (customer_id INT NOT NULL PRIMARY KEY, order_count BIGINT NOT NULL, total DECIMAL(65, 0), n_amount BIGINT NOT NULL) ENGINE=InnoDB
$$
INSERT INTO mv_store SELECT c.id, COUNT(o.id), SUM(o.amount), COUNT(o.amount) FROM customers c LEFT JOIN orders o ON o.customer_id = c.id GROUP BY c.id
$$
CREATE VIEW customer_totals AS SELECT customer_id, order_count, total FROM mv_store
$$
CREATE TRIGGER mv_c_ai AFTER INSERT ON customers FOR EACH ROW BEGIN IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'mv_store' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary mv_store'; END IF; IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'orders' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary orders'; END IF;
  INSERT INTO mv_store SELECT NEW.id, COUNT(o.id), SUM(o.amount), COUNT(o.amount) FROM orders o WHERE o.customer_id = NEW.id LOCK IN SHARE MODE;
END
$$
CREATE TRIGGER mv_c_ad AFTER DELETE ON customers FOR EACH ROW BEGIN IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'mv_store' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary mv_store'; END IF;
  DELETE FROM mv_store WHERE customer_id = OLD.id;
END
$$
CREATE TRIGGER mv_c_au AFTER UPDATE ON customers FOR EACH ROW BEGIN
  IF NOT (OLD.id <=> NEW.id) THEN IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'mv_store' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary mv_store'; END IF; IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'orders' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary orders'; END IF;
    DELETE FROM mv_store WHERE customer_id = OLD.id;
    INSERT INTO mv_store SELECT NEW.id, COUNT(o.id), SUM(o.amount), COUNT(o.amount) FROM orders o WHERE o.customer_id = NEW.id LOCK IN SHARE MODE;
  END IF;
END
$$
CREATE TRIGGER mv_o_ai AFTER INSERT ON orders FOR EACH ROW BEGIN IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'mv_store' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary mv_store'; END IF;
  UPDATE mv_store SET order_count = order_count + 1, total = IF(NEW.amount IS NULL, total, IFNULL(total, 0) + NEW.amount),
    n_amount = n_amount + (NEW.amount IS NOT NULL) WHERE customer_id = NEW.customer_id;
END
$$
CREATE TRIGGER mv_o_ad AFTER DELETE ON orders FOR EACH ROW BEGIN IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'mv_store' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary mv_store'; END IF;
  UPDATE mv_store SET order_count = order_count - 1,
    total = IF(OLD.amount IS NULL, total, IF(n_amount = 1, NULL, total - OLD.amount)),
    n_amount = n_amount - (OLD.amount IS NOT NULL) WHERE customer_id = OLD.customer_id;
END
$$
CREATE TRIGGER mv_o_au AFTER UPDATE ON orders FOR EACH ROW BEGIN
  IF NOT (OLD.customer_id <=> NEW.customer_id AND OLD.amount <=> NEW.amount) THEN IF EXISTS (SELECT 1 FROM information_schema.TABLES WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'mv_store' AND TABLE_TYPE = 'TEMPORARY') THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'temporary mv_store'; END IF;
    UPDATE mv_store SET order_count = order_count - 1,
      total = IF(OLD.amount IS NULL, total, IF(n_amount = 1, NULL, total - OLD.amount)),
      n_amount = n_amount - (OLD.amount IS NOT NULL) WHERE customer_id = OLD.customer_id;
    UPDATE mv_store SET order_count = order_count + 1, total = IF(NEW.amount IS NULL, total, IFNULL(total, 0) + NEW.amount),
      n_amount = n_amount + (NEW.amount IS NOT NULL) WHERE customer_id = NEW.customer_id;
  END IF;
END
