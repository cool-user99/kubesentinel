"""Règles de détection d'anomalies sur un pod — déterministes, sans LLM.

Le LLM (voir app.py) ne sert qu'à EXPLIQUER une anomalie déjà détectée ici : plus rapide,
plus fiable qu'une détection par LLM, et testable sans dépendre d'une inférence (~20s).
Ces fonctions ne font aucun appel réseau ni à l'API Kubernetes : elles prennent des
structures déjà construites, pour rester testables en pytest pur.
"""
from dataclasses import dataclass, field

CRASHLOOP_REASON = "CrashLoopBackOff"
IMAGE_PULL_REASONS = {"ImagePullBackOff", "ErrImagePull"}
OOMKILLED_REASON = "OOMKilled"
NOT_READY_THRESHOLD_SECONDS_DEFAULT = 300

# Anomalies "persistantes" : vraies tant que la condition l'est, à ré-évaluer à chaque
# cycle (ex: toujours en CrashLoopBackOff). Anomalies "transitoires" : un événement
# ponctuel (ex: le compteur de redémarrages vient d'augmenter), pas un état durable.
PERSISTENT_KINDS = {"CrashLoopBackOff", "ImagePullBackOff", "OOMKilled", "NotReadyTooLong"}
TRANSIENT_KINDS = {"RestartCountIncrease"}


@dataclass
class ContainerSummary:
    name: str
    restart_count: int
    waiting_reason: str | None = None
    terminated_reason: str | None = None


@dataclass
class PodSummary:
    name: str
    namespace: str
    phase: str
    containers: list[ContainerSummary] = field(default_factory=list)
    # None si Ready=True ou si le pod n'est pas en phase Running (ex: Pending normal au démarrage)
    ready_condition_false_since_seconds: float | None = None


@dataclass
class Anomaly:
    pod: str
    namespace: str
    container: str | None
    kind: str
    detail: str

    @property
    def key(self) -> str:
        """Identifiant stable : sert à ne pas ré-expliquer une anomalie déjà vue par le LLM."""
        return f"{self.namespace}/{self.pod}/{self.container or '-'}/{self.kind}"


def detect_anomalies(
    pod: PodSummary,
    last_restart_counts: dict[str, int],
    not_ready_threshold_seconds: int = NOT_READY_THRESHOLD_SECONDS_DEFAULT,
) -> list[Anomaly]:
    """Applique les règles à un pod. `last_restart_counts` : snapshot du cycle précédent,
    clé `namespace/pod/container` -> nombre de redémarrages, pour détecter une hausse."""
    anomalies: list[Anomaly] = []

    for c in pod.containers:
        if c.waiting_reason == CRASHLOOP_REASON:
            anomalies.append(
                Anomaly(
                    pod.name, pod.namespace, c.name, "CrashLoopBackOff",
                    f"conteneur {c.name} en CrashLoopBackOff ({c.restart_count} redémarrages)",
                )
            )
        if c.waiting_reason in IMAGE_PULL_REASONS:
            anomalies.append(
                Anomaly(
                    pod.name, pod.namespace, c.name, "ImagePullBackOff",
                    f"conteneur {c.name} ne peut pas récupérer son image ({c.waiting_reason})",
                )
            )
        if c.terminated_reason == OOMKILLED_REASON:
            anomalies.append(
                Anomaly(
                    pod.name, pod.namespace, c.name, "OOMKilled",
                    f"conteneur {c.name} tué pour dépassement mémoire (OOMKilled)",
                )
            )

        key = f"{pod.namespace}/{pod.name}/{c.name}"
        previous = last_restart_counts.get(key)
        if previous is not None and c.restart_count > previous:
            anomalies.append(
                Anomaly(
                    pod.name, pod.namespace, c.name, "RestartCountIncrease",
                    f"redémarrages de {c.name} passés de {previous} à {c.restart_count}",
                )
            )

    if (
        pod.phase == "Running"
        and pod.ready_condition_false_since_seconds is not None
        and pod.ready_condition_false_since_seconds > not_ready_threshold_seconds
    ):
        anomalies.append(
            Anomaly(
                pod.name, pod.namespace, None, "NotReadyTooLong",
                f"pod non prêt depuis {int(pod.ready_condition_false_since_seconds)}s "
                f"(seuil {not_ready_threshold_seconds}s)",
            )
        )

    return anomalies
