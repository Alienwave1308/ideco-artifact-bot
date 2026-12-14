"""Explicit operator composition; this module reads no credentials or environment."""

from agents.runtime import Registry, Binding, GatewayAdapter, OutboundPolicy
from core.billing.gateway import Gateway
from core.pipeline.engine import Pipeline, PipelineConfig
from core.pipeline.design import OfficeRenderer


def configured_pipeline(
    space,
    ledger,
    manifests,
    providers,
    *,
    disclosure_approved=False,
    disclosure_policy_version="unapproved",
    allowed_sources=frozenset(),
    release_enabled=False,
    renderer=None,
    letter_template=None,
):
    """Only trusted server startup may supply bindings, approvals and provider clients.

    allowed_sources contains exact (str(source_uuid), version, sha256) tuples;
    knowledge ACL and current membership are still checked on every dispatch.
    Caller installs the returned pipeline/config into its trusted worker/web app.
    """
    registry = Registry()

    def deny_unconfigured(*args):
        raise RuntimeError("Composition incomplete")

    gateway = Gateway(ledger, providers, data_policy=deny_unconfigured)
    adapter = GatewayAdapter(gateway)
    configured = Registry(Binding(manifest, adapter) for manifest in manifests)
    registry.bindings.update(configured.bindings)
    pipeline = Pipeline(
        space,
        PipelineConfig(
            registry=registry,
            renderer=renderer or OfficeRenderer(),
            release_enabled=release_enabled,
            letter_template=letter_template,
        ),
    )
    gateway.data_policy = OutboundPolicy(
        registry,
        pipeline.authorize_snapshot,
        approved=disclosure_approved,
        policy_version=disclosure_policy_version,
        allowed_sources=allowed_sources,
    )
    return pipeline
