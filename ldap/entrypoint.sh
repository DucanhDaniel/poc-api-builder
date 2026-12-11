#!/bin/sh
# OpenLDAP cho PoC.
# Lần đầu (volume rỗng): tạo cấu hình cn=config, rồi nạp dữ liệu mẫu qua một slapd tạm (ldapadd chứ không
# slapadd, để overlay memberOf tự điền thuộc tính memberOf cho user). Các lần sau: chạy thẳng slapd.
set -eu

: "${LDAP_BASE_DN:=dc=poc,dc=local}"
: "${LDAP_ADMIN_PASSWORD:?Thiếu LDAP_ADMIN_PASSWORD}"
: "${LDAP_KEYCLOAK_BIND_PASSWORD:?Thiếu LDAP_KEYCLOAK_BIND_PASSWORD}"
: "${LDAP_USER_PASSWORD:?Thiếu LDAP_USER_PASSWORD}"

BASE="$LDAP_BASE_DN"
ADMIN_DN="cn=admin,$BASE"
ROOT=/var/lib/openldap
CONF_DIR="$ROOT/slapd.d"
DATA_DIR="$ROOT/data"
RUN_DIR=/run/openldap
LDAPI="ldapi://%2Frun%2Fopenldap%2Fldapi"

mkdir -p "$RUN_DIR" "$CONF_DIR" "$DATA_DIR"
chown -R ldap:ldap "$RUN_DIR" "$ROOT"

# Giá trị có dấu tiếng Việt phải ghi dạng base64 trong LDIF ("attr:: ...")
b64() { printf '%s' "$1" | base64 | tr -d '\n'; }

write_config() {
  admin_hash=$(slappasswd -s "$LDAP_ADMIN_PASSWORD")
  {
    cat <<EOF
dn: cn=config
objectClass: olcGlobal
cn: config
olcPidFile: $RUN_DIR/slapd.pid
olcArgsFile: $RUN_DIR/slapd.args

dn: cn=module{0},cn=config
objectClass: olcModuleList
cn: module{0}
olcModulePath: /usr/lib/openldap
olcModuleLoad: back_mdb.so
olcModuleLoad: memberof.so
olcModuleLoad: refint.so

dn: cn=schema,cn=config
objectClass: olcSchemaConfig
cn: schema

EOF
    for s in core cosine inetorgperson; do
      cat "/etc/openldap/schema/$s.ldif"
      echo
    done
    cat <<EOF
dn: olcDatabase={-1}frontend,cn=config
objectClass: olcDatabaseConfig
objectClass: olcFrontendConfig
olcDatabase: {-1}frontend
olcPasswordHash: {SSHA}

dn: olcDatabase={0}config,cn=config
objectClass: olcDatabaseConfig
olcDatabase: {0}config
olcAccess: {0}to * by dn.exact=gidNumber=0+uidNumber=0,cn=peercred,cn=external,cn=auth manage by * none

dn: olcDatabase={1}mdb,cn=config
objectClass: olcDatabaseConfig
objectClass: olcMdbConfig
olcDatabase: {1}mdb
olcSuffix: $BASE
olcRootDN: $ADMIN_DN
olcRootPW: $admin_hash
olcDbDirectory: $DATA_DIR
olcDbMaxSize: 1073741824
olcDbIndex: objectClass eq
olcDbIndex: uid,cn,mail eq,sub
olcDbIndex: member,memberOf eq
olcDbIndex: entryUUID eq
olcAccess: {0}to attrs=userPassword by self write by anonymous auth by * none
olcAccess: {1}to * by users read by * none

dn: olcOverlay={0}memberof,olcDatabase={1}mdb,cn=config
objectClass: olcOverlayConfig
objectClass: olcMemberOf
olcOverlay: {0}memberof
olcMemberOfRefInt: TRUE
olcMemberOfGroupOC: groupOfNames
olcMemberOfMemberAD: member
olcMemberOfMemberOfAD: memberOf

dn: olcOverlay={1}refint,olcDatabase={1}mdb,cn=config
objectClass: olcOverlayConfig
objectClass: olcRefintConfig
olcOverlay: {1}refint
olcRefintAttribute: memberOf
olcRefintAttribute: member
EOF
  } > /tmp/config.ldif
}

# uid, tên (givenName), họ (sn), chức danh
user_entry() {
  cat <<EOF
dn: uid=$1,ou=people,$BASE
objectClass: inetOrgPerson
uid: $1
givenName:: $(b64 "$2")
sn:: $(b64 "$3")
cn:: $(b64 "$3 $2")
displayName:: $(b64 "$3 $2")
mail: $1@poc.local
title:: $(b64 "$4")
userPassword: $USER_HASH

EOF
}

# cn, mô tả, các uid thành viên
group_entry() {
  cn=$1; desc=$2; shift 2
  echo "dn: cn=$cn,ou=groups,$BASE"
  echo "objectClass: groupOfNames"
  echo "cn: $cn"
  echo "description:: $(b64 "$desc")"
  for m in "$@"; do echo "member: uid=$m,ou=people,$BASE"; done
  echo
}

write_data() {
  USER_HASH=$(slappasswd -s "$LDAP_USER_PASSWORD")
  svc_hash=$(slappasswd -s "$LDAP_KEYCLOAK_BIND_PASSWORD")
  dc=$(printf '%s' "$BASE" | sed 's/^dc=\([^,]*\).*/\1/')
  {
    cat <<EOF
dn: $BASE
objectClass: dcObject
objectClass: organization
dc: $dc
o: PoC Data API

dn: ou=people,$BASE
objectClass: organizationalUnit
ou: people

dn: ou=groups,$BASE
objectClass: organizationalUnit
ou: groups

dn: ou=services,$BASE
objectClass: organizationalUnit
ou: services

dn: cn=svc-keycloak,ou=services,$BASE
objectClass: organizationalRole
objectClass: simpleSecurityObject
cn: svc-keycloak
description: Tai khoan bind chi doc cho Keycloak (User Federation)
userPassword: $svc_hash

EOF
    user_entry an.nguyen  "Văn An"    "Nguyễn" "Trưởng nhóm Data Platform"
    user_entry binh.tran  "Thị Bình"  "Trần"   "Data Engineer"
    user_entry cuong.le   "Văn Cường" "Lê"     "Data Analyst"
    user_entry dung.pham  "Thị Dung"  "Phạm"   "Thực tập sinh"
    user_entry em.vo      "Thị Em"    "Võ"     "Data Engineer (mới vào)"
    group_entry api-admins     "Quản trị Fusio (role Backend/Administrator)" an.nguyen
    group_entry data-engineers "Tạo và sửa Data API"                         an.nguyen binh.tran em.vo
    group_entry api-consumers  "Chỉ gọi Data API"                            binh.tran cuong.le
  } > /tmp/data.ldif
}

if [ ! -e "$CONF_DIR/cn=config.ldif" ]; then
  echo "[openldap] Khởi tạo lần đầu: base $BASE"
  write_config
  slapadd -n 0 -F "$CONF_DIR" -l /tmp/config.ldif
  chown -R ldap:ldap "$CONF_DIR" "$DATA_DIR"

  # slapd tạm chỉ nghe socket nội bộ để nạp dữ liệu
  slapd -u ldap -g ldap -F "$CONF_DIR" -h "$LDAPI"
  i=0
  until ldapwhoami -x -H "$LDAPI" -D "$ADMIN_DN" -w "$LDAP_ADMIN_PASSWORD" >/dev/null 2>&1; do
    i=$((i + 1)); [ "$i" -lt 30 ] || { echo "[openldap] slapd tạm không lên" >&2; exit 1; }
    sleep 1
  done

  write_data
  ldapadd -x -H "$LDAPI" -D "$ADMIN_DN" -w "$LDAP_ADMIN_PASSWORD" -f /tmp/data.ldif >/dev/null
  rm -f /tmp/config.ldif /tmp/data.ldif

  kill "$(cat "$RUN_DIR/slapd.pid")"
  while [ -e "$RUN_DIR/slapd.pid" ]; do sleep 0.5; done
  echo "[openldap] Đã nạp dữ liệu mẫu: 4 user, 3 group, 1 service account"
fi

# -d 256 (stats): chạy foreground, ghi log từng BIND/SEARCH ra stdout -> docker logs để quan sát Keycloak làm gì
exec slapd -u ldap -g ldap -F "$CONF_DIR" -h "ldap:/// $LDAPI" -d "${LDAP_LOG_LEVEL:-256}"
