# GUESS: nothing in the README on HTTPS with the KEDA engine; I install an ingress controller (Traefik, my choice) and follow keda.sh/http-add-on/0.16/user-guide/configure-ingress: an Ingress in the namespace keda, in front of the interceptor, plus the cert-manager annotation
export PATH="$PWD/venv/bin:$PATH" KUBECONFIG="$PWD/kubeconfig"
cat > hello-ingress.yaml <<'Y'
apiVersion: networking.k8s.io/v1
kind: Ingress
metadata:
  name: hello
  namespace: keda
  annotations:
    cert-manager.io/cluster-issuer: company-ca
spec:
  ingressClassName: traefik
  tls:
    - hosts: [hello.example.test]
      secretName: hello-example-test-tls
  rules:
    - host: hello.example.test
      http:
        paths:
          - path: /
            pathType: Prefix
            backend:
              service:
                name: keda-add-ons-http-interceptor-proxy
                port:
                  number: 8080
Y
set -x
helm repo add traefik https://traefik.github.io/charts
helm repo update
helm install traefik traefik/traefik --namespace traefik --create-namespace
kubectl -n traefik rollout status deployment/traefik --timeout=180s
kubectl get ingressclass
kubectl get svc -n traefik
kubectl apply -f hello-ingress.yaml
sleep 10
kubectl wait --for=condition=Ready certificate/hello-example-test-tls -n keda --timeout=120s
kubectl get ingress,certificate -n keda
