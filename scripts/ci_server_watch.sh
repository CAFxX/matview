#!/bin/sh
# Runs inside a CI MySQL/MariaDB server container and records, every 5 seconds,
# the container's anonymous memory, the server's own memory accounting and the
# statements in flight. When the server dies (OOM kill, crash) the job's
# failure step prints the last samples: what it held and what it was running.
client=$(command -v mariadb || command -v mysql)
export MYSQL_PWD=password # the CI servers' root password; keeps the log free of warnings
while :; do
  date -u +%H:%M:%S
  grep -E '^anon ' /sys/fs/cgroup/memory.stat
  # --force: each server answers only its own memory query (Memory_used is
  # MariaDB's, sp_head and friends are MySQL's performance_schema).
  "$client" -uroot --force -e "
    SHOW GLOBAL STATUS LIKE 'Memory_used';
    SELECT event_name, current_number_of_bytes_used AS bytes
      FROM performance_schema.memory_summary_global_by_event_name
      WHERE current_number_of_bytes_used > 104857600 ORDER BY bytes DESC LIMIT 3;
    SELECT id, db, time, state, LEFT(info, 300) AS statement
      FROM information_schema.processlist
      WHERE command NOT IN ('Sleep', 'Daemon') AND id <> CONNECTION_ID()"
  sleep 5
done
