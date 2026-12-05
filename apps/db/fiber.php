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

// 32 pooled Fibers and pre-opened PG connections per worker (8 workers = 256 PG connections, < 509 max_connections and < 1024 FD_SETSIZE).
const DB_FIBER_CONCURRENCY = 32;
const DB_FIBER_POLL_TIMEOUT_US = 1_000;

function db_pg_host(): string
{
    $host = getenv('BENCH_DB_HOST');
    return ($host === false || $host === '') ? '127.0.0.1' : $host;
}

/**
 * Opens one dedicated PostgreSQL connection and prepares the workload statements.
 *
 * @return array{conn: \PgSql\Connection, sock: resource}
 */
function db_pg_open(string $host): array
{
    $escaped = str_replace(['\\', "'"], ['\\\\', "\\'"], $host);
    $conn = pg_connect(
        "host='{$escaped}' port=5432 dbname=bench user=bench password=rapirabench",
        PGSQL_CONNECT_FORCE_NEW,
    );
    if ($conn === false) {
        throw new \RuntimeException("pg_connect failed for host {$host}");
    }
    if (pg_prepare($conn, 'world', 'SELECT id, randomnumber FROM world WHERE id = $1') === false) {
        throw new \RuntimeException('pg_prepare(world) failed: ' . pg_last_error($conn));
    }
    if (pg_prepare($conn, 'fortunes', 'SELECT id, message FROM fortune') === false) {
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
    // pg_connection_busy() resets PQsetnonblocking(0) in ext/pgsql/pgsql.c; set nonblocking before sending.
    stream_set_blocking($sock, false);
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

    // pg_connection_busy() calls PQconsumeInput() and PQisBusy() in one step (ext/pgsql/pgsql.c).
    do {
        \Fiber::suspend(['r', $sock]);
    } while (pg_connection_busy($conn));

    $res = pg_get_result($conn);
    // Drain until pg_get_result() returns false so the connection accepts the next async query.
    while (pg_get_result($conn) !== false) {
    }
    if ($res === false || pg_result_status($res) !== PGSQL_TUPLES_OK) {
        throw new \RuntimeException('pg_get_result failed: ' . pg_last_error($conn));
    }
    return $res;
}

/** @param resource $sock */
function db_fiber_world(\PgSql\Connection $conn, mixed $sock, int $id): string
{
    $res = db_pg_execute($conn, $sock, 'world', [(string) db_clamp_id($id)]);
    $row = pg_fetch_row($res);
    pg_free_result($res);
    if ($row === false) {
        throw new \RuntimeException('world row not found');
    }
    return json_encode(['id' => (int) $row[0], 'randomNumber' => (int) $row[1]], JSON_THROW_ON_ERROR);
}

/** @param resource $sock */
function db_fiber_queries(\PgSql\Connection $conn, mixed $sock, int $count, int $seed): string
{
    $rows = [];
    foreach (db_query_ids($count, $seed) as $id) {
        $res = db_pg_execute($conn, $sock, 'world', [(string) $id]);
        $row = pg_fetch_row($res);
        pg_free_result($res);
        if ($row === false) {
            throw new \RuntimeException('world row not found');
        }
        $rows[] = ['id' => (int) $row[0], 'randomNumber' => (int) $row[1]];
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
                $ex->writeHead(200, ['content-type' => ['text/plain']]);
                $ex->writeBody("ok\n");
                break;
            case '/db':
                parse_str(parse_url($req->target, PHP_URL_QUERY) ?: '', $q);
                $body = db_fiber_world($conn, $sock, (int) ($q['id'] ?? 1));
                if (!$ex->isCancelled()) {
                    $ex->writeHead(200, ['content-type' => ['application/json']]);
                    $ex->writeBody($body);
                }
                break;
            case '/queries':
                parse_str(parse_url($req->target, PHP_URL_QUERY) ?: '', $q);
                $body = db_fiber_queries($conn, $sock, (int) ($q['queries'] ?? 5), (int) ($q['seed'] ?? 1));
                if (!$ex->isCancelled()) {
                    $ex->writeHead(200, ['content-type' => ['application/json']]);
                    $ex->writeBody($body);
                }
                break;
            case '/fortunes':
                $body = db_fiber_fortunes($conn, $sock);
                if (!$ex->isCancelled()) {
                    $ex->writeHead(200, ['content-type' => ['text/html; charset=utf-8']]);
                    $ex->writeBody($body);
                }
                break;
            default:
                $ex->writeHead(404, ['content-type' => ['text/plain']]);
                $ex->writeBody("not found\n");
                break;
        }
    } catch (RapiraThrowable) {
        // Client vanished mid-response, routine at high concurrency.
    } catch (\Throwable) {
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
$host = db_pg_host();

/** @var list<\Fiber> $idle */
$idle = [];
for ($i = 0; $i < DB_FIBER_CONCURRENCY; $i++) {
    ['conn' => $conn, 'sock' => $sock] = db_pg_open($host);
    $fiber = new \Fiber(static function () use ($conn, $sock): void {
        while (true) {
            /** @var Exchange $ex */
            $ex = \Fiber::suspend();
            try {
                db_fiber_handle($ex, $conn, $sock);
            } finally {
                // Release the Exchange before parking so Rapira reclaims the unit at once.
                $ex = null;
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
        if (!$fiber->isTerminated()) {
            $idle[] = $fiber;
        }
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
        if ($closed || $idle === []) {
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
    // Wait indefinitely while draining; otherwise wake up to poll tryReceive().
    $ready = @stream_select($r, $w, $e, $closed ? null : 0, $closed ? null : DB_FIBER_POLL_TIMEOUT_US);
    if ($ready === false || $ready === 0) {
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
