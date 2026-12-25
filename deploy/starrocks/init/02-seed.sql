-- __SEED_ROWS__ được run.sh thay bằng biến môi trường SEED_ROWS. Dữ liệu tổng hợp, không có PII thật.
SET query_timeout = 3600;

INSERT INTO iceberg_catalog.telecom.cdr_detail
  (call_id, call_time, province, caller_msisdn, callee_msisdn, duration_sec, call_type, call_date)
SELECT
  g,
  ts,
  ['Ha Noi', 'Ho Chi Minh', 'Da Nang', 'Hai Phong', 'Can Tho',
   'Nghe An', 'Thanh Hoa', 'Dong Nai', 'Binh Duong', 'Khanh Hoa'][CAST(g % 10 AS INT) + 1],
  concat('849', lpad(CAST((g * 7919) % 50000 AS VARCHAR), 7, '0')),
  concat('848', lpad(CAST((g * 104729) % 200000 AS VARCHAR), 7, '0')),
  CAST((g * 37) % 600 + 1 AS INT),
  ['VOICE', 'VOICE', 'SMS'][CAST(g % 3 AS INT) + 1],
  to_date(ts)
FROM (
  SELECT generate_series AS g,
         seconds_add(CAST('2025-01-01 00:00:00' AS DATETIME),
                     CAST(generate_series * (31535999 / __SEED_ROWS__) AS INT)) AS ts
  FROM TABLE(generate_series(1, __SEED_ROWS__))
) s;

INSERT INTO iceberg_catalog.telecom.cdr_daily (province, total_calls, total_duration_sec, call_date)
SELECT province, COUNT(*), SUM(duration_sec), call_date
FROM iceberg_catalog.telecom.cdr_detail
GROUP BY call_date, province;
