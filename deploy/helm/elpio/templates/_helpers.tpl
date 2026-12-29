{{- define "elpio.image" -}}
{{- $tag := .Values.image.tag | default .Chart.AppVersion -}}
{{- printf "%s:%s" .Values.image.repository $tag -}}
{{- end -}}

{{- define "elpio.labels" -}}
app.kubernetes.io/name: elpio
app.kubernetes.io/managed-by: {{ .Release.Service }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
helm.sh/chart: {{ printf "%s-%s" .Chart.Name .Chart.Version }}
{{- end -}}

{{/* What tells the namespaces of the platform: the operator and the webhook read the same. */}}
{{- define "elpio.platformEnv" -}}
- name: ELPIO_ENGINE
  value: {{ .Values.engine | quote }}
{{- with (.Values.keda).httpScaler }}
- name: ELPIO_KEDA_HTTP_SCALER
  value: {{ . | quote }}
{{- end }}
{{- with (.Values.tenants).allowedNamespaces }}
- name: ELPIO_TENANT_ALLOWED_NAMESPACES
  value: {{ join "," . | quote }}
{{- end }}
{{- end -}}
