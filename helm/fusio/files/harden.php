<?php
/*
 * Siết Fusio sau migrate (giống job fusio-harden của docker compose). Chạy trong khoá, mỗi lần pod khởi động; chạy lại
 * nhiều lần không sao.
 *  HARDEN_REMOVE_SYSTEM=1  xoá hẳn connection System (Fusio tra connection không kiểm status -> xoá mềm không đủ)
 *  HARDEN_REDACT_LOG=1     trigger che Authorization/Cookie trong fusio_log + che các dòng cũ
 */
chdir('/var/www/html/fusio');
require 'vendor/autoload.php';
$container = require 'container.php';
$conn = $container->get(\Doctrine\DBAL\Connection::class);

if (getenv('HARDEN_REMOVE_SYSTEM') === '1') {
    $n = $conn->executeStatement("DELETE FROM fusio_connection WHERE class = 'Fusio.Impl.Connection.System'");
    echo "[fusio-k8s] harden: xoa connection System: {$n} dong\n";
}

if (getenv('HARDEN_REDACT_LOG') === '1') {
    $redact = <<<'SQL'
REGEXP_REPLACE(%s, '^(Authorization|Cookie): .*$', '$1: <redacted>', 1, 0, 'm')
SQL;
    // Đã có trigger thì thôi: UPDATE quét cả fusio_log, chạy ở mỗi lần pod khởi động (trong khoá) là rollout chậm
    $exists = (int) $conn->fetchOne(
        "SELECT COUNT(*) FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = DATABASE() AND TRIGGER_NAME = 'fusio_log_redact'"
    );
    if ($exists) {
        echo "[fusio-k8s] harden: trigger fusio_log_redact da co\n";
        exit(0);
    }
    // Cần log_bin_trust_function_creators=ON (hoặc SUPER) khi DB bật binlog: lỗi ở đây thì pod không lên, cố ý
    $conn->executeStatement(
        'CREATE TRIGGER fusio_log_redact BEFORE INSERT ON fusio_log FOR EACH ROW SET NEW.header = '
        . sprintf($redact, 'NEW.header')
    );
    $n = $conn->executeStatement(
        'UPDATE fusio_log SET header = ' . sprintf($redact, 'header')
        . " WHERE header LIKE '%Authorization: %' OR header LIKE '%Cookie: %'"
    );
    echo "[fusio-k8s] harden: trigger fusio_log_redact da tao, che token trong {$n} dong log cu\n";
}
