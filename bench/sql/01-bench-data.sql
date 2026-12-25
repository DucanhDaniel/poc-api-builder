-- Dữ liệu cho benchmark ngưỡng rows/bytes (bench/README.md). Chạy lại được: xóa và tạo lại.
--   docker exec -i poc-starrocks mysql -uroot -h 127.0.0.1 -P 9030 < bench/sql/01-bench-data.sql
-- Bảng nội bộ (không phải Iceberg): thời gian phía StarRocks nhỏ và ổn định, để đo riêng phần FastAPI.
CREATE DATABASE IF NOT EXISTS bench;
USE bench;

-- Hẹp: 5 cột (số, ngày, chuỗi ngắn) ~ một dòng KPI/tra cứu
DROP TABLE IF EXISTS narrow;
CREATE TABLE narrow (
  id BIGINT NOT NULL, d DATE, k INT, v DOUBLE, s VARCHAR(16)
) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 4 PROPERTIES ("replication_num" = "1");

INSERT INTO narrow
SELECT g, date_add('2024-01-01', g % 700), (g * 7919) % 100000, (g % 100000) / 7.0,
       substr(md5(cast(g AS VARCHAR)), 1, 10)
FROM TABLE(generate_series(1, 2000000)) t(g);

-- Rộng: 50 cột = id + 10 INT + 10 DOUBLE + 5 DATE + 5 DATETIME + 15 chuỗi ngắn (8-20 ký tự) + 4 chuỗi dài (128 ký tự)
DROP TABLE IF EXISTS wide;
CREATE TABLE wide (
  id BIGINT NOT NULL,
  i01 INT, i02 INT, i03 INT, i04 INT, i05 INT, i06 INT, i07 INT, i08 INT, i09 INT, i10 INT,
  f01 DOUBLE, f02 DOUBLE, f03 DOUBLE, f04 DOUBLE, f05 DOUBLE, f06 DOUBLE, f07 DOUBLE, f08 DOUBLE, f09 DOUBLE, f10 DOUBLE,
  d01 DATE, d02 DATE, d03 DATE, d04 DATE, d05 DATE,
  t01 DATETIME, t02 DATETIME, t03 DATETIME, t04 DATETIME, t05 DATETIME,
  s01 VARCHAR(32), s02 VARCHAR(32), s03 VARCHAR(32), s04 VARCHAR(32), s05 VARCHAR(32),
  s06 VARCHAR(32), s07 VARCHAR(32), s08 VARCHAR(32), s09 VARCHAR(32), s10 VARCHAR(32),
  s11 VARCHAR(32), s12 VARCHAR(32), s13 VARCHAR(32), s14 VARCHAR(32), s15 VARCHAR(32),
  l01 VARCHAR(256), l02 VARCHAR(256), l03 VARCHAR(256), l04 VARCHAR(256)
) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 4 PROPERTIES ("replication_num" = "1");

INSERT INTO wide
SELECT g,
  (g * 3) % 1000003, (g * 5) % 1000003, (g * 7) % 1000003, (g * 11) % 1000003, (g * 13) % 1000003,
  (g * 17) % 100003, (g * 19) % 100003, (g * 23) % 10007, (g * 29) % 1009, (g * 31) % 101,
  (g % 100000) / 7.0, (g % 99991) / 3.0, (g % 9973) * 1.25, (g % 997) / 9.0, g / 13.0,
  (g % 100000) / 11.0, (g % 77777) / 17.0, (g % 5000) * 0.1, (g % 12345) / 19.0, g / 23.0,
  date_add('2024-01-01', g % 700), date_add('2023-06-01', g % 365), date_add('2025-01-01', g % 90),
  date_add('2020-01-01', g % 2000), date_add('2024-12-31', -(g % 400)),
  seconds_add('2024-01-01 00:00:00', g * 37), seconds_add('2024-03-01 00:00:00', g * 41),
  seconds_add('2024-06-01 00:00:00', g * 43), seconds_add('2025-01-01 00:00:00', g * 47),
  seconds_add('2025-06-01 00:00:00', g * 53),
  substr(md5(concat(g, 's01')), 1, 8),  substr(md5(concat(g, 's02')), 1, 9),  substr(md5(concat(g, 's03')), 1, 10),
  substr(md5(concat(g, 's04')), 1, 11), substr(md5(concat(g, 's05')), 1, 12), substr(md5(concat(g, 's06')), 1, 13),
  substr(md5(concat(g, 's07')), 1, 14), substr(md5(concat(g, 's08')), 1, 15), substr(md5(concat(g, 's09')), 1, 16),
  substr(md5(concat(g, 's10')), 1, 17), substr(md5(concat(g, 's11')), 1, 18), substr(md5(concat(g, 's12')), 1, 19),
  substr(md5(concat(g, 's13')), 1, 20), substr(md5(concat(g, 's14')), 1, 8),  substr(md5(concat(g, 's15')), 1, 12),
  concat(md5(concat(g, 'l1a')), md5(concat(g, 'l1b')), md5(concat(g, 'l1c')), md5(concat(g, 'l1d'))),
  concat(md5(concat(g, 'l2a')), md5(concat(g, 'l2b')), md5(concat(g, 'l2c')), md5(concat(g, 'l2d'))),
  concat(md5(concat(g, 'l3a')), md5(concat(g, 'l3b')), md5(concat(g, 'l3c')), md5(concat(g, 'l3d'))),
  concat(md5(concat(g, 'l4a')), md5(concat(g, 'l4b')), md5(concat(g, 'l4c')), md5(concat(g, 'l4d')))
FROM TABLE(generate_series(1, 500000)) t(g);

ANALYZE TABLE narrow WITH SYNC MODE;
ANALYZE TABLE wide WITH SYNC MODE;
SELECT 'narrow' AS t, COUNT(*) AS n FROM narrow UNION ALL SELECT 'wide', COUNT(*) FROM wide;
