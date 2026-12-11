# Fusio + giao diện backend (apps/fusio) đã vá.
#
# Vá:
#  - backend-ui-role-scopes.patch: sửa user, chọn Role khác -> tick sẵn đúng bộ scope của role đó (Fusio gốc
#    giữ nguyên scope cũ, nên đổi role trên giao diện không đổi quyền).
#  - backend-ui-integration.patch + backend-ui/overlay/: trang "Hệ thống kết nối" (menu Tích hợp) - wizard cấp
#    API cho hệ thống khác, secret chỉ hiện một lần; trang App không hiện lại secret nữa.
#
# Stage 1 build lại đúng tag của giao diện có trong image fusio/fusio:7.2.1 (fusio-apps-backend v7.2.0),
# stage 2 chép bản build đè lên public/apps/fusio. index.html giữ placeholder ${API_URL} / ${APP_KEY}:
# entrypoint của image (php bin/fusio marketplace:env) điền lúc khởi động, như bản gốc.
# Nâng FUSIO_VERSION thì nâng BACKEND_UI_VERSION theo và kiểm lại patch còn áp được.

ARG FUSIO_VERSION=7.2.1

FROM node:22-alpine AS ui
ARG BACKEND_UI_VERSION=7.2.0
WORKDIR /src
RUN apk add --no-cache patch \
 && wget -qO- "https://github.com/apioo/fusio-apps-backend/archive/refs/tags/v${BACKEND_UI_VERSION}.tar.gz" \
    | tar xz --strip-components=1
# npm ci trước khi vá: sửa giao diện không làm tải lại node_modules
RUN npm ci --no-audit --no-fund
COPY backend-ui-role-scopes.patch backend-ui-integration.patch /tmp/
RUN patch -p1 < /tmp/backend-ui-role-scopes.patch \
 && patch -p1 < /tmp/backend-ui-integration.patch
# file mới (trang Hệ thống kết nối): chép thẳng, không cần patch
COPY backend-ui/overlay/ ./
RUN npx ng build --base-href /apps/fusio/ --deploy-url /apps/fusio/

FROM fusio/fusio:${FUSIO_VERSION}
# Chép đè: index.html + bundle mới. app.yaml, .htaccess của bản gốc giữ nguyên; bundle cũ (tên có hash)
# còn nằm lại nhưng không được index.html mới tham chiếu.
COPY --from=ui --chown=www-data:www-data /src/dist/fusio/browser/ /var/www/html/fusio/public/apps/fusio/
