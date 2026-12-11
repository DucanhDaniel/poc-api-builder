<?php
/*
 * with-lock.php <tên khoá> <số giây chờ> <lệnh>
 *
 * Giữ GET_LOCK của MySQL trong lúc chạy <lệnh>. Nhiều pod khởi động cùng lúc (cài mới, scale, rollout) thì chỉ một
 * pod migrate / tạo admin / harden; các pod sau chờ khoá rồi thấy DB đã xong và bỏ qua.
 * Khoá gắn với phiên DB: pod chết giữa chừng thì MySQL tự nhả khoá, không kẹt như file lock hay bảng cờ.
 * Dùng chính kết nối DBAL của Fusio (FUSIO_CONNECTION), không cần cấu hình riêng.
 */
[, $name, $timeout, $cmd] = $argv;

chdir('/var/www/html/fusio');
require 'vendor/autoload.php';
$container = require 'container.php';
$conn = $container->get(\Doctrine\DBAL\Connection::class);

fwrite(STDOUT, "[fusio-k8s] cho khoa {$name} (toi da {$timeout}s)\n");
if ((int) $conn->fetchOne('SELECT GET_LOCK(?, ?)', [$name, (int) $timeout]) !== 1) {
    fwrite(STDERR, "[fusio-k8s] khong lay duoc khoa {$name} sau {$timeout}s\n");
    exit(1);
}
fwrite(STDOUT, "[fusio-k8s] da giu khoa {$name}\n");

passthru($cmd, $code);

$conn->fetchOne('SELECT RELEASE_LOCK(?)', [$name]);
exit($code);
