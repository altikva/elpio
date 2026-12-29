# GUESS: README l.106 'Create the ClusterIssuer first', with no example nor link; I followed cert-manager.io/docs/configuration/selfsigned (bootstrapping a CA)
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
cat > company-ca.yaml <<'EOF'
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: selfsigned-bootstrap
spec:
  selfSigned: {}
---
apiVersion: cert-manager.io/v1
kind: Certificate
metadata:
  name: company-ca
  namespace: cert-manager
spec:
  isCA: true
  commonName: company-ca
  secretName: company-ca
  privateKey:
    algorithm: ECDSA
    size: 256
  issuerRef:
    name: selfsigned-bootstrap
    kind: ClusterIssuer
    group: cert-manager.io
---
apiVersion: cert-manager.io/v1
kind: ClusterIssuer
metadata:
  name: company-ca
spec:
  ca:
    secretName: company-ca
EOF
set -x
for i in $(seq 1 10); do kubectl apply -f company-ca.yaml && break; sleep 6; done
kubectl wait --for=condition=Ready clusterissuer/company-ca --timeout=120s
kubectl get clusterissuer
kubectl get secret company-ca -n cert-manager -o jsonpath='{.data.tls\.crt}' | base64 -d > ca.crt
openssl x509 -in ca.crt -noout -subject -dates
