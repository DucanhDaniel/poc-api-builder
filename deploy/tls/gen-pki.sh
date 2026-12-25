#!/bin/sh
# CA riêng của PoC (đóng vai CA nội bộ công ty) + chứng chỉ máy chủ cho hostname netserve.
# - Khóa riêng (ca.key, <host>.key) chỉ nằm trong volume pki, không ra thư mục dự án.
# - ca.crt (public) chép ra ./deploy/tls/ca.crt: phát cho hệ thống gọi và import vào Windows để trình duyệt tin.
# Chạy lại an toàn: CA đã có thì giữ; cert máy chủ chỉ ký lại khi chưa có, sai hostname hoặc còn < 30 ngày.
set -eu

HOST="${TLS_HOSTNAME:-netserve}"
D=/pki
OUT=/out

apk add --no-cache openssl >/dev/null

if [ ! -f "$D/ca.key" ]; then
  echo "[pki] Tạo Root CA"
  openssl ecparam -name prime256v1 -genkey -noout -out "$D/ca.key"
  openssl req -x509 -new -key "$D/ca.key" -sha256 -days 3650 \
    -subj "/O=PoC Data API/CN=PoC Data API Internal Root CA" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign" \
    -addext "subjectKeyIdentifier=hash" \
    -out "$D/ca.crt"
fi

need_cert=1
if [ -f "$D/$HOST.crt" ] \
   && openssl x509 -in "$D/$HOST.crt" -noout -checkend 2592000 >/dev/null \
   && openssl x509 -in "$D/$HOST.crt" -noout -ext subjectAltName | grep -q "DNS:$HOST\$"; then
  need_cert=0
fi

if [ "$need_cert" = 1 ]; then
  echo "[pki] Ký chứng chỉ máy chủ cho $HOST (397 ngày, mức tối đa trình duyệt chấp nhận)"
  openssl ecparam -name prime256v1 -genkey -noout -out "$D/$HOST.key"
  openssl req -new -key "$D/$HOST.key" -subj "/O=PoC Data API/CN=$HOST" -out /tmp/$HOST.csr
  cat > /tmp/ext.cnf <<EOF
basicConstraints=critical,CA:FALSE
keyUsage=critical,digitalSignature
extendedKeyUsage=serverAuth
subjectAltName=DNS:$HOST
subjectKeyIdentifier=hash
authorityKeyIdentifier=keyid
EOF
  openssl x509 -req -in /tmp/$HOST.csr -CA "$D/ca.crt" -CAkey "$D/ca.key" -CAcreateserial \
    -days 397 -sha256 -extfile /tmp/ext.cnf -out "$D/$HOST.crt"
  rm -f /tmp/$HOST.csr /tmp/ext.cnf
fi

chmod 600 "$D/ca.key" "$D/$HOST.key"
chmod 644 "$D/ca.crt" "$D/$HOST.crt"
cp "$D/ca.crt" "$OUT/ca.crt"

openssl x509 -in "$D/$HOST.crt" -noout -subject -issuer -enddate -ext subjectAltName | sed 's/^/[pki] /'
openssl verify -CAfile "$D/ca.crt" "$D/$HOST.crt" | sed 's/^/[pki] /'
