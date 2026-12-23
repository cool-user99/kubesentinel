"""KubeSentinel Agent — diagnostic IA en lecture seule, propulsé par un LLM local (Ollama).

Deux fonctions :
1. Diagnostic à la demande (GET /diagnose/<pod>) : contexte brut d'un pod envoyé au LLM.
2. Détection d'anomalies en continu (voir rules.py) : des règles déterministes et testables
   repèrent les problèmes (CrashLoopBackOff, OOMKilled, etc.), le LLM ne sert qu'à les
   EXPLIQUER une fois détectées — jamais à les détecter (trop lent, ~20s par appel, et pas
   fiable pour une tâche binaire "il y a un problème ou pas").

L'agent ne modifie jamais le cluster : aucun appel kubernetes.client autre que get/list/watch.
"""
import os
import threading
import time
from datetime import UTC, datetime

import requests
from flask import Flask, Response, jsonify
from kubernetes import client, config
from kubernetes.client.rest import ApiException
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest

from rules import TRANSIENT_KINDS, ContainerSummary, PodSummary, detect_anomalies

app = Flask(__name__)

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
DEFAULT_NAMESPACE = os.environ.get("DEFAULT_NAMESPACE", "kubesentinel")
LOG_TAIL_LINES = 100

ANOMALY_DETECTION_ENABLED = os.environ.get("ANOMALY_DETECTION_ENABLED", "true").lower() == "true"
ANOMALY_CHECK_INTERVAL_SECONDS = int(os.environ.get("ANOMALY_CHECK_INTERVAL_SECONDS", "30"))
NOT_READY_THRESHOLD_SECONDS = int(os.environ.get("NOT_READY_THRESHOLD_SECONDS", "300"))

ANOMALIES_DETECTED_TOTAL = Counter(
    "agent_anomalies_detected_total", "Anomalies détectées depuis le démarrage, par type", ["kind"]
)
ANOMALIES_ACTIVE = Gauge(
    "agent_anomalies_active", "Anomalies persistantes actuellement actives (toujours présentes au dernier cycle)"
)

try:
    # En cluster : credentials du ServiceAccount monté automatiquement dans le pod.
    config.load_incluster_config()
except config.ConfigException:
    # En local (dev sur la machine du développeur) : ~/.kube/config.
    config.load_kube_config()

core_v1 = client.CoreV1Api()

# État de la détection, protégé par un verrou : accédé par la boucle de fond et par /anomalies.
_anomaly_lock = threading.Lock()
_active_anomalies: dict[str, dict] = {}  # clé Anomaly.key -> {anomaly, first_seen, last_seen, diagnosis}
_recent_events: list[dict] = []  # anomalies transitoires (ex: hausse de redémarrages), bornée
_last_restart_counts: dict[str, int] = {}  # snapshot du cycle précédent, pour détecter une hausse


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


@app.get("/healthz")
def healthz():
    return jsonify(status="ok")


def collect_pod_context(namespace: str, pod_name: str) -> dict:
    """Rassemble le contexte brut d'un pod : statut, logs, événements. Lecture seule.

    Si un conteneur a déjà redémarré, on récupère À LA FOIS ses logs actuels et ses logs
    précédents (avant le dernier redémarrage) : les deux sont utiles au diagnostic, l'un
    seul ne suffit pas (le pod peut aller bien maintenant mais avoir planté juste avant).
    """
    pod = core_v1.read_namespaced_pod(name=pod_name, namespace=namespace)

    container_statuses = []
    for cs in pod.status.container_statuses or []:
        if cs.state.waiting:
            state, reason, message = "waiting", cs.state.waiting.reason, cs.state.waiting.message
        elif cs.state.terminated:
            state, reason, message = "terminated", cs.state.terminated.reason, cs.state.terminated.message
        elif cs.state.running:
            state, reason, message = "running", None, None
        else:
            state, reason, message = "unknown", None, None
        container_statuses.append(
            {
                "name": cs.name,
                "ready": cs.ready,
                "restart_count": cs.restart_count,
                "state": state,
                "reason": reason,
                "message": message,
            }
        )

    logs = {}
    for cs in pod.status.container_statuses or []:
        entry = {}
        try:
            entry["current"] = core_v1.read_namespaced_pod_log(
                name=pod_name, namespace=namespace, container=cs.name, tail_lines=LOG_TAIL_LINES
            )
        except ApiException as exc:
            entry["current"] = f"(logs indisponibles : {exc.reason})"
        if cs.restart_count > 0:
            try:
                entry["previous"] = core_v1.read_namespaced_pod_log(
                    name=pod_name,
                    namespace=namespace,
                    container=cs.name,
                    tail_lines=LOG_TAIL_LINES,
                    previous=True,
                )
            except ApiException as exc:
                entry["previous"] = f"(logs du conteneur précédent indisponibles : {exc.reason})"
        logs[cs.name] = entry

    events = core_v1.list_namespaced_event(
        namespace=namespace,
        field_selector=f"involvedObject.name={pod_name}",
    )
    recent_events = [
        {
            "reason": e.reason,
            "message": e.message,
            "count": e.count,
            "type": e.type,
        }
        for e in events.items
    ]

    return {
        "pod_name": pod_name,
        "namespace": namespace,
        "phase": pod.status.phase,
        "container_statuses": container_statuses,
        "logs": logs,
        "events": recent_events,
    }


def build_prompt(ctx: dict) -> str:
    lines = [
        (
            "Tu es un ingénieur SRE Kubernetes expérimenté. Diagnostique ce pod en 1 courts "
            "paragraphe : cause probable puis correctif suggéré. Réponds en français."
        ),
        "",
        f"Pod: {ctx['pod_name']} (namespace {ctx['namespace']}), phase: {ctx['phase']}",
        "",
        "Statuts des conteneurs:",
    ]
    for cs in ctx["container_statuses"]:
        lines.append(
            f"- {cs['name']}: ready={cs['ready']}, restarts={cs['restart_count']}, "
            f"état={cs['state']}, raison={cs['reason']}, message={cs['message']}"
        )

    lines.append("\nÉvénements récents du namespace liés à ce pod:")
    for e in ctx["events"][-10:]:
        lines.append(f"- [{e['type']}] {e['reason']}: {e['message']} (x{e['count']})")

    lines.append("\nDerniers logs:")
    for name, entry in ctx["logs"].items():
        lines.append(f"--- {name} (logs actuels) ---")
        lines.append(entry.get("current", "")[-2000:])  # borne la taille envoyée au LLM
        if "previous" in entry:
            lines.append(f"--- {name} (logs du conteneur précédent, avant le dernier redémarrage) ---")
            lines.append(entry["previous"][-2000:])

    return "\n".join(lines)


def _call_ollama(prompt: str) -> str | None:
    try:
        resp = requests.post(
            f"{OLLAMA_URL}/api/generate",
            json={"model": OLLAMA_MODEL, "prompt": prompt, "stream": False},
            # Inférence CPU sans GPU dédié : lente, surtout au premier appel (chargement
            # du modèle en mémoire, ~25-30s à lui seul). Le modèle reste ensuite chargé
            # quelques minutes, les appels suivants sont plus rapides.
            timeout=180,
        )
        resp.raise_for_status()
        return resp.json().get("response", "").strip()
    except requests.RequestException as exc:
        app.logger.warning("Ollama injoignable (%s): %s", OLLAMA_URL, exc)
        return None


@app.get("/diagnose/<pod_name>")
def diagnose(pod_name: str):
    namespace = DEFAULT_NAMESPACE

    try:
        ctx = collect_pod_context(namespace, pod_name)
    except ApiException as exc:
        if exc.status == 404:
            return jsonify(error=f"pod '{pod_name}' introuvable dans le namespace '{namespace}'"), 404
        return jsonify(error=f"erreur API Kubernetes: {exc.reason}"), 502

    diagnosis = _call_ollama(build_prompt(ctx))
    if diagnosis is None:
        return jsonify(error=f"Ollama injoignable ({OLLAMA_URL})", context=ctx), 502

    return jsonify(pod=pod_name, namespace=namespace, diagnosis=diagnosis, context=ctx)


def _build_pod_summary(pod) -> PodSummary:
    containers = [
        ContainerSummary(
            name=cs.name,
            restart_count=cs.restart_count,
            waiting_reason=cs.state.waiting.reason if cs.state.waiting else None,
            terminated_reason=cs.state.terminated.reason if cs.state.terminated else None,
        )
        for cs in (pod.status.container_statuses or [])
    ]

    ready_false_since = None
    for cond in pod.status.conditions or []:
        if cond.type == "Ready" and cond.status == "False" and cond.last_transition_time:
            ready_false_since = (datetime.now(UTC) - cond.last_transition_time).total_seconds()
            break

    return PodSummary(
        name=pod.metadata.name,
        namespace=pod.metadata.namespace,
        phase=pod.status.phase,
        containers=containers,
        ready_condition_false_since_seconds=ready_false_since,
    )


def _explain_anomaly(anomaly) -> str | None:
    prompt = (
        "Tu es un ingénieur SRE Kubernetes. Une règle automatique a déjà détecté cette "
        "anomalie (ne la redétecte pas, explique-la seulement) et propose un correctif, "
        "en français, en 2-3 phrases maximum.\n\n"
        f"Anomalie : {anomaly.kind}\n"
        f"Pod: {anomaly.pod} (namespace {anomaly.namespace})"
        + (f", conteneur {anomaly.container}" if anomaly.container else "")
        + f"\nDétail : {anomaly.detail}"
    )
    return _call_ollama(prompt)


def _run_detection_cycle():
    global _last_restart_counts

    try:
        pods = core_v1.list_namespaced_pod(namespace=DEFAULT_NAMESPACE)
    except ApiException as exc:
        app.logger.warning("Impossible de lister les pods pour la détection: %s", exc.reason)
        return

    current_keys = set()
    new_restart_counts: dict[str, int] = {}

    for pod in pods.items:
        summary = _build_pod_summary(pod)
        anomalies = detect_anomalies(summary, _last_restart_counts, NOT_READY_THRESHOLD_SECONDS)

        for anomaly in anomalies:
            if anomaly.kind in TRANSIENT_KINDS:
                ANOMALIES_DETECTED_TOTAL.labels(kind=anomaly.kind).inc()
                with _anomaly_lock:
                    _recent_events.append(
                        {
                            "pod": anomaly.pod,
                            "namespace": anomaly.namespace,
                            "container": anomaly.container,
                            "kind": anomaly.kind,
                            "detail": anomaly.detail,
                            "detected_at": _now_iso(),
                        }
                    )
                    del _recent_events[:-50]  # borne la liste
                continue

            current_keys.add(anomaly.key)
            with _anomaly_lock:
                existing = _active_anomalies.get(anomaly.key)
                if existing is None:
                    # Nouvelle anomalie : le LLM n'est appelé qu'ICI, une seule fois,
                    # jamais à chaque cycle tant qu'elle reste active (l'inférence CPU
                    # prend ~20s, inutile de la refaire pour un état déjà expliqué).
                    ANOMALIES_DETECTED_TOTAL.labels(kind=anomaly.kind).inc()
                    diagnosis = _explain_anomaly(anomaly)
                    _active_anomalies[anomaly.key] = {
                        "anomaly": anomaly,
                        "first_seen": _now_iso(),
                        "last_seen": _now_iso(),
                        "diagnosis": diagnosis,
                    }
                else:
                    existing["last_seen"] = _now_iso()

        for c in summary.containers:
            new_restart_counts[f"{summary.namespace}/{summary.name}/{c.name}"] = c.restart_count

    with _anomaly_lock:
        for key in list(_active_anomalies):
            if key not in current_keys:
                del _active_anomalies[key]  # anomalie résolue depuis le dernier cycle
        ANOMALIES_ACTIVE.set(len(_active_anomalies))

    _last_restart_counts = new_restart_counts


def _detection_loop():
    while True:
        try:
            _run_detection_cycle()
        except Exception:
            app.logger.exception("Erreur pendant le cycle de détection d'anomalies")
        time.sleep(ANOMALY_CHECK_INTERVAL_SECONDS)


@app.get("/anomalies")
def anomalies_endpoint():
    with _anomaly_lock:
        active = [
            {
                "pod": v["anomaly"].pod,
                "namespace": v["anomaly"].namespace,
                "container": v["anomaly"].container,
                "kind": v["anomaly"].kind,
                "detail": v["anomaly"].detail,
                "first_seen": v["first_seen"],
                "last_seen": v["last_seen"],
                "diagnosis": v["diagnosis"],
            }
            for v in _active_anomalies.values()
        ]
        recent_events = list(_recent_events)
    return jsonify(active=active, recent_events=recent_events)


@app.get("/metrics")
def metrics():
    return Response(generate_latest(), mimetype=CONTENT_TYPE_LATEST)


# Démarrée une seule fois par import du module. Nécessite gunicorn --workers 1 (voir
# Dockerfile) : avec plusieurs workers, chaque worker importerait ce module et démarrerait
# sa propre boucle, dupliquant les détections et les appels LLM (coûteux, ~20s chacun).
if ANOMALY_DETECTION_ENABLED:
    threading.Thread(target=_detection_loop, daemon=True).start()


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
