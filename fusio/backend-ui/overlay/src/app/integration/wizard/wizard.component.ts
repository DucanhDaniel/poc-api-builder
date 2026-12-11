import {Component, computed, OnInit, signal} from '@angular/core';
import {FormsModule} from "@angular/forms";
import {Router, RouterLink} from "@angular/router";
import {ErrorService, MessageComponent} from "ngx-fusio-sdk";
import {BackendOperation, CommonMessage} from "fusio-sdk";
import {Credentials, IntegrationService, Step, SYSTEM_USER_PREFIX, SystemInfo} from "../integration.service";
import {HandoverComponent} from "../handover/handover.component";

/**
 * Cấp API cho một hệ thống: 1 thông tin -> 2 chọn API -> 3 xem lại -> 4 bàn giao (secret hiện một lần).
 */
@Component({
  selector: 'app-integration-wizard',
  templateUrl: './wizard.component.html',
  imports: [FormsModule, RouterLink, MessageComponent, HandoverComponent],
})
export class WizardComponent implements OnInit {

  readonly prefix = SYSTEM_USER_PREFIX;

  step = signal(1);
  busy = signal(false);
  response = signal<CommonMessage | undefined>(undefined);

  info: SystemInfo = {code: '', name: '', contact: '', sourceIp: '', email: ''};
  codeError = signal<string | undefined>(undefined);

  operations = signal<Array<BackendOperation>>([]);
  selected = signal<Set<number>>(new Set());
  unpublish = signal<Set<number>>(new Set());

  chosen = computed(() => this.operations().filter((operation) => this.selected().has(operation.id as number)));
  chosenPublic = computed(() => this.chosen().filter((operation) => operation.public));

  steps = signal<Array<Step>>([]);
  credentials = signal<Credentials | undefined>(undefined);

  constructor(private service: IntegrationService, private error: ErrorService, private router: Router) {
  }

  async ngOnInit() {
    try {
      this.operations.set(await this.service.getOperations());
    } catch (error) {
      this.response.set(this.error.convert(error));
    }
  }

  async next1() {
    this.response.set(undefined);
    this.info.code = (this.info.code || '').trim().toLowerCase();
    this.info.name = (this.info.name || '').trim();
    this.info.email = (this.info.email || '').trim();
    const codeError = IntegrationService.validateCode(this.info.code);
    this.codeError.set(codeError);
    if (codeError) {
      return;
    }
    if (!this.info.name) {
      this.response.set({success: false, message: 'Nhập tên hệ thống.'});
      return;
    }
    this.busy.set(true);
    try {
      const conflicts = await this.service.findConflicts(this.info.code);
      if (conflicts.length > 0) {
        this.response.set({
          success: false,
          message: 'Mã "' + this.info.code + '" đã được dùng (' + conflicts.join(', ') + '). Chọn mã khác, hoặc quản lý hệ thống đó ở trang danh sách.'
        });
        return;
      }
      this.step.set(2);
    } catch (error) {
      this.response.set(this.error.convert(error));
    } finally {
      this.busy.set(false);
    }
  }

  toggle(operation: BackendOperation) {
    const id = operation.id as number;
    const selected = new Set(this.selected());
    const unpublish = new Set(this.unpublish());
    if (selected.has(id)) {
      selected.delete(id);
      unpublish.delete(id);
    } else {
      selected.add(id);
      if (operation.public) {
        unpublish.add(id);
      }
    }
    this.selected.set(selected);
    this.unpublish.set(unpublish);
  }

  toggleUnpublish(operation: BackendOperation) {
    const id = operation.id as number;
    const unpublish = new Set(this.unpublish());
    unpublish.has(id) ? unpublish.delete(id) : unpublish.add(id);
    this.unpublish.set(unpublish);
  }

  next2() {
    this.response.set(undefined);
    if (this.selected().size === 0) {
      this.response.set({success: false, message: 'Chọn ít nhất một API.'});
      return;
    }
    this.step.set(3);
  }

  back() {
    this.response.set(undefined);
    this.step.set(this.step() - 1);
  }

  async execute() {
    this.response.set(undefined);
    this.busy.set(true);
    const steps: Array<Step> = [];
    this.steps.set(steps);
    try {
      const credentials = await this.service.createSystem(
        this.info,
        this.chosen().map((operation) => operation.id as number),
        this.chosen().filter((operation) => this.unpublish().has(operation.id as number)).map((operation) => operation.id as number),
        steps
      );
      this.steps.set([...steps]);
      this.credentials.set(credentials);
      this.step.set(4);
    } catch (error) {
      const message = this.error.convert(error);
      steps.push({label: 'Dừng do lỗi', state: 'error', message: message.message});
      this.steps.set([...steps]);
      this.response.set({
        success: false,
        message: (message.message || 'Lỗi') + ' — các bước đã xong được giữ lại; sửa nguyên nhân rồi bấm "Tạo" lần nữa, bước nào đã có sẽ được dùng lại.'
      });
    } finally {
      this.busy.set(false);
    }
  }

  finish() {
    // bỏ secret khỏi bộ nhớ trang trước khi rời đi
    this.credentials.set(undefined);
    this.router.navigate(['/integration']);
  }

}
