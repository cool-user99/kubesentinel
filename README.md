# KubeSentinel

**Plateforme GitOps complète sur Kubernetes (k3d)** : une app 3-tiers déployée et maintenue
exclusivement via Git + ArgoCD, avec CI/CD sécurisée, monitoring, secrets chiffrés,
autoscaling et un agent IA qui détecte seul les pannes.

Projet personnel (PFE / recherche de stage/alternance Cloud), construit phase par phase,
chaque décision et chaque incident documentés avec des résultats mesurés — pas de chiffres
inventés : voir [`docs/results.md`](docs/results.md).

## Architecture

```mermaid
flowchart TB
    subgraph Git["GitHub (source de vérité)"]
        Repo[cool-user99/kubesentinel]
    end

    subgraph CI["GitHub Actions"]
        Lint[lint-chart] --> TestAPI[test-api] & TestAgent[test-agent]
        TestAPI & TestAgent --> Build[build-scan-push<br/>Trivy bloquant CRITICAL]
        Build --> Update[update-values<br/>commit du tag SHA]
    end

    Repo -->|push| CI
    Update -->|push| Repo

    subgraph Cluster["Cluster k3d"]
        subgraph argocd_ns["namespace argocd"]
            ArgoCD[ArgoCD<br/>selfHeal + prune]
        end

        subgraph ks_ns["namespace kubesentinel"]
            Front[Frontend Angular]
            API[API Flask]
            DB[(PostgreSQL)]
            Agent[Agent IA<br/>règles + LLM]
            Front -->|/api| API --> DB
            Agent -.diagnostic lecture seule.-> API
            Agent -.diagnostic lecture seule.-> DB
            HPA[HPA] -.scale.-> API
        end

        subgraph mon_ns["namespace monitoring"]
            Prom[Prometheus]
            Graf[Grafana]
            Prom --> Graf
        end

        subgraph sealed_ns["namespace kube-system"]
            SS[Contrôleur sealed-secrets]
        end

        ArgoCD -->|sync| ks_ns
        ArgoCD -->|sync| mon_ns
        ArgoCD -->|sync| sealed_ns
        Prom -. scrape /metrics .-> API
        Prom -. scrape /metrics .-> Agent
        Ollama[Ollama LLM local<br/>hors cluster] -.explique les anomalies.-> Agent
    end

    Repo -->|poll Git| ArgoCD
```

## Stack

| Couche | Techno |
|---|---|
| Frontend | Angular, servi par `nginx-unprivileged` |
| API | Flask, PostgreSQL |
| Base de données | PostgreSQL (StatefulSet, volume persistant) |
| Cluster | k3d (k3s dans Docker), Ingress Traefik |
| CI/CD | GitHub Actions, scan de vulnérabilités Trivy (bloquant sur CRITICAL) |
| GitOps | ArgoCD (`selfHeal: true`, `prune: true`) |
| Monitoring | kube-prometheus-stack (Prometheus + Grafana) |
| Secrets | Bitnami SealedSecrets (chiffrés dans Git, déchiffrés seulement en cluster) |
| Autoscaling | HorizontalPodAutoscaler (métrique CPU) |
| Agent IA | Détection d'anomalies par règles + diagnostic via LLM local (Ollama, `llama3.2:3b`) |

## Comment fonctionne le GitOps ici

Tout changement durable passe par un commit Git, jamais par une commande `kubectl`/`helm`
manuelle sur le cluster :

1. Un commit modifie un manifeste Helm, une valeur, ou un secret chiffré, et est poussé sur
   `main`.
2. ArgoCD détecte la dérive entre Git et le cluster (`OutOfSync`), puis applique
   automatiquement le changement (`selfHeal: true`).
3. Si quelqu'un modifiait le cluster directement avec `kubectl`, ArgoCD annulerait ce
   changement au prochain cycle — Git reste la seule source de vérité, démontré en pratique
   avec un `git revert` (voir `docs/results.md`, section GitOps).
4. Les images Docker ne sont jamais construites manuellement : la CI les construit, les scanne
   (Trivy, bloquant sur CRITICAL), les pousse sur GHCR, puis commit le nouveau tag SHA dans
   `values.yaml` — ce commit redéclenche automatiquement un déploiement via ArgoCD.

## Sécurité

- **Scan de vulnérabilités bloquant** en CI (Trivy, `--severity CRITICAL --exit-code 1`) :
  aucune image vulnérable ne peut atteindre le registre. A réellement bloqué un push en
  production (4 CVE CRITICAL sur `nginx`), voir `docs/results.md`.
- **Secrets jamais en clair dans Git** : mot de passe PostgreSQL et mot de passe admin
  Grafana chiffrés avec SealedSecrets (`kubeseal`), déchiffrables uniquement par le
  contrôleur en cluster via sa clé privée.
- **RBAC minimal pour l'agent IA** : `get`/`list`/`watch` uniquement, sur `pods`,
  `pods/log`, `events`, dans le namespace de l'app — jamais d'écriture, même après une
  détection d'anomalie.
- **Conteneurs non-root** (`nginx-unprivileged`, utilisateur non privilégié dans l'image de
  l'agent).
- Incident réel traité : un mot de passe Grafana resté en clair dans ce dépôt a été tourné
  (nouvelle valeur générée et chiffrée sans jamais être affichée) et l'ancien vérifié comme
  définitivement rejeté — l'historique Git n'a pas été réécrit, car ce n'est pas une
  protection fiable ; seule la rotation de la valeur en est une.

## Résultats mesurés (extraits, détails complets dans `docs/results.md`)

- CI : ~1min10 par run, gate Trivy bloquant réellement vérifié en production.
- HPA : scale-up 2→5 pods en **54s** sous charge (k6, 50 VUs), 0% d'erreur sur 15 466
  requêtes, scale-down en 26s après la fenêtre de stabilisation par défaut (5 min).
- Détection d'anomalies : pod cassé détecté en **22s**, anomalie résolue nettoyée en **25s**,
  aucun faux positif sur cluster sain, pas de double appel LLM.
- 3 incidents réels sur le stack de monitoring (CRDs trop volumineux pour le client-side
  apply, Grafana en crash-loop, opérateur ne revérifiant pas ses pré-requis) diagnostiqués et
  corrigés, documentés avec cause racine.

## Captures d'écran

**ArgoCD** — `Application`s `Synced`/`Healthy` :

![ArgoCD](docs/screenshots/argocd.png)

**CI** — run GitHub Actions vert (`lint-chart`, `test-api`, `test-agent`,
`build-scan-push`, `update-values`) :

![CI](docs/screenshots/ci.png)

**Grafana** — dashboard Kubernetes avec de vraies métriques du cluster :

![Grafana](docs/screenshots/grafana.png)

**HPA** — scale-up réel sous charge (5/5 pods, `cpu: 171%/70%`) :

![HPA](docs/screenshots/hpa.png)

**Agent IA** — anomalie détectée (`ImagePullBackOff`) avec diagnostic LLM :

![Anomalie détectée](docs/screenshots/anomaly.png)

## Installation (cluster de démo local)

Prérequis : Docker Desktop, `k3d`, `kubectl`, `helm`, `kubeseal` (pour recréer vos propres
secrets — ceux de ce dépôt sont chiffrés avec une clé qui n'existe que sur ma machine).

```bash
# 1. Cluster k3d avec le port 80 du load-balancer exposé en local
k3d cluster create kubesentinel -p "8081:80@loadbalancer"

# 2. ArgoCD
kubectl create namespace argocd
kubectl apply -n argocd -f https://raw.githubusercontent.com/argoproj/argo-cd/stable/manifests/install.yaml

# 3. Contrôleur de secrets (requis avant l'app, qui référence un SealedSecret)
kubectl apply -f argocd/sealed-secrets.yaml

# 4. Vos propres secrets chiffrés (ceux du dépôt ne sont pas déchiffrables sans ma clé) :
#    régénérez-les avec kubeseal contre VOTRE contrôleur avant de pousser sur votre fork,
#    pour le mot de passe PostgreSQL (k8s/security/db-sealed-secret.yaml) et Grafana
#    (monitoring/secrets/grafana-sealed-secret.yaml).

# 5. Application principale + monitoring
kubectl apply -f argocd/application.yaml
kubectl apply -f argocd/monitoring.yaml

# 6. (Optionnel) Ollama en local, pour l'agent IA
ollama pull llama3.2:3b
ollama serve
```

Une fois synchronisé : l'app est sur `http://localhost:8081`, Grafana sur
`http://grafana.localhost` (via le même port 8081, en-tête `Host`), identifiant `admin` et
mot de passe récupérable dans le `SealedSecret` que vous aurez généré.

## Limites connues

- Agent IA basé sur un petit modèle local (3B paramètres) : fiable pour collecter le contexte,
  pas toujours pour l'interpréter correctement (voir `docs/results.md`, Phase 5).
- Pas d'alerting actif (Alertmanager désactivé) : la détection d'anomalies expose un état et
  une métrique, mais ne notifie personne automatiquement.
- Testé sur un unique cluster k3d local, pas en conditions multi-nœuds ou multi-tenant.

## Pour aller plus loin

Le détail complet — chaque incident réel, sa cause racine, sa correction, et tous les
chiffres mesurés phase par phase — est dans [`docs/results.md`](docs/results.md).
