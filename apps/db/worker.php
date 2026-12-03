<?php
// Read-only PostgreSQL workload, worker mode.

declare(strict_types=1);

require_once __DIR__ . '/common.php';

$db = null;

$handler = static function () use (&$db): void {
    $path = parse_url($_SERVER['REQUEST_URI'] ?? '/', PHP_URL_PATH) ?: '/';
    switch ($path) {
        case '/':
            header('Content-Type: text/plain');
            echo "ok\n";
            return;
        case '/db':
            $db ??= db_open();
            header('Content-Type: application/json');
            echo db_handle_world($db, (int) ($_GET['id'] ?? 1));
            return;
        case '/queries':
            $db ??= db_open();
            header('Content-Type: application/json');
            echo db_handle_queries($db, (int) ($_GET['queries'] ?? 5), (int) ($_GET['seed'] ?? 1));
            return;
        case '/fortunes':
            $db ??= db_open();
            header('Content-Type: text/html; charset=utf-8');
            echo db_handle_fortunes($db);
            return;
        default:
            http_response_code(404);
            header('Content-Type: text/plain');
            echo "not found\n";
            return;
    }
};

while (\Rapira\handle_request($handler)) {
}
