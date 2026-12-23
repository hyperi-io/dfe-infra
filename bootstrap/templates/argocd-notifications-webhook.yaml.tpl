# The webhook URL Argo CD's notices go to, merged into the Secret the argo-cd chart creates.
# Rendered when DFE_NOTIFICATIONS_WEBHOOK_REF names its path in the secrets store, under the key url.
apiVersion: external-secrets.io/v1
kind: ExternalSecret
metadata:
  name: argocd-notifications-webhook
  namespace: argocd
spec:
  refreshInterval: 1h
  secretStoreRef:
    name: dfe-secret-store
    kind: ClusterSecretStore
  target:
    name: argocd-notifications-secret
    creationPolicy: Merge
  data:
    - secretKey: deploy-webhook-url
      remoteRef:
        key: "${DFE_NOTIFICATIONS_WEBHOOK_REF}"
        property: url
