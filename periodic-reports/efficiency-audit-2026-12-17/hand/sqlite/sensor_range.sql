-- expert set: same exactness guards (REPLACE probe on INSERT and on UPDATE OF the key), one statement per same-group update
CREATE TABLE mv_store (sensor TEXT NOT NULL PRIMARY KEY, readings INTEGER NOT NULL, valued INTEGER NOT NULL, lowest INTEGER, highest INTEGER) WITHOUT ROWID;
INSERT INTO mv_store SELECT sensor, COUNT(*), COUNT(value), MIN(value), MAX(value) FROM readings GROUP BY sensor;
CREATE VIEW sensor_range AS SELECT sensor, readings, valued, lowest, highest FROM mv_store;
CREATE TABLE mv_wp (probe_key INTEGER PRIMARY KEY);
CREATE TRIGGER mv_bp BEFORE INSERT ON mv_wp FOR EACH ROW WHEN NEW.probe_key IN (0, 1) BEGIN
  INSERT INTO mv_wp (probe_key) SELECT 1 WHERE NEW.probe_key = 0;
  SELECT RAISE(ABORT, 'configure recursive_triggers') WHERE NEW.probe_key = 0 AND EXISTS (SELECT 1 FROM mv_wp WHERE probe_key = 1);
  SELECT RAISE(IGNORE);
END;

CREATE TRIGGER mv_bi BEFORE INSERT ON readings BEGIN INSERT INTO mv_wp (probe_key) VALUES (0); END;
CREATE TRIGGER mv_bu BEFORE UPDATE OF id ON readings BEGIN INSERT INTO mv_wp (probe_key) VALUES (0); END;
CREATE TRIGGER mv_ai AFTER INSERT ON readings BEGIN
  INSERT INTO mv_store VALUES (NEW.sensor, 1, NEW.value IS NOT NULL, NEW.value, NEW.value)
  ON CONFLICT (sensor) DO UPDATE SET readings = readings + 1, valued = valued + (NEW.value IS NOT NULL),
    lowest = CASE WHEN lowest IS NULL OR NEW.value < lowest THEN coalesce(NEW.value, lowest) ELSE lowest END,
    highest = CASE WHEN highest IS NULL OR NEW.value > highest THEN coalesce(NEW.value, highest) ELSE highest END;
END;
CREATE TRIGGER mv_ad AFTER DELETE ON readings BEGIN
  DELETE FROM mv_store WHERE sensor = OLD.sensor AND readings = 1;
  UPDATE mv_store SET readings = readings - 1, valued = valued - (OLD.value IS NOT NULL),
    lowest = CASE WHEN OLD.value = lowest THEN (SELECT MIN(value) FROM readings WHERE sensor = OLD.sensor) ELSE lowest END,
    highest = CASE WHEN OLD.value = highest THEN (SELECT MAX(value) FROM readings WHERE sensor = OLD.sensor) ELSE highest END
  WHERE sensor = OLD.sensor;
END;
CREATE TRIGGER mv_au_same AFTER UPDATE OF sensor, value ON readings
WHEN OLD.sensor = NEW.sensor AND OLD.value IS NOT NEW.value BEGIN
  UPDATE mv_store SET valued = valued - (OLD.value IS NOT NULL) + (NEW.value IS NOT NULL),
    lowest = CASE WHEN NEW.value <= lowest THEN NEW.value
                  WHEN OLD.value = lowest OR lowest IS NULL THEN (SELECT MIN(value) FROM readings WHERE sensor = NEW.sensor)
                  ELSE lowest END,
    highest = CASE WHEN NEW.value >= highest THEN NEW.value
                  WHEN OLD.value = highest OR highest IS NULL THEN (SELECT MAX(value) FROM readings WHERE sensor = NEW.sensor)
                  ELSE highest END
  WHERE sensor = NEW.sensor;
END;
CREATE TRIGGER mv_au_move AFTER UPDATE OF sensor ON readings WHEN OLD.sensor <> NEW.sensor BEGIN
  DELETE FROM mv_store WHERE sensor = OLD.sensor AND readings = 1;
  UPDATE mv_store SET readings = readings - 1, valued = valued - (OLD.value IS NOT NULL),
    lowest = CASE WHEN OLD.value = lowest THEN (SELECT MIN(value) FROM readings WHERE sensor = OLD.sensor) ELSE lowest END,
    highest = CASE WHEN OLD.value = highest THEN (SELECT MAX(value) FROM readings WHERE sensor = OLD.sensor) ELSE highest END
  WHERE sensor = OLD.sensor;
  INSERT INTO mv_store VALUES (NEW.sensor, 1, NEW.value IS NOT NULL, NEW.value, NEW.value)
  ON CONFLICT (sensor) DO UPDATE SET readings = readings + 1, valued = valued + (NEW.value IS NOT NULL),
    lowest = CASE WHEN lowest IS NULL OR NEW.value < lowest THEN coalesce(NEW.value, lowest) ELSE lowest END,
    highest = CASE WHEN highest IS NULL OR NEW.value > highest THEN coalesce(NEW.value, highest) ELSE highest END;
END;
