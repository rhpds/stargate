{{/*
Which clusters the scanner is told to scan.

`scanner.clusters` wins when set. Otherwise the fleet is the set of clusters the
chart itself renders kubeconfigs for, so a fresh install names its clusters once
(in `secrets.kubeconfigs.clusters`) instead of twice, and the two can never
disagree. An install that supplies cluster credentials some other way has to
say which clusters to scan: the chart cannot read a Secret it does not render.
*/}}
{{- define "stargate.scannerClusters" -}}
{{- $explicit := .Values.scanner.clusters | default "" -}}
{{- if $explicit -}}
{{- $explicit -}}
{{- else -}}
{{- $clusters := .Values.secrets.kubeconfigs.clusters | default dict -}}
{{- join "," (keys $clusters | sortAlpha) -}}
{{- end -}}
{{- end -}}

{{/*
The Secret the API, scheduler and Babylon worker all mount at
secrets.mountPath. It holds one `kubeconfig-<cluster>` key per cluster plus an
optional `kubeconfig-executor`.
*/}}
{{- define "stargate.kubeconfigSecretName" -}}
{{- .Values.secrets.kubeconfigs.existingSecret | default "stargate-kubeconfigs" -}}
{{- end -}}
