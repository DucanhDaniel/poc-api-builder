import {Component, OnInit, signal} from '@angular/core';
import {DatePipe} from "@angular/common";
import {RouterLink} from "@angular/router";
import {ErrorService, MessageComponent} from "ngx-fusio-sdk";
import {BackendApp, BackendOperation, CommonMessage} from "fusio-sdk";
import {APP_STATUS, Credentials, IntegrationService, SystemEntry, SYSTEM_USER_PREFIX} from "../integration.service";
import {HandoverComponent} from "../handover/handover.component";

/**
 * Danh sách hệ thống đã cấp API + các việc sau bàn giao: sửa API, đổi secret, khoá app, cắt quyền.
 */
@Component({
  selector: 'app-integration-list',
  templateUrl: './list.component.html',
  imports: [RouterLink, MessageComponent, DatePipe, HandoverComponent],
})
export class ListComponent implements OnInit {

  readonly prefix = SYSTEM_USER_PREFIX;
  readonly appStatus = APP_STATUS;

  loading = signal(true);
  busy = signal(false);
  response = signal<CommonMessage | undefined>(undefined);
  operations = signal<Array<BackendOperation>>([]);
  systems = signal<Array<SystemEntry>>([]);

  // sửa API của một hệ thống
  editing = signal<string | undefined>(undefined);
  editSelected = signal<Set<number>>(new Set());
  editUnpublish = signal<Set<number>>(new Set());

  // secret mới sau khi đổi: chỉ giữ tới khi bấm Xong
  handover = signal<{ entry: SystemEntry, credentials: Credentials } | undefined>(undefined);

  constructor(private service: IntegrationService, private error: ErrorService) {
  }

  async ngOnInit() {
    await this.load();
  }

  async load() {
    this.loading.set(true);
    try {
      const operations = await this.service.getOperations();
      this.operations.set(operations);
      this.systems.set(await this.service.listSystems(operations));
    } catch (error) {
      this.response.set(this.error.convert(error));
    } finally {
      this.loading.set(false);
    }
  }

  activeApps(entry: SystemEntry): number {
    return entry.apps.filter((item) => item.app.status === 1).length;
  }

  startEdit(entry: SystemEntry) {
    this.response.set(undefined);
    this.editing.set(entry.code);
    this.editSelected.set(new Set(entry.operations.map((operation) => operation.id as number)));
    this.editUnpublish.set(new Set());
  }

  toggleEdit(operation: BackendOperation) {
    const id = operation.id as number;
    const selected = new Set(this.editSelected());
    const unpublish = new Set(this.editUnpublish());
    if (selected.has(id)) {
      selected.delete(id);
      unpublish.delete(id);
    } else {
      selected.add(id);
      if (operation.public) {
        unpublish.add(id);
      }
    }
    this.editSelected.set(selected);
    this.editUnpublish.set(unpublish);
  }

  toggleEditUnpublish(operation: BackendOperation) {
    const unpublish = new Set(this.editUnpublish());
    const id = operation.id as number;
    unpublish.has(id) ? unpublish.delete(id) : unpublish.add(id);
    this.editUnpublish.set(unpublish);
  }

  async saveEdit(entry: SystemEntry) {
    if (this.editSelected().size === 0) {
      this.response.set({success: false, message: 'Hệ thống phải còn ít nhất một API; muốn cắt hết thì dùng "Cắt quyền".'});
      return;
    }
    await this.run(async () => {
      const unpublish = [...this.editUnpublish()].filter((id) => this.editSelected().has(id));
      const steps = await this.service.updateOperations(entry, [...this.editSelected()], unpublish);
      this.editing.set(undefined);
      const errors = steps.filter((step) => step.state === 'error');
      if (errors.length > 0) {
        return {success: false, message: 'Đã lưu danh sách API, nhưng: ' + errors.map((step) => step.label + ' (' + step.message + ')').join('; ')};
      }
      return {success: true, message: 'Đã lưu: ' + entry.code + ' gọi được ' + this.editSelected().size + ' API. Có hiệu lực ngay, kể cả token đang dùng.'};
    });
  }

  async rotate(entry: SystemEntry) {
    if (!confirm('Tạo App-Key/Secret mới cho ' + entry.info.name + '?\n\nApp cũ vẫn chạy để hệ thống chuyển dần; khoá app cũ sau khi họ đã đổi xong.')) {
      return;
    }
    await this.run(async () => {
      const credentials = await this.service.rotate(entry);
      this.handover.set({entry: entry, credentials: credentials});
      return undefined;
    });
  }

  closeHandover() {
    this.handover.set(undefined);
    this.load();
  }

  async disableApp(entry: SystemEntry, app: BackendApp) {
    if (!confirm('Khoá app "' + app.name + '" của ' + entry.info.name + '?\n\nMọi token app này đã cấp bị thu hồi ngay; hệ thống còn dùng key/secret của app này sẽ bị 401.')) {
      return;
    }
    await this.run(async () => {
      const revoked = await this.service.disableApp(app);
      return {success: true, message: 'Đã khoá app ' + app.name + ', thu hồi ' + revoked + ' token.'};
    });
  }

  async revoke(entry: SystemEntry) {
    if (!confirm('Cắt quyền toàn bộ hệ thống ' + entry.info.name + '?\n\nKhoá mọi app, thu hồi mọi token, khoá user ' + this.prefix + entry.code + '. Có hiệu lực ngay.')) {
      return;
    }
    await this.run(async () => {
      const revoked = await this.service.revokeSystem(entry);
      return {success: true, message: 'Đã cắt quyền ' + entry.code + ': thu hồi ' + revoked + ' token.'};
    });
  }

  async enable(entry: SystemEntry) {
    if (!confirm('Mở lại hệ thống ' + entry.info.name + '?\n\nApp cũ vẫn khoá; sau đó bấm "Đổi secret" để cấp key/secret mới.')) {
      return;
    }
    await this.run(async () => {
      await this.service.enableUser(entry);
      return {success: true, message: 'Đã mở lại user ' + this.prefix + entry.code + '. Bấm "Đổi secret" để cấp key mới.'};
    });
  }

  private async run(action: () => Promise<CommonMessage | undefined>) {
    this.response.set(undefined);
    this.busy.set(true);
    try {
      const message = await action();
      if (message) {
        this.response.set(message);
      }
      if (!this.handover()) {
        await this.load();
      }
    } catch (error) {
      this.response.set(this.error.convert(error));
      await this.load();
    } finally {
      this.busy.set(false);
    }
  }

}
