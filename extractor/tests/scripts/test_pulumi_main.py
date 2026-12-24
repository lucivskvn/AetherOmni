"""Wiring and validation tests for infra/pulumi/__main__.py without a pulumi runtime.

``__main__`` fails closed on missing/inconsistent release config and wires
buckets, queues, service accounts, IAM, jobs, schedulers, and stack outputs.
"""

from unittest import TestCase

from extractor.tests.scripts._pulumi_stubs import (
    _env_map,
    _env_value,
    _find,
    _find_all,
    _load_main,
    _Registry,
    _unwrap,
)


class MainEntrypointValidationTests(TestCase):
    """__main__.py fails closed on missing or inconsistent release config."""

    def _env(self, **overrides):
        env = {
            "GCP_PROJECT_ID": "test-proj",
            "RELEASE_VERSION": "1.2.3",
            "IMAGE_TAG": "1.2.3",
            "GCP_QUEUE_LOCATION": "asia-southeast2",
        }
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

    def test_missing_queue_region_fails_closed(self):
        # Round-10: the queue region must never silently derive from the
        # provider region — Cloud Build deploys an independent _QUEUE_REGION
        # default, so an unpinned stack strands every dispatched task.
        registry = _Registry()
        with self.assertRaises(ValueError):
            _load_main(registry, env=self._env(GCP_QUEUE_LOCATION=""))

    def test_queue_region_config_pin_satisfies_the_gate(self):
        registry = _Registry()
        env = self._env(GCP_QUEUE_LOCATION="")
        module = _load_main(registry, env=env, config_values={"queue_region": "asia-southeast2"})
        self.assertEqual(module.queue_region, "asia-southeast2")


class MainEntrypointWiringTests(TestCase):
    def setUp(self):
        self.registry = _Registry()
        self.module = _load_main(
            self.registry,
            env={
                "GCP_PROJECT_ID": "test-proj",
                "RELEASE_VERSION": "1.2.3",
                "IMAGE_TAG": "1.2.3",
                "GCP_QUEUE_LOCATION": "asia-southeast2",
            },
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
        self.assertEqual(queue["location"], "asia-southeast2")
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
        self.assertEqual(len(secret_members), 11)
        self.assertTrue(all(m["role"] == "roles/secretmanager.secretAccessor" for m in secret_members))
        # SUPABASE_SERVICE_ROLE_KEY must never be mounted or IAM-bound: zero
        # runtime consumers exist, so the privileged key was pure attack
        # surface (round-9 infra audit). A regression re-adding it to
        # secret_keys re-creates both the binding and the mount.
        self.assertNotIn("SUPABASE_SERVICE_ROLE_KEY", repr(secret_members))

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
        self.assertEqual(_env_value(worker_env["GCP_QUEUE_LOCATION"]), "asia-southeast2")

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
        # Backups never invoke the LLM, and the train advances the job image —
        # not its env — so model pins baked into the job fossilize at the last
        # reconcile (observed live: gemini-2.5 pins surviving the 3.x fleet
        # migration). The unpinned job inherits correct defaults from the
        # train-advanced image.
        for model_pin in ("GEMINI_MODEL", "GEMINI_MODEL_BATCH", "GEMINI_MODEL_LITE", "GEMINI_MODEL_PRO"):
            self.assertNotIn(model_pin, env_names)

        schedule = _find(self.registry, "gcp:cloudscheduler/Job", "korda-backup-schedule")
        self.assertEqual(schedule["schedule"], "0 3 * * *")
        self.assertIn("jobs/korda-backup-job:run", schedule["http_target"].uri)
        # Bounded retries must stay declared: a transient 403/503 without them
        # silently costs an entire day of backups. The live scheduler drifted
        # to no-retryConfig because reconciliation is manual — this pin keeps
        # the code side honest.
        self.assertIsNotNone(schedule["retry_config"])
        self.assertGreaterEqual(schedule["retry_config"].retry_count, 1)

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
        # Retention invariant: the KEEP policy protects recent versions and no
        # DELETE policy may target tagged images — a delete-any rule combined
        # with tag_state ANY can age out the live deployed digest during a
        # deployment pause, breaking scale-up and self-healing pulls.
        policies = repo["cleanup_policies"]
        self.assertEqual(len(policies), 2)
        delete_policies = [p for p in policies if p.action == "DELETE"]
        for p in delete_policies:
            self.assertEqual(p.condition.tag_state, "UNTAGGED")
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
            env={
                "GCP_PROJECT_ID": "test-proj",
                "RELEASE_VERSION": "1.2.3",
                "IMAGE_TAG": "1.2.3",
                "GCP_QUEUE_LOCATION": "asia-southeast2",
            },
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
