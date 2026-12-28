<?php
// Shared PostgreSQL queries and response formatters for the read-only DB workload.
// Both dispatcher.php and worker.php call these functions so responses stay byte-identical.

declare(strict_types=1);

const DB_NAME = 'bench';
const DB_USER = 'bench';
const DB_PASS = 'rapirabench';
const DB_SQL_WORLD = 'SELECT id, randomnumber FROM world WHERE id = ';
const DB_SQL_FORTUNES = 'SELECT id, message FROM fortune';

function db_open(): array
{
    $host = getenv('BENCH_DB_HOST');
    if ($host === false || $host === '') {
        $host = '127.0.0.1';
    }
    // Each worker thread keeps one PDO instance and its prepared statements open for the worker loop lifetime.
    $pdo = new PDO(
        'pgsql:host=' . $host . ';port=5432;dbname=' . DB_NAME,
        DB_USER,
        DB_PASS,
        [
            PDO::ATTR_ERRMODE => PDO::ERRMODE_EXCEPTION,
            PDO::ATTR_DEFAULT_FETCH_MODE => PDO::FETCH_ASSOC,
            PDO::ATTR_EMULATE_PREPARES => false,
        ]
    );
    return [
        'pdo' => $pdo,
        'world' => $pdo->prepare(DB_SQL_WORLD . '?'),
        'fortunes' => $pdo->prepare(DB_SQL_FORTUNES),
    ];
}

function db_clamp_id(int $id): int
{
    if ($id < 1) {
        return 1;
    }
    if ($id > 10000) {
        return 10000;
    }
    return $id;
}

function db_query_ids(int $count, int $seed): array
{
    $count = max(1, min(500, $count));
    $seed = max(1, $seed);
    $ids = [];
    for ($i = 0; $i < $count; $i++) {
        $ids[] = (($seed * 197 + $i * 997) % 10000) + 1;
    }
    return $ids;
}

function db_fortunes_html(array $rows): string
{
    $rows[0] = 'Additional fortune added at request time.';
    asort($rows);
    $out = '<!DOCTYPE html><html><head><title>Fortunes</title></head><body><table><tr><th>id</th><th>message</th></tr>';
    foreach ($rows as $id => $message) {
        $out .= '<tr><td>' . $id . '</td><td>' . htmlspecialchars((string) $message, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8') . '</td></tr>';
    }
    return $out . "</table></body></html>\n";
}

function db_handle_world(array $db, int $id): string
{
    $stmt = $db['world'];
    $stmt->execute([db_clamp_id($id)]);
    $row = $stmt->fetch();
    return json_encode(['id' => (int) $row['id'], 'randomNumber' => (int) $row['randomnumber']], JSON_THROW_ON_ERROR);
}

function db_handle_queries(array $db, int $count, int $seed): string
{
    $stmt = $db['world'];
    $rows = [];
    foreach (db_query_ids($count, $seed) as $id) {
        $stmt->execute([$id]);
        $row = $stmt->fetch();
        $rows[] = ['id' => (int) $row['id'], 'randomNumber' => (int) $row['randomnumber']];
    }
    return json_encode($rows, JSON_THROW_ON_ERROR);
}

function db_handle_fortunes(array $db): string
{
    $stmt = $db['fortunes'];
    $stmt->execute();
    $rows = $stmt->fetchAll(PDO::FETCH_KEY_PAIR);
    return db_fortunes_html($rows);
}
