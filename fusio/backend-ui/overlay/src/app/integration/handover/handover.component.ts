import {Component, computed, input, output, signal} from '@angular/core';
import {FormsModule} from "@angular/forms";
import {ClipboardModule} from "ngx-clipboard";
import {BackendOperation} from "fusio-sdk";
import {Credentials, IntegrationService, SystemInfo} from "../integration.service";

/**
 * Hiện App-Key/App-Secret đúng một lần. Rời trang là mất: Fusio vẫn lưu secret, nhưng giao diện này
 * không có chỗ nào khác hiện lại (trang App cũng đã bỏ). Mất secret thì "Đổi secret".
 */
@Component({
  selector: 'app-integration-handover',
  templateUrl: './handover.component.html',
  imports: [FormsModule, ClipboardModule],
})
export class HandoverComponent {

  info = input.required<SystemInfo>();
  credentials = input.required<Credentials>();
  operations = input.required<Array<BackendOperation>>();
  done = output<void>();

  showSecret = signal(false);
  saved = signal(false);

  text = computed(() => this.service.handoverText(this.info(), this.credentials(), this.operations()));
  baseUrl = computed(() => this.service.getBaseUrl());

  constructor(private service: IntegrationService) {
  }

  download() {
    const blob = new Blob([this.text()], {type: 'text/plain;charset=utf-8'});
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'ban-giao-' + this.credentials().appName + '.txt';
    link.click();
    URL.revokeObjectURL(url);
    this.saved.set(true);
  }

}
