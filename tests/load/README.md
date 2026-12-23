# Test de charge (Phase 6 — HPA)

Script k6 qui génère du trafic sur `GET /api/items` pour vérifier que le `HorizontalPodAutoscaler`
de l'API scale bien quand le CPU dépasse 70% des `requests` (50m par pod).

## Installer k6 (Windows)

```powershell
winget install k6.k6
```

Ferme et rouvre le terminal après l'installation (le PATH ne se met à jour qu'au prochain terminal).

```powershell
k6 version
```

## Lancer le test

Le cluster doit être up et l'Ingress accessible sur `http://localhost:8081` (vérifié en Phase 1).

```powershell
k6 run tests/load/api-items-load.js
```

## Observer le HPA et ArgoCD pendant le test

Dans d'autres terminaux, en parallèle :

```powershell
kubectl get hpa -n kubesentinel -w
kubectl get pods -n kubesentinel -l app.kubernetes.io/component=api -w
kubectl get application kubesentinel -n argocd -w
```

**Pourquoi surveiller ArgoCD** : le HPA change `spec.replicas` du Deployment directement en
cluster, en dehors de Git. Comme `api-deployment.yaml` omet `replicas` quand l'autoscaling est
actif, ArgoCD ne voit plus ce champ dans la définition Git : il ne doit donc jamais revenir en
arrière dessus (pas de conflit `OutOfSync`/`selfHeal`).

## Durées attendues

- **Scale-up** : réactif, le HPA vérifie toutes les 15s (comportement par défaut de Kubernetes).
- **Scale-down** : volontairement plus lent (`stabilizationWindowSeconds` par défaut de 5 minutes
  côté Kubernetes), pour éviter un flapping si la charge est intermittente.

Les durées et le nombre de pods réellement observés sont consignés dans `docs/results.md`
(Phase 6), mesurés lors d'une exécution réelle de ce script — pas des valeurs théoriques.
