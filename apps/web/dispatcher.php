<?php
// Mixed HTTP web workload, dispatcher mode.

declare(strict_types=1);

require_once __DIR__ . '/common.php';

use Rapira\Exception\ClosedException;
use Rapira\Exception\RapiraThrowable;
use Rapira\Http\Multipart;

$d = \Rapira\get_dispatcher();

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
            case '/api/item':
                parse_str(parse_url($req->target, PHP_URL_QUERY) ?: '', $q);
                $ex->writeHead(200, ['content-type' => ['application/json']]);
                $ex->writeBody(web_item((int) ($q['id'] ?? 1)));
                break;
            case '/api/echo':
                $raw = is_string($req->body) ? $req->body : '';
                $ex->writeHead(200, ['content-type' => ['application/json']]);
                $ex->writeBody(web_echo($raw));
                break;
            case '/api/upload':
                if (!$req->body instanceof Multipart) {
                    $ex->writeHead(400, ['content-type' => ['text/plain']]);
                    $ex->writeBody("expected multipart\n");
                    break;
                }
                $bytes = 0;
                $hash = hash_init('crc32b');
                foreach ($req->body->files as $file) {
                    $bytes += (int) filesize($file->tmpPath);
                    hash_update_file($hash, $file->tmpPath);
                }
                $crc = hash_final($hash);
                $ex->writeHead(200, ['content-type' => ['application/json']]);
                $ex->writeBody(web_upload_summary(count($req->body->fields), count($req->body->files), $bytes, $crc));
                break;
            case '/fortunes':
                $ex->writeHead(200, ['content-type' => ['text/html; charset=utf-8']]);
                $ex->writeBody(web_fortunes());
                break;
            case '/api/feed':
                $ex->writeHead(200, ['content-type' => ['application/json']]);
                $ex->writeBody(web_feed());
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
