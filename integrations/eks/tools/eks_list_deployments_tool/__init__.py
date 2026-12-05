"""List deployments in an EKS namespace with replica health — Kubernetes SDK backed."""

from __future__ import annotations

import logging
from typing import Any, cast

from core.tool import SideEffectLevel, report_run_error
from core.tool_framework import tool
from core.tool_framework.utils import tool_unavailable
from integrations.eks.availability import eks_available_or_backend
from integrations.eks.eks_k8s_client import build_k8s_clients
from integrations.eks.workload_helper import extract_workload_params

logger = logging.getLogger(__name__)


@tool(
    name="list_eks_deployments",
    side_effect_level=SideEffectLevel.READ_ONLY,
    source="eks",
    description="List all deployments in a namespace with replica counts and availability status.",
    use_cases=[
        "Discovering what deployments exist and which are degraded/unavailable",
        "Scanning all namespaces for degraded deployments",
    ],
    requires=["cluster_name"],
    input_schema={
        "type": "object",
        "properties": {
            "cluster_name": {"type": "string"},
            "namespace": {"type": "string", "description": "Use 'all' for all namespaces"},
            "role_arn": {"type": "string"},
            "external_id": {"type": "string", "default": ""},
            "region": {"type": "string", "default": "us-east-1"},
            "credentials": {"type": ["object", "null"], "default": None},
        },
        "required": ["cluster_name", "namespace", "role_arn"],
    },
    is_available=eks_available_or_backend,
    injected_params=("credentials", "external_id", "role_arn"),
    extract_params=extract_workload_params,
)
def list_eks_deployments(
    cluster_name: str,
    namespace: str,
    role_arn: str = "",
    external_id: str = "",
    region: str = "us-east-1",
    credentials: dict[str, Any] | None = None,
    eks_backend: Any = None,
    **_kwargs: Any,
) -> dict[str, Any]:
    """List all deployments in a namespace with replica counts and availability status.

    When ``eks_backend`` is provided (e.g. a FixtureEKSBackend from the synthetic
    harness) the call short-circuits and returns the backend's response directly.
    """
    logger.info("[eks] list_eks_deployments cluster=%s ns=%s", cluster_name, namespace)
    if eks_backend is not None:
        return cast(
            "dict[str, Any]",
            eks_backend.list_deployments(cluster_name=cluster_name, namespace=namespace),
        )
    try:
        _, apps_v1 = build_k8s_clients(
            cluster_name,
            role_arn,
            external_id,
            region,
            credentials=credentials,
        )
        dep_list = (
            apps_v1.list_deployment_for_all_namespaces()
            if namespace == "all"
            else apps_v1.list_namespaced_deployment(namespace=namespace)
        )
        deployments = []
        for dep in dep_list.items:
            meta = dep.metadata
            status = dep.status
            if meta is None or status is None:
                raise ValueError("Deployment response is missing metadata or status")
            desired = dep.spec.replicas or 0
            ready = status.ready_replicas or 0
            unavailable = status.unavailable_replicas or 0
            deployments.append(
                {
                    "name": meta.name,
                    "namespace": meta.namespace,
                    "desired": desired,
                    "ready": ready,
                    "available": status.available_replicas or 0,
                    "unavailable": unavailable,
                    "degraded": unavailable > 0 or ready < desired,
                }
            )
        degraded = [d for d in deployments if d["degraded"]]
        return {
            "source": "eks",
            "available": True,
            "cluster_name": cluster_name,
            "namespace": namespace,
            "total_deployments": len(deployments),
            "deployments": deployments,
            "degraded_deployments": degraded,
            "error": None,
        }
    except Exception as e:
        report_run_error(
            e,
            tool_name="list_eks_deployments",
            source="eks",
            component="integrations.eks.tools.eks_list_deployments_tool",
            method="apps_v1.list_namespaced_deployment",
            logger=logger,
            extras={"cluster_name": cluster_name, "namespace": namespace},
        )
        return tool_unavailable("eks", str(e), namespace=namespace)
