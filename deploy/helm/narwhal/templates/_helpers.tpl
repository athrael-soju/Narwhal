{{- define "narwhal.selector" -}}
app.kubernetes.io/name: narwhal
app.kubernetes.io/instance: {{ .root.Release.Name }}
app.kubernetes.io/component: {{ .component }}
{{- end -}}

{{- define "narwhal.routerName" -}}
narwhal-router
{{- end -}}

{{- define "narwhal.labels" -}}
{{ include "narwhal.selector" . }}
app.kubernetes.io/managed-by: {{ .root.Release.Service }}
app.kubernetes.io/version: {{ .root.Chart.AppVersion | quote }}
{{- end -}}

{{- define "narwhal.directChecks" -}}
{{- $e := .Values.directEngines -}}
{{- if ne $e.namespace .Release.Namespace -}}
{{- fail (printf "the engine URLs name namespace %s; install the release there, not in %s" $e.namespace .Release.Namespace) -}}
{{- end -}}
{{- if eq $e.serviceName "routers" -}}
{{- fail "the engines' headless Service may not be named routers, the router pair's Service" -}}
{{- end -}}
{{- if eq $e.sharedMount $e.modelMount -}}
{{- fail "directEngines mounts the model and the shared directory at one path; give each its own" -}}
{{- end -}}
{{- end -}}

{{- define "narwhal.stateClaim" -}}
{{- if .Values.directEngines -}}
{{ .Values.directEngines.stateClaim }}
{{- else -}}
{{ .Values.state.claimName }}
{{- end -}}
{{- end -}}

{{- define "narwhal.controller" -}}
{{ .Release.Name }}-controller
{{- end -}}

{{- define "narwhal.engineAccount" -}}
{{ .Release.Name }}-engine
{{- end -}}

{{- define "narwhal.clusterName" -}}
{{ .Release.Namespace }}-{{ .Release.Name }}-narwhal
{{- end -}}

{{/* JSON: monitoring.grafana.admin, or the generated Secret with "generated" set. Empty while the chart runs no Grafana. */}}
{{- define "narwhal.grafanaAdmin" -}}
{{- $monitoring := .Values.monitoring -}}
{{- if and $monitoring.enabled (not ($monitoring.dashboardConfigMap).enabled) -}}
{{- with $monitoring.grafana.admin -}}
{{- toJson . -}}
{{- else -}}
{{- toJson (dict "secretName" "grafana-admin" "userKey" "user" "passwordKey" "password" "generated" true) -}}
{{- end -}}
{{- end -}}
{{- end -}}

{{- define "narwhal.dashboard" -}}
{{- $dashboard := .Files.Get "files/observability/grafana-narwhal.json" -}}
{{- if or (not $dashboard) (contains "<<" $dashboard) (hasKey (fromJson $dashboard) "Error") -}}
{{- fail "the chart holds no rendered dashboard at files/observability/grafana-narwhal.json; run tools/maintenance/crd_schema.py" -}}
{{- end -}}
{{- $dashboard -}}
{{- end -}}

{{/* Input: {"configs", "fleet"}. */}}
{{- define "narwhal.relabelings" -}}
{{- $found := list -}}
{{- range .configs -}}
{{- $item := dict -}}
{{- range $key, $value := . -}}
{{- $_ := set $item (untitle (camelcase $key)) (ternary (replace "<<fleet>>" $.fleet (toString $value)) $value (kindIs "string" $value)) -}}
{{- end -}}
{{- $found = append $found $item -}}
{{- end -}}
{{- toJson $found -}}
{{- end -}}
