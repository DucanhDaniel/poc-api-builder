-- User dùng chung cho Data API (FastAPI, Fusio, Data API Platform): chỉ SELECT, gắn resource group riêng.
CREATE USER IF NOT EXISTS 'api_reader'@'%' IDENTIFIED BY '__API_READER_PASSWORD__';
ALTER USER 'api_reader'@'%' IDENTIFIED BY '__API_READER_PASSWORD__';

-- View trong default_catalog.api_views (Fusio, catalog của Data API Platform)
GRANT SELECT ON ALL VIEWS IN DATABASE api_views TO USER 'api_reader'@'%';

-- Bảng Iceberg (FastAPI đọc thẳng 3 cấp iceberg_catalog.telecom.*)
GRANT USAGE ON CATALOG iceberg_catalog TO USER 'api_reader'@'%';
SET CATALOG iceberg_catalog;
GRANT SELECT ON ALL TABLES IN DATABASE telecom TO USER 'api_reader'@'%';
SET CATALOG default_catalog;

-- User riêng cho OpenMetadata (connector StarRocks đọc metadata qua information_schema).
-- Tách khỏi api_reader để không mở rộng quyền của user mà API dùng.
-- information_schema của catalog Iceberg cũng cần SELECT, thiếu thì lỗi 5203 "SELECT privilege(s) on TABLE tables".
CREATE USER IF NOT EXISTS 'om_reader'@'%' IDENTIFIED BY '__OM_READER_PASSWORD__';
ALTER USER 'om_reader'@'%' IDENTIFIED BY '__OM_READER_PASSWORD__';
GRANT USAGE ON CATALOG iceberg_catalog TO USER 'om_reader'@'%';
SET CATALOG iceberg_catalog;
GRANT SELECT ON ALL TABLES IN DATABASE telecom TO USER 'om_reader'@'%';
GRANT SELECT ON ALL TABLES IN DATABASE information_schema TO USER 'om_reader'@'%';
SET CATALOG default_catalog;

-- User cho người xem dữ liệu bằng DBeaver/SQL client: chỉ SELECT, tách khỏi api_reader (API) và om_reader (OM).
-- Cần SELECT trên information_schema của catalog Iceberg để DBeaver duyệt được danh sách bảng.
CREATE USER IF NOT EXISTS 'data_viewer'@'%' IDENTIFIED BY '__DATA_VIEWER_PASSWORD__';
ALTER USER 'data_viewer'@'%' IDENTIFIED BY '__DATA_VIEWER_PASSWORD__';
GRANT SELECT ON ALL VIEWS IN DATABASE api_views TO USER 'data_viewer'@'%';
GRANT USAGE ON CATALOG iceberg_catalog TO USER 'data_viewer'@'%';
SET CATALOG iceberg_catalog;
GRANT SELECT ON ALL TABLES IN DATABASE telecom TO USER 'data_viewer'@'%';
GRANT SELECT ON ALL TABLES IN DATABASE information_schema TO USER 'data_viewer'@'%';
SET CATALOG default_catalog;

-- Cô lập tải: query của API không chiếm hết cluster khi có ad-hoc nặng chạy song song.
CREATE RESOURCE GROUP rg_data_api
TO (user = 'api_reader')
WITH (
  'cpu_weight'        = '4',
  'mem_limit'         = '30%',
  'concurrency_limit' = '20'
);
