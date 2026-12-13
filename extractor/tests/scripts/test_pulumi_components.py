"""Constructor and wiring tests for infra/pulumi without a pulumi runtime.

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
from unittest import TestCase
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
        "ServiceTemplateContainerPortArgs",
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
    pulumi.ROOT_STACK_OBJECT = object()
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


class ComplianceBucketTests(TestCase):
    def setUp(self):
        self.registry = _Registry()
        self.components = _load_components(self.registry)

    def test_ephemeral_bucket_contract(self):
        self.components.ComplianceBucket(
            "media",
            bucket_name="proj-media-korda",
            location="asia-southeast1",
            project="proj",
            ephemeral=True,
            export_retention_days=14,
        )
        kwargs = _find(self.registry, "gcp:storage/Bucket", "media-bucket")
        self.assertIsNotNone(kwargs)
        self.assertEqual(kwargs["name"], "proj-media-korda")
        self.assertEqual(kwargs["location"], "asia-southeast1")
        self.assertEqual(kwargs["project"], "proj")
        self.assertTrue(kwargs["uniform_bucket_level_access"])
        self.assertEqual(kwargs["public_access_prevention"], "enforced")
        self.assertEqual(kwargs["soft_delete_policy"].retention_duration_seconds, 0)
        self.assertFalse(kwargs["versioning"].enabled)
        self.assertEqual(kwargs["labels"], {"korda-tier": "ephemeral"})

        rules = _lifecycle_rules(kwargs)
        self.assertEqual(len(rules), 3)
        delete_rules = [r for r in rules if r.action.type == "Delete"]
        prefixes = {tuple(r.condition.matches_prefixes or []): r.condition.age for r in delete_rules}
        self.assertEqual(prefixes[("raw/ephemeral/",)], 1)
        self.assertEqual(prefixes[("exports/",)], 14)
        abort = [r for r in rules if r.action.type == "AbortIncompleteMultipartUpload"]
        self.assertEqual(len(abort), 1)
        self.assertEqual(abort[0].condition.age, 1)

    def test_backup_bucket_contract(self):
        self.components.ComplianceBucket(
            "backup",
            bucket_name="proj-backup-korda",
            location="asia-southeast1",
            project="proj",
            ephemeral=False,
            backup_retention_days=90,
        )
        kwargs = _find(self.registry, "gcp:storage/Bucket", "backup-bucket")
        self.assertIsNotNone(kwargs)
        self.assertEqual(kwargs["soft_delete_policy"].retention_duration_seconds, 604800)
        self.assertTrue(kwargs["versioning"].enabled)
        self.assertEqual(kwargs["labels"], {"korda-tier": "backup"})

        rules = _lifecycle_rules(kwargs)
        delete_rules = [r for r in rules if r.action.type == "Delete"]
        prefixes = {tuple(r.condition.matches_prefixes or []): r.condition.age for r in delete_rules}
        self.assertEqual(prefixes[("staging/",)], 1)
        self.assertEqual(prefixes[("backups/",)], 90)
        abort = [r for r in rules if r.action.type == "AbortIncompleteMultipartUpload"]
        self.assertEqual(len(abort), 1)

    def test_backup_bucket_without_retention_omits_backups_rule(self):
        self.components.ComplianceBucket(
            "backup",
            bucket_name="proj-backup-korda",
            location="asia-southeast1",
            project="proj",
            ephemeral=False,
        )
        kwargs = _find(self.registry, "gcp:storage/Bucket", "backup-bucket")
        prefixes = {
            tuple(r.condition.matches_prefixes or []) for r in _lifecycle_rules(kwargs) if r.action.type == "Delete"
        }
        self.assertIn(("staging/",), prefixes)
        self.assertNotIn(("backups/",), prefixes)

    def test_legacy_name_alias_and_parent_opts(self):
        bucket = self.components.ComplianceBucket(
            "media",
            bucket_name="proj-media-korda",
            location="asia-southeast1",
            project="proj",
            legacy_name="korda-media-bucket",
        )
        kwargs = _find(self.registry, "gcp:storage/Bucket", "media-bucket")
        child_opts = kwargs["opts"]
        self.assertIs(child_opts.parent, bucket)
        self.assertEqual(len(child_opts.aliases), 1)
        self.assertEqual(child_opts.aliases[0].name, "korda-media-bucket")
        self.assertIs(child_opts.aliases[0].parent, self.registry.pulumi.ROOT_STACK_OBJECT)


class ScaleToZeroWorkerTests(TestCase):
    def setUp(self):
        self.registry = _Registry()
        self.components = _load_components(self.registry)

    def _make_worker(self, **overrides):
        params = {
            "service_name": "korda-worker",
            "location": "asia-southeast1",
            "project": "proj",
            "image": "img:tag",
            "service_account_email": "sa@proj.iam.gserviceaccount.com",
            "envs": [],
        }
        params.update(overrides)
        return self.components.ScaleToZeroWorker("worker", **params)

    def test_private_worker_has_no_public_invoker(self):
        self._make_worker(is_public=False)
        service = _find(self.registry, "gcp:cloudrunv2/Service", "worker-service")
        self.assertEqual(service["labels"], {"korda-role": "worker"})
        self.assertEqual(service["ingress"], "INGRESS_TRAFFIC_ALL")
        self.assertEqual(_find_all(self.registry, "gcp:cloudrunv2/ServiceIamMember"), [])

    def test_public_worker_gets_all_users_invoker(self):
        self._make_worker(service_name="korda-web", is_public=True)
        service = _find(self.registry, "gcp:cloudrunv2/Service", "worker-service")
        self.assertEqual(service["labels"], {"korda-role": "web"})
        members = _find_all(self.registry, "gcp:cloudrunv2/ServiceIamMember")
        self.assertEqual(len(members), 1)
        self.assertEqual(members[0]["role"], "roles/run.invoker")
        self.assertEqual(members[0]["member"], "allUsers")

    def test_default_sizing_and_container_shape(self):
        self._make_worker()
        service = _find(self.registry, "gcp:cloudrunv2/Service", "worker-service")
        template = service["template"]
        self.assertEqual(template.scaling.min_instance_count, 0)
        self.assertEqual(template.scaling.max_instance_count, 5)
        self.assertEqual(template.timeout, "900s")
        container = template.containers[0]
        self.assertEqual(container.image, "img:tag")
        self.assertEqual(container.resources.limits, {"cpu": "2000m", "memory": "2Gi"})
        self.assertEqual(container.ports[0].container_port, 8080)

    def test_custom_sizing_and_execution_environment(self):
        sizing = self.components.WorkerSizing(
            cpu="1000m",
            memory="1Gi",
            min_instances=1,
            max_instances=3,
            timeout="300s",
            execution_environment="EXECUTION_ENVIRONMENT_GEN2",
        )
        self._make_worker(sizing=sizing)
        template = _find(self.registry, "gcp:cloudrunv2/Service", "worker-service")["template"]
        self.assertEqual(template.scaling.min_instance_count, 1)
        self.assertEqual(template.scaling.max_instance_count, 3)
        self.assertEqual(template.timeout, "300s")
        self.assertEqual(template.execution_environment, "EXECUTION_ENVIRONMENT_GEN2")
        self.assertEqual(template.containers[0].resources.limits, {"cpu": "1000m", "memory": "1Gi"})


class EventarcRawTriggerTests(TestCase):
    def setUp(self):
        self.registry = _Registry()
        self.components = _load_components(self.registry)

    def _make_trigger(self, **overrides):
        params = {
            "trigger_name": "korda-raw-upload-trigger",
            "location": "asia-southeast1",
            "project": "proj",
            "bucket_name": "proj-media-korda",
            "worker_service_name": "korda-worker",
            "service_account_email": "sa@proj.iam.gserviceaccount.com",
        }
        params.update(overrides)
        return self.components.EventarcRawTrigger("raw", **params)

    def test_trigger_scoped_to_raw_prefix_and_worker(self):
        self._make_trigger()
        kwargs = _find(self.registry, "gcp:eventarc/Trigger", "raw-trigger")
        self.assertEqual(kwargs["name"], "korda-raw-upload-trigger")
        self.assertEqual(kwargs["location"], "asia-southeast1")
        self.assertEqual(kwargs["project"], "proj")

        criteria = {(c.attribute, getattr(c, "operator", None)): c.value for c in kwargs["matching_criterias"]}
        self.assertEqual(criteria[("type", None)], "google.cloud.storage.object.v1.finalized")
        self.assertEqual(criteria[("bucket", None)], "proj-media-korda")
        self.assertEqual(criteria[("subject", "match-path-pattern")], "objects/raw/**")

        destination = kwargs["destination"].cloud_run_service
        self.assertEqual(destination.service, "korda-worker")
        self.assertEqual(destination.path, "/internal/events/gcs-raw/")
        self.assertEqual(destination.region, "asia-southeast1")

    def test_custom_destination_path(self):
        self._make_trigger(destination_path="/internal/custom/")
        kwargs = _find(self.registry, "gcp:eventarc/Trigger", "raw-trigger")
        self.assertEqual(kwargs["destination"].cloud_run_service.path, "/internal/custom/")


class MainEntrypointValidationTests(TestCase):
    """__main__.py fails closed on missing or inconsistent release config."""

    def _env(self, **overrides):
        env = {"GCP_PROJECT_ID": "test-proj", "RELEASE_VERSION": "1.2.3", "IMAGE_TAG": "1.2.3"}
        env.update(overrides)
        return env

    def test_missing_project_fails_closed(self):
        registry = _Registry()
        with self.assertRaises(ValueError):
            _load_main(registry, env={})

    def test_missing_release_version_fails_closed(self):
        registry = _Registry()
        with self.assertRaises(ValueError):
            _load_main(registry, env={"GCP_PROJECT_ID": "test-proj"})

    def test_non_semver_release_version_fails_closed(self):
        registry = _Registry()
        with self.assertRaises(ValueError):
            _load_main(registry, env=self._env(RELEASE_VERSION="v1.2.3"))

    def test_floating_latest_image_tag_fails_closed(self):
        registry = _Registry()
        with self.assertRaises(ValueError):
            _load_main(registry, env=self._env(IMAGE_TAG="latest"))

    def test_image_tag_must_match_release_version(self):
        registry = _Registry()
        with self.assertRaises(ValueError):
            _load_main(registry, env=self._env(IMAGE_TAG="1.2.4"))


class MainEntrypointWiringTests(TestCase):
    def setUp(self):
        self.registry = _Registry()
        self.module = _load_main(
            self.registry,
            env={"GCP_PROJECT_ID": "test-proj", "RELEASE_VERSION": "1.2.3", "IMAGE_TAG": "1.2.3"},
        )

    def test_compliance_buckets_wired_with_project_names(self):
        media = _find(self.registry, "gcp:storage/Bucket", "korda-media-bucket")
        self.assertEqual(media["name"], "test-proj-media-korda")
        self.assertEqual(media["soft_delete_policy"].retention_duration_seconds, 0)
        backup = _find(self.registry, "gcp:storage/Bucket", "korda-backup-bucket")
        self.assertEqual(backup["name"], "test-proj-backup-korda")
        self.assertEqual(backup["soft_delete_policy"].retention_duration_seconds, 604800)

    def test_tasks_queue_defaults_and_retry_policy(self):
        queue = _find(self.registry, "gcp:cloudtasks/Queue", "korda-tasks-queue")
        self.assertEqual(queue["name"], "extractor-tasks-v2")
        self.assertEqual(queue["location"], "asia-southeast1")
        self.assertEqual(queue["rate_limits"].max_concurrent_dispatches, 10)
        self.assertEqual(queue["retry_config"].max_attempts, 5)

    def test_service_accounts_and_iam_surface(self):
        runtime = _find(self.registry, "gcp:serviceaccount/Account", "korda-service-account")
        self.assertEqual(runtime["account_id"], "korda-runtime")
        invoker = _find(self.registry, "gcp:serviceaccount/Account", "korda-task-invoker-account")
        self.assertEqual(invoker["account_id"], "korda-tasks-invoker")

        project_roles = {
            _unwrap(kwargs["role"]) for kwargs in _find_all(self.registry, "gcp:projects/IAMMember") if "role" in kwargs
        }
        self.assertTrue(
            {"roles/aiplatform.user", "roles/cloudtasks.enqueuer", "roles/run.viewer", "roles/eventarc.eventReceiver"}
            <= project_roles
        )
        custom_roles = _find_all(self.registry, "gcp:projects/IAMCustomRole")
        self.assertEqual(
            {r["role_id"] for r in custom_roles},
            {
                "kordaTasksReader",
                "kordaBackupStagingManager",
                "kordaDeployPreflight",
            },
        )
        # Per-secret accessor bindings replace the project-wide grant.
        secret_members = _find_all(self.registry, "gcp:secretmanager/SecretIamMember")
        self.assertEqual(len(secret_members), 12)
        self.assertTrue(all(m["role"] == "roles/secretmanager.secretAccessor" for m in secret_members))

    def test_worker_is_private_and_web_is_public(self):
        worker = _find(self.registry, "gcp:cloudrunv2/Service", "korda-worker-service")
        self.assertEqual(worker["name"], "korda-worker")
        self.assertEqual(worker["labels"], {"korda-role": "worker"})
        web = _find(self.registry, "gcp:cloudrunv2/Service", "korda-web-service")
        self.assertEqual(web["labels"], {"korda-role": "web"})

        invoker_members = _find_all(self.registry, "gcp:cloudrunv2/ServiceIamMember")
        public = [m for m in invoker_members if m.get("member") == "allUsers"]
        self.assertEqual(len(public), 1)
        self.assertEqual(public[0]["role"], "roles/run.invoker")
        # Only the web service may grant allUsers; the worker stays OIDC-only.
        self.assertEqual(_unwrap(public[0]["name"]), "korda-web")

    def test_worker_and_web_env_contract(self):
        worker_env = _env_map(_find(self.registry, "gcp:cloudrunv2/Service", "korda-worker-service"))
        self.assertEqual(_env_value(worker_env["GUNICORN_WORKERS"]), "1")
        self.assertEqual(_env_value(worker_env["GUNICORN_TIMEOUT"]), "1800")
        self.assertEqual(_env_value(worker_env["RUN_MIGRATIONS_ON_STARTUP"]), "False")
        self.assertEqual(_env_value(worker_env["DJANGO_DEBUG"]), "False")
        self.assertEqual(
            _env_value(worker_env["WORKER_URL"]),
            "https://korda-worker-123456789012.asia-southeast1.run.app",
        )
        self.assertEqual(_env_value(worker_env["GS_BUCKET_NAME"]), "test-proj-media-korda")
        self.assertEqual(_env_value(worker_env["GCP_QUEUE_LOCATION"]), "asia-southeast1")

        web_env = _env_map(_find(self.registry, "gcp:cloudrunv2/Service", "korda-web-service"))
        self.assertEqual(_env_value(web_env["GUNICORN_WORKERS"]), "2")
        self.assertEqual(_env_value(web_env["GUNICORN_TIMEOUT"]), "900")
        self.assertEqual(
            _env_value(web_env["APP_URL"]),
            "https://korda-web-123456789012.asia-southeast1.run.app",
        )

        # SUPABASE_DATABASE_URL mounts as DATABASE_URL for both services.
        for env_name in ("DATABASE_URL",):
            self.assertIn(env_name, worker_env)
            self.assertIn(env_name, web_env)
            self.assertEqual(_unwrap(worker_env[env_name].value_source.secret_key_ref.secret), "SUPABASE_DATABASE_URL")

    def test_backup_job_and_schedule(self):
        job = _find(self.registry, "gcp:cloudrunv2/Job", "korda-backup-job")
        container = job["template"].template.containers[0]
        self.assertEqual(container.args, ["manage.py", "backup_surreal"])
        env_names = {getattr(e, "name", None) for e in container.envs}
        self.assertIn("SURREAL_URL", env_names)
        self.assertNotIn("GEMINI_API_KEY", env_names)

        schedule = _find(self.registry, "gcp:cloudscheduler/Job", "korda-backup-schedule")
        self.assertEqual(schedule["schedule"], "0 3 * * *")
        self.assertIn("jobs/korda-backup-job:run", schedule["http_target"].uri)

    def test_maintenance_schedulers_target_worker_tasks(self):
        jobs = {
            logical: kwargs
            for path, logical, _args, kwargs in self.registry.resources
            if path == "gcp:cloudscheduler/Job"
        }
        self.assertEqual(set(jobs), {"korda-backup-schedule", "korda-reaper-schedule", "korda-cleanup-schedule"})
        reaper = jobs["korda-reaper-schedule"]
        self.assertTrue(reaper["http_target"].uri.endswith("/internal/tasks/reap_stale_tasks/"))
        cleanup = jobs["korda-cleanup-schedule"]
        self.assertTrue(cleanup["http_target"].uri.endswith("/internal/tasks/cleanup_expired_documents/"))
        for kwargs in (reaper, cleanup):
            target = kwargs["http_target"]
            self.assertEqual(target.oidc_token.audience, target.uri.split("/internal/")[0])
            self.assertEqual(kwargs["retry_config"].retry_count, 3)

    def test_eventarc_trigger_and_artifact_repo(self):
        trigger = _find(self.registry, "gcp:eventarc/Trigger", "korda-raw-upload-trigger")
        self.assertEqual(trigger["location"], "asia-southeast1")
        repo = _find(self.registry, "gcp:artifactregistry/Repository", "korda-artifact-registry")
        self.assertEqual(repo["repository_id"], "cloud-run-source-deploy")
        self.assertEqual(repo["format"], "DOCKER")
        self.assertEqual(len(repo["cleanup_policies"]), 3)
        legacy = _find(self.registry, "gcp:artifactregistry/Repository", "korda-repo")
        self.assertTrue(legacy["opts"].protect)

    def test_stack_outputs_exported(self):
        for key in ("web_url", "worker_url", "bucket_name", "backup_bucket_name", "queue_name"):
            self.assertIn(key, self.registry.outputs)


class MainEntrypointCustomDomainTests(TestCase):
    def setUp(self):
        self.registry = _Registry()
        self.module = _load_main(
            self.registry,
            env={"GCP_PROJECT_ID": "test-proj", "RELEASE_VERSION": "1.2.3", "IMAGE_TAG": "1.2.3"},
            config_values={
                "custom_domain": "korda.example.com",
                "extra_allowed_hosts": "alt.example.com",
                "extra_csrf_origins": "https://alt.example.com",
            },
        )

    def test_domain_mapping_and_extra_envs(self):
        mapping = _find(self.registry, "gcp:cloudrun/DomainMapping", "korda-custom-domain-mapping")
        self.assertEqual(mapping["name"], "korda.example.com")
        self.assertEqual(mapping["spec"].route_name.value, "korda-web")

        web_env = _env_map(_find(self.registry, "gcp:cloudrunv2/Service", "korda-web-service"))
        self.assertEqual(_env_value(web_env["APP_URL"]), "https://korda.example.com")
        self.assertEqual(_env_value(web_env["EXTRA_ALLOWED_HOSTS"]), "alt.example.com")
        self.assertEqual(_env_value(web_env["EXTRA_CSRF_ORIGINS"]), "https://alt.example.com")
        self.assertEqual(self.registry.outputs["custom_domain"], "korda.example.com")
