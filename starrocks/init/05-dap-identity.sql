-- Data API Platform: danh tính người viết + role riêng cho từng API (cần StarRocks >= 3.5: xác thực JWT).
--
-- 1. Quyền theo NHÓM LDAP: role grp_<nhóm>. Production dùng Ranger + group provider; ở PoC, Security Integration
--    không đi được với phân quyền native của StarRocks, nên mô phỏng bằng role native gán tay cho từng user.
-- 2. User đăng nhập bằng token Keycloak (authentication_jwt): portal / SSA kiểm và chạy thử SQL bằng chính
--    danh tính người viết, StarRocks tự cưỡng chế quyền.
-- 3. User dịch vụ của DAP (tách khỏi api_reader mà profile fastapi đang dùng):
--      dap_runner   chạy API. Không có quyền trực tiếp nào: mỗi truy vấn SET ROLE dap_api_<tên API>.
--      dap_grantor  control plane tạo role dap_api_* và cấp/thu quyền đọc đúng các bảng trong SQL (user_admin).
--      dap_probe    kiểm định kỳ "nhóm sở hữu còn đủ quyền không": SET ROLE grp_<nhóm> rồi chạy thử LIMIT 0.

-- ---------------------------------------------------------------- quyền theo nhóm LDAP
CREATE ROLE IF NOT EXISTS grp_api_admins;
CREATE ROLE IF NOT EXISTS grp_data_engineers;
CREATE ROLE IF NOT EXISTS grp_api_consumers;

-- api-admins: đọc mọi view và bảng telecom (kể cả chi tiết cuộc gọi có số thuê bao)
GRANT SELECT ON ALL VIEWS IN DATABASE api_views TO ROLE grp_api_admins;
GRANT USAGE ON CATALOG iceberg_catalog TO ROLE grp_api_admins;
-- data-engineers: chỉ số liệu tổng hợp, KHÔNG đọc chi tiết cuộc gọi (cdr_detail, v_cdr_detail)
GRANT SELECT ON VIEW api_views.v_kpi_daily_by_province TO ROLE grp_data_engineers;
GRANT USAGE ON CATALOG iceberg_catalog TO ROLE grp_data_engineers;
SET CATALOG iceberg_catalog;
GRANT SELECT ON ALL TABLES IN DATABASE telecom TO ROLE grp_api_admins;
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

-- Thành viên nhóm, khớp dữ liệu mẫu trong ldap/entrypoint.sh
GRANT grp_api_admins, grp_data_engineers TO USER 'an.nguyen'@'%';
GRANT grp_data_engineers, grp_api_consumers TO USER 'binh.tran'@'%';
GRANT grp_api_consumers TO USER 'cuong.le'@'%';
GRANT grp_data_engineers TO USER 'em.vo'@'%';
SET DEFAULT ROLE ALL TO 'an.nguyen'@'%';
SET DEFAULT ROLE ALL TO 'binh.tran'@'%';
SET DEFAULT ROLE ALL TO 'cuong.le'@'%';
SET DEFAULT ROLE ALL TO 'em.vo'@'%';

-- ---------------------------------------------------------------- user dịch vụ của DAP
CREATE USER IF NOT EXISTS 'dap_runner'@'%' IDENTIFIED BY '__DAP_RUNNER_PASSWORD__';
ALTER USER 'dap_runner'@'%' IDENTIFIED BY '__DAP_RUNNER_PASSWORD__';
CREATE USER IF NOT EXISTS 'dap_grantor'@'%' IDENTIFIED BY '__DAP_GRANTOR_PASSWORD__';
ALTER USER 'dap_grantor'@'%' IDENTIFIED BY '__DAP_GRANTOR_PASSWORD__';
GRANT user_admin TO USER 'dap_grantor'@'%';
SET DEFAULT ROLE ALL TO 'dap_grantor'@'%';
-- Cấp quyền trên bảng của catalog ngoài phải SET CATALOG trước, việc này cần USAGE trên catalog (user_admin không đủ)
GRANT USAGE ON ALL CATALOGS TO USER 'dap_grantor'@'%';
CREATE USER IF NOT EXISTS 'dap_probe'@'%' IDENTIFIED BY '__DAP_PROBE_PASSWORD__';
ALTER USER 'dap_probe'@'%' IDENTIFIED BY '__DAP_PROBE_PASSWORD__';
GRANT grp_api_admins, grp_data_engineers, grp_api_consumers TO USER 'dap_probe'@'%';

-- Mỗi hệ thống gọi API là một user StarRocks dap_sys_<mã> (control plane tạo, cấp SELECT đúng các bảng của API được
-- cấp). Role chung dap_systems KHÔNG có quyền dữ liệu, chỉ để resource group rg_dap_systems nhận diện.
CREATE ROLE IF NOT EXISTS dap_systems;
