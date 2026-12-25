-- Data API Platform: danh tính người viết + role riêng cho từng API (cần StarRocks >= 3.5: xác thực JWT).
--
-- 1. Quyền theo NHÓM LDAP: role grp_<nhóm>. Production dùng Ranger + group provider; ở PoC, Security Integration
--    không đi được với phân quyền native của StarRocks, nên mô phỏng bằng role native gán tay cho từng user.
-- 2. User đăng nhập bằng token Keycloak (authentication_jwt): portal / SSA kiểm và chạy thử SQL bằng chính
--    danh tính người viết, StarRocks tự cưỡng chế quyền.
-- 3. User dịch vụ của DAPI (tách khỏi api_reader mà profile fastapi đang dùng):
--      dapi_runner   chạy API. Không có quyền dữ liệu nào: mỗi request EXECUTE AS <người gọi>, DAPI cấp IMPERSONATE trên
--                   từng người khi admin duyệt phiếu yêu cầu của người đó.
--      dapi_grantor  control plane tạo user native cho người gọi, cấp/thu SELECT trên bảng của API và IMPERSONATE (user_admin).
--      dapi_probe    kiểm định kỳ "nhóm sở hữu còn đủ quyền không": SET ROLE grp_<nhóm> rồi chạy thử LIMIT 0.

-- ---------------------------------------------------------------- quyền theo nhóm LDAP
CREATE ROLE IF NOT EXISTS grp_admins;
CREATE ROLE IF NOT EXISTS grp_data_engineers;
CREATE ROLE IF NOT EXISTS grp_api_consumers;

-- admins: toàn quyền (mọi catalog/database/bảng, quản trị user và cluster), như policy "all - *" của Ranger
GRANT db_admin, user_admin, cluster_admin TO ROLE grp_admins;
-- data-engineers: chỉ số liệu tổng hợp, KHÔNG đọc chi tiết cuộc gọi (cdr_detail, v_cdr_detail)
GRANT SELECT ON VIEW api_views.v_kpi_daily_by_province TO ROLE grp_data_engineers;
GRANT USAGE ON CATALOG iceberg_catalog TO ROLE grp_data_engineers;
SET CATALOG iceberg_catalog;
GRANT SELECT ON TABLE telecom.cdr_daily TO ROLE grp_data_engineers;
SET CATALOG default_catalog;

-- ---------------------------------------------------------------- user LDAP đăng nhập bằng JWT
-- principal_field = preferred_username (= uid LDAP). Token phải do realm poc ký và có aud "starrocks".
CREATE USER IF NOT EXISTS 'an.nguyen'@'%' IDENTIFIED WITH authentication_jwt AS '__JWT_PROPS__';
CREATE USER IF NOT EXISTS 'binh.tran'@'%' IDENTIFIED WITH authentication_jwt AS '__JWT_PROPS__';
CREATE USER IF NOT EXISTS 'cuong.le'@'%'  IDENTIFIED WITH authentication_jwt AS '__JWT_PROPS__';
CREATE USER IF NOT EXISTS 'em.vo'@'%'     IDENTIFIED WITH authentication_jwt AS '__JWT_PROPS__';
ALTER USER 'an.nguyen'@'%' IDENTIFIED WITH authentication_jwt AS '__JWT_PROPS__';
ALTER USER 'binh.tran'@'%' IDENTIFIED WITH authentication_jwt AS '__JWT_PROPS__';
ALTER USER 'cuong.le'@'%'  IDENTIFIED WITH authentication_jwt AS '__JWT_PROPS__';
ALTER USER 'em.vo'@'%'     IDENTIFIED WITH authentication_jwt AS '__JWT_PROPS__';

-- Thành viên nhóm, khớp dữ liệu mẫu trong deploy/ldap/entrypoint.sh
GRANT grp_admins, grp_data_engineers TO USER 'an.nguyen'@'%';
GRANT grp_data_engineers, grp_api_consumers TO USER 'binh.tran'@'%';
GRANT grp_api_consumers TO USER 'cuong.le'@'%';
GRANT grp_data_engineers TO USER 'em.vo'@'%';
SET DEFAULT ROLE ALL TO 'an.nguyen'@'%';
SET DEFAULT ROLE ALL TO 'binh.tran'@'%';
SET DEFAULT ROLE ALL TO 'cuong.le'@'%';
SET DEFAULT ROLE ALL TO 'em.vo'@'%';

-- ---------------------------------------------------------------- user dịch vụ của DAPI
CREATE USER IF NOT EXISTS 'dapi_runner'@'%' IDENTIFIED BY '__DAPI_RUNNER_PASSWORD__';
ALTER USER 'dapi_runner'@'%' IDENTIFIED BY '__DAPI_RUNNER_PASSWORD__';
CREATE USER IF NOT EXISTS 'dapi_grantor'@'%' IDENTIFIED BY '__DAPI_GRANTOR_PASSWORD__';
ALTER USER 'dapi_grantor'@'%' IDENTIFIED BY '__DAPI_GRANTOR_PASSWORD__';
GRANT user_admin TO USER 'dapi_grantor'@'%';
SET DEFAULT ROLE ALL TO 'dapi_grantor'@'%';
-- Cấp quyền trên bảng của catalog ngoài phải SET CATALOG trước, việc này cần USAGE trên catalog (user_admin không đủ)
GRANT USAGE ON ALL CATALOGS TO USER 'dapi_grantor'@'%';
CREATE USER IF NOT EXISTS 'dapi_probe'@'%' IDENTIFIED BY '__DAPI_PROBE_PASSWORD__';
ALTER USER 'dapi_probe'@'%' IDENTIFIED BY '__DAPI_PROBE_PASSWORD__';
GRANT grp_admins, grp_data_engineers, grp_api_consumers TO USER 'dapi_probe'@'%';

