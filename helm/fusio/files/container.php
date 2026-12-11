<?php
/*
 * Đè resources/container.php của image (nạp sau container của framework/impl nên định nghĩa ở đây thắng).
 * Giữ nguyên phần gốc, chỉ thêm: cache file của PSX có tuổi tối đa FUSIO_CACHE_TTL giây.
 *
 * Vì sao: Fusio cache bảng định tuyến (psx-routing-collection) trong cache/ của từng pod. Tạo/sửa/xoá operation
 * hoặc schema chỉ xoá cache của pod nhận request đó (CacheInvalidateListener). Image gốc để tuổi = 0 (vĩnh viễn)
 * -> các pod còn lại trả 404 cho API mới cho đến khi khởi động lại. Có TTL thì sau tối đa TTL giây mọi pod đều thấy.
 *
 * FUSIO_OFFLINE=1: gỡ nguồn generator sdkgen.app. Không cấu hình gì thì mỗi lần sinh tài liệu (spec-openapi,
 * spec-typeapi, SDK) PSX vẫn GET https://api.sdkgen.app/types để liệt kê generator từ xa và không bắt lỗi kết nối:
 * mạng DROP thì request treo, mạng từ chối thì 500. Gỡ đi thì chỉ còn generator cục bộ (LocalRepository...).
 */

use Fusio\Engine\Adapter\ServiceBuilder;
use PSX\Api\Repository\SDKgenRepository;
use PSX\Framework\Dependency\Configurator;
use Symfony\Component\Cache\Adapter\FilesystemAdapter;
use Symfony\Component\DependencyInjection\Loader\Configurator\ContainerConfigurator;

use function Symfony\Component\DependencyInjection\Loader\Configurator\param;

return static function (ContainerConfigurator $container) {
    $services = ServiceBuilder::build($container);
    $services = Configurator::services($services);

    $services->set(FilesystemAdapter::class)
        ->args(['psx', (int) (getenv('FUSIO_CACHE_TTL') ?: 0), param('psx_path_cache')]);

    if (getenv('FUSIO_OFFLINE') === '1') {
        $services->remove(SDKgenRepository::class);
    }
};
