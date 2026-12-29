{{- define "marrow.image" -}}
{{- $repo := required "image.repository is required" .Values.image.repository -}}
{{- if .Values.image.digest -}}
{{- if not (regexMatch "^sha256:[a-f0-9]{64}$" .Values.image.digest) -}}
{{- fail "image.digest must be a sha256 digest" -}}
{{- end -}}
{{- printf "%s@%s" $repo .Values.image.digest -}}
{{- else -}}
{{- printf "%s:%s" $repo (default .Chart.AppVersion .Values.image.tag | toString) -}}
{{- end -}}
{{- end -}}

{{/* Arguments: the name of the value for the message, and the value. */}}
{{- define "marrow.replicas" -}}
{{- $value := index . 1 | toString -}}
{{- if not (regexMatch "^[1-9][0-9]{0,2}$" $value) -}}
{{- fail (printf "%s must be a whole number from 1 to 999, got %q" (index . 0) $value) -}}
{{- end -}}
{{- $value -}}
{{- end -}}

{{/* Without a CA the API server would trust only public ones, and every write would be rejected. */}}
{{- define "marrow.webhookCa" -}}
{{- $ca := .Values.webhook.caBundle -}}
{{- if and $ca .Values.webhook.injectCaFrom -}}
{{- fail "set only one of webhook.caBundle and webhook.injectCaFrom" -}}
{{- else if $ca -}}
caBundle: {{ $ca | quote }}
{{- else if not .Values.webhook.injectCaFrom -}}
{{- fail "webhook.enabled needs webhook.caBundle or webhook.injectCaFrom" -}}
{{- end -}}
{{- end -}}
