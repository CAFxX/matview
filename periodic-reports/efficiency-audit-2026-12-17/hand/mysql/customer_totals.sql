CREATE TABLE mv_store (customer_id INT NOT NULL PRIMARY KEY, order_count BIGINT NOT NULL, total DECIMAL(65, 0), n_amount BIGINT NOT NULL) ENGINE=InnoDB
$$
INSERT INTO mv_store SELECT c.id, COUNT(o.id), SUM(o.amount), COUNT(o.amount) FROM customers c LEFT JOIN orders o ON o.customer_id = c.id GROUP BY c.id
$$
CREATE VIEW customer_totals AS SELECT customer_id, order_count, total FROM mv_store
$$
CREATE TRIGGER mv_c_ai AFTER INSERT ON customers FOR EACH ROW BEGIN DO (SELECT 1 FROM `mv_store` AS `mv1 temporary table hides mv_store`, `mv_store` AS `mv2 temporary table hides mv_store` WHERE FALSE); DO (SELECT 1 FROM `orders` AS `mv1 temporary table hides orders`, `orders` AS `mv2 temporary table hides orders` WHERE FALSE);
  INSERT INTO mv_store SELECT NEW.id, COUNT(o.id), SUM(o.amount), COUNT(o.amount) FROM orders o WHERE o.customer_id = NEW.id LOCK IN SHARE MODE;
END
$$
CREATE TRIGGER mv_c_ad AFTER DELETE ON customers FOR EACH ROW BEGIN DO (SELECT 1 FROM `mv_store` AS `mv1 temporary table hides mv_store`, `mv_store` AS `mv2 temporary table hides mv_store` WHERE FALSE);
  DELETE FROM mv_store WHERE customer_id = OLD.id;
END
$$
CREATE TRIGGER mv_c_au AFTER UPDATE ON customers FOR EACH ROW BEGIN
  IF NOT (OLD.id <=> NEW.id) THEN DO (SELECT 1 FROM `mv_store` AS `mv1 temporary table hides mv_store`, `mv_store` AS `mv2 temporary table hides mv_store` WHERE FALSE); DO (SELECT 1 FROM `orders` AS `mv1 temporary table hides orders`, `orders` AS `mv2 temporary table hides orders` WHERE FALSE);
    DELETE FROM mv_store WHERE customer_id = OLD.id;
    INSERT INTO mv_store SELECT NEW.id, COUNT(o.id), SUM(o.amount), COUNT(o.amount) FROM orders o WHERE o.customer_id = NEW.id LOCK IN SHARE MODE;
  END IF;
END
$$
CREATE TRIGGER mv_o_ai AFTER INSERT ON orders FOR EACH ROW BEGIN DO (SELECT 1 FROM `mv_store` AS `mv1 temporary table hides mv_store`, `mv_store` AS `mv2 temporary table hides mv_store` WHERE FALSE);
  UPDATE mv_store SET order_count = order_count + 1, total = IF(NEW.amount IS NULL, total, IFNULL(total, 0) + NEW.amount),
    n_amount = n_amount + (NEW.amount IS NOT NULL) WHERE customer_id = NEW.customer_id;
END
$$
CREATE TRIGGER mv_o_ad AFTER DELETE ON orders FOR EACH ROW BEGIN DO (SELECT 1 FROM `mv_store` AS `mv1 temporary table hides mv_store`, `mv_store` AS `mv2 temporary table hides mv_store` WHERE FALSE);
  UPDATE mv_store SET order_count = order_count - 1,
    total = IF(OLD.amount IS NULL, total, IF(n_amount = 1, NULL, total - OLD.amount)),
    n_amount = n_amount - (OLD.amount IS NOT NULL) WHERE customer_id = OLD.customer_id;
END
$$
CREATE TRIGGER mv_o_au AFTER UPDATE ON orders FOR EACH ROW BEGIN
  IF NOT (OLD.customer_id <=> NEW.customer_id AND OLD.amount <=> NEW.amount) THEN DO (SELECT 1 FROM `mv_store` AS `mv1 temporary table hides mv_store`, `mv_store` AS `mv2 temporary table hides mv_store` WHERE FALSE);
    UPDATE mv_store SET order_count = order_count - 1,
      total = IF(OLD.amount IS NULL, total, IF(n_amount = 1, NULL, total - OLD.amount)),
      n_amount = n_amount - (OLD.amount IS NOT NULL) WHERE customer_id = OLD.customer_id;
    UPDATE mv_store SET order_count = order_count + 1, total = IF(NEW.amount IS NULL, total, IFNULL(total, 0) + NEW.amount),
      n_amount = n_amount + (NEW.amount IS NOT NULL) WHERE customer_id = NEW.customer_id;
  END IF;
END
