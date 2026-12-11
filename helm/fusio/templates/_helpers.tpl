{{- define "fusio.fullname" -}}
{{- if contains .Chart.Name .Release.Name -}}
{{- .Release.Name | trunc 63 | trimSuffix "-" -}}
{{- else -}}
{{- printf "%s-%s" .Release.Name .Chart.Name | trunc 63 | trimSuffix "-" -}}
{{- end -}}
{{- end -}}

{{- define "fusio.labels" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{- define "fusio.selector" -}}
app.kubernetes.io/name: {{ .Chart.Name }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end -}}

{{- define "fusio.secretName" -}}
{{- .Values.existingSecret | default (printf "%s-secret" (include "fusio.fullname" .)) -}}
{{- end -}}

{{- define "fusio.dbHost" -}}
{{- if .Values.mysql.enabled -}}
{{- printf "%s-mysql" (include "fusio.fullname" .) -}}
{{- else -}}
{{- required "Cần externalDatabase.host (hoặc mysql.enabled=true cho dev)" .Values.externalDatabase.host -}}
{{- end -}}
{{- end -}}

{{- define "fusio.image" -}}
{{- printf "%s:%s" .Values.image.repository (.Values.image.tag | default .Chart.AppVersion) -}}
{{- end -}}

{{/* Biến môi trường chung cho init, web, worker */}}
{{- define "fusio.env" -}}
- name: FUSIO_PROJECT_KEY
  valueFrom: { secretKeyRef: { name: {{ include "fusio.secretName" . }}, key: project-key } }
- name: FUSIO_DB_PASSWORD
  valueFrom: { secretKeyRef: { name: {{ include "fusio.secretName" . }}, key: db-password } }
- name: FUSIO_CONNECTION
  value: "pdo-mysql://{{ .Values.externalDatabase.user }}:$(FUSIO_DB_PASSWORD)@{{ include "fusio.dbHost" . }}:{{ .Values.externalDatabase.port }}/{{ .Values.externalDatabase.database }}"
- name: FUSIO_ENV
  value: prod
- name: FUSIO_DEBUG
  value: "false"
- name: FUSIO_URL
  value: {{ .Values.publicUrl | quote }}
- name: FUSIO_APPS_URL
  value: {{ printf "%s/apps" .Values.publicUrl | quote }}
- name: FUSIO_TRUSTED_IP_HEADER
  value: {{ .Values.trustedIpHeader | quote }}
- name: FUSIO_OFFLINE
  value: {{ ternary "1" "0" .Values.offline | quote }}
- name: FUSIO_BACKEND_USER
  value: {{ .Values.backendUser.username | quote }}
- name: FUSIO_BACKEND_EMAIL
  value: {{ .Values.backendUser.email | quote }}
- name: FUSIO_BACKEND_PW
  valueFrom: { secretKeyRef: { name: {{ include "fusio.secretName" . }}, key: backend-password } }
- name: FUSIO_CACHE_TTL
  value: {{ .Values.cacheTtlSeconds | quote }}
{{- end -}}

{{- define "fusio.volumeMounts" -}}
- name: fusio-k8s
  mountPath: /var/www/html/fusio/provider.php
  subPath: provider.php
  readOnly: true
- name: fusio-k8s
  mountPath: /var/www/html/fusio/resources/container.php
  subPath: container.php
  readOnly: true
- name: fusio-scripts
  mountPath: /opt/fusio-k8s
  readOnly: true
{{- end -}}

{{- define "fusio.volumes" -}}
- name: fusio-k8s
  configMap:
    name: {{ include "fusio.fullname" . }}-config
- name: fusio-scripts
  configMap:
    name: {{ include "fusio.fullname" . }}-scripts
    defaultMode: 0755
{{- end -}}

{{/*
offline: trỏ marketplace của Fusio về 127.0.0.1. Mỗi lần pod web khởi động, `marketplace:env` (điền API_URL vào
giao diện) gọi https://api.fusio-project.org trước, chỉ khi lỗi mới dùng app có sẵn trong image. Mạng nội bộ chặn
kiểu DROP thì kết nối treo ~2 phút -> startup probe giết pod. Bị từ chối ngay thì fallback trong 0 s.
(sdkgen.app thì không trỏ được kiểu này: lỗi kết nối ở đó không được bắt -> 500; gỡ trong container.php.)
*/}}
{{- define "fusio.hostAliases" -}}
{{- if .Values.offline -}}
hostAliases:
  - ip: "127.0.0.1"
    hostnames: ["api.fusio-project.org"]
{{- end }}
{{- end }}

{{/* Đường ra chung của web và worker (networkpolicy.yaml) */}}
{{- define "fusio.np.egress" -}}
- to: {{- toYaml .Values.networkPolicy.dns | nindent 4 }}
  ports:
    - { protocol: UDP, port: 53 }
    - { protocol: TCP, port: 53 }
{{- if .Values.mysql.enabled }}
- to:
    - podSelector:
        matchLabels: {{- include "fusio.selector" . | nindent 10 }}
          app.kubernetes.io/component: mysql
  ports:
    - { protocol: TCP, port: 3306 }
{{- else }}
- to:
    - ipBlock:
        cidr: {{ required "networkPolicy.enabled cần networkPolicy.databaseCIDR (dải IP của DB ngoài, vd 10.0.5.10/32)" .Values.networkPolicy.databaseCIDR }}
  ports:
    - { protocol: TCP, port: {{ .Values.externalDatabase.port }} }
{{- end }}
{{- with .Values.networkPolicy.extraEgress }}
{{ toYaml . }}
{{- end }}
{{- end }}
