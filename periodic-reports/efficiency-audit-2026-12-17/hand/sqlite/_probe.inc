CREATE TABLE mv_wp (probe_key INTEGER PRIMARY KEY);
CREATE TRIGGER mv_bp BEFORE INSERT ON mv_wp FOR EACH ROW WHEN NEW.probe_key IN (0, 1) BEGIN
  INSERT INTO mv_wp (probe_key) SELECT 1 WHERE NEW.probe_key = 0;
  SELECT RAISE(ABORT, 'configure recursive_triggers') WHERE NEW.probe_key = 0 AND EXISTS (SELECT 1 FROM mv_wp WHERE probe_key = 1);
  SELECT RAISE(IGNORE);
END;
