#!/bin/bash
# Bọc /home/ranger/scripts/ranger.sh của image apache/ranger: chạy y nguyên, chỉ chèn một bước ngay trước lệnh start
# Ranger Admin để bật ranger.admin.allow.unauthenticated.download.access trong ranger-admin-site.xml (file do setup
# sinh ra, nên không mount đè được).
#
# Vì sao: plugin Ranger của FE StarRocks (RangerAdminRESTClient) chỉ gửi danh tính khi có Kerberos. Không Kerberos
# thì nó gọi /service/plugins/policies/download/<dịch vụ> không xác thực, mặc định bị chặn. Khóa này chỉ mở các
# endpoint download (policy, tag, role), không mở REST quản trị. Production: Kerberos cho plugin, hoặc chặn cổng
# 6080 ở mạng chỉ cho FE tới. Ở PoC, 6080 chỉ nghe 127.0.0.1 của VPS, FE tới qua ssh -L.
set -e
SITE=/opt/ranger/admin/ews/webapp/WEB-INF/classes/conf/ranger-admin-site.xml
PATCH='if ! grep -q "ranger.admin.allow.unauthenticated.download.access" '"$SITE"'; then
  sed -i "s#</configuration>#  <property><name>ranger.admin.allow.unauthenticated.download.access</name><value>true</value></property>\n</configuration>#" '"$SITE"'
  echo "[ranger-start] bật ranger.admin.allow.unauthenticated.download.access"
fi'
printf '%s\n' "$PATCH" > /tmp/patch-site.sh
sed 's#^cd ${RANGER_HOME}/admin && ./ews/ranger-admin-services.sh start#bash /tmp/patch-site.sh\n&#' \
  "${RANGER_SCRIPTS}/ranger.sh" > /tmp/ranger.sh
grep -q 'patch-site' /tmp/ranger.sh || { echo "[ranger-start] không tìm thấy lệnh start trong ranger.sh" >&2; exit 1; }
exec bash /tmp/ranger.sh
