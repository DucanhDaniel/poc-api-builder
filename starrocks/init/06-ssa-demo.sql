-- Bảng giả lập cho kịch bản SSA "chia sẻ query thành API": cùng tên và kiểu cột với câu SQL mẫu trong SSA
-- (voltemon_hive.xmon.sip_ebs_mapping, part_date là SỐ yyyymmdd). PoC không có catalog Hive đó nên đặt ở
-- default_catalog.xmon; dữ liệu sinh từ cdr_detail, dời sang năm 2026.
CREATE DATABASE IF NOT EXISTS xmon;
CREATE TABLE IF NOT EXISTS xmon.sip_ebs_mapping (
  part_date INT NOT NULL COMMENT 'yyyymmdd',
  call_id BIGINT NOT NULL,
  end_cell_province VARCHAR(8),
  call_state VARCHAR(16),
  call_type VARCHAR(16),
  terminate_side VARCHAR(16)
) DUPLICATE KEY(part_date, call_id)
PARTITION BY RANGE(part_date) (START ("20260101") END ("20270101") EVERY (100))
DISTRIBUTED BY HASH(call_id) BUCKETS 4
PROPERTIES ("replication_num" = "1");
