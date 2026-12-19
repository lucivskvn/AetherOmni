"""Constructor tests for infra/pulumi/components.py without a pulumi runtime.

Resource constructors record their arguments; assertions verify bucket
contracts, worker sizing/IAM, and Eventarc trigger wiring.
"""

from unittest import TestCase

from extractor.tests.scripts._pulumi_stubs import (
    _find,
    _find_all,
    _lifecycle_rules,
    _load_components,
    _Registry,
)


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
        # The bucket-wide noncurrent-expiry rule carries no matches_prefixes —
        # the stub materializes only passed kwargs, so access must be tolerant.
        prefixes = {
            tuple(getattr(r.condition, "matches_prefixes", None) or []): r.condition.age
            for r in delete_rules
            if getattr(r.condition, "age", None) is not None
        }
        self.assertEqual(prefixes[("staging/",)], 7)
        self.assertEqual(prefixes[("backups/",)], 90)
        noncurrent = [r for r in delete_rules if getattr(r.condition, "days_since_noncurrent_time", None)]
        self.assertEqual(len(noncurrent), 1)
        self.assertEqual(noncurrent[0].condition.days_since_noncurrent_time, 1)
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
            tuple(getattr(r.condition, "matches_prefixes", None) or [])
            for r in _lifecycle_rules(kwargs)
            if r.action.type == "Delete"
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
        self.assertIs(child_opts.aliases[0].parent, self.registry.pulumi.ROOT_STACK_RESOURCE)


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
        self.assertEqual(container.ports.container_port, 8080)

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

    def test_trigger_filters_type_and_bucket_and_targets_worker(self):
        # Direct Cloud Storage events only support type+bucket filtering: the
        # provider metadata (gcloud eventarc providers describe storage.googleapis.com)
        # lists no subject attribute and no pathPattern support, so a
        # match-path-pattern criteria is silently dropped server-side. Prefix
        # scoping is enforced by the receiver's raw/{scope}/{owner}/{slug}/ validation.
        self._make_trigger()
        kwargs = _find(self.registry, "gcp:eventarc/Trigger", "raw-trigger")
        self.assertEqual(kwargs["name"], "korda-raw-upload-trigger")
        self.assertEqual(kwargs["location"], "asia-southeast1")
        self.assertEqual(kwargs["project"], "proj")

        criteria = {(c.attribute, getattr(c, "operator", None)): c.value for c in kwargs["matching_criterias"]}
        self.assertEqual(criteria[("type", None)], "google.cloud.storage.object.v1.finalized")
        self.assertEqual(criteria[("bucket", None)], "proj-media-korda")
        self.assertNotIn(("subject", "match-path-pattern"), criteria)
        self.assertEqual(len(criteria), 2)

        destination = kwargs["destination"].cloud_run_service
        self.assertEqual(destination.service, "korda-worker")
        self.assertEqual(destination.path, "/internal/events/gcs-raw/")
        self.assertEqual(destination.region, "asia-southeast1")

    def test_custom_destination_path(self):
        self._make_trigger(destination_path="/internal/custom/")
        kwargs = _find(self.registry, "gcp:eventarc/Trigger", "raw-trigger")
        self.assertEqual(kwargs["destination"].cloud_run_service.path, "/internal/custom/")
