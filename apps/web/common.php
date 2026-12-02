<?php
// Shared deterministic handlers for the mixed HTTP web workload.
// Both dispatcher.php and worker.php call these functions so responses stay byte-identical.

declare(strict_types=1);

const WEB_FORTUNES = [
    1 => 'fortune: No such file or directory',
    2 => 'A computer scientist is someone who fixes things that aren\'t broken.',
    3 => 'After enough decimal places, nobody gives a damn.',
    4 => 'A bad random number generator: 1, 1, 1, 1, 1, 4.33e+67, 1, 1, 1',
    5 => 'A computer program does what you tell it to do, not what you want it to do.',
    6 => 'Emacs is a nice operating system, but I prefer UNIX. — Tom Christaensen',
    7 => 'Any program that runs right is obsolete.',
    8 => 'A list is only as strong as its weakest link. — Donald Knuth',
    9 => 'Feature: A bug with seniority.',
    10 => 'Computers make very fast, very accurate mistakes.',
    11 => '<script>alert("This should not be displayed in a browser alert box.");</script>',
    12 => 'フレームワークのベンチマーク',
];

function web_item(int $id): string
{
    return json_encode([
        'id' => $id,
        'name' => 'item-' . $id,
        'category' => 'cat-' . ($id % 5),
        'price_cents' => 1000 + $id * 37,
        'in_stock' => true,
    ], JSON_THROW_ON_ERROR);
}

function web_echo(string $raw): string
{
    $data = json_decode($raw, true, 512, JSON_THROW_ON_ERROR);
    $total = 0;
    foreach ($data['items'] as $item) {
        $total += (int) $item['qty'];
    }
    return json_encode([
        'user' => (string) $data['user'],
        'items' => count($data['items']),
        'total_qty' => $total,
        'bytes' => strlen($raw),
    ], JSON_THROW_ON_ERROR);
}

function web_upload_summary(int $fields, int $files, int $bytes, string $crc32b): string
{
    return json_encode([
        'fields' => $fields,
        'files' => $files,
        'bytes' => $bytes,
        'crc32b' => $crc32b,
    ], JSON_THROW_ON_ERROR);
}

function web_fortunes(): string
{
    $rows = WEB_FORTUNES;
    $rows[0] = 'Additional fortune added at request time.';
    asort($rows);
    $out = "<!DOCTYPE html><html><head><title>Fortunes</title></head><body><table><tr><th>id</th><th>message</th></tr>";
    foreach ($rows as $id => $message) {
        $out .= '<tr><td>' . $id . '</td><td>' . htmlspecialchars($message, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8') . '</td></tr>';
    }
    return $out . "</table></body></html>\n";
}

function web_feed(): string
{
    $items = [];
    for ($i = 1; $i <= 200; $i++) {
        $items[] = [
            'id' => $i,
            'slug' => 'entry-' . $i,
            'title' => 'Benchmark feed item number ' . $i . ' for payload serialization and transfer',
            'summary' => 'Deterministic summary text describing item ' . $i . ' across categories and status buckets for compression testing.',
            'category' => 'cat-' . ($i % 5),
            'score' => 100 + ($i * 13) % 900,
            'tags' => ['php', 'rapira', 'http', 'bucket-' . ($i % 7)],
        ];
    }
    return json_encode(['count' => count($items), 'items' => $items], JSON_THROW_ON_ERROR);
}
