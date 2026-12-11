-- View trong default_catalog đọc từ Iceberg catalog. Ban đầu làm cho DAB (đã gỡ); nay Fusio (connection
-- api_views) và catalog của Data API Platform (DAP_CATALOG_SCHEMAS) dùng.
CREATE DATABASE IF NOT EXISTS default_catalog.api_views;

CREATE VIEW IF NOT EXISTS default_catalog.api_views.v_kpi_daily_by_province AS
SELECT call_date, province, total_calls, total_duration_sec
FROM iceberg_catalog.telecom.cdr_daily;

CREATE VIEW IF NOT EXISTS default_catalog.api_views.v_cdr_detail AS
SELECT call_id, call_date, call_time, province, caller_msisdn, duration_sec, call_type
FROM iceberg_catalog.telecom.cdr_detail;

CREATE VIEW IF NOT EXISTS default_catalog.api_views.v_caller_daily_usage AS
SELECT caller_msisdn, call_date,
       COUNT(*)          AS total_calls,
       SUM(duration_sec) AS total_duration_sec
FROM iceberg_catalog.telecom.cdr_detail
GROUP BY caller_msisdn, call_date;
