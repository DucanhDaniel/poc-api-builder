# OpenLDAP 2.6 trên Alpine (gói chính thức của Alpine, cập nhật theo bản Alpine).
# Không dùng osixia/openldap: ngừng cập nhật từ 2021, vẫn là OpenLDAP 2.4 (đã hết hỗ trợ).
ARG ALPINE_VERSION=3.25
FROM alpine:${ALPINE_VERSION}

RUN apk add --no-cache \
      openldap \
      openldap-back-mdb \
      openldap-overlay-memberof \
      openldap-overlay-refint \
      openldap-clients

COPY entrypoint.sh /entrypoint.sh

EXPOSE 389
VOLUME ["/var/lib/openldap"]
ENTRYPOINT ["/bin/sh", "/entrypoint.sh"]
