<?php
// Read-only PostgreSQL workload, multi-unit Fiber dispatcher mode.
// Uses pooled Fibers paired 1:1 with pre-opened ext-pgsql connections so every
// PostgreSQL socket stays below FD_SETSIZE (1024) and Fibers avoid per-request
// 2 MiB C-stack mmap/munmap churn.

declare(strict_types=1);

require_once __DIR__ . '/common.php';

use Rapira\Exception\ClosedException;
use Rapira\Exception\RapiraThrowable;
use Rapira\Http\Exchange;
use Rapira\LogLevel;

// Default 32 pooled Fibers and pre-opened PG connections per worker (8 workers = 256 PG connections, < 509 max_connections and < 1024 FD_SETSIZE).
const DB_FIBER_DEFAULT_CONCURRENCY = 32;
const DB_FIBER_POLL_TIMEOUT_US = 1_000;

/**
 * Opens one dedicated PostgreSQL connection and prepares the workload statements.
 *
 * @return array{conn: \PgSql\Connection, sock: resource}
 */
function db_pg_open(string $host): array
{
    $escaped = str_replace(['\\', "'"], ['\\\\', "\\'"], $host);
    $conn = pg_connect(
        "host='{$escaped}' port=5432 dbname=" . DB_NAME . ' user=' . DB_USER . ' password=' . DB_PASS,
        PGSQL_CONNECT_FORCE_NEW,
    );
    if ($conn === false) {
        throw new \RuntimeException("pg_connect failed for host {$host}");
    }
    if (pg_prepare($conn, 'world', DB_SQL_WORLD . '$1') === false) {
        throw new \RuntimeException('pg_prepare(world) failed: ' . pg_last_error($conn));
    }
    if (pg_prepare($conn, 'fortunes', DB_SQL_FORTUNES) === false) {
        throw new \RuntimeException('pg_prepare(fortunes) failed: ' . pg_last_error($conn));
    }
    $sock = pg_socket($conn);
    if ($sock === false) {
        throw new \RuntimeException('pg_socket failed');
    }
    return ['conn' => $conn, 'sock' => $sock];
}

/**
 * Executes a prepared statement asynchronously inside the current Fiber.
 *
 * @param resource $sock
 * @param list<string> $params
 */
function db_pg_execute(\PgSql\Connection $conn, mixed $sock, string $stmt, array $params): \PgSql\Result
{
    // ext/pgsql php_pgsql_fd_set_option() passes the bool straight to PQsetnonblocking(pgsql, value)
    // without inverting it, and pg_connection_busy() resets it to 0 on return; true sets nonblocking mode (1).
    stream_set_blocking($sock, true);
    $sent = pg_send_execute($conn, $stmt, $params);
    if ($sent === false) {
        throw new \RuntimeException('pg_send_execute failed: ' . pg_last_error($conn));
    }
    while ($sent === 0) {
        \Fiber::suspend(['w', $sock]);
        $sent = pg_flush($conn);
        if ($sent === false) {
            throw new \RuntimeException('pg_flush failed: ' . pg_last_error($conn));
        }
    }

    // Wait for the first readable event, then check pg_connection_busy() before every pg_get_result()
    // so a trailing ReadyForQuery split across TCP packets never blocks the worker thread.
    \Fiber::suspend(['r', $sock]);
    $res = false;
    while (true) {
        while (pg_connection_busy($conn)) {
            \Fiber::suspend(['r', $sock]);
        }
        $next = pg_get_result($conn);
        if ($next === false) {
            break;
        }
        if ($res !== false) {
            pg_free_result($res);
        }
        $res = $next;
    }
    if ($res === false || pg_result_status($res) !== PGSQL_TUPLES_OK) {
        if ($res !== false) {
            pg_free_result($res);
        }
        throw new \RuntimeException('pg_get_result failed: ' . pg_last_error($conn));
    }
    return $res;
}

/**
 * @param resource $sock
 * @return array{id: int, randomNumber: int}
 */
function db_fiber_world_row(\PgSql\Connection $conn, mixed $sock, int $id): array
{
    $res = db_pg_execute($conn, $sock, 'world', [(string) $id]);
    $row = pg_fetch_row($res);
    pg_free_result($res);
    if ($row === false) {
        throw new \RuntimeException('world row not found');
    }
    return ['id' => (int) $row[0], 'randomNumber' => (int) $row[1]];
}

/** @param resource $sock */
function db_fiber_world(\PgSql\Connection $conn, mixed $sock, int $id): string
{
    return json_encode(db_fiber_world_row($conn, $sock, db_clamp_id($id)), JSON_THROW_ON_ERROR);
}

/** @param resource $sock */
function db_fiber_queries(\PgSql\Connection $conn, mixed $sock, int $count, int $seed): string
{
    $rows = [];
    foreach (db_query_ids($count, $seed) as $id) {
        $rows[] = db_fiber_world_row($conn, $sock, $id);
    }
    return json_encode($rows, JSON_THROW_ON_ERROR);
}

/** @param resource $sock */
function db_fiber_fortunes(\PgSql\Connection $conn, mixed $sock): string
{
    $res = db_pg_execute($conn, $sock, 'fortunes', []);
    $rows = [];
    while (($row = pg_fetch_row($res)) !== false) {
        $rows[(int) $row[0]] = (string) $row[1];
    }
    pg_free_result($res);
    return db_fortunes_html($rows);
}

/** @param resource $sock */
function db_fiber_handle(Exchange $ex, \PgSql\Connection $conn, mixed $sock): void
{
    try {
        $req = $ex->getRequest();
        $path = parse_url($req->target, PHP_URL_PATH) ?: '/';
        switch ($path) {
            case '/':
                $status = 200;
                $type = 'text/plain';
                $body = "ok\n";
                break;
            case '/db':
                parse_str(parse_url($req->target, PHP_URL_QUERY) ?: '', $q);
                $status = 200;
                $type = 'application/json';
                $body = db_fiber_world($conn, $sock, (int) ($q['id'] ?? 1));
                break;
            case '/queries':
                parse_str(parse_url($req->target, PHP_URL_QUERY) ?: '', $q);
                $status = 200;
                $type = 'application/json';
                $body = db_fiber_queries($conn, $sock, (int) ($q['queries'] ?? 5), (int) ($q['seed'] ?? 1));
                break;
            case '/fortunes':
                $status = 200;
                $type = 'text/html; charset=utf-8';
                $body = db_fiber_fortunes($conn, $sock);
                break;
            default:
                $status = 404;
                $type = 'text/plain';
                $body = "not found\n";
                break;
        }
        if (!$ex->isCancelled()) {
            $ex->writeHead($status, ['content-type' => [$type]]);
            $ex->writeBody($body);
        }
    } catch (RapiraThrowable) {
        // Client vanished mid-response, routine at high concurrency.
    } catch (\Throwable $e) {
        \Rapira\log($e->getMessage(), LogLevel::Error);
        if (!$ex->isFinalized()) {
            try {
                $ex->writeHead(500, ['content-type' => ['text/plain']]);
                $ex->writeBody("internal error\n");
            } catch (RapiraThrowable) {
            }
        }
    }
}

/** @var \Rapira\Http\HttpDispatcher $d */
$d = \Rapira\get_dispatcher();
$host = getenv('BENCH_DB_HOST') ?: '127.0.0.1';
$rawConcurrency = getenv('BENCH_DB_FIBER_CONCURRENCY');
$concurrency = $rawConcurrency !== false && $rawConcurrency !== '' ? (int) $rawConcurrency : DB_FIBER_DEFAULT_CONCURRENCY;
if ($concurrency < 1) {
    throw new \RuntimeException("BENCH_DB_FIBER_CONCURRENCY must be at least 1, got {$rawConcurrency}");
}

/** @var list<\Fiber> $idle */
$idle = [];
for ($i = 0; $i < $concurrency; $i++) {
    ['conn' => $conn, 'sock' => $sock] = db_pg_open($host);
    $fiber = new \Fiber(static function () use ($host, $conn, $sock): void {
        while (true) {
            /** @var Exchange $ex */
            $ex = \Fiber::suspend();
            try {
                db_fiber_handle($ex, $conn, $sock);
            } finally {
                // Release the Exchange before parking so Rapira reclaims the unit at once.
                $ex = null;
            }
            if (pg_connection_status($conn) !== PGSQL_CONNECTION_OK) {
                @pg_close($conn);
                // Reopen right after closing so Linux reuses the freed FD below FD_SETSIZE.
                ['conn' => $conn, 'sock' => $sock] = db_pg_open($host);
            }
        }
    });
    $fiber->start();
    $idle[] = $fiber;
}

/** @var array<int, resource> $reads */
$reads = [];
/** @var array<int, resource> $writes */
$writes = [];
/** @var array<int, \Fiber> $waiters */
$waiters = [];

$active = 0;
$closed = false;

$step = static function (\Fiber $fiber, mixed $value = null) use (&$active, &$idle, &$reads, &$writes, &$waiters): void {
    $wait = $fiber->resume($value);
    if ($wait === null) {
        $active--;
        $idle[] = $fiber;
        return;
    }
    [$op, $stream] = $wait;
    $id = (int) $stream;
    if ($op === 'r') {
        $reads[$id] = $stream;
    } else {
        $writes[$id] = $stream;
    }
    $waiters[$id] = $fiber;
};

$dispatch = static function (Exchange $ex) use (&$active, &$idle, $step): void {
    $active++;
    $step(array_pop($idle), $ex);
};

while (true) {
    if ($active === 0) {
        if ($closed) {
            break;
        }
        try {
            $dispatch($d->receive());
        } catch (ClosedException) {
            break;
        }
    }

    if (!$closed) {
        try {
            while ($idle !== [] && ($ex = $d->tryReceive()) !== null) {
                $dispatch($ex);
                // Clear outer reference so a cancelled 32nd unit drops when its Fiber parks.
                $ex = null;
            }
        } catch (ClosedException) {
            // Stop accepting new units and drain the active Fibers below.
            $closed = true;
        }
    }

    if ($active === 0) {
        continue;
    }

    $r = $reads;
    $w = $writes;
    $e = [];
    // Wait indefinitely while draining or saturated; otherwise wake up to poll tryReceive().
    $block = $closed || $idle === [];
    error_clear_last();
    $ready = @stream_select($r, $w, $e, $block ? null : 0, $block ? null : DB_FIBER_POLL_TIMEOUT_US);
    if ($ready === false) {
        $err = error_get_last();
        error_clear_last();
        if ($err !== null && (str_contains($err['message'], '[4]:') || str_contains($err['message'], 'Interrupted system call'))) {
            // Interrupted system call (EINTR) on signal delivery; retry and check ClosedException.
            continue;
        }
        throw new \RuntimeException($err['message'] ?? 'stream_select failed');
    }
    if ($ready === 0) {
        continue;
    }

    foreach ($r as $stream) {
        $id = (int) $stream;
        $fiber = $waiters[$id];
        unset($reads[$id], $waiters[$id]);
        $step($fiber);
    }
    foreach ($w as $stream) {
        $id = (int) $stream;
        $fiber = $waiters[$id];
        unset($writes[$id], $waiters[$id]);
        $step($fiber);
    }
}
