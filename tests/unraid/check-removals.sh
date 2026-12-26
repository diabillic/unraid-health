#!/bin/bash
# Exercises the "removals" command of deploy/unraid/userscripts-report.php on a Linux host with php and sqlite3:
#   ssh root@unraid 'cat > /tmp/rm.php' < deploy/unraid/userscripts-report.php
#   ssh root@unraid 'bash -s' < tests/unraid/check-removals.sh
# Uses scratch databases under /tmp and removes them.
set -u
T=/tmp/rmtest; rm -rf $T; mkdir -p $T
sed "s#/boot/config/unraid-agent/removals.conf#$T/conf#" /tmp/rm.php > $T/r.php
run() { SSH_ORIGINAL_COMMAND="${1:-removals 1798000000}" php $T/r.php; }  # 2026-12-23 04:26:40 UTC
fail=0
expect() { if [[ "$(run "${3:-}")" =~ $2 ]]; then echo "ok   $1"; else echo "FAIL $1: $(run "${3:-}" | head -c 400)"; fail=1; fi; }
refuse() { if [[ "$(run)" =~ $2 ]]; then echo "FAIL $1"; fail=1; else echo "ok   $1"; fi; }
expect "no conf"               '^\{"configured":false,"removals":\[\],"failed":\[\]\}$'
sqlite3 $T/radarr.db <<'S'
CREATE TABLE History (Id INTEGER PRIMARY KEY, SourceTitle TEXT, Date TEXT, Data TEXT);
INSERT INTO History VALUES (1, '/movies/Before/a.mkv', '2026-12-23 04:26:39.9Z', '{"reason":"Upgrade"}'),
  (2, '/movies/After (2020)/a.mkv', '2026-12-23 04:26:41.1Z', '{"reason":"Upgrade"}'),
  (3, '/movies/Gone/a.mkv', '2026-12-24 01:00:00Z', '{"reason":"MissingFromDisk"}'),
  (4, 'Some.Release', '2026-12-24 01:00:00Z', '{"size":"1"}');
S
sqlite3 $T/reclaimerr.db <<'S'
CREATE TABLE reclaim_rules (id INTEGER PRIMARY KEY, name TEXT);
CREATE TABLE lifecycle_events (id INTEGER PRIMARY KEY, event_type TEXT, payload TEXT, occurred_at TEXT);
INSERT INTO reclaim_rules VALUES (1, 'Old rule'), (6, 'Unwatched Movies');
INSERT INTO lifecycle_events VALUES
  (1, 'candidate.scheduled', '{"candidate":{"media_type":"movie","tmdb_id":5,"matched_rule_ids":[1]}}', '2026-12-01 00:00:00'),
  (2, 'candidate.scheduled', '{"candidate":{"media_type":"movie","tmdb_id":5,"matched_rule_ids":[6]}}', '2026-12-20 00:00:00'),
  (3, 'candidate.scheduled', '{"candidate":{"media_type":"series","tmdb_id":5,"matched_rule_ids":[1]}}', '2026-12-21 00:00:00'),
  (4, 'candidate.deleted', '{"media_type":"movie","tmdb_id":5,"path":"/data/movies/Five/f.mkv"}', '2026-12-24 17:00:00'),
  (5, 'candidate.deleted', '{"media_type":"movie","tmdb_id":7,"path":"/data/movies/Seven/s.mkv"}', '2026-12-24 17:00:01'),
  (6, 'candidate.deleted', '{"media_type":"movie","tmdb_id":8,"path":"/data/movies/Eight/e.mkv"}', '2026-12-01 17:00:01');
S
printf '# test\nRadarr=%s/radarr.db\nReclaimerr = %s/reclaimerr.db\nSonarr=%s/none.db\nBroken=%s/conf\n' $T $T $T $T > $T/conf
expect "upgrade since then"    '"app":"Radarr","why":"upgrade","path":"/movies/After \(2020\)/a.mkv","rule":null'
refuse "nothing older"         'Before|Eight'
refuse "only upgrades"         'Gone|Some.Release'
expect "latest rule, same type" '"app":"Reclaimerr","why":"cleanup","path":"/data/movies/Five/f.mkv","rule":"Unwatched Movies"'
expect "rule not known"        'Seven/s.mkv","rule":null'
expect "unreadable ones named" '"failed":\["Sonarr","Broken"\]'
expect "time is required"      '"error":"unknown command"' 'removals'
expect "only a time"           '"error":"unknown command"' 'removals 1;id'
[ -e $T/none.db ] && { echo "FAIL created a database"; fail=1; }
rm -rf $T /tmp/rm.php
exit $fail
