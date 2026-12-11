-- Iceberg catalog qua Hive Metastore, dữ liệu trên HDFS.
CREATE EXTERNAL CATALOG IF NOT EXISTS iceberg_catalog
COMMENT 'Lakehouse Iceberg (HMS + HDFS)'
PROPERTIES (
  "type"                 = "iceberg",
  "iceberg.catalog.type" = "hive",
  "hive.metastore.uris"  = "thrift://hive-metastore:9083"
);

CREATE DATABASE IF NOT EXISTS iceberg_catalog.telecom
PROPERTIES ("location" = "hdfs://namenode:8020/warehouse/telecom.db");

-- Chi tiết cuộc gọi: nguồn cho API 2 (phân trang keyset) và API 3 (truy vấn nặng).
-- Cột partition phải đứng cuối.
CREATE TABLE IF NOT EXISTS iceberg_catalog.telecom.cdr_detail (
  call_id       BIGINT,
  call_time     DATETIME,
  province      VARCHAR(64),
  caller_msisdn VARCHAR(16),
  callee_msisdn VARCHAR(16),
  duration_sec  INT,
  call_type     VARCHAR(8),
  call_date     DATE
)
PARTITION BY (call_date)
PROPERTIES ("file_format" = "parquet", "compression_codec" = "zstd");

-- Tổng hợp theo ngày/tỉnh: nguồn cho API 1 (tra cứu nhỏ)
CREATE TABLE IF NOT EXISTS iceberg_catalog.telecom.cdr_daily (
  province           VARCHAR(64),
  total_calls        BIGINT,
  total_duration_sec BIGINT,
  call_date          DATE
)
PARTITION BY (call_date)
PROPERTIES ("file_format" = "parquet", "compression_codec" = "zstd");
