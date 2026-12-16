INSERT INTO xmon.sip_ebs_mapping
SELECT CAST(date_format(years_add(call_date, 1), '%Y%m%d') AS INT), call_id,
       CASE province WHEN 'Ha Noi' THEN 'HNI' WHEN 'Ho Chi Minh' THEN 'HCM' WHEN 'Da Nang' THEN 'DNG'
         WHEN 'Hai Phong' THEN 'HPG' WHEN 'Can Tho' THEN 'CTO' WHEN 'Binh Duong' THEN 'BDG' WHEN 'Dong Nai' THEN 'DNI'
         WHEN 'Khanh Hoa' THEN 'KHA' WHEN 'Nghe An' THEN 'NAN' WHEN 'Thanh Hoa' THEN 'THA' ELSE 'KXD' END,
       IF(duration_sec < 8, 'drop', 'normal'), call_type, IF(call_id % 3 = 0, call_type, 'other')
FROM iceberg_catalog.telecom.cdr_detail;
