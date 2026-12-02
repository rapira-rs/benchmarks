<?php
// Read-only PostgreSQL workload, dispatcher mode.

declare(strict_types=1);

require_once __DIR__ . '/common.php';

use Rapira\Exception\ClosedException;
use Rapira\Exception\RapiraThrowable;

$d = \Rapira\get_dispatcher();
$db = null;

while (true) {
    try {
        $ex = $d->receive();
        $req = $ex->getRequest();
        $path = parse_url($req->target, PHP_URL_PATH) ?: '/';
        switch ($path) {
            case '/':
                $ex->writeHead(200, ['content-type' => ['text/plain']]);
                $ex->writeBody("ok\n");
                break;
            case '/db':
                $db ??= db_open();
                parse_str(parse_url($req->target, PHP_URL_QUERY) ?: '', $q);
                $ex->writeHead(200, ['content-type' => ['application/json']]);
                $ex->writeBody(db_handle_world($db, (int) ($q['id'] ?? 1)));
                break;
            case '/queries':
                $db ??= db_open();
                parse_str(parse_url($req->target, PHP_URL_QUERY) ?: '', $q);
                $ex->writeHead(200, ['content-type' => ['application/json']]);
                $ex->writeBody(db_handle_queries($db, (int) ($q['queries'] ?? 5), (int) ($q['seed'] ?? 1)));
                break;
            case '/fortunes':
                $db ??= db_open();
                $ex->writeHead(200, ['content-type' => ['text/html; charset=utf-8']]);
                $ex->writeBody(db_handle_fortunes($db));
                break;
            default:
                $ex->writeHead(404, ['content-type' => ['text/plain']]);
                $ex->writeBody("not found\n");
                break;
        }
    } catch (ClosedException) {
        break;
    } catch (RapiraThrowable) {
        // Client vanished mid-response, routine at high concurrency.
    }
}
