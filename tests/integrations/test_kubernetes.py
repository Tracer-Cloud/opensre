"""Tests for the Kubernetes integration: config, classify, and client probe."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from unittest.mock import MagicMock, patch

import pytest

from integrations.config_models import KubernetesIntegrationConfig
from integrations.kubernetes import classify

_MINIMAL_KUBECONFIG = (
    "apiVersion: v1\n"
    "clusters: []\n"
    "contexts: []\n"
    "current-context: ''\n"
    "kind: Config\n"
    "preferences: {}\n"
    "users: []\n"
)


# ---------------------------------------------------------------------------
# Config model
# ---------------------------------------------------------------------------


def test_kubernetes_config_validates_minimal() -> None:
    cfg = KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    assert cfg.kubeconfig == _MINIMAL_KUBECONFIG.strip()
    assert cfg.context == ""
    assert cfg.namespace == "default"
    assert cfg.is_configured is True


def test_kubernetes_config_strips_context_whitespace() -> None:
    cfg = KubernetesIntegrationConfig.model_validate(
        {"kubeconfig": _MINIMAL_KUBECONFIG, "context": "  my-ctx  "}
    )
    assert cfg.context == "my-ctx"


def test_kubernetes_config_defaults_namespace_when_empty() -> None:
    cfg = KubernetesIntegrationConfig.model_validate(
        {"kubeconfig": _MINIMAL_KUBECONFIG, "namespace": ""}
    )
    assert cfg.namespace == "default"


def test_kubernetes_config_is_configured_false_when_both_empty() -> None:
    cfg = KubernetesIntegrationConfig(kubeconfig="", kubeconfig_path="")
    assert cfg.is_configured is False


def test_kubernetes_config_is_configured_true_with_path_only() -> None:
    cfg = KubernetesIntegrationConfig(kubeconfig_path="/home/user/.kube/config")
    assert cfg.is_configured is True


def test_kubernetes_config_accepts_missing_kubeconfig() -> None:
    # Both kubeconfig and kubeconfig_path are optional — empty config is valid
    cfg = KubernetesIntegrationConfig.model_validate({})
    assert cfg.is_configured is False


# ---------------------------------------------------------------------------
# classify()
# ---------------------------------------------------------------------------


def test_classify_returns_config_and_key() -> None:
    cfg, key = classify({"kubeconfig": _MINIMAL_KUBECONFIG}, "rec-1")
    assert key == "kubernetes"
    assert cfg is not None
    assert cfg.kubeconfig == _MINIMAL_KUBECONFIG.strip()


def test_classify_returns_none_when_kubeconfig_missing() -> None:
    cfg, key = classify({}, "rec-2")
    assert cfg is None
    assert key is None


def test_classify_preserves_context_and_namespace() -> None:
    cfg, key = classify(
        {"kubeconfig": _MINIMAL_KUBECONFIG, "context": "staging", "namespace": "prod"},
        "rec-3",
    )
    assert key == "kubernetes"
    assert cfg is not None
    assert cfg.context == "staging"
    assert cfg.namespace == "prod"


# ---------------------------------------------------------------------------
# KubernetesClient._build_clients()
# ---------------------------------------------------------------------------


def test_build_clients_passes_single_kubeconfig_path_through() -> None:
    from integrations.kubernetes.client import KubernetesClient

    cfg = KubernetesIntegrationConfig(kubeconfig_path="/home/user/.kube/config")
    client = KubernetesClient(cfg)

    with patch("integrations.kubernetes.client.k8s_config.load_kube_config") as mock_load:
        client._build_clients()

    assert mock_load.call_args.kwargs["config_file"] == "/home/user/.kube/config"


def test_build_clients_passes_colon_separated_kubeconfig_path_through() -> None:
    """Colon-separated paths must reach the SDK's own KubeConfigMerger, not fall
    back to reading the process environment's KUBECONFIG variable."""
    from integrations.kubernetes.client import KubernetesClient

    colon_path = "/home/user/.kube/config:/home/user/.kube/dev"
    cfg = KubernetesIntegrationConfig(kubeconfig_path=colon_path)
    client = KubernetesClient(cfg)

    with patch("integrations.kubernetes.client.k8s_config.load_kube_config") as mock_load:
        client._build_clients()

    assert mock_load.call_args.kwargs["config_file"] == colon_path


# ---------------------------------------------------------------------------
# KubernetesClient.probe_access()
# ---------------------------------------------------------------------------


def test_probe_access_missing_when_not_configured() -> None:
    from integrations.kubernetes.client import KubernetesClient

    cfg = KubernetesIntegrationConfig(kubeconfig="", kubeconfig_path="")
    client = KubernetesClient(cfg)
    result = client.probe_access()
    assert result.status == "missing"
    assert "kubeconfig" in result.detail.lower()


def test_probe_access_passed_when_api_succeeds() -> None:
    from integrations.kubernetes.client import KubernetesClient

    cfg = KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    client = KubernetesClient(cfg)

    mock_pod = MagicMock()
    mock_pod_list = MagicMock()
    mock_pod_list.items = [mock_pod]

    mock_core = MagicMock()
    mock_core.list_namespaced_pod.return_value = mock_pod_list

    with patch.object(client, "_get_clients", return_value=(mock_core, MagicMock(), MagicMock())):
        result = client.probe_access()

    assert result.ok
    assert "default" in result.detail


def test_probe_access_failed_on_api_exception() -> None:
    from kubernetes.client.exceptions import ApiException

    from integrations.kubernetes.client import KubernetesClient

    cfg = KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    client = KubernetesClient(cfg)

    mock_core = MagicMock()
    mock_core.list_namespaced_pod.side_effect = ApiException(status=401, reason="Unauthorized")

    with patch.object(client, "_get_clients", return_value=(mock_core, MagicMock(), MagicMock())):
        result = client.probe_access()

    assert result.status == "failed"
    assert "401" in result.detail


# ---------------------------------------------------------------------------
# Env loader (catalog integration)
# ---------------------------------------------------------------------------


def test_env_loader_reads_kubeconfig_content(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBECONFIG_CONTENT", _MINIMAL_KUBECONFIG)
    monkeypatch.setenv("KUBECONFIG_CONTEXT", "test-ctx")
    monkeypatch.setenv("KUBECONFIG_NAMESPACE", "kube-system")
    monkeypatch.delenv("KUBECONFIG", raising=False)

    from integrations._catalog_impl import load_env_integrations

    records = load_env_integrations()
    k8s_records = [r for r in records if r.get("service") == "kubernetes"]
    assert len(k8s_records) == 1
    creds = k8s_records[0].get("credentials", {})
    assert creds.get("kubeconfig") == _MINIMAL_KUBECONFIG.strip()
    assert creds.get("kubeconfig_path") == ""
    assert creds.get("context") == "test-ctx"
    assert creds.get("namespace") == "kube-system"


def test_env_loader_stores_kubeconfig_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pytest.TempdirFactory
) -> None:
    kube_file = tmp_path / "config"
    kube_file.write_text(_MINIMAL_KUBECONFIG)
    monkeypatch.setenv("KUBECONFIG", str(kube_file))
    monkeypatch.delenv("KUBECONFIG_CONTENT", raising=False)

    from integrations._catalog_impl import load_env_integrations

    records = load_env_integrations()
    k8s_records = [r for r in records if r.get("service") == "kubernetes"]
    assert len(k8s_records) == 1
    creds = k8s_records[0].get("credentials", {})
    # Path is stored; file content is NOT read at classify time
    assert creds.get("kubeconfig_path") == str(kube_file)
    assert creds.get("kubeconfig") == ""


def test_env_loader_skips_when_no_kubeconfig_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("KUBECONFIG", raising=False)
    monkeypatch.delenv("KUBECONFIG_CONTENT", raising=False)

    from integrations._catalog_impl import load_env_integrations

    records = load_env_integrations()
    k8s_records = [r for r in records if r.get("service") == "kubernetes"]
    assert len(k8s_records) == 0


# ---------------------------------------------------------------------------
# KubernetesClient.get_pod_logs() -- bytes-repr unwrap
# ---------------------------------------------------------------------------


def test_get_pod_logs_decodes_raw_response_correctly() -> None:
    """kubernetes-client 36.0.3's generated deserializer declares this endpoint's
    response type as str, but a plain-text log body is never valid JSON, so its
    fallback path calls str() directly on the raw response bytes instead of
    decoding them -- producing the literal text "b'...'" rather than the actual
    log content (confirmed live against a real cluster, while kubectl logs on
    the same pod showed plain text). Fetching with _preload_content=False and
    decoding the raw bytes ourselves sidesteps that broken path entirely."""
    from integrations.kubernetes.client import KubernetesClient

    cfg = KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    client = KubernetesClient(cfg)

    raw_response = MagicMock()
    raw_response.data = b"payment-service: connection refused to billing-api\n"

    mock_core = MagicMock()
    mock_core.read_namespaced_pod_log.return_value = raw_response

    with patch.object(client, "_get_clients", return_value=(mock_core, MagicMock(), MagicMock())):
        result = client.get_pod_logs(namespace="demo", pod_name="demo-crashloop")

    assert result["success"] is True
    assert result["lines"] == ["payment-service: connection refused to billing-api"]
    assert mock_core.read_namespaced_pod_log.call_args.kwargs["_preload_content"] is False


def test_get_pod_logs_preserves_content_that_looks_like_a_bytes_repr() -> None:
    """A real log line can legitimately read like a Python bytes repr (e.g. an
    app that logs raw byte strings for debugging) -- decoding the raw response
    directly, rather than pattern-matching the final string for a "b\'...\'"
    wrapper, must never rewrite genuine log content that merely looks similar."""
    from integrations.kubernetes.client import KubernetesClient

    cfg = KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    client = KubernetesClient(cfg)

    raw_response = MagicMock()
    raw_response.data = b"b'this legitimately looks like bytes repr'"

    mock_core = MagicMock()
    mock_core.read_namespaced_pod_log.return_value = raw_response

    with patch.object(client, "_get_clients", return_value=(mock_core, MagicMock(), MagicMock())):
        result = client.get_pod_logs(namespace="demo", pod_name="demo-web")

    assert result["lines"] == ["b'this legitimately looks like bytes repr'"]


def test_get_pod_logs_handles_multiline_text() -> None:
    from integrations.kubernetes.client import KubernetesClient

    cfg = KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    client = KubernetesClient(cfg)

    raw_response = MagicMock()
    raw_response.data = b"line one\nline two"

    mock_core = MagicMock()
    mock_core.read_namespaced_pod_log.return_value = raw_response

    with patch.object(client, "_get_clients", return_value=(mock_core, MagicMock(), MagicMock())):
        result = client.get_pod_logs(namespace="demo", pod_name="demo-web")

    assert result["lines"] == ["line one", "line two"]


def test_get_pod_logs_previous_reads_the_crashed_container() -> None:
    """After a restart the failure is only in the previous container's logs."""
    from integrations.kubernetes.client import KubernetesClient

    client = KubernetesClient(
        KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    )
    raw_response = MagicMock()
    raw_response.data = b"panic: missing DATABASE_URL"
    mock_core = MagicMock()
    mock_core.read_namespaced_pod_log.return_value = raw_response

    with patch.object(client, "_get_clients", return_value=(mock_core, MagicMock(), MagicMock())):
        result = client.get_pod_logs(namespace="demo", pod_name="api-1", previous=True)

    assert result["lines"] == ["panic: missing DATABASE_URL"]
    assert result["previous"] is True
    assert mock_core.read_namespaced_pod_log.call_args.kwargs["previous"] is True


@pytest.mark.parametrize(
    ("api_message", "expected", "unexpected"),
    [
        (
            'previous terminated container "app" in pod "api-1" not found',
            "has not restarted",
            "choose one of",
        ),
        # Same 400 status, different cause: the fix is naming a container, not
        # giving up on previous logs.
        (
            "a container name must be specified for pod api-1, choose one of: [app sidecar]",
            "choose one of: [app sidecar]",
            "has not restarted",
        ),
    ],
)
def test_get_pod_logs_400_reports_the_apis_reason(
    api_message: str, expected: str, unexpected: str
) -> None:
    import json

    from kubernetes.client.exceptions import ApiException

    from integrations.kubernetes.client import KubernetesClient

    client = KubernetesClient(
        KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    )
    exc = ApiException(status=HTTPStatus.BAD_REQUEST, reason="Bad Request")
    exc.body = json.dumps({"kind": "Status", "message": api_message})
    mock_core = MagicMock()
    mock_core.read_namespaced_pod_log.side_effect = exc

    with patch.object(client, "_get_clients", return_value=(mock_core, MagicMock(), MagicMock())):
        result = client.get_pod_logs(namespace="demo", pod_name="api-1", previous=True)

    assert result["success"] is False
    assert expected in result["error"]
    assert unexpected not in result["error"]


def _event(name: str, **times: datetime | None) -> MagicMock:
    ev = MagicMock()
    ev.metadata.name = name
    ev.metadata.namespace = "demo"
    ev.metadata.creation_timestamp = None
    ev.reason = "BackOff"
    ev.message = name
    ev.type = "Warning"
    ev.count = 1
    ev.series = None
    ev.first_timestamp = times.get("first_timestamp")
    ev.last_timestamp = times.get("last_timestamp")
    ev.event_time = times.get("event_time")
    return ev


def test_get_events_keeps_the_newest_events_when_truncating() -> None:
    """The API returns events in storage order; the newest must survive the limit,
    including new-style events that only set eventTime."""
    from integrations.kubernetes.client import KubernetesClient

    client = KubernetesClient(
        KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    )
    base = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    event_list = MagicMock()
    event_list.metadata._continue = None
    event_list.items = [
        _event("oldest", last_timestamp=base),
        _event("newest-event-time-only", event_time=base + timedelta(minutes=10)),
        _event("middle", last_timestamp=base + timedelta(minutes=5)),
    ]
    mock_core = MagicMock()
    mock_core.list_namespaced_event.return_value = event_list

    with patch.object(client, "_get_clients", return_value=(mock_core, MagicMock(), MagicMock())):
        result = client.get_events(namespace="demo", limit=2)

    assert [e["name"] for e in result["events"]] == ["newest-event-time-only", "middle"]
    assert result["events"][0]["last_timestamp"] == (base + timedelta(minutes=10)).isoformat()
    assert result["truncated"] is True
    assert result["partial"] is False
    # The server-side page is wider than the caller's limit, so sorting sees more than it returns.
    assert mock_core.list_namespaced_event.call_args.kwargs["limit"] > 2


def test_describe_pod_includes_container_command_and_args() -> None:
    """describe_pod previously omitted a container's command/args entirely,
    which is often the actual root cause for a crash-looping bare pod (e.g. a
    busybox image with no entrypoint) -- confirmed live, where its absence led
    an investigation to the wrong conclusion about why a pod was crashing."""
    from datetime import UTC, datetime

    from integrations.kubernetes.client import KubernetesClient

    cfg = KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    client = KubernetesClient(cfg)

    container = MagicMock()
    container.name = "crasher"
    container.image = "busybox"
    container.command = ["sh", "-c", "exit 1"]
    container.args = []
    container.ports = []
    container.resources = None
    container.env = []

    pod = MagicMock()
    pod.metadata.name = "demo-crashloop"
    pod.metadata.namespace = "demo"
    pod.metadata.labels = {}
    pod.metadata.annotations = {}
    pod.metadata.creation_timestamp = datetime.now(UTC)
    pod.metadata.owner_references = []
    pod.spec.node_name = "node-1"
    pod.spec.service_account_name = "default"
    pod.spec.node_selector = {}
    pod.spec.containers = [container]
    pod.spec.init_containers = []
    pod.spec.volumes = []
    pod.status.phase = "Running"
    pod.status.host_ip = "10.0.0.1"
    pod.status.pod_ip = "10.0.0.2"
    pod.status.conditions = []
    pod.status.container_statuses = []
    pod.status.init_container_statuses = []

    mock_core = MagicMock()
    mock_core.read_namespaced_pod.return_value = pod

    with patch.object(client, "_get_clients", return_value=(mock_core, MagicMock(), MagicMock())):
        result = client.describe_pod(namespace="demo", pod_name="demo-crashloop")

    assert result["success"] is True
    described = result["spec"]["containers"][0]
    assert described["command"] == ["sh", "-c", "exit 1"]
    assert described["args"] == []


def test_kubernetes_config_allowed_namespaces_defaults_empty() -> None:
    cfg = KubernetesIntegrationConfig.model_validate({"kubeconfig": _MINIMAL_KUBECONFIG})
    assert cfg.allowed_namespaces == ()


def test_kubernetes_config_parses_comma_separated_allowed_namespaces() -> None:
    cfg = KubernetesIntegrationConfig.model_validate(
        {"kubeconfig": _MINIMAL_KUBECONFIG, "allowed_namespaces": " prod, staging,,prod , "}
    )
    assert cfg.allowed_namespaces == ("prod", "staging")


def test_kubernetes_config_rejects_non_list_allowed_namespaces() -> None:
    with pytest.raises(ValueError, match="allowed_namespaces"):
        KubernetesIntegrationConfig.model_validate(
            {"kubeconfig": _MINIMAL_KUBECONFIG, "allowed_namespaces": 5}
        )


def test_classify_preserves_allowed_namespaces() -> None:
    cfg, service = classify(
        {"kubeconfig": _MINIMAL_KUBECONFIG, "allowed_namespaces": ["prod", "staging"]},
        "rec-1",
    )
    assert service == "kubernetes"
    assert cfg is not None
    assert cfg.allowed_namespaces == ("prod", "staging")


def test_env_loader_reads_allowed_namespaces(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("KUBECONFIG_CONTENT", _MINIMAL_KUBECONFIG)
    monkeypatch.setenv("KUBECONFIG_NAMESPACE", "prod")
    monkeypatch.setenv("KUBECONFIG_NAMESPACES", "prod,staging")
    monkeypatch.delenv("KUBECONFIG", raising=False)

    from integrations._catalog_impl import load_env_integrations

    records = [r for r in load_env_integrations() if r.get("service") == "kubernetes"]
    assert len(records) == 1
    creds = records[0].get("credentials", {})
    assert tuple(creds.get("allowed_namespaces")) == ("prod", "staging")

    cfg, _service = classify(creds, "env")
    assert cfg is not None
    assert cfg.allowed_namespaces == ("prod", "staging")


def test_env_loader_leaves_allowed_namespaces_empty_when_unset(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("KUBECONFIG_CONTENT", _MINIMAL_KUBECONFIG)
    monkeypatch.delenv("KUBECONFIG_NAMESPACES", raising=False)
    monkeypatch.delenv("KUBECONFIG", raising=False)

    from integrations._catalog_impl import load_env_integrations

    records = [r for r in load_env_integrations() if r.get("service") == "kubernetes"]
    assert len(records) == 1
    assert tuple(records[0].get("credentials", {}).get("allowed_namespaces", ())) == ()
