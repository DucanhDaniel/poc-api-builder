-- Bảng nhỏ phủ các kiểu khó, để so output JSON/CSV của runtime trước và sau khi đổi cách dựng response
-- (bench/golden.py). Chạy lại được.
USE bench;
DROP TABLE IF EXISTS types;
CREATE TABLE types (
  id BIGINT NOT NULL, dec DECIMAL(18, 4), dec_f DECIMAL(10, 2), b BOOLEAN, ti TINYINT, li LARGEINT,
  f DOUBLE, fl FLOAT, s VARCHAR(64), d DATE, t DATETIME, vb VARBINARY(16)
) DUPLICATE KEY(id) DISTRIBUTED BY HASH(id) BUCKETS 1 PROPERTIES ("replication_num" = "1");

INSERT INTO types VALUES
  (1, 1.2300, 3.10, true, 1, 170141183460469231731687303715884105727, 1e16, 0.1, 'a "quoted", comma', '2024-01-02',
   '2024-01-01 12:34:56.123456', 'xyz'),
  (2, -0.0001, -0.50, false, -128, -5, 1e-7, 3.4028235e38, 'tiếng Việt\nxuống dòng', '1970-01-01',
   '1970-01-01 00:00:00', 'abc'),
  (3, 12345678901234.5678, 0.00, true, 127, 0, -0.0, -1.5, '', '9999-12-31', '9999-12-31 23:59:59', ''),
  (4, 0, 99999999.99, false, 0, 42, 123456789.123456789, 1, 'x', '2000-02-29', '2000-02-29 00:00:00.000001', 'q');
