<?php
/*
 * Đặt hạn mức của 2 rate có sẵn của Fusio theo values (rateLimits.*). Rỗng = không đụng.
 *  RATE_DEFAULT    rate "Default":           mọi app/user đã xác thực (mặc định Fusio 3600/PT1H)
 *  RATE_ANONYMOUS  rate "Default-Anonymous": gọi không token, tính theo IP (mặc định Fusio 900/PT1H)
 * Giá trị:
 *   "off"                  tắt rate (status = 0). Đây là cách duy nhất để KHÔNG chạy COUNT trên fusio_log.
 *   "<số>/<ISO 8601>"      bật với hạn mức đó, vd "3600/PT1H".
 *
 * Vì sao "off" chứ không đặt số thật cao: Service\Rate\Limiter::assertLimit với mọi request tìm rate áp dụng
 * (fusio_rate_allocation join fusio_rate, status = 1). Có rate là chạy
 *   SELECT COUNT(*) FROM fusio_log WHERE tenant/user (hoặc ip) AND date BETWEEN now - timespan AND now
 * dù hạn mức cao đến đâu. Không có rate nào khớp thì return trước câu COUNT.
 * Rate riêng gắn cho app/operation cụ thể vẫn có hiệu lực (và vẫn COUNT) cho đúng phạm vi đó.
 *
 * Chart là nguồn sự thật: sửa 2 rate này trên giao diện sẽ bị ghi đè ở lần pod khởi động sau.
 */
chdir('/var/www/html/fusio');
require 'vendor/autoload.php';
$container = require 'container.php';
$conn = $container->get(\Doctrine\DBAL\Connection::class);

foreach (['Default' => getenv('RATE_DEFAULT'), 'Default-Anonymous' => getenv('RATE_ANONYMOUS')] as $name => $spec) {
    if ($spec === false || $spec === '') {
        continue;
    }
    if ($spec === 'off') {
        $n = $conn->executeStatement('UPDATE fusio_rate SET status = 0 WHERE name = ?', [$name]);
        echo "[fusio-k8s] rate {$name} = off ({$n} dong doi)\n";
        continue;
    }
    if (!preg_match('#^(\d+)/(P[0-9A-Z]+)$#', $spec, $m)) {
        fwrite(STDERR, "[fusio-k8s] rate {$name}: sai dang '{$spec}', can 'off' hoac '<so>/<ISO 8601>' vd 3600/PT1H\n");
        exit(1);
    }
    $n = $conn->executeStatement(
        'UPDATE fusio_rate SET status = 1, rate_limit = ?, timespan = ? WHERE name = ?',
        [(int) $m[1], $m[2], $name]
    );
    echo "[fusio-k8s] rate {$name} = {$m[1]}/{$m[2]} ({$n} dong doi)\n";
}
