# Résultats

Ce document consigne les résultats mesurés du projet KubeSentinel : performance de la CI,
vulnérabilités détectées et corrigées, et validation du GitOps avec ArgoCD.

## Architecture déployée

- **Frontend** : Angular, servi par `nginx-unprivileged` (utilisateur non-root, port 8080)
- **API** : Flask, endpoints santé (`/healthz`), readiness et métriques Prometheus
- **Base de données** : PostgreSQL en StatefulSet, volume persistant 1Gi
- **Cluster** : k3d (1 serveur + 1 agent), Ingress Traefik, namespace `kubesentinel`
- **Images** : `ghcr.io/cool-user99/kubesentinel-{api,frontend}`, taguées par SHA de commit

## Pipeline CI/CD

Jobs : `lint-chart` → `test-api` → `build-scan-push (api / frontend)` → `update-values`.

| Run | Date | Durée | Résultat |
|---|---|---|---|
| Premier run (mise en place de la pipeline) | 2026-11-04 | 1m06s | ✅ succès |
| Run le plus récent | 2026-12-23 | 1m16s | ✅ succès |

Chaque job `build-scan-push` : construit l'image, exécute un rapport Trivy non bloquant
(CRITICAL + HIGH, informatif), puis un **scan bloquant** (`--severity CRITICAL --exit-code 1`).
Si une CVE CRITICAL est trouvée, le job échoue **avant** le push vers GHCR : aucune image
vulnérable ne peut atteindre le registre. Le job `update-values` ne tourne qu'après un push
réussi des deux images ; il commit le nouveau tag SHA dans `values.yaml` (`[skip ci]` pour
ne pas redéclencher la pipeline).

## Sécurité des images : deux incidents réels, deux corrections

### 1. Images initiales (v0.1.0) — avant la mise en place du gate CI

Premier scan Trivy des images de base :

| Image | CVE CRITICAL trouvées | Cause |
|---|---|---|
| API | CVE-2025-7458, CVE-2023-45853 | image de base `python` obsolète |
| Frontend | CVE-2026-111497 | `brotli-libs` obsolète dans l'image Alpine |

**Correction** : base API migrée vers `python:3.12.16-slim-trixie` ; base frontend vers
`nginx-unprivileged:1.30.6-alpine3.24` + `apk upgrade`. Résultat : **0 CRITICAL** sur les
deux images (l'API garde 45 HIGH, sans correctif disponible à cette date).

### 2. Nouvelles CVE découvertes par le gate CI en production (2026-12-23)

Le gate bloquant a arrêté un push légitime : 4 nouvelles CVE CRITICAL sur `nginx` dans
l'image frontend (CVE-2026-113425, 121810, 123007, 123633), corrigées en amont par
`nginx 1.30.7`. **Diagnostic** : l'image de base `nginxinc/nginx-unprivileged` épingle
`nginx` à une version exacte dans `/etc/apk/world` ; un simple `apk upgrade` ne le touche
jamais, car il respecte ce pin.

**Correction** : suppression des modules nginx non utilisés par ce projet (`geoip`,
`image-filter`, `njs`, `xslt` — aucun n'est référencé dans `nginx.conf`), ce qui lève la
contrainte de version et permet de forcer `nginx>=1.30.7`. Effet secondaire positif : 35
paquets de dépendances (libgd, freetype, libjpeg-turbo, etc.) devenus inutiles ont été
purgés, réduisant la surface d'attaque de l'image.

Vérifié par rebuild + rescan Trivy local avant le commit : **0 CRITICAL**. Confirmé ensuite
par le run CI `51332931481` (succès) et le déploiement en cluster via ArgoCD (image
`sha-5a3fa21`).

**Conclusion** : le gate CI a fonctionné exactement comme conçu — il a empêché une image
vulnérable d'atteindre le registre et la production, sans intervention manuelle sur le
cluster.

## GitOps avec ArgoCD

L'`Application` ArgoCD (`argocd/application.yaml`) pointe sur `helm/kubesentinel` avec
`syncPolicy.automated: { prune: true, selfHeal: true }`. Deux comportements validés :

### Push-to-deploy

Ajout d'une variable `LOG_LEVEL` dans `api-configmap.yaml`, commit + push sur `main`.
Cycle observé : `Synced/Healthy` → `OutOfSync` (détection du changement Git) →
`Synced/Progressing` (rolling update) → `Synced/Healthy`. Aucune commande `kubectl` ou
`helm` manuelle n'a été nécessaire ; la variable a été vérifiée présente dans le pod
(`LOG_LEVEL=info`).

### Rollback

Annulation du changement précédent avec `git revert` (nouveau commit, historique
préservé) + push. ArgoCD a détecté la dérive et redéployé l'état antérieur automatiquement,
confirmant que Git reste la seule source de vérité du cluster.

## Enseignements

- Un gate de sécurité automatisé n'est utile que s'il est **bloquant** : le scan non
  bloquant seul aurait laissé passer les 4 CVE nginx de décembre.
- Une image de base peut épingler ses propres paquets : `apk upgrade` (ou équivalent) ne
  suffit pas toujours, il faut vérifier les contraintes (`/etc/apk/world` sous Alpine).
- Avec `selfHeal: true`, tout changement doit passer par Git : un rollback ou un correctif
  fait directement sur le cluster serait automatiquement annulé par ArgoCD.
