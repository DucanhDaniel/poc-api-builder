<?php
/*
 * Danh sách adapter Fusio được bật (mount đè /var/www/html/fusio/provider.php của image).
 *
 * Chỉ giữ SQL: nhu cầu hiện tại là API đọc StarRocks. Ai có quyền backend.action tạo được action của
 * MỌI adapter được bật, nên mỗi adapter dưới đây là quyền mà role DataEngineer có trên server Fusio:
 *   Cli (CLI-Processor)         chạy lệnh shell trong container
 *   Php (PHP-Processor/Sandbox) chạy file PHP
 *   File (File-Processor)       đọc file bất kỳ theo đường dẫn tuyệt đối (vd .env có mật khẩu DB)
 *   Worker, Fcgi                chạy code qua worker / FastCGI
 *   Util (Util-Template)        Twig không sandbox: chuỗi tên hàm PHP trong map/filter vẫn chạy (Twig 3.30
 *                               chỉ báo deprecated) -> chạy lệnh shell
 *   Http, Soap, GraphQL         gọi mọi dịch vụ nội bộ từ container Fusio (vd WebHDFS không xác thực)
 *   Ai, SdkFabric, Smtp, Stripe, Amqp, Beanstalk, Elasticsearch, Memcache, Mongodb, Redis: chưa cần
 *
 * Bật lại adapter nào thì cân nhắc như trên. Nâng phiên bản Fusio: so với provider.php của image mới.
 * Đổi file này phải tạo lại container fusio (cache DI dựng lúc khởi động, không theo dõi file này).
 */
return [
    \Fusio\Adapter\Sql\Adapter::class,
];
