// Test de charge k6 pour la Phase 6 (autoscaling HPA).
// Cible GET /api/items (requête DB réelle) via l'Ingress, pour générer assez de CPU sur
// les pods de l'API et observer le HPA (cible : 70% d'utilisation CPU, requests=50m) scaler.
//
// Lancer : k6 run tests/load/api-items-load.js
// Variable d'env optionnelle : BASE_URL (défaut http://localhost:8081)
import http from "k6/http";
import { check, sleep } from "k6";

const BASE_URL = __ENV.BASE_URL || "http://localhost:8081";

export const options = {
  stages: [
    { duration: "30s", target: 20 }, // montée progressive
    { duration: "3m", target: 50 }, // charge soutenue : doit dépasser 70% CPU sur 2 pods
    { duration: "30s", target: 0 }, // redescente : observer le scale-down (~5 min, comportement par défaut du HPA)
  ],
  thresholds: {
    http_req_failed: ["rate<0.05"], // moins de 5% d'erreurs toléré
  },
};

export default function () {
  const res = http.get(`${BASE_URL}/api/items`);
  check(res, { "status 200": (r) => r.status === 200 });
  sleep(0.1);
}
