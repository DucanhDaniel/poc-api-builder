import {Injectable} from '@angular/core';
import {ConfigService, FusioService} from "ngx-fusio-sdk";
import {BackendApp, BackendOperation, BackendScope, BackendUser, CommonMetadata} from "fusio-sdk";

/**
 * Nghiệp vụ "cấp API cho hệ thống khác" gói các thao tác rời rạc của Fusio (Scope, User, App, Token).
 *
 * Quy ước: hệ thống có mã <code> gồm
 *   scope  <code>         các API hệ thống được gọi
 *   user   svc-<code>     role Consumer, chỉ mang scope <code> (đại diện cho hệ thống, không phải người)
 *   app    <code>[-...]   của user đó, scope <code>; mỗi lần đổi secret là một app mới
 *
 * Bẫy của Fusio đã xử lý ở đây:
 *   - Tạo user bỏ qua scope gửi kèm (luôn chép scope của role) -> tạo xong phải sửa scope.
 *   - Sửa user/scope mà không gửi metadata thì Fusio xoá metadata -> luôn gửi kèm.
 *   - Khoá/xoá app không làm token đã cấp mất hiệu lực -> thu hồi từng token.
 */

export const SYSTEM_USER_PREFIX = 'svc-';
export const SYSTEM_ROLE = 'Consumer';

export const APP_STATUS: Record<number, string> = {1: 'Đang dùng', 2: 'Chờ duyệt', 3: 'Đã khoá', 4: 'Đã xoá'};

export interface SystemInfo {
  code: string;
  name: string;
  contact: string;
  sourceIp: string;
  email: string;
}

export interface SystemApp {
  app: BackendApp;
  activeTokens: number;
}

export interface SystemEntry {
  code: string;
  info: SystemInfo;
  user: BackendUser;
  scope?: BackendScope;
  operations: Array<BackendOperation>;
  apps: Array<SystemApp>;
  lastCall?: string;
}

export interface Credentials {
  appId: number;
  appName: string;
  appKey: string;
  appSecret: string;
}

export interface Step {
  label: string;
  state: 'ok' | 'skip' | 'error';
  message?: string;
}

@Injectable({
  providedIn: 'root'
})
export class IntegrationService {

  constructor(private fusio: FusioService, private config: ConfigService) {
  }

  static validateCode(code: string): string | undefined {
    if (!/^[a-z0-9][a-z0-9-]{1,38}[a-z0-9]$/.test(code)) {
      return 'Mã chỉ gồm chữ thường không dấu, số và dấu gạch ngang, dài 3-40 ký tự, không bắt đầu/kết thúc bằng "-".';
    }
    return undefined;
  }

  getBaseUrl(): string {
    return this.config.getBaseUrl().replace(/\/+$/, '');
  }

  async getOperations(): Promise<Array<BackendOperation>> {
    const response = await this.backend().operation().getAll(0, 1024);
    return (response.entry || [])
      .filter((operation) => operation.status !== 0 && !!operation.httpPath && operation.httpPath !== '/')
      .sort((a, b) => (a.httpPath || '').localeCompare(b.httpPath || ''));
  }

  /** Các tên sẽ tạo đã bị dùng chưa (hệ thống mới thì không được trùng). */
  async findConflicts(code: string): Promise<Array<string>> {
    const conflicts: Array<string> = [];
    if (await this.findUser(SYSTEM_USER_PREFIX + code)) {
      conflicts.push('user "' + SYSTEM_USER_PREFIX + code + '"');
    }
    if (await this.findScope(code)) {
      conflicts.push('scope "' + code + '"');
    }
    if (await this.findApp(code)) {
      conflicts.push('app "' + code + '"');
    }
    return conflicts;
  }

  /**
   * Tạo hệ thống. Mỗi bước "có rồi thì dùng lại" để bấm chạy lại được khi bị lỗi giữa chừng.
   */
  async createSystem(info: SystemInfo, operationIds: Array<number>, unpublish: Array<number>, steps: Array<Step>): Promise<Credentials> {
    const code = info.code;
    const metadata = IntegrationService.toMetadata(info);

    // 1. scope chỉ gồm các API được chọn
    let scope = await this.findScope(code);
    if (scope) {
      steps.push({label: 'Scope "' + code + '"', state: 'skip', message: 'đã có, dùng lại'});
    } else {
      await this.backend().scope().create({
        name: code,
        description: 'Hệ thống ' + info.name,
        operations: operationIds.map((id) => ({operationId: id, allow: true})),
        metadata: metadata,
      });
      steps.push({label: 'Scope "' + code + '"', state: 'ok', message: operationIds.length + ' API'});
    }

    // 2. API đang Public thì ai cũng gọi được, không cần token -> tắt Public nếu admin chọn
    steps.push(...await this.unpublish(unpublish));

    // 3. user đại diện cho hệ thống
    const userName = SYSTEM_USER_PREFIX + code;
    let user = await this.findUser(userName);
    if (user) {
      steps.push({label: 'User "' + userName + '"', state: 'skip', message: 'đã có, dùng lại'});
    } else {
      const role = await this.findRole(SYSTEM_ROLE);
      await this.backend().user().create({
        roleId: role.id,
        status: 1,
        name: userName,
        email: info.email || (userName + '@integration.local'),
        password: IntegrationService.randomPassword(),
        metadata: metadata,
      });
      user = await this.findUser(userName);
      steps.push({label: 'User "' + userName + '" (role ' + SYSTEM_ROLE + ')', state: 'ok'});
    }
    if (!user || !user.id) {
      throw new Error('Không tìm thấy user ' + userName + ' sau khi tạo');
    }

    // 4. Fusio bỏ qua scope lúc tạo user (chép scope của role Consumer) -> đặt lại chỉ còn scope của hệ thống
    await this.backend().user().update('' + user.id, {scopes: [code], metadata: metadata});
    steps.push({label: 'Scope của user chỉ còn [' + code + ']', state: 'ok'});

    // 5. app -> key/secret
    const credentials = await this.createApp(user.id, code, code, metadata);
    steps.push({label: 'App "' + credentials.appName + '"', state: 'ok'});

    return credentials;
  }

  /** Đổi secret: Fusio không có lệnh đổi secret -> tạo app mới cho cùng user, app cũ khoá sau. */
  async rotate(entry: SystemEntry): Promise<Credentials> {
    if (!entry.user.id) {
      throw new Error('User không hợp lệ');
    }
    const stamp = new Date().toISOString().replace(/[-:T]/g, '').substring(0, 14);
    return this.createApp(entry.user.id, entry.code + '-' + stamp, entry.code, IntegrationService.toMetadata(entry.info));
  }

  /** Khoá app và thu hồi mọi token còn hạn của nó (khoá thôi thì token cũ vẫn dùng được tới khi hết hạn). */
  async disableApp(app: BackendApp): Promise<number> {
    const id = '' + app.id;
    // phải gửi metadata: thiếu thì Fusio chép parameters đè lên metadata
    await this.backend().app().update(id, {status: 3, metadata: app.metadata || {}});
    const detail = await this.backend().app().get(id);
    let revoked = 0;
    for (const token of detail.tokens || []) {
      if (token.id !== undefined && token.status === 1) {
        await this.backend().app().deleteToken(id, '' + token.id);
        revoked++;
      }
    }
    return revoked;
  }

  /** Cắt quyền cả hệ thống: khoá mọi app + thu hồi token, khoá user. */
  async revokeSystem(entry: SystemEntry): Promise<number> {
    let revoked = 0;
    for (const item of entry.apps) {
      if (item.app.status !== 3 || item.activeTokens > 0) {
        revoked += await this.disableApp(item.app);
      }
    }
    await this.backend().user().update('' + entry.user.id, {status: 2, metadata: IntegrationService.toMetadata(entry.info)});
    return revoked;
  }

  /** Mở lại: bật user. App phải tạo mới (đổi secret), vì app cũ có thể đã lộ. */
  async enableUser(entry: SystemEntry): Promise<void> {
    await this.backend().user().update('' + entry.user.id, {status: 1, metadata: IntegrationService.toMetadata(entry.info)});
  }

  /** Thay danh sách API của hệ thống. Có hiệu lực ngay, kể cả với token đang dùng. */
  async updateOperations(entry: SystemEntry, operationIds: Array<number>, unpublish: Array<number>): Promise<Array<Step>> {
    if (!entry.scope || entry.scope.id === undefined) {
      throw new Error('Hệ thống chưa có scope ' + entry.code);
    }
    await this.backend().scope().update('' + entry.scope.id, {
      name: entry.scope.name,
      description: entry.scope.description,
      operations: operationIds.map((id) => ({operationId: id, allow: true})),
      metadata: entry.scope.metadata,
    });
    return this.unpublish(unpublish);
  }

  /**
   * Tắt Public. Fusio chỉ cho sửa operation ở trạng thái Experimental; Stable/Deprecated/Legacy thì
   * chỉ đổi được stability -> báo lỗi để DE xử lý, không tự hạ về Experimental.
   */
  private async unpublish(operationIds: Array<number>): Promise<Array<Step>> {
    const steps: Array<Step> = [];
    for (const id of operationIds) {
      const operation = await this.backend().operation().get('' + id);
      if (!operation.public) {
        continue;
      }
      const label = 'Tắt Public ' + (operation.httpMethod || '') + ' ' + operation.httpPath;
      if (operation.stability !== 1) {
        steps.push({label: label, state: 'error', message: 'API không ở trạng thái Experimental nên Fusio không cho sửa; nhờ DE tắt Public'});
        continue;
      }
      // gửi kèm stability để Fusio không coi là chuyển sang Stable (ghim phiên bản action/schema)
      await this.backend().operation().update('' + id, {public: false, stability: operation.stability});
      steps.push({label: label, state: 'ok'});
    }
    return steps;
  }

  async listSystems(operations: Array<BackendOperation>): Promise<Array<SystemEntry>> {
    const byId = new Map<number, BackendOperation>();
    operations.forEach((operation) => operation.id !== undefined && byId.set(operation.id, operation));

    const users = await this.backend().user().getAll(0, 1024, SYSTEM_USER_PREFIX);
    const result: Array<SystemEntry> = [];
    for (const summary of users.entry || []) {
      if (!summary.name || !summary.name.startsWith(SYSTEM_USER_PREFIX) || summary.id === undefined || summary.status === 0) {
        continue;
      }
      const user = await this.backend().user().get('' + summary.id);
      const code = summary.name.substring(SYSTEM_USER_PREFIX.length);
      const info = IntegrationService.fromMetadata(code, user);

      let scope = await this.findScope(code);
      if (scope && scope.id !== undefined) {
        scope = await this.backend().scope().get('' + scope.id);
      }
      const ops = (scope?.operations || [])
        .filter((item) => item.allow !== false && item.operationId !== undefined)
        .map((item) => byId.get(item.operationId as number) || {id: item.operationId, httpPath: '#' + item.operationId});

      const apps: Array<SystemApp> = [];
      for (const app of user.apps || []) {
        // app đã xoá vẫn nằm trong user.apps, nhưng GET app đó thì Fusio trả 410 "App was deleted"
        if (app.id === undefined || app.status === 4) {
          continue;
        }
        let detail: BackendApp;
        try {
          detail = await this.backend().app().get('' + app.id);
        } catch (e) {
          continue;
        }
        if (detail.status === 4) {
          continue;
        }
        delete detail.appSecret;
        const activeTokens = (detail.tokens || []).filter((token) => token.status === 1).length;
        apps.push({app: detail, activeTokens: activeTokens});
      }

      let lastCall: string | undefined;
      try {
        const logs = await this.backend().log().getAll(0, 1, undefined, undefined, undefined, undefined, undefined, summary.id);
        lastCall = logs.entry && logs.entry.length > 0 ? logs.entry[0].date : undefined;
      } catch (e) {
        lastCall = undefined;
      }

      result.push({code: code, info: info, user: user, scope: scope, operations: ops, apps: apps, lastCall: lastCall});
    }
    return result.sort((a, b) => a.code.localeCompare(b.code));
  }

  /** Nội dung bàn giao cho hệ thống (secret chỉ có ở đây, ngay sau khi tạo). */
  handoverText(info: SystemInfo, credentials: Credentials, operations: Array<BackendOperation>): string {
    const base = this.getBaseUrl();
    const lines = [
      'BÀN GIAO TRUY CẬP DATA API',
      '',
      'Hệ thống:      ' + info.name + ' (' + info.code + ')',
      'Đầu mối:       ' + (info.contact || '-'),
      'URL API:       ' + base,
      'CA nội bộ:     ' + base + '/ca.crt  (cài vào kho tin cậy, KHÔNG tắt kiểm tra chứng chỉ)',
      'App-Key:       ' + credentials.appKey,
      'App-Secret:    ' + credentials.appSecret,
      '',
      'Xin token (OAuth2 client credentials):',
      '  POST ' + base + '/authorization/token',
      '  Authorization: Basic base64(App-Key:App-Secret)',
      '  Content-Type: application/x-www-form-urlencoded',
      '  grant_type=client_credentials',
      '  -> access_token, expires_in (giây). Giữ token tới gần hết hạn rồi xin lại; gặp 401 thì xin lại 1 lần.',
      '  Không xin token cho mỗi request: sai quá 10 lần/phút thì IP bị chặn.',
      '',
      'Gọi API:  Authorization: Bearer <access_token>',
    ];
    operations.forEach((operation) => lines.push('  ' + (operation.httpMethod || 'GET') + ' ' + base + operation.httpPath));
    lines.push('', 'Secret chỉ được hiện MỘT lần. Mất secret: liên hệ quản trị để cấp secret mới.');
    return lines.join('\n');
  }

  private async createApp(userId: number, appName: string, scope: string, metadata: CommonMetadata): Promise<Credentials> {
    // url bắt buộc (Fusio lỗi 500 nếu thiếu); chỉ dùng cho redirect_uri, client credentials không cần
    await this.backend().app().create({userId: userId, status: 1, name: appName, url: '', scopes: [scope], metadata: metadata});
    // tìm trong app của chính user này: tên app chỉ duy nhất theo từng user
    const owner = await this.backend().user().get('' + userId);
    const created = (owner.apps || []).find((entry) => entry.name === appName && entry.status !== 4);
    if (!created || created.id === undefined) {
      throw new Error('Không tìm thấy app ' + appName + ' sau khi tạo');
    }
    const app = await this.backend().app().get('' + created.id);
    return {appId: created.id, appName: appName, appKey: app.appKey || '', appSecret: app.appSecret || ''};
  }

  private async findUser(name: string): Promise<BackendUser | undefined> {
    const response = await this.backend().user().getAll(0, 1024, name);
    return (response.entry || []).find((entry) => entry.name === name);
  }

  private async findScope(name: string): Promise<BackendScope | undefined> {
    const response = await this.backend().scope().getAll(0, 1024, name);
    return (response.entry || []).find((entry) => entry.name === name);
  }

  private async findApp(name: string): Promise<BackendApp | undefined> {
    const response = await this.backend().app().getAll(0, 1024, name);
    return (response.entry || []).find((entry) => entry.name === name);
  }

  private async findRole(name: string) {
    const response = await this.backend().role().getAll(0, 1024, name);
    const role = (response.entry || []).find((entry) => entry.name === name);
    if (!role) {
      throw new Error('Không tìm thấy role ' + name);
    }
    return role;
  }

  private backend() {
    return this.fusio.getClient().backend();
  }

  private static toMetadata(info: SystemInfo): CommonMetadata {
    return {
      integration: 'system',
      systemName: info.name,
      contact: info.contact,
      sourceIp: info.sourceIp,
    };
  }

  private static fromMetadata(code: string, user: BackendUser): SystemInfo {
    const metadata: Record<string, string> = user.metadata || {};
    return {
      code: code,
      name: metadata['systemName'] || code,
      contact: metadata['contact'] || '',
      sourceIp: metadata['sourceIp'] || '',
      email: user.email || '',
    };
  }

  private static randomPassword(): string {
    const bytes = new Uint8Array(24);
    crypto.getRandomValues(bytes);
    // không ai dùng mật khẩu này: hệ thống xác thực bằng App-Key/Secret
    return 'Sv1-' + btoa(String.fromCharCode(...bytes)).replace(/[+/=]/g, 'x');
  }

}
