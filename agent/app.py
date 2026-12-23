"""KubeSentinel Agent — diagnostic IA en lecture seule, propulsé par un LLM local (Ollama).

Principe : on donne au LLM le contexte brut d'un pod (statut, derniers logs, événements
récents du namespace) et on lui demande un diagnostic en langage naturel. L'agent ne
modifie jamais le cluster : aucun appel kubernetes.client autre que get/list/watch.
"""
import os

import requests
from flask import Flask, jsonify
from kubernetes import client, config
from kubernetes.client.rest import ApiException

app = Flask(__name__)

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://host.docker.internal:11434")
OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.2:3b")
DEFAULT_NAMESPACE = os.environ.get("DEFAULT_NAMESPACE", "kubesentinel")
LOG_TAIL_LINES = 100

try:
    # En cluster : credentials du ServiceAccount monté automatiquement dans le pod.
    config.load_incluster_config()
except config.ConfigException:
    # En local (dev sur la machine du développeur) : ~/.kube/config.
    config.load_kube_config()

core_v1 = client.CoreV1Api()


@app.get("/healthz")
def healthz():
    return jsonify(status="ok")


def collect_pod_context(namespace: str, pod_name: str) -> dict:
    """Rassemble le contexte brut d'un pod : statut, logs, événements. Lecture seule."""
    pod = core_v1.read_namespaced_pod(name=pod_name, namespace=namespace)

    container_statuses = []
    for cs in pod.status.container_statuses or []:
        state = cs.state.waiting or cs.state.terminated or cs.state.running
        container_statuses.append(
            {
                "name": cs.name,
                "ready": cs.ready,
                "restart_count": cs.restart_count,
                "state": type(cs.state.waiting or cs.state.terminated or cs.state.running).__name__
                if state
                else "unknown",
                "reason": getattr(state, "reason", None),
                "message": getattr(state, "message", None),
            }
        )

    logs = {}
    for cs in pod.status.container_statuses or []:
        try:
            logs[cs.name] = core_v1.read_namespaced_pod_log(
                name=pod_name,
                namespace=namespace,
                container=cs.name,
                tail_lines=LOG_TAIL_LINES,
                previous=cs.restart_count > 0,
            )
        except ApiException as exc:
            logs[cs.name] = f"(logs indisponibles : {exc.reason})"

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
        f"Tu es un ingénieur SRE Kubernetes expérimenté. Diagnostique ce pod en 1 courts "
        f"paragraphe : cause probable puis correctif suggéré. Réponds en français.",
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
    for name, log in ctx["logs"].items():
        lines.append(f"--- {name} ---")
        lines.append(log[-2000:])  # borne la taille envoyée au LLM

    return "\n".join(lines)


@app.get("/diagnose/<pod_name>")
def diagnose(pod_name: str):
    namespace = DEFAULT_NAMESPACE

    try:
        ctx = collect_pod_context(namespace, pod_name)
    except ApiException as exc:
        if exc.status == 404:
            return jsonify(error=f"pod '{pod_name}' introuvable dans le namespace '{namespace}'"), 404
        return jsonify(error=f"erreur API Kubernetes: {exc.reason}"), 502

    prompt = build_prompt(ctx)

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
        diagnosis = resp.json().get("response", "").strip()
    except requests.RequestException as exc:
        return jsonify(error=f"Ollama injoignable ({OLLAMA_URL}): {exc}", context=ctx), 502

    return jsonify(pod=pod_name, namespace=namespace, diagnosis=diagnosis, context=ctx)


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=8080)
