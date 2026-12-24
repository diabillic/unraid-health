<?php
// Read-only report on the User Scripts plugin and the download folders, for unraid-agent. It is the
// forced command of the agent's SSH key (deploy/install-userscripts-access.sh), so the key can run
// nothing else. Prints one JSON object. Only two commands change anything: "delete" (one stale download)
// and "update-containers" (the containers listed in UPDATE_CONF).
//
// User Scripts discards each script's exit code, so the agent judges a run by its log: the plugin
// appends every run to /tmp/user.scripts/tmpScripts/<name>/log.txt between "Script Starting <date>"
// and "Script Finished <date>". Only the latest run of each script is read, from the end of the log.
//
// Download folders are the ones listed in DOWNLOADS_CONF (written by the installer), one per line as
// "<path> [depth]". Depth 2 (default) treats each subfolder as a category (tv, movies, ...) and
// reports the entries inside it; depth 1 reports the folder's own entries. Names starting with "."
// are skipped. Each item gets its size on disk, file count and newest modification time.
//
// The space scan covers the one share in SPACE_CONF (also written by the installer): the path, then
// "exclude=<top-level folder>" lines. It gives the size on disk and file count of each item inside each
// top-level folder. A scan that couldn't read something is an error, never a smaller total.
//
// Appdata Backup (appdata.backup plugin) status, config metadata, cron schedule and latest run log are
// included read-only in the default report when the plugin directory is present.

const BASE = '/boot/config/plugins/user.scripts';
const APPDATA_BACKUP_DIR = '/boot/config/plugins/appdata.backup';
const APPDATA_BACKUP_TMP = '/tmp/appdata.backup';
const MAX_AB_LOG = 2 << 20;  // read at most 2 MiB of the Appdata Backup log
const MAX_AB_ERRORS = 100;
const MAX_AB_WARNINGS = 50;
const AB_TAIL_LINES = 25;
const DOWNLOADS_CONF = '/boot/config/unraid-agent/downloads.conf';
const SPACE_CONF = '/boot/config/unraid-agent/space.conf';
const UPDATE_CONF = '/boot/config/unraid-agent/auto-update.conf';  // container names, one per line
const UPDATE_LOCK = '/var/run/unraid-agent-update.lock';
const PULL_ATTEMPTS = 3;
const PULL_DELAY = 15;       // seconds between download attempts
const PULL_SECONDS = 150;    // give up on one download attempt after this long
const UPDATE_SECONDS = 300;  // start no further download attempt after this long
const BACKUP_MARGIN = 900;   // don't touch containers this close to the next Appdata Backup
const SPACE_SECONDS = 540;   // give up on a space scan after this long
const MAX_ITEMS = 300;       // per download folder
const MAX_WALK = 200000;     // directory entries read per download folder
const DOCKER_MANAGER = '/usr/local/emhttp/plugins/dynamix.docker.manager';
const TMP = '/tmp/user.scripts';
const TAIL_LINES = 30;
const MAX_HITS = 100;
const MAX_LINE = 400;
const MAX_SCAN = 16 << 20;  // read at most the last 16 MB of a run
// Lines worth sending; the agent decides which of them are errors.
const HINT = '/error|fail|fatal|denied|not found|no such|cannot|can\'t|unable|killed|traceback|exception|abort|refused|timed? ?out|segmentation|panic/i';
const STAMP = 'M d, Y  H:i.s';  // the plugin's date() format

function stamp(string $line): ?int {
  $d = DateTime::createFromFormat(STAMP, trim(preg_replace('/^Script (Starting|Finished) /', '', $line)));
  return $d ? $d->getTimestamp() : null;
}

function clip(string $line): string {
  $s = rtrim($line, "\r\n");
  if (function_exists('mb_substr')) {
    return mb_substr($s, 0, MAX_LINE, 'UTF-8');
  }
  if (strlen($s) <= MAX_LINE) return $s;
  $out = substr($s, 0, MAX_LINE);
  $len = strlen($out);
  $i = $len - 1;
  while ($i >= 0 && (ord($out[$i]) & 0xC0) === 0x80) $i--;
  if ($i >= 0) {
    $b = ord($out[$i]);
    $need = ($b & 0x80) === 0 ? 1 : (($b & 0xE0) === 0xC0 ? 2 : (($b & 0xF0) === 0xE0 ? 3 : (($b & 0xF8) === 0xF0 ? 4 : 1)));
    if ($i + $need > $len) $out = substr($out, 0, $i);
  }
  return $out;
}

function last_run(string $log): ?array {
  $size = filesize($log);
  $hit = exec('grep -a -b ' . escapeshellarg('^Script Starting ') . ' ' . escapeshellarg($log) . ' | tail -n 1');
  if (!$hit || !preg_match('/^(\d+):(.*)$/', $hit, $m)) return null;
  $offset = (int)$m[1];
  $run = ['started' => trim(substr($m[2], 16)), 'started_at' => stamp($m[2]), 'bytes' => $size - $offset,
          'finished' => null, 'finished_at' => null, 'hits' => [], 'hits_total' => 0, 'tail' => [], 'truncated' => false];
  $fh = fopen($log, 'rb');
  if (!$fh) return $run;
  if ($size - $offset > MAX_SCAN) {
    $run['truncated'] = true;
    fseek($fh, $size - MAX_SCAN);
    fgets($fh);  // skip the partial line
  } else {
    fseek($fh, $offset);
  }
  $tail = [];
  while (($line = fgets($fh)) !== false) {
    if (strncmp($line, 'Script Finished ', 16) === 0) {
      $run['finished'] = trim(substr($line, 16));
      $run['finished_at'] = stamp($line);
      continue;
    }
    if (strncmp($line, 'Script Starting ', 16) === 0 || strncmp($line, 'Full logs for this script', 25) === 0
        || trim($line) === '') continue;
    // rclone -P and similar redraw a line with \r: keep the last frame
    $parts = explode("\r", rtrim($line, "\r\n"));
    $line = end($parts);
    if (preg_match(HINT, $line)) {
      $run['hits_total']++;
      if (count($run['hits']) < MAX_HITS) $run['hits'][] = clip($line);
    }
    $tail[] = clip($line);
    if (count($tail) > TAIL_LINES) array_shift($tail);
  }
  fclose($fh);
  $run['tail'] = $tail;
  return $run;
}

function entries(string $dir): array {
  $names = @scandir($dir);
  return $names === false ? [] : array_values(array_filter($names, fn($n) => $n[0] !== '.'));
}

// Size on disk, file count and newest mtime of a file or a whole tree, without following links.
function item(string $rel, string $path, int &$budget): ?array {
  $st = @lstat($path);
  if (!$st) return null;
  $isdir = ($st['mode'] & 0170000) === 0040000;
  $it = ['path' => $rel, 'dir' => $isdir, 'bytes' => $isdir ? 0 : $st['blocks'] * 512, 'files' => $isdir ? 0 : 1,
         'newest' => $st['mtime'], 'partial' => false];
  $stack = $isdir ? [$path] : [];
  while ($stack) {
    $dir = array_pop($stack);
    $h = @opendir($dir);
    if (!$h) continue;
    while (($e = readdir($h)) !== false) {
      if ($e === '.' || $e === '..') continue;
      if (--$budget < 0) { $it['partial'] = true; break; }
      $s = @lstat("$dir/$e");
      if (!$s) continue;
      $it['newest'] = max($it['newest'], $s['mtime']);
      if (($s['mode'] & 0170000) === 0040000) { $stack[] = "$dir/$e"; continue; }
      $it['files']++;
      $it['bytes'] += $s['blocks'] * 512;
    }
    closedir($h);
    if ($it['partial']) break;
  }
  return $it;
}

// downloads.conf: "<path> [1|2] [min_age=N]" per line; the trailing tokens are optional, in any order.
function parse_conf(): array {
  $out = [];
  foreach (@file(DOWNLOADS_CONF, FILE_IGNORE_NEW_LINES) ?: [] as $line) {
    $line = trim($line);
    if ($line === '' || $line[0] === '#') continue;
    $depth = 2;
    $min_age = 7;
    while (preg_match('/^(.*\S)\s+([12]|min_age=(\d+))$/', $line, $m)) {
      $line = $m[1];
      if (isset($m[3]) && $m[3] !== '') $min_age = (int)$m[3]; else $depth = (int)$m[2];
    }
    $out[] = ['root' => rtrim($line, '/'), 'depth' => $depth, 'min_age' => $min_age];
  }
  return $out;
}

// Remove a tree without following links: links and files are unlinked, directories removed bottom-up.
function rm_tree(string $path): bool {
  $st = @lstat($path);
  if (!$st) return true;
  if (($st['mode'] & 0170000) !== 0040000) return @unlink($path);
  foreach (@scandir($path) ?: [] as $e) {
    if ($e === '.' || $e === '..') continue;
    if (!rm_tree("$path/$e")) return false;
  }
  return @rmdir($path);
}

// Delete one stale item of a configured download folder.
function delete_item(string $root, string $rel): array {
  $no = fn(string $why) => ['deleted' => false, 'reason' => $why];
  $conf = null;
  foreach (parse_conf() as $c) if ($c['root'] === $root) $conf = $c;
  if (!$conf) return $no('not a configured download folder');
  $parts = explode('/', $rel);
  if (count($parts) !== $conf['depth']) return $no("an item is exactly {$conf['depth']} level(s) below the folder");
  foreach ($parts as $p) {
    if ($p === '' || $p[0] === '.' || strpos($p, "\0") !== false) return $no('invalid path component');
  }
  $path = "$root/$rel";
  if (is_link($path)) return $no('the item is a symlink');
  $real = realpath($path);
  $real_root = realpath($root);
  if ($real === false || $real_root === false) return $no('no such item');
  if (strpos($real, $real_root . '/') !== 0) return $no('the item resolves outside the folder');
  $budget = PHP_INT_MAX;
  $it = item($rel, $path, $budget);
  if (!$it) return $no('no such item');
  $age = time() - $it['newest'];
  if ($age < $conf['min_age'] * 86400) return $no(sprintf('changed %.1f days ago (minimum %d)', $age / 86400, $conf['min_age']));
  if (!rm_tree($path)) return $no('removing it failed partway: ' . (error_get_last()['message'] ?? 'unknown error'));
  return ['deleted' => true, 'bytes' => $it['bytes'], 'files' => $it['files']];
}

function downloads(): array {
  $out = [];
  foreach (parse_conf() as $c) {
    ['root' => $root, 'depth' => $depth] = $c;
    $r = ['root' => $root, 'depth' => $depth, 'items' => [], 'truncated' => false, 'error' => null];
    if (!is_dir($root)) { $r['error'] = 'not a directory'; $out[] = $r; continue; }
    $budget = MAX_WALK;
    $paths = [];
    foreach (entries($root) as $e) {
      $p = "$root/$e";
      if ($depth === 2 && is_dir($p) && !is_link($p)) {
        foreach (entries($p) as $e2) $paths["$e/$e2"] = "$p/$e2";
      } else {
        $paths[$e] = $p;
      }
    }
    foreach ($paths as $rel => $p) {
      if (count($r['items']) >= MAX_ITEMS || $budget < 0) { $r['truncated'] = true; break; }
      $it = item((string)$rel, $p, $budget);
      if ($it) $r['items'][] = $it;
    }
    $out[] = $r;
  }
  return $out;
}

// Size on disk and file count of a file or a whole tree, without following links. Throws if any of it
// can't be read; something deleted during the scan is skipped.
function space_item(string $path, float $deadline): array {
  $bytes = $files = 0;
  $stack = [$path];
  while ($stack) {
    if (microtime(true) > $deadline) throw new RuntimeException('the scan took too long');
    $p = array_pop($stack);
    $s = @lstat($p);
    if (!$s) {
      clearstatcache();
      if (file_exists(dirname($p)) && !in_array(basename($p), @scandir(dirname($p)) ?: [], true)) continue;
      throw new RuntimeException('something in it could not be read');
    }
    if (($s['mode'] & 0170000) !== 0040000) { $files++; $bytes += $s['blocks'] * 512; continue; }
    $names = @scandir($p);
    if ($names === false) {
      clearstatcache();
      if (!file_exists($p)) continue;
      throw new RuntimeException('a folder in it could not be read');
    }
    foreach ($names as $e) if ($e !== '.' && $e !== '..') $stack[] = "$p/$e";
  }
  return [$bytes, $files];
}

function space(): array {
  $conf = @file(SPACE_CONF, FILE_IGNORE_NEW_LINES | FILE_SKIP_EMPTY_LINES) ?: [];
  $conf = array_values(array_filter(array_map('trim', $conf), fn($l) => $l !== '' && $l[0] !== '#'));
  if (!$conf) return ['configured' => false];
  $root = rtrim($conf[0], '/');
  $skip = ['.', '..', '.zfs'];
  foreach (array_slice($conf, 1) as $l) if (strncmp($l, 'exclude=', 8) === 0) $skip[] = substr($l, 8);
  $out = ['configured' => true, 'name' => basename($root), 'now' => time(), 'free' => 0, 'items' => [], 'error' => null];
  try {
    $deadline = microtime(true) + SPACE_SECONDS;
    $tops = @scandir($root);
    if ($tops === false) throw new RuntimeException('the share is not there');
    $out['free'] = (int)@disk_free_space($root);
    foreach (array_diff($tops, $skip) as $top) {
      $p = "$root/$top";
      if (is_link($p) || !is_dir($p)) { $out['items'][$top] = space_item($p, $deadline); continue; }
      $names = @scandir($p);
      if ($names === false) throw new RuntimeException('a top-level folder could not be read');
      foreach ($names as $e) {
        if ($e === '.' || $e === '..') continue;
        $out['items']["$top/$e"] = space_item("$p/$e", $deadline);
      }
    }
  } catch (RuntimeException $ex) {
    $out['error'] = $ex->getMessage();
    $out['items'] = [];
  }
  $out['items'] = (object)$out['items'];
  return $out;
}

function appdata_backup_log(string $path, string $source): ?array {
  $size = @filesize($path);
  if ($size === false || $size <= 0) return null;
  $fh = @fopen($path, 'rb');
  if (!$fh) return null;

  $parsed = [
    'started' => null,
    'started_at' => null,
    'finished' => null,
    'finished_at' => null,
    'done' => false,
    'log_source' => $source,
    'truncated' => false,
    'containers_selected' => [],
    'containers_backed_up' => [],
    'flash_backup' => null,
    'checksums' => null,
    'retention' => null,
    'errors' => [],
    'errors_total' => 0,
    'warnings' => [],
    'warnings_total' => 0,
    'tail' => [],
  ];

  if ($size > MAX_AB_LOG) {
    $parsed['truncated'] = true;
    fseek($fh, $size - MAX_AB_LOG);
    fgets($fh);  // skip partial line
  }

  $backed = [];
  $tail = [];
  while (($raw = fgets($fh)) !== false) {
    $trimmed = trim($raw);
    if ($trimmed === '') continue;
    $tail[] = clip($raw);
    if (count($tail) > AB_TAIL_LINES) array_shift($tail);

    if (!preg_match('/^\[(\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2})\]\[([^\]]+)\]\[([^\]]+)\]\s*(.*)$/', $trimmed, $m)) {
      continue;
    }
    $ts_str = $m[1];
    $level = trim($m[2]);
    $src = trim($m[3]);
    $msg = trim($m[4]);
    $dt = DateTime::createFromFormat('d.m.Y H:i:s', $ts_str);
    $ts = $dt ? $dt->getTimestamp() : null;

    if ($parsed['started'] === null) {
      $parsed['started'] = $ts_str;
      $parsed['started_at'] = $ts;
    }

    if ($src === 'Main' && strpos($msg, 'DONE!') === 0) {
      $parsed['done'] = true;
      $parsed['finished'] = $ts_str;
      $parsed['finished_at'] = $ts;
    }

    if (preg_match('/^Selected containers:\s*(.+)$/i', $msg, $cm)) {
      $list = array_values(array_filter(array_map('trim', explode(',', $cm[1])), fn($v) => $v !== ''));
      $parsed['containers_selected'] = $list;
    } elseif (preg_match('/Archive created\s*\(([^,)]+),\s*took\s+([^)]+)\)/i', $msg, $am)) {
      if (!isset($backed[$src])) {
        $backed[$src] = ['name' => $src, 'size' => null, 'archive_time' => null, 'verified' => false, 'verify_time' => null];
      }
      $backed[$src]['size'] = trim($am[1]);
      $backed[$src]['archive_time'] = trim($am[2]);
    } elseif (preg_match('/Verified\s*\(\s*took\s+([^)]+)\)/i', $msg, $vm)) {
      if (!isset($backed[$src])) {
        $backed[$src] = ['name' => $src, 'size' => null, 'archive_time' => null, 'verified' => false, 'verify_time' => null];
      }
      $backed[$src]['verified'] = true;
      $backed[$src]['verify_time'] = trim($vm[1]);
    } elseif (stripos($msg, 'Flash backup created!') !== false) {
      $parsed['flash_backup'] = 'ok';
    } elseif (preg_match('/^(Checksums written for .+)$/i', $msg, $km)) {
      $parsed['checksums'] = clip($km[1]);
    } elseif (preg_match('/^(Retention:\s*.+)$/i', $msg, $rm)) {
      $parsed['retention'] = clip($rm[1]);
    }

    if (strpos($level, '❌') !== false || preg_match('/^err/i', $level)) {
      $parsed['errors_total']++;
      if (count($parsed['errors']) < MAX_AB_ERRORS) {
        $parsed['errors'][] = ['time' => $ts_str, 'source' => $src, 'message' => clip($msg)];
      }
      if (stripos($msg, 'flash backup') !== false || strcasecmp($src, 'flash') === 0) {
        $parsed['flash_backup'] = 'failed';
      }
    } elseif (strpos($level, '⚠️') !== false || strpos($level, '⚠') !== false || preg_match('/^warn/i', $level)) {
      $parsed['warnings_total']++;
      if (count($parsed['warnings']) < MAX_AB_WARNINGS) {
        $parsed['warnings'][] = ['time' => $ts_str, 'source' => $src, 'message' => clip($msg)];
      }
    }
  }
  fclose($fh);
  $parsed['containers_backed_up'] = array_values($backed);
  $parsed['tail'] = $tail;
  return $parsed;
}

function appdata_backup(): array {
  if (!is_dir(APPDATA_BACKUP_DIR)) return ['installed' => false];

  $running = null;
  $lock = APPDATA_BACKUP_TMP . '/lock';
  if (is_file($lock)) {
    $fh = @fopen($lock, 'rb');
    if ($fh) {
      if (!@flock($fh, LOCK_SH | LOCK_NB)) {
        $running = [
          'active' => true,
          'since' => @filemtime(APPDATA_BACKUP_TMP . '/ab.log') ?: @filemtime($lock) ?: null,
        ];
      } else {
        @flock($fh, LOCK_UN);
      }
      fclose($fh);
    }
  }

  $status = null;
  $status_raw = json_decode((string)@file_get_contents(APPDATA_BACKUP_DIR . '/status.json'), true);
  if (is_array($status_raw)) {
    $sets = [];
    if (is_array($status_raw['sets'] ?? null)) {
      foreach ($status_raw['sets'] as $entry) {
        if (!is_array($entry)) continue;
        $sets[] = [
          'date' => $entry['date'] ?? null,
          'state' => $entry['state'] ?? null,
          'size' => $entry['size'] ?? null,
        ];
      }
    }
    $status = [
      'recorded' => $status_raw['recorded'] ?? null,
      'destination' => $status_raw['destination'] ?? null,
      'duration' => $status_raw['duration'] ?? null,
      'sets' => $sets,
    ];
  }

  $config = [];
  $cfg_keys = [
    'backupFrequency', 'backupFrequencyHour', 'backupFrequencyMinute', 'destination',
    'deleteBackupsOlderThan', 'keepMinBackups', 'flashBackup', 'backupMethod', 'compression',
  ];
  $cfg_raw = json_decode((string)@file_get_contents(APPDATA_BACKUP_DIR . '/config.json'), true);
  if (is_array($cfg_raw)) {
    foreach ($cfg_keys as $k) {
      if (array_key_exists($k, $cfg_raw)) $config[$k] = $cfg_raw[$k];
    }
  }

  $cron = null;
  foreach (@file(APPDATA_BACKUP_DIR . '/appdata_backup.cron', FILE_IGNORE_NEW_LINES) ?: [] as $line) {
    $line = trim($line);
    if ($line === '' || $line[0] === '#') continue;
    if (preg_match('/^(\S+\s+\S+\s+\S+\s+\S+\s+\S+)(?:\s+|$)/', $line, $m)) {
      $cron = $m[1];
      break;
    }
  }

  $latest_date = null;
  $latest_state = null;
  $latest_ts = null;
  if (is_array($status['sets'] ?? null)) {
    foreach ($status['sets'] as $entry) {
      $d = $entry['date'] ?? null;
      if (is_string($d) && preg_match('/^\d{8}_\d{6}$/', $d)) {
        if ($latest_date === null || $d > $latest_date) {
          $latest_date = $d;
          $latest_state = is_string($entry['state'] ?? null) ? strtolower($entry['state']) : null;
        }
      }
    }
    if ($latest_date !== null) {
      $dt = DateTime::createFromFormat('Ymd_His', $latest_date);
      $latest_ts = $dt ? $dt->getTimestamp() : null;
    }
  }

  $set_log = null;
  $dest = is_string($status['destination'] ?? null) && $status['destination'] !== ''
    ? $status['destination']
    : (is_string($config['destination'] ?? null) && $config['destination'] !== '' ? $config['destination'] : null);
  $real_dest = $dest !== null ? realpath($dest) : false;
  if ($real_dest !== false && $latest_date !== null) {
    $candidates = $latest_state === 'failed'
      ? ["$real_dest/ab_{$latest_date}-failed/backup.log", "$real_dest/ab_{$latest_date}/backup.log"]
      : ["$real_dest/ab_{$latest_date}/backup.log", "$real_dest/ab_{$latest_date}-failed/backup.log"];
    foreach ($candidates as $cand) {
      if (is_link($cand)) continue;
      $real_log = realpath($cand);
      if ($real_log === false || strpos($real_log, $real_dest . '/') !== 0) continue;
      if (is_file($real_log) && is_readable($real_log) && (@filesize($real_log) ?: 0) > 0) {
        $set_log = $real_log;
        break;
      }
    }
  }

  $log = null;
  $tmp_log = APPDATA_BACKUP_TMP . '/ab.log';
  if (is_file($tmp_log) && is_readable($tmp_log) && (@filesize($tmp_log) ?: 0) > 0) {
    $tmp_parsed = appdata_backup_log($tmp_log, 'tmp');
    $tmp_ts = $tmp_parsed['started_at'] ?? (@filemtime($tmp_log) ?: null);
    if ($latest_ts !== null && $tmp_ts !== null && ($latest_ts - $tmp_ts) > 1800 && $set_log !== null) {
      $log = appdata_backup_log($set_log, 'set');
    } else {
      $log = $tmp_parsed;
    }
  } elseif ($set_log !== null) {
    $log = appdata_backup_log($set_log, 'set');
  }

  return [
    'installed' => true,
    'running' => $running,
    'status' => $status,
    'config' => (object)$config,
    'cron' => $cron,
    'log' => $log,
  ];
}

// Run docker with these arguments: [exit code, output lines].
function docker(string ...$args): array {
  exec('docker ' . implode(' ', array_map('escapeshellarg', $args)) . ' 2>&1', $out, $code);
  return [$code, $out];
}

function docker_inspect(string $kind, string $name): ?array {
  [$code, $out] = docker($kind, 'inspect', $name);
  $rows = $code === 0 ? json_decode(implode("\n", $out), true) : null;
  return is_array($rows[0] ?? null) ? $rows[0] : null;
}

// Why containers must be left alone now, or null. Appdata Backup stops and updates containers itself.
function update_blocked(): ?string {
  $fh = @fopen(APPDATA_BACKUP_TMP . '/lock', 'rb');
  if ($fh) {
    $free = @flock($fh, LOCK_SH | LOCK_NB);
    if ($free) @flock($fh, LOCK_UN);
    fclose($fh);
    if (!$free) return 'the appdata backup is running';
  }
  $c = json_decode((string)@file_get_contents(APPDATA_BACKUP_DIR . '/config.json'), true);
  if (is_numeric($c['backupFrequencyHour'] ?? null) && is_numeric($c['backupFrequencyMinute'] ?? null)) {
    $at = (int)$c['backupFrequencyHour'] * 3600 + (int)$c['backupFrequencyMinute'] * 60;
    $now = (int)date('G') * 3600 + (int)date('i') * 60 + (int)date('s');
    $until = ($at - $now + 86400) % 86400;
    // just after the start time it may not hold its lock yet
    if ($until <= BACKUP_MARGIN || $until > 86400 - 120) return 'the appdata backup is about to start';
  }
  return null;
}

// Bring every listed container that uses $image up to the registry's current image. The download comes
// first: Unraid's own script recreates a container from the old image when the registry refuses it.
function update_image(string $image, array $names, float $deadline): array {
  $r = ['image' => $image, 'containers' => $names, 'updated' => [], 'error' => null, 'broken' => []];
  $stop = function (string $why) use (&$r) { $r['error'] = clip($why); return $r; };
  $remote = (new DockerUpdate())->getRemoteVersionV2($image);
  if (!$remote) return $stop("couldn't read the current version from the registry");
  $has = function () use ($image, $remote): bool {
    foreach (docker_inspect('image', $image)['RepoDigests'] ?? [] as $d) if (str_ends_with($d, "@$remote")) return true;
    return false;
  };
  for ($try = 1; !$has(); $try++) {
    exec('timeout ' . PULL_SECONDS . ' docker pull -q ' . escapeshellarg($image) . ' 2>&1', $out, $code);
    if ($code === 0) break;
    if ($try >= PULL_ATTEMPTS || microtime(true) > $deadline) return $stop('the download failed: ' . trim((string)end($out)));
    sleep(PULL_DELAY);
  }
  $old = [];
  foreach ($names as $name) {
    $want = docker_inspect('image', $image)['Id'] ?? null;
    $before = docker_inspect('container', $name);
    if (!$want || !$before) return $stop("couldn't inspect $name");
    if ($before['Image'] === $want) continue;
    if ($why = update_blocked()) return $stop("not updated yet: $why");
    exec(DOCKER_MANAGER . '/scripts/update_container ' . escapeshellarg($name) . ' 2>&1');
    $after = docker_inspect('container', $name);
    if (!$after || ($before['State']['Running'] && !$after['State']['Running'])) {
      $r['broken'][] = $name;  // leave the others as they are
      return $stop($after ? "$name didn't start again after its update" : "$name wasn't recreated after its update");
    }
    if ($after['Image'] !== $want && $after['Image'] === $before['Image']) return $stop("$name still runs the old image after its update");
    $r['updated'][] = $name;
    $old[$before['Image']] = true;
  }
  foreach (array_keys($old) as $id) docker('image', 'rm', $id);  // docker refuses if anything still uses it
  return $r;
}

function update_containers(): array {
  $names = [];
  foreach (@file(UPDATE_CONF, FILE_IGNORE_NEW_LINES) ?: [] as $line) {
    if (preg_match('/^[A-Za-z0-9][A-Za-z0-9_.-]*$/', trim($line))) $names[trim($line)] = true;
  }
  $out = ['configured' => (bool)$names, 'skipped' => null, 'images' => []];
  if (!$names) return $out;
  $lock = fopen(UPDATE_LOCK, 'c');
  if (!$lock || !flock($lock, LOCK_EX | LOCK_NB)) return ['skipped' => 'another update is running'] + $out;
  if (docker('info')[0] !== 0) return ['skipped' => "Docker isn't running"] + $out;
  if ($why = update_blocked()) return ['skipped' => $why] + $out;

  // Unraid's own registry lookup, loaded the way its update_container script does
  $docroot = $_SERVER['DOCUMENT_ROOT'] = '/usr/local/emhttp';
  $_SERVER['REQUEST_URI'] = '';
  require_once "$docroot/webGui/include/Wrappers.php";
  extract(parse_plugin_cfg('dynamix', true));
  $login_locale = _var($display, 'locale');
  require_once DOCKER_MANAGER . '/include/DockerClient.php';

  $deadline = microtime(true) + UPDATE_SECONDS;
  $images = $missing = [];
  foreach (array_keys($names) as $name) {
    $c = docker_inspect('container', (string)$name);
    if ($c) $images[$c['Config']['Image']][] = (string)$name; else $missing[] = (string)$name;
  }
  foreach ($images as $image => $list) $out['images'][] = update_image((string)$image, $list, $deadline);
  foreach ($missing as $name) {
    $out['images'][] = ['image' => "container $name", 'containers' => [$name], 'updated' => [],
                        'error' => 'no such container', 'broken' => [$name]];
  }
  return $out;
}

// The agent's command: "report" (default), "space", "update-containers", or "delete <base64url of {"root": ..., "path": ...}>".
$command = trim((string)getenv('SSH_ORIGINAL_COMMAND'));
if (preg_match('/^delete ([A-Za-z0-9_-]+={0,2})$/', $command, $m)) {
  $args = json_decode((string)base64_decode(strtr($m[1], '-_', '+/'), true), true);
  $ok = is_array($args) && is_string($args['root'] ?? null) && is_string($args['path'] ?? null);
  echo json_encode($ok ? delete_item($args['root'], $args['path']) : ['deleted' => false, 'reason' => 'bad arguments'],
                   JSON_UNESCAPED_SLASHES), "\n";
  exit;
}
if ($command === 'update-containers') {
  ob_start();  // Unraid's includes may print; the reply is one JSON object
  $result = update_containers();
  ob_end_clean();
  echo json_encode($result, JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE), "\n";
  exit;
}
if ($command === 'space') {
  echo json_encode(space(), JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE), "\n";
  exit;
}
if ($command !== '' && $command !== 'report') {
  echo json_encode(['error' => 'unknown command']), "\n";
  exit(1);
}

$schedule = json_decode((string)@file_get_contents(BASE . '/schedule.json'), true);
$crontab = [];
exec('crontab -l 2>/dev/null', $lines);
foreach ($lines as $l) if (preg_match('#run-parts /etc/cron\.(hourly|daily|weekly|monthly)#', $l)) $crontab[] = $l;

$out = [
  'now' => time(),
  'timezone' => date_default_timezone_get(),
  'booted' => @filemtime(TMP . '/booted') ?: null,
  'crontab' => $crontab,
  'schedule' => is_array($schedule) ? array_values($schedule) : [],
  'scripts' => [],
];
foreach (glob(BASE . '/scripts/*', GLOB_ONLYDIR) as $dir) {
  if (!is_file("$dir/script")) continue;
  $name = basename($dir);
  $s = ['name' => $name, 'path' => "$dir/script", 'running' => null, 'log' => null];
  $pidfile = TMP . "/running/$name";
  if (is_file($pidfile)) {
    $pid = (int)trim((string)@file_get_contents($pidfile));
    $s['running'] = ['pid' => $pid, 'since' => filemtime($pidfile), 'alive' => $pid > 0 && is_dir("/proc/$pid")];
  }
  $log = TMP . "/tmpScripts/$name/log.txt";
  if (is_file($log)) $s['log'] = last_run($log);
  $out['scripts'][] = $s;
}
$out['downloads'] = downloads();
$out['appdata_backup'] = appdata_backup();
echo json_encode($out, JSON_UNESCAPED_SLASHES | JSON_INVALID_UTF8_SUBSTITUTE), "\n";
