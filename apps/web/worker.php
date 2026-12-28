<?php
// Mixed HTTP web workload, worker mode.

declare(strict_types=1);

require_once __DIR__ . '/common.php';

$handler = static function (): void {
    $path = parse_url($_SERVER['REQUEST_URI'] ?? '/', PHP_URL_PATH) ?: '/';
    switch ($path) {
        case '/':
            header('Content-Type: text/plain');
            echo "ok\n";
            return;
        case '/api/item':
            header('Content-Type: application/json');
            echo web_item((int) ($_GET['id'] ?? 1));
            return;
        case '/api/echo':
            header('Content-Type: application/json');
            echo web_echo((string) file_get_contents('php://input'));
            return;
        case '/api/upload':
            if (empty($_FILES)) {
                http_response_code(400);
                header('Content-Type: text/plain');
                echo "expected multipart\n";
                return;
            }
            $bytes = 0;
            $hash = hash_init('crc32b');
            $files = 0;
            foreach ($_FILES as $file) {
                if (($file['error'] ?? UPLOAD_ERR_NO_FILE) !== UPLOAD_ERR_OK) {
                    http_response_code(400);
                    header('Content-Type: text/plain');
                    echo "upload failed\n";
                    return;
                }
                $files++;
                $bytes += (int) filesize($file['tmp_name']);
                hash_update_file($hash, $file['tmp_name']);
            }
            $crc = hash_final($hash);
            header('Content-Type: application/json');
            echo web_upload_summary(count($_POST), $files, $bytes, $crc);
            return;
        case '/fortunes':
            header('Content-Type: text/html; charset=utf-8');
            echo web_fortunes();
            return;
        case '/api/feed':
            header('Content-Type: application/json');
            echo web_feed();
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
