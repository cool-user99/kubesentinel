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

## Enseignements (Phases 1-2)

- Un gate de sécurité automatisé n'est utile que s'il est **bloquant** : le scan non
  bloquant seul aurait laissé passer les 4 CVE nginx de décembre.
- Une image de base peut épingler ses propres paquets : `apk upgrade` (ou équivalent) ne
  suffit pas toujours, il faut vérifier les contraintes (`/etc/apk/world` sous Alpine).
- Avec `selfHeal: true`, tout changement doit passer par Git : un rollback ou un correctif
  fait directement sur le cluster serait automatiquement annulé par ArgoCD.

## Phase 3 — Monitoring (Prometheus / Grafana)

Déployé via une seconde `Application` ArgoCD (`argocd/monitoring.yaml`), en multi-source :
le chart `kube-prometheus-stack` (dépôt Helm `prometheus-community`) combiné aux valeurs
personnalisées `monitoring/values.yaml` de ce dépôt (alias `$values`). Namespace `monitoring`,
Alertmanager désactivé (non nécessaire pour un cluster de démo), rétention Prometheus 2j.

### Trois incidents réels, résolus en diagnostiquant les logs des composants

| # | Symptôme | Cause racine | Correction |
|---|---|---|---|
| 1 | `SyncFailed` sur les CRDs (`prometheuses`, `alertmanagers`...) | Les CRDs du chart dépassent la limite de 262 144 octets de l'annotation `last-applied-configuration` utilisée par le client-side apply | `syncOptions: [ServerSideApply=true]` — mais l'`operation` de sync en cours avait mis en cache les anciennes options ; il a fallu la vider (`kubectl patch application ... -p '{"operation":null}'`) pour forcer une relecture du spec |
| 2 | Pod Grafana en crash-loop (tué par le liveness probe) | Grafana 13.x tente de télécharger des plugins par défaut depuis grafana.com au démarrage ; sur ce cluster l'egress est trop lent, le démarrage dépasse le délai du probe | `"grafana.ini": { plugins: { preinstall_disabled: true } }` dans `monitoring/values.yaml` |
| 3 | `Prometheus` CR `Synced` mais aucun pod/StatefulSet créé | prometheus-operator vérifie l'existence des CRDs **uniquement à son démarrage** et met le résultat en cache ; il avait démarré avant la correction de l'incident 1 et n'a jamais revérifié | `kubectl rollout restart deployment monitoring-kube-prometheus-operator` |

### Vérification de bout en bout

- ArgoCD `monitoring` : `Synced` / `Healthy`.
- Grafana accessible (`kubectl port-forward svc/monitoring-grafana 3000:80`, identifiant
  `admin` ; mot de passe initial retiré de ce document en Phase 8, voir plus bas) ;
  dashboards `kubernetes-mixin` auto-provisionnés affichent de
  vraies données (CPU/mémoire par namespace, confirmant même le pic de charge de
  l'installation du stack lui-même).
- Instrumentation applicative : l'API expose déjà `/metrics` (`prometheus-client`, Flask).
  Ajout d'un `ServiceMonitor` custom dans le chart `helm/kubesentinel`
  (`templates/api-servicemonitor.yaml`, activé par `api.metrics.enabled: true`), labellisé
  `release: monitoring` (requis : ce Prometheus ne sélectionne par défaut que les
  `ServiceMonitor` portant ce label). Confirmé dans l'API de Prometheus : les deux pods de
  l'API apparaissent avec `health:"up"`, scrapés toutes les 15s.
- Comme pour l'app principale, ce `ServiceMonitor` est géré par Git/ArgoCD : un push seul
  n'est repris qu'au prochain cycle de polling (~3 min) ; `argocd.argoproj.io/refresh=hard`
  force une resynchronisation immédiate pour une démo.

### Incident tardif : Grafana sous-dimensionné (observé en Phase 5)

Plusieurs jours après la mise en place de la Phase 3, l'UI Grafana est devenue inutilisable
(timeouts en cascade, dashboards ne chargeant plus, 8 redémarrages). Diagnostic via les
logs du pod : des centaines d'erreurs `context deadline exceeded` sur les requêtes internes
de Grafana (son moteur de stockage interne, SQLite, utilisé par son "app platform" depuis
la 13.x). `kubectl top pod` a montré la vraie cause : **203m CPU utilisés contre une limite
de 200m**, et **421Mi de mémoire contre une limite de 256Mi** — un throttling CPU sévère qui
ralentissait chaque requête SQLite de quelques millisecondes à plusieurs dizaines de
secondes, en cascade sur toute l'interface.

**Correction** : limites remontées à 500m CPU / 512Mi mémoire dans `monitoring/values.yaml`.
Résultat immédiat : `3/3 Running`, 0 redémarrage, CPU retombé à 10m au repos.

**Enseignement** : les limites de ressources fixées en Phase 3 avaient été choisies "à
vue de nez" pour un cluster de démo, sans mesure réelle de la charge. Un simple
`kubectl top pod` aurait révélé le sous-dimensionnement bien avant que ça devienne
bloquant — un rappel que des limites trop basses sont aussi dangereuses qu'absentes :
elles ne font pas juste ralentir un pod, elles peuvent le rendre complètement inutilisable
par throttling en cascade.

## Enseignements (Phase 3)

- Un opérateur Kubernetes qui vérifie des pré-requis (CRDs) seulement à son démarrage peut
  rester bloqué indéfiniment si ces pré-requis changent après coup : un simple
  `rollout restart` suffit à le faire revérifier, mais il faut savoir le diagnostiquer dans
  les logs plutôt que supposer qu'un objet `Synced` est forcément fonctionnel.
- Le Server-Side Apply n'est pas qu'une option parmi d'autres pour ArgoCD : certains CRDs
  volumineux (ex. l'écosystème Prometheus Operator) ne peuvent tout simplement pas être
  appliqués en client-side.
- Une `Application` ArgoCD en cours de synchronisation fige ses `syncOptions` au moment où
  l'opération démarre ; changer le spec pendant qu'une sync est en cours ne suffit pas
  toujours, il faut parfois vider `.operation` pour forcer une relecture.

## Phase 4 — Sécurité : secrets chiffrés avec SealedSecrets

**Problème** : le mot de passe PostgreSQL (`Secret kubesentinel-db`) avait été créé
manuellement avec `kubectl` en Phase 1 — absent de Git, contrairement au reste du cluster.

**Solution** : contrôleur Bitnami `sealed-secrets` (chart `2.22.0`) installé via une
nouvelle `Application` ArgoCD (`argocd/sealed-secrets.yaml`, namespace `kube-system`).
Le mot de passe existant a été chiffré avec `kubeseal` (clé publique du contrôleur) en un
`SealedSecret` versionné (`k8s/security/db-sealed-secret.yaml`), illisible sans la clé
privée que seul le contrôleur possède. Ajouté comme deuxième source de l'`Application`
`kubesentinel` (`argocd/application.yaml` passé de `source` à `sources`).

**Incident** : le contrôleur a refusé de prendre en charge le `Secret` existant
(`"already exists and is not managed by SealedSecret"`) — protection volontaire contre
l'écrasement accidentel d'un secret non lié. Résolu en supprimant l'ancien `Secret` manuel ;
comme le mot de passe chiffré était identique à l'original, aucune coupure de service.
Le contrôleur n'ayant pas réagi immédiatement à la suppression (il ne surveille pas en
continu la disparition de sa cible), un `rollout restart` a forcé la réconciliation.

**Vérifié** : `ownerReferences` du `Secret` recréé pointe vers l'objet `SealedSecret` ;
mot de passe identique à l'original ; aucun pod redémarré ; ArgoCD `Synced`/`Healthy`.

## Enseignements (Phase 4)

- Un `Secret` créé hors GitOps (`kubectl create` manuel) doit être explicitement "libéré"
  (supprimé) avant qu'un contrôleur de secrets puisse en prendre possession — ce n'est pas
  automatique, et c'est voulu pour éviter des écrasements accidentels.
- Chiffrer un secret ne change rien à son contenu : réutiliser la valeur existante lors de
  la migration vers SealedSecrets évite toute interruption de service.

## Phase 5 — Agent de diagnostic IA (lecture seule, LLM local)

**Objectif** : un service (`agent/`) qui collecte le contexte d'un pod (statut, derniers
logs, événements Kubernetes du namespace) et demande à un LLM un diagnostic en langage
naturel — sans jamais modifier le cluster (RBAC limité à `get`/`list`/`watch` sur
`pods`, `pods/log`, `events`, dans le namespace de l'app uniquement).

**Choix d'architecture** :
- LLM **local via Ollama**, pas d'API externe payante : tourne sur la machine hôte (pas
  dans le cluster — trop lourd à côté de Prometheus/Grafana/l'app sur ce cluster k3d),
  accessible depuis le pod via `host.docker.internal` (fonctionne car les nodes k3d sont
  eux-mêmes des conteneurs Docker Desktop, qui expose cette résolution DNS par défaut).
- Modèle `llama3.2:3b` (2GB), suffisant pour une inférence CPU sans GPU dédié.
- Intégré à la CI/CD existante comme un 3e composant (`agent`), même pipeline
  build→scan Trivy→push GHCR que `api`/`frontend`.
- Déclenchement manuel (`GET /diagnose/<pod>`) pour cette première version — pas de
  watcher automatique, plus simple à expliquer et à déboguer.

**Vérifié de bout en bout** : appel sur un pod réel de l'API → contexte collecté
correctement (statut des conteneurs, événements de scheduling/pull d'image, derniers
logs) → diagnostic retourné par le LLM en JSON.

**Résultat honnête sur la qualité du diagnostic** : testé sur un pod `Running`/`Ready`
sans réel problème, le modèle 3B s'est focalisé à tort sur une ligne de log anodine
(une erreur interne non bloquante de gunicorn, `Control server error: Read-only file
system`, déjà présente sur chaque démarrage de pod du projet) et en a fait la "cause"
du problème — alors qu'il n'y avait pas de problème. C'est une limite réelle et attendue
d'un petit modèle local sans fine-tuning spécifique aux logs Kubernetes, pas un bug de
l'agent : la collecte de contexte était exacte, l'interprétation du LLM était fausse.

**Incident de latence** : la première inférence a pris **73 secondes** (dont 26s pour
charger le modèle en mémoire), dépassant le timeout initial de 60s côté agent. Corrigé
en portant le timeout HTTP à 180s (agent) et le timeout gunicorn à 200s. Les appels
suivants, modèle déjà chargé, répondent en ~20s.

## Enseignements (Phase 5)

- L'inférence LLM en local sur CPU est lente et variable (modèle à charger en mémoire au
  premier appel) : les timeouts doivent être dimensionnés en conséquence, très au-dessus
  de ce qu'on mettrait pour un appel HTTP classique.
- Un agent IA de diagnostic n'est fiable que sur la qualité de son contexte, pas sur
  l'interprétation du LLM : un petit modèle local peut collecter les bonnes données et
  quand même produire une conclusion incorrecte. Pour un usage réel, il faudrait soit un
  modèle plus gros, soit un prompt qui filtre explicitement le bruit connu (requêtes de
  health-check, erreurs non bloquantes habituelles) avant de solliciter le LLM.
- Garder l'agent strictement en lecture seule (RBAC `get`/`list`/`watch`) est d'autant
  plus justifié que la Phase 5 vient de démontrer qu'un LLM local peut se tromper de
  diagnostic : laisser un tel agent agir automatiquement sur le cluster serait risqué.

## Phase 6 — Autoscaling (HPA)

**Objectif** : scaler automatiquement l'API sous charge, sans jamais entrer en conflit
avec ArgoCD (`selfHeal: true`).

**Mise en œuvre** :
- `HorizontalPodAutoscaler` (`autoscaling/v2`) ciblant le CPU à 70% d'utilisation,
  2 à 5 replicas, activable via `api.autoscaling.enabled`.
- `api-deployment.yaml` n'écrit `replicas` que si l'autoscaling est **désactivé** — sinon
  Helm réécrirait cette valeur à chaque sync ArgoCD et entrerait en conflit avec le nombre
  de replicas décidé par le HPA. Validé par `helm template` dans les deux configurations
  (HPA présent sans `replicas` / HPA absent avec `replicas: 2`).
- Script de charge reproductible : `tests/load/api-items-load.js` (k6), ciblant
  `GET /api/items` (requête PostgreSQL réelle) via l'Ingress, 20→50 VUs sur 4 minutes.

**Résultats mesurés** (exécution réelle du 2026-12-23, horodatage UTC) :

| Événement | Heure | Délai |
|---|---|---|
| Repos (2 pods, CPU 4%/70%) | 22:07:48 | — |
| CPU dépasse 70% | 22:08:06 | +18s |
| Scale-up complet (2 → 5 pods) | 22:08:42 | **+54s** depuis le début de la charge |
| Charge soutenue (5 pods, CPU 150-420%) | 22:08:42 → 22:12:24 | ~3min42 |
| Fin de charge (k6 terminé, CPU retombe à 3%) | 22:12:33 | — |
| Début du scale-down | 22:17:04 | **+4min31** depuis la fin de charge (fenêtre de stabilisation HPA par défaut, 5 min) |
| Scale-down complet (5 → 2 pods) | 22:17:30 | **+26s** une fois déclenché |

**ArgoCD `kubesentinel` est resté `Synced` en continu** pendant toute la montée en charge
(seulement `Progressing` passager, statut de santé normal pendant la création de pods, pas
une dérive Git) — confirme que l'omission conditionnelle de `replicas` évite le conflit.

**Résultats k6** (4 minutes, pic à 50 VUs) :

| Métrique | Valeur |
|---|---|
| Requêtes totales | 15 466 |
| Taux d'erreur | 0.00% (0/15 466) |
| Checks réussis | 100.00% |
| Latence moyenne | 370.59 ms |
| Latence médiane | 301.89 ms |
| p90 | 704.71 ms |
| p95 | 947.50 ms |
| Latence max | 2.09 s |

## Enseignements (Phase 6)

- Le CPU réellement consommé sous charge (jusqu'à 422%, soit ~4.2 cœurs cumulés sur 5 pods)
  a largement dépassé le seuil de déclenchement (70% de la `request` de 50m par pod) : le
  scale-up a donc été quasi immédiat, pas un cas limite.
- Le scale-down est volontairement plus lent que le scale-up (26s une fois déclenché, mais
  ~4min30 d'attente avant déclenchement) : c'est le comportement par défaut de Kubernetes
  (`stabilizationWindowSeconds`), pour éviter un flapping si la charge est intermittente.
  Mesuré ici, pas supposé.
- Rendre `replicas` conditionnel dans le template est la seule façon propre de faire
  cohabiter un Deployment géré par GitOps (ArgoCD) et un HPA qui modifie ce même champ en
  dehors de Git : sans ça, `selfHeal: true` écraserait le travail du HPA à chaque sync.

## Phase 7 — Détection automatique d'anomalies

**Objectif** : étendre l'agent (jusqu'ici déclenché à la demande sur un pod, Phase 5) avec
une boucle périodique qui détecte seule les pannes courantes, sans attendre qu'on l'interroge.

**Choix d'architecture** :
- **Détection par règles déterministes** (`agent/rules.py`), pas par LLM : des fonctions
  pures sans I/O (`detect_anomalies`), testables unitairement sans cluster. Le LLM n'est
  sollicité qu'**après** qu'une anomalie a été détectée, pour en produire une explication en
  langage naturel — jamais pour détecter. Raison : une inférence LLM locale prend ~20s, bien
  trop lent et trop peu fiable pour tourner en boucle toutes les 30s.
- Anomalies couvertes : `CrashLoopBackOff`, `ImagePullBackOff`/`ErrImagePull`, `OOMKilled`,
  pod `Running` mais `Ready=False` depuis plus de 5 min (`NotReadyTooLong`), et hausse du
  compteur de redémarrages (`RestartCountIncrease`, événement ponctuel, pas une anomalie
  persistante).
- **Anti-répétition** : chaque anomalie persistante a une clé stable
  (`namespace/pod/conteneur/type`). Le LLM n'est appelé qu'à la **première** détection de
  cette clé ; les cycles suivants mettent juste à jour `last_seen` tant que l'anomalie reste
  présente. Dès qu'elle disparaît, la clé est retirée de l'état actif.
- **Un seul worker gunicorn** (`--workers 1`, déjà en place dans le Dockerfile) : la boucle
  de détection démarre un thread à l'import du module — plusieurs workers dupliqueraient les
  détections et les appels LLM.
- Nouveaux endpoints : `GET /anomalies` (anomalies actives + événements récents) et
  `GET /metrics` (format Prometheus), avec un `ServiceMonitor` dédié (`release: monitoring`,
  même convention que celui de l'API en Phase 3).
- RBAC inchangé : toujours `get`/`list`/`watch` uniquement, namespace de l'app.

**Bug corrigé au passage** : `collect_pod_context` ne récupérait que les logs du conteneur
*actuel* **ou** du conteneur *précédent* (selon qu'il avait redémarré), jamais les deux. Un
pod qui vient de redémarrer puis tourne normalement perdait donc l'historique de son dernier
crash. Corrigé pour toujours remonter les logs actuels **et**, si `restart_count > 0`, les
logs du conteneur précédent en plus.

**Tests** : 10 tests `pytest` sur les règles de détection (cas sain, chaque type d'anomalie,
non-déclenchement sur premier relevé ou compteur inchangé, anomalie ignorée hors phase
`Running`, stabilité de la clé) — tous passés localement et en CI. Nouveau job CI
`test-agent`, désormais requis avant `build-scan-push` (aux côtés de `test-api`).

**Test en conditions réelles (2026-12-23, namespace `kubesentinel`, cluster par ailleurs
sain)** :

| Étape | Résultat mesuré |
|---|---|
| Avant le test | `GET /anomalies` → `{"active":[],"recent_events":[]}` (aucun faux positif) |
| Pod volontairement cassé créé (image inexistante) | détecté en **22s**, type `ImagePullBackOff`, diagnostic LLM déjà présent dès la première détection |
| Pod supprimé | anomalie disparue de `/active` en **25s** |
| Métrique `agent_anomalies_detected_total{kind="ImagePullBackOff"}` | incrémentée **une seule fois** (pas de double détection, pas de ré-appel LLM en boucle) |
| Après suppression | retour à `{"active":[],"recent_events":[]}`, `agent_anomalies_active` = 0 |

## Enseignements (Phase 7)

- Séparer détection (règles pures, rapides, testables) et explication (LLM, lent,
  non-déterministe) permet d'avoir une boucle automatique fiable toutes les 30s sans jamais
  dépendre de la latence ou de la justesse du LLM pour savoir *qu'*une anomalie existe.
- Une clé stable par anomalie est ce qui rend l'anti-répétition possible : sans elle,
  impossible de distinguer "anomalie déjà vue, juste toujours présente" de "nouvelle
  anomalie" à chaque cycle.
- Un bug de collecte de contexte (logs actuel *ou* précédent au lieu des deux) est resté
  invisible en Phase 5 car les tests manuels portaient sur des pods qui n'avaient pas
  redémarré entre-temps — un rappel que le chemin "conteneur qui vient de crasher" mérite un
  test dédié, pas juste le chemin nominal.

## Phase 8 — Rotation du mot de passe Grafana

**Problème** : le mot de passe admin Grafana (`kubesentinel`) était en clair dans
`monitoring/values.yaml` et cité dans ce document, sur un dépôt public — donc compromis dès
le premier push, même après correction.

**Solution** :
- Nouveau mot de passe généré aléatoirement (`openssl rand`), jamais affiché ni écrit en
  clair : généré directement dans une variable shell, passée telle quelle à
  `kubectl create secret --dry-run=client ... | kubeseal ...`, puis la variable a été
  immédiatement supprimée (`unset`).
- `monitoring/secrets/grafana-sealed-secret.yaml` (nouveau) : `SealedSecret` namespace
  `monitoring`, contenant `admin-user`/`admin-password` chiffrés — ajouté comme 3e source de
  l'`Application` ArgoCD `monitoring` (`argocd/monitoring.yaml`).
- `monitoring/values.yaml` : remplacement de `grafana.adminPassword` (en clair) par
  `grafana.admin.existingSecret: kubesentinel-grafana-admin` (+ `userKey`/`passwordKey`),
  comme le permet le chart `grafana/grafana`.
- Ancien mot de passe retiré de ce document (section Phase 3).

**Incident de déploiement, deux causes superposées** :
1. **Opération de sync figée** : comme en Phase 3, l'`Application` avait démarré une sync
   automatique avec l'ancienne liste de sources (2 au lieu de 3) juste avant le push —
   `kubectl patch application monitoring --type merge -p '{"operation":null}'` puis
   `refresh=hard` pour la forcer à relire le spec.
2. **Spec de l'`Application` lui-même pas à jour** : contrairement au contenu qu'elle
   pointe, l'objet `Application` n'est pas lui-même géré par GitOps dans ce projet (pas de
   pattern app-of-apps) — éditer `argocd/monitoring.yaml` dans Git ne met pas à jour
   `spec.sources` du vrai objet en cluster. Il a fallu un `kubectl apply -f
   argocd/monitoring.yaml` explicite pour que la 3e source soit prise en compte.

**Vérifié** :
- `SealedSecret` déchiffré et adopté (`status.conditions[0].status: "True"`, `type:
  "Synced"`) ; `Secret` réel avec `ownerReferences` pointant vers le `SealedSecret`.
- Rollout Grafana terminé sans downtime notable (nouveau pod `3/3 Running`, ancien terminé),
  ArgoCD `Synced`/`Healthy`.
- **Ancien mot de passe rejeté** : `curl -u admin:kubesentinel .../api/org` → `HTTP 401`,
  confirmant qu'il ne peut plus servir même si quelqu'un le retrouve dans l'historique Git.
- Le nouveau mot de passe n'a, à aucun moment, été affiché, loggé ou écrit en clair dans un
  fichier suivi par Git ou dans cette conversation.
- Historique Git **non réécrit** : l'ancien mot de passe (désormais invalide) reste visible
  dans les anciens commits, comme prévu par la consigne de ne pas réécrire l'historique.

## Enseignements (Phase 8)

- Un secret retiré d'un fichier suivi par Git n'est pas "effacé" : il reste dans l'historique.
  La seule protection réelle est de **changer la valeur**, pas de la masquer a posteriori.
- "L'`Application` ArgoCD n'est pas gérée par GitOps elle-même" (déjà observé en Phase 3 sous
  une autre forme — l'opération figée) a ici une deuxième conséquence distincte : même une
  fois l'opération débloquée, le `spec.sources` vit dans l'objet live et doit être réappliqué
  manuellement après une modification structurelle (ajout d'une source), ce qui est différent
  d'un simple changement de *contenu* pointé par une source existante.
- Générer, chiffrer et jeter un secret dans la même commande (sans jamais le stocker ni
  l'afficher) élimine la fenêtre où il pourrait fuiter par un historique de shell, un
  presse-papiers ou une capture d'écran.

## Conclusion

Le projet couvre maintenant 8 phases : application 3-tiers (Angular/Flask/PostgreSQL),
CI/CD avec gate de sécurité bloquant, GitOps avec ArgoCD, monitoring Prometheus/Grafana,
secrets chiffrés avec SealedSecrets, un agent de diagnostic IA en lecture seule (LLM local),
autoscaling HPA validé par un test de charge réel, et une détection automatique d'anomalies
par règles déterministes (le LLM ne servant qu'à l'explication). Le mot de passe Grafana
compromis par sa présence initiale en clair dans Git a été tourné et chiffré avec
SealedSecrets.

Le fil conducteur de ce document n'est pas "tout a marché du premier coup" : chaque phase a
rencontré au moins un incident réel (CVE découvertes en production, limites d'annotations
Kubernetes, opérateurs qui ne revérifient pas leurs pré-requis, ressources sous-dimensionnées,
limites d'un petit LLM local, objets ArgoCD dont le spec live doit être réappliqué
manuellement après un changement structurel, secret compromis par un simple commit public),
diagnostiqué à partir des logs ou de l'état réel du cluster, et corrigé en suivant le principe
GitOps : toute correction durable passe par un commit Git, jamais par une modification
manuelle persistante du cluster.

**Limites connues, assumées** :
- Un seul nœud de contrôle testé en conditions de charge (Phase 6) ; pas de test multi-nœud
  ni de panne de nœud.
- Le LLM local (3B paramètres) peut mal interpréter un contexte correct (Phase 5) : fiable
  pour la collecte de données, pas pour la conclusion qu'il en tire.
- Pas d'alerting (Alertmanager désactivé) : la détection d'anomalies (Phase 7) expose un état
  et une métrique, mais ne notifie personne activement (pas de Slack/email/pager).
- Le cluster est un k3d local, pas un environnement multi-tenant ou multi-cluster.
