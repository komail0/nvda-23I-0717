# Kubernetes on Minikube (bonus)

Two deployments use the same image:

- **`nvda-agent`** runs 1 replica with the `Recreate` strategy and `AGENT_ENABLED=true`. It trains and promotes the model into the PVC `nvda-models`. It is the only pod that makes decisions or submits, so an event is never submitted twice.
- **`nvda-api`** runs `AGENT_ENABLED=false`. These are API-only replicas behind the Service `nvda-api`. They load the promoted model from the shared PVC, which they mount read-only. The HPA scales them from 1 to 4 replicas on CPU (target 50% of the 100m request).

Probes are the same in both deployments:

- `startupProbe`: `/health`. It allows up to 3 minutes for the agent's first model bootstrap.
- `livenessProbe`: `/health`
- `readinessProbe`: `/ready`. It returns 503 until a model is loaded.

## Run

```sh
minikube start --driver=docker --cpus=2 --memory=3072
minikube addons enable metrics-server
minikube image load ghcr.io/komail0/nvda-23i-0717:local   # or a GHCR tag, with imagePullPolicy changed

kubectl create namespace nvda
# the dataset is DVC-tracked, not in git, so the ConfigMap is created from the local file
kubectl -n nvda create configmap nvda-data --from-file=nvda.csv=data/nvda.csv
kubectl apply -f k8s/
kubectl -n nvda rollout status deploy/nvda-agent
kubectl -n nvda get deploy,pods,svc,hpa,pvc
kubectl -n nvda port-forward svc/nvda-api 8080:8000   # then: curl localhost:8080/ready
```

The cluster runs in offline mode, so it needs no secrets.

## How scaling was demonstrated

The full transcript with timestamps is in `evidence/k8s_scaling.txt`.

1. **Load.** An in-cluster load generator ran 8 parallel `curl` loops against `http://nvda-api:8000/metrics`:
   ```sh
   kubectl -n nvda run loadgen --image=curlimages/curl:8.11.1 --restart=Never -- sh -c 'for i in 1 2 3 4 5 6 7 8; do (while true; do curl -s -o /dev/null http://nvda-api:8000/metrics; done) & done; wait'
   ```
2. **Scale up.** CPU reached 468% of the request, and the HPA scaled `nvda-api` from 1 to 4 replicas. All 4 pods became Ready behind the Service.
3. **Scale down.** After `kubectl -n nvda delete pod loadgen`, the HPA scaled back down. The scale-down stabilization window is 60 s.
4. **Self-healing.** One api pod was deleted with `kubectl delete pod`. The Deployment created a replacement, which became Ready.

Stop the cluster with `minikube stop`. This keeps the cluster and the PVC.
