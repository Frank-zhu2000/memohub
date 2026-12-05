{{/*
Expand the name of the chart.
*/}}
{{- define "memohub.name" -}}
{{- default .Chart.Name .Values.nameOverride | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Create a default fully qualified app name.
*/}}
{{- define "memohub.fullname" -}}
{{- if .Values.fullnameOverride }}
{{- .Values.fullnameOverride | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- $name := default .Chart.Name .Values.nameOverride }}
{{- if contains $name .Release.Name }}
{{- .Release.Name | trunc 63 | trimSuffix "-" }}
{{- else }}
{{- printf "%s-%s" .Release.Name $name | trunc 63 | trimSuffix "-" }}
{{- end }}
{{- end }}
{{- end }}

{{/*
Create chart name and version as used by the chart label.
*/}}
{{- define "memohub.chart" -}}
{{- printf "%s-%s" .Chart.Name .Chart.Version | replace "+" "_" | trunc 63 | trimSuffix "-" }}
{{- end }}

{{/*
Common labels
*/}}
{{- define "memohub.labels" -}}
helm.sh/chart: {{ include "memohub.chart" . }}
{{ include "memohub.selectorLabels" . }}
{{- if .Chart.AppVersion }}
app.kubernetes.io/version: {{ .Chart.AppVersion | quote }}
{{- end }}
app.kubernetes.io/managed-by: {{ .Release.Service }}
{{- end }}

{{/*
Selector labels
*/}}
{{- define "memohub.selectorLabels" -}}
app.kubernetes.io/name: {{ include "memohub.name" . }}
app.kubernetes.io/instance: {{ .Release.Name }}
{{- end }}

{{- define "memohub.apiSelectorLabels" -}}
{{ include "memohub.selectorLabels" . }}
app.kubernetes.io/component: api
{{- end }}

{{- define "memohub.mcpSelectorLabels" -}}
{{ include "memohub.selectorLabels" . }}
app.kubernetes.io/component: mcp
{{- end }}

{{- define "memohub.proxySelectorLabels" -}}
{{ include "memohub.selectorLabels" . }}
app.kubernetes.io/component: proxy
{{- end }}

{{- define "memohub.postgresSelectorLabels" -}}
{{ include "memohub.selectorLabels" . }}
app.kubernetes.io/component: postgres
{{- end }}

{{- define "memohub.redisSelectorLabels" -}}
{{ include "memohub.selectorLabels" . }}
app.kubernetes.io/component: redis
{{- end }}

{{- define "memohub.image" -}}
{{- $tag := default .Chart.AppVersion .Values.image.tag -}}
{{- printf "%s:%s" .Values.image.repository $tag -}}
{{- end }}

{{- define "memohub.configMapName" -}}
{{- printf "%s-config" (include "memohub.fullname" .) -}}
{{- end }}

{{- define "memohub.secretName" -}}
{{- if .Values.secrets.existingSecret -}}
{{- .Values.secrets.existingSecret -}}
{{- else -}}
{{- printf "%s-secrets" (include "memohub.fullname" .) -}}
{{- end -}}
{{- end }}

{{- define "memohub.apiUrl" -}}
{{- printf "http://%s-api:%d" (include "memohub.fullname" .) (int .Values.api.service.port) -}}
{{- end }}

{{- define "memohub.postgresDsn" -}}
{{- if .Values.secrets.postgresDsn -}}
{{- .Values.secrets.postgresDsn -}}
{{- else if .Values.postgresql.internal.enabled -}}
{{- printf "postgresql://%s:%s@%s-postgres:%d/%s" .Values.postgresql.internal.auth.username .Values.postgresql.internal.auth.password (include "memohub.fullname" .) (int .Values.postgresql.internal.port) .Values.postgresql.internal.auth.database -}}
{{- else -}}
{{- "" -}}
{{- end -}}
{{- end }}

{{- define "memohub.redisUrl" -}}
{{- if .Values.secrets.redisUrl -}}
{{- .Values.secrets.redisUrl -}}
{{- else if .Values.redis.internal.enabled -}}
{{- printf "redis://%s-redis:%d/0" (include "memohub.fullname" .) (int .Values.redis.internal.port) -}}
{{- else -}}
{{- "" -}}
{{- end -}}
{{- end }}
