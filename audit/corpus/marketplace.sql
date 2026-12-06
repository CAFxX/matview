-- Shared audit schema: compact marketplace with deliberate fanout,
-- duplicate values, nullable attributes, composite keys, and skew.
-- Portable SQL only; dialect-specific cases must declare their engine/version.

CREATE TABLE customers (
 customer_id INTEGER PRIMARY KEY, region VARCHAR(32) NOT NULL,
 segment VARCHAR(32), created_day INTEGER NOT NULL
);
CREATE TABLE products (
 product_id INTEGER PRIMARY KEY, category VARCHAR(32) NOT NULL,
 supplier_id INTEGER, active INTEGER NOT NULL
);
CREATE TABLE orders (
 order_id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL,
 status VARCHAR(24) NOT NULL, ordered_day INTEGER NOT NULL,
 coupon_code VARCHAR(32),
 FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
);
CREATE TABLE order_items (
 order_id INTEGER NOT NULL, line_no INTEGER NOT NULL,
 product_id INTEGER NOT NULL, quantity INTEGER NOT NULL,
 unit_price DECIMAL(12,2) NOT NULL, discount DECIMAL(5,2), note VARCHAR(80),
 PRIMARY KEY (order_id,line_no),
 FOREIGN KEY (order_id) REFERENCES orders(order_id),
 FOREIGN KEY (product_id) REFERENCES products(product_id)
);
CREATE TABLE payments (
 payment_id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL,
 method VARCHAR(24) NOT NULL, amount DECIMAL(12,2) NOT NULL, settled INTEGER,
 FOREIGN KEY (order_id) REFERENCES orders(order_id)
);
CREATE TABLE refunds (
 refund_id INTEGER PRIMARY KEY, payment_id INTEGER NOT NULL,
 amount DECIMAL(12,2) NOT NULL, reason VARCHAR(32),
 FOREIGN KEY (payment_id) REFERENCES payments(payment_id)
);
CREATE TABLE employees (
 employee_id INTEGER PRIMARY KEY, manager_id INTEGER,
 region VARCHAR(32) NOT NULL, active INTEGER NOT NULL
);
CREATE TABLE product_tags (
 product_id INTEGER NOT NULL, tag VARCHAR(32) NOT NULL,
 PRIMARY KEY (product_id,tag),
 FOREIGN KEY (product_id) REFERENCES products(product_id)
);

INSERT INTO customers VALUES
 (1,'north','enterprise',1),(2,'north','smb',2),(3,'south','smb',2),
 (4,'west',NULL,3),(5,'north','enterprise',4),(6,'east','smb',4);
INSERT INTO products VALUES
 (10,'hardware',100,1),(11,'hardware',100,1),(12,'software',200,1),
 (13,'service',NULL,1),(14,'hardware',300,0);
INSERT INTO orders VALUES
 (100,1,'paid',10,'SPRING'),(101,1,'paid',11,NULL),
 (102,2,'open',11,'SPRING'),(103,3,'cancelled',12,NULL),
 (104,4,'paid',13,'VIP'),(105,5,'paid',13,'SPRING'),(106,1,'paid',14,NULL);
INSERT INTO order_items VALUES
 (100,1,10,2,10.00,1.00,'bulk'),(100,2,11,1,10.00,NULL,NULL),
 (101,1,12,1,30.00,0.00,'license'),(102,1,10,3,10.00,NULL,'bulk'),
 (104,1,13,1,50.00,5.00,'setup'),(105,1,10,1,10.00,NULL,NULL),
 (105,2,10,1,10.00,NULL,NULL),(106,1,11,2,10.00,0.00,'bulk');
INSERT INTO payments VALUES
 (1000,100,'card',30.00,1),(1001,101,'card',30.00,1),
 (1002,102,'wire',30.00,NULL),(1003,104,'card',45.00,1),
 (1004,105,'wire',20.00,1),(1005,106,'card',20.00,0);
INSERT INTO refunds VALUES
 (5000,1000,5.00,'partial'),(5001,1000,2.00,NULL),(5002,1004,20.00,'full');
INSERT INTO employees VALUES
 (1,NULL,'north',1),(2,1,'north',1),(3,1,'south',1),(4,2,'north',0),(5,3,'west',1);
INSERT INTO product_tags VALUES
 (10,'popular'),(10,'clearance'),(11,'popular'),(12,'digital'),(13,'service'),(14,'clearance');
