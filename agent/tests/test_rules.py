"""Tests unitaires des règles de détection — purs, aucune dépendance Kubernetes."""
from rules import ContainerSummary, PodSummary, detect_anomalies


def healthy_pod():
    return PodSummary(
        name="api-1",
        namespace="kubesentinel",
        phase="Running",
        containers=[ContainerSummary(name="api", restart_count=0)],
        ready_condition_false_since_seconds=None,
    )


def test_healthy_pod_has_no_anomaly():
    anomalies = detect_anomalies(healthy_pod(), last_restart_counts={})
    assert anomalies == []


def test_crashloopbackoff_detected():
    pod = PodSummary(
        name="api-1", namespace="kubesentinel", phase="Running",
        containers=[ContainerSummary(name="api", restart_count=5, waiting_reason="CrashLoopBackOff")],
    )
    anomalies = detect_anomalies(pod, last_restart_counts={})
    assert len(anomalies) == 1
    assert anomalies[0].kind == "CrashLoopBackOff"
    assert anomalies[0].container == "api"


def test_image_pull_backoff_detected():
    pod = PodSummary(
        name="api-1", namespace="kubesentinel", phase="Pending",
        containers=[ContainerSummary(name="api", restart_count=0, waiting_reason="ImagePullBackOff")],
    )
    anomalies = detect_anomalies(pod, last_restart_counts={})
    assert [a.kind for a in anomalies] == ["ImagePullBackOff"]


def test_err_image_pull_also_detected():
    pod = PodSummary(
        name="api-1", namespace="kubesentinel", phase="Pending",
        containers=[ContainerSummary(name="api", restart_count=0, waiting_reason="ErrImagePull")],
    )
    anomalies = detect_anomalies(pod, last_restart_counts={})
    assert [a.kind for a in anomalies] == ["ImagePullBackOff"]


def test_oomkilled_detected():
    pod = PodSummary(
        name="api-1", namespace="kubesentinel", phase="Running",
        containers=[ContainerSummary(name="api", restart_count=1, terminated_reason="OOMKilled")],
    )
    anomalies = detect_anomalies(pod, last_restart_counts={})
    assert [a.kind for a in anomalies] == ["OOMKilled"]


def test_restart_count_increase_detected_only_when_it_rises():
    pod = PodSummary(
        name="api-1", namespace="kubesentinel", phase="Running",
        containers=[ContainerSummary(name="api", restart_count=2)],
    )
    # Pas de précédent connu : pas d'anomalie (premier cycle de surveillance)
    assert detect_anomalies(pod, last_restart_counts={}) == []

    # Même valeur que le cycle précédent : pas de hausse, pas d'anomalie
    assert detect_anomalies(pod, last_restart_counts={"kubesentinel/api-1/api": 2}) == []

    # Valeur en hausse : anomalie transitoire
    anomalies = detect_anomalies(pod, last_restart_counts={"kubesentinel/api-1/api": 1})
    assert [a.kind for a in anomalies] == ["RestartCountIncrease"]
    assert "1 à 2" in anomalies[0].detail


def test_not_ready_too_long_detected_above_threshold():
    pod = PodSummary(
        name="api-1", namespace="kubesentinel", phase="Running",
        containers=[ContainerSummary(name="api", restart_count=0)],
        ready_condition_false_since_seconds=301,
    )
    anomalies = detect_anomalies(pod, last_restart_counts={}, not_ready_threshold_seconds=300)
    assert [a.kind for a in anomalies] == ["NotReadyTooLong"]


def test_not_ready_below_threshold_is_not_an_anomaly():
    pod = PodSummary(
        name="api-1", namespace="kubesentinel", phase="Running",
        containers=[ContainerSummary(name="api", restart_count=0)],
        ready_condition_false_since_seconds=10,
    )
    anomalies = detect_anomalies(pod, last_restart_counts={}, not_ready_threshold_seconds=300)
    assert anomalies == []


def test_not_ready_ignored_outside_running_phase():
    # Un pod "Pending" juste après sa création n'est pas une anomalie : il démarre normalement.
    pod = PodSummary(
        name="api-1", namespace="kubesentinel", phase="Pending",
        containers=[ContainerSummary(name="api", restart_count=0)],
        ready_condition_false_since_seconds=9999,
    )
    anomalies = detect_anomalies(pod, last_restart_counts={}, not_ready_threshold_seconds=300)
    assert anomalies == []


def test_anomaly_key_is_stable_for_deduplication():
    a1 = PodSummary(
        name="api-1", namespace="kubesentinel", phase="Running",
        containers=[ContainerSummary(name="api", restart_count=1, waiting_reason="CrashLoopBackOff")],
    )
    first = detect_anomalies(a1, last_restart_counts={})[0]
    second = detect_anomalies(a1, last_restart_counts={})[0]
    assert first.key == second.key == "kubesentinel/api-1/api/CrashLoopBackOff"
