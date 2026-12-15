"""Shared pulumi/pulumi_gcp stubs and module loaders for infra/pulumi tests.

``pulumi``/``pulumi_gcp`` are stubbed in ``sys.modules`` so the component
classes and the ``__main__`` entrypoint can be exec'd directly. Resource
constructors record their arguments; assertions verify resource names,
regions, IAM bindings, and lifecycle wiring rather than provider behavior.
"""

import importlib.util
import os
import sys
import types
from pathlib import Path
from unittest.mock import patch

PULUMI_DIR = Path(__file__).resolve().parents[3] / "infra" / "pulumi"


class _Output:
    """Minimal pulumi.Output stand-in supporting ``.apply`` composition."""

    def __init__(self, value=None):
        self.value = value

    def apply(self, fn):
        return _Output(fn(self.value))

    def __repr__(self):
        return f"_Output({self.value!r})"


def _unwrap(value):
    return value.value if isinstance(value, _Output) else value


class _Registry:
    def __init__(self):
        self.resources = []  # (type_path, logical_name, args, kwargs)
        self.components = []  # (component_type, name, opts)
        self.outputs = {}
        self.config_values = {}


class _StubResource:
    def __init__(self, registry, type_path, logical_name, *args, **kwargs):
        self._type_path = type_path
        self._logical_name = logical_name
        for key, value in kwargs.items():
            setattr(self, key, value)
        registry.resources.append((type_path, logical_name, args, kwargs))
        name_value = kwargs.get("name") or kwargs.get("account_id") or logical_name
        self.name = _Output(name_value)
        self.uri = _Output(f"https://{name_value}.run.app")
        self.url = _Output(f"https://storage.googleapis.com/{name_value}")
        self.email = _Output(f"{kwargs.get('account_id', name_value)}@test-project.iam.gserviceaccount.com")


_ARGS_NAMES = {
    "storage": [
        "BucketSoftDeletePolicyArgs",
        "BucketVersioningArgs",
        "BucketLifecycleRuleArgs",
        "BucketLifecycleRuleActionArgs",
        "BucketLifecycleRuleConditionArgs",
        "BucketIAMMemberConditionArgs",
    ],
    "cloudrunv2": [
        "ServiceTemplateScalingArgs",
        "ServiceTemplateContainerArgs",
        "ServiceTemplateContainerPortsArgs",
        "ServiceTemplateContainerResourcesArgs",
        "ServiceTemplateArgs",
        "ServiceTemplateContainerEnvArgs",
        "ServiceTemplateContainerEnvValueSourceArgs",
        "ServiceTemplateContainerEnvValueSourceSecretKeyRefArgs",
        "JobTemplateArgs",
        "JobTemplateTemplateArgs",
        "JobTemplateTemplateContainerArgs",
        "JobTemplateTemplateContainerResourcesArgs",
    ],
    "eventarc": [
        "TriggerMatchingCriteriaArgs",
        "TriggerDestinationArgs",
        "TriggerDestinationCloudRunServiceArgs",
    ],
    "cloudtasks": ["QueueRateLimitsArgs", "QueueRetryConfigArgs"],
    "artifactregistry": [
        "RepositoryCleanupPolicyArgs",
        "RepositoryCleanupPolicyConditionArgs",
        "RepositoryCleanupPolicyMostRecentVersionsArgs",
    ],
    "cloudrun": ["DomainMappingMetadataArgs", "DomainMappingSpecArgs"],
    "cloudscheduler": [
        "JobHttpTargetArgs",
        "JobHttpTargetOauthTokenArgs",
        "JobHttpTargetOidcTokenArgs",
        "JobRetryConfigArgs",
    ],
}

_RESOURCE_NAMES = {
    "storage": ["Bucket", "BucketIAMMember"],
    "cloudrunv2": ["Service", "ServiceIamMember", "Job", "JobIamMember"],
    "eventarc": ["Trigger"],
    "cloudtasks": ["Queue", "QueueIamMember"],
    "serviceaccount": ["Account", "IAMMember"],
    "projects": ["IAMMember", "IAMCustomRole"],
    "artifactregistry": ["Repository"],
    "cloudrun": ["DomainMapping"],
    "cloudscheduler": ["Job"],
    "secretmanager": ["SecretIamMember"],
}


def _args_factory(**kwargs):
    return types.SimpleNamespace(**kwargs)


def _gcp_stub(registry):
    gcp = types.ModuleType("pulumi_gcp")
    submodules = {name: types.SimpleNamespace() for name in set(_ARGS_NAMES) | set(_RESOURCE_NAMES)}
    for submodule, arg_names in _ARGS_NAMES.items():
        for arg_name in arg_names:
            setattr(submodules[submodule], arg_name, _args_factory)
    for submodule, resource_names in _RESOURCE_NAMES.items():
        for resource_name in resource_names:
            path = f"gcp:{submodule}/{resource_name}"

            def factory(logical_name, *args, _path=path, **kwargs):
                return _StubResource(registry, _path, logical_name, *args, **kwargs)

            setattr(submodules[submodule], resource_name, factory)
    for name, namespace in submodules.items():
        setattr(gcp, name, namespace)
    gcp.organizations = types.SimpleNamespace(get_project=lambda **kwargs: types.SimpleNamespace(number="123456789012"))
    gcp.Provider = lambda logical_name, *args, **kwargs: _StubResource(
        registry, "gcp:Provider", logical_name, *args, **kwargs
    )
    return gcp


def _pulumi_stub(registry):
    pulumi = types.ModuleType("pulumi")

    class ResourceOptions:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            for key, value in kwargs.items():
                setattr(self, key, value)

    class Alias:
        def __init__(self, name=None, parent=None, **kwargs):
            self.name = name
            self.parent = parent
            self.kwargs = kwargs

    class ComponentResource:
        def __init__(self, type_, name, props=None, opts=None):
            self.type_ = type_
            self.component_name = name
            self.opts = opts
            registry.components.append((type_, name, opts))

        def register_outputs(self, outputs):
            registry.outputs[self.component_name] = outputs

    class Config:
        def __init__(self, namespace=None):
            self._namespace = namespace or ""

        def _key(self, key):
            return f"{self._namespace}:{key}" if self._namespace else key

        def get(self, key, default=None):
            return registry.config_values.get(self._key(key), default)

        def get_int(self, key, default=None):
            value = self.get(key)
            return int(value) if value is not None else default

    class InvokeOptions:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            for key, value in kwargs.items():
                setattr(self, key, value)

    def export(name, value):
        registry.outputs[name] = value

    pulumi.ResourceOptions = ResourceOptions
    pulumi.Alias = Alias
    pulumi.ComponentResource = ComponentResource
    pulumi.Config = Config
    pulumi.InvokeOptions = InvokeOptions
    pulumi.ROOT_STACK_RESOURCE = object()
    pulumi.export = export
    return pulumi


def _load_components(registry, pulumi=None, gcp=None):
    pulumi = pulumi or _pulumi_stub(registry)
    gcp = gcp or _gcp_stub(registry)
    registry.pulumi = pulumi
    registry.gcp = gcp
    spec = importlib.util.spec_from_file_location("korda_pulumi_components", PULUMI_DIR / "components.py")
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    modules = {"pulumi": pulumi, "pulumi_gcp": gcp, spec.name: module}
    with patch.dict(sys.modules, modules):
        spec.loader.exec_module(module)
    return module


def _load_main(registry, *, env, config_values=None):
    pulumi = _pulumi_stub(registry)
    gcp = _gcp_stub(registry)
    components = _load_components(registry, pulumi, gcp)
    registry.config_values.update(config_values or {})
    spec = importlib.util.spec_from_file_location("korda_pulumi_main", PULUMI_DIR / "__main__.py")
    module = importlib.util.module_from_spec(spec)
    assert spec is not None and spec.loader is not None
    modules = {"pulumi": pulumi, "pulumi_gcp": gcp, "components": components, spec.name: module}
    with patch.dict(sys.modules, modules), patch.dict(os.environ, env, clear=True):
        spec.loader.exec_module(module)
    return module


def _find(registry, type_path, logical_name):
    for path, logical, _args, kwargs in registry.resources:
        if path == type_path and logical == logical_name:
            return kwargs
    return None


def _find_all(registry, type_path):
    return [kwargs for path, _logical, _args, kwargs in registry.resources if path == type_path]


def _lifecycle_rules(bucket_kwargs):
    return bucket_kwargs["lifecycle_rules"]


def _env_map(service_kwargs):
    container = service_kwargs["template"].containers[0]
    return {getattr(env, "name", None): env for env in container.envs}


def _env_value(env):
    return _unwrap(getattr(env, "value", None))
