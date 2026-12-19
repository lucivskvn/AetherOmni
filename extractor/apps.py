# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.

from __future__ import annotations

import atexit
import logging
import os
import sys
import threading
from collections.abc import Callable

from django.apps import AppConfig

logger = logging.getLogger(__name__)


class ExtractorConfig(AppConfig):
    # The 'extractor' app name predates the broader KORDA scope
    # (deployment/auth/RAG/quiz) and is kept for migration/import stability.
    default_auto_field = "django.db.models.BigAutoField"
    name = "extractor"

    def ready(self) -> None:
        """
        Called once when Django starts.
        Schedules periodic background tasks that must run automatically:
          - reap_stale_tasks  : every 5 minutes, recovers EXTRACTING/REFINING/EMBEDDING
                                documents that are stuck due to worker restarts.
          - cleanup_expired_documents_task : every 60 minutes, purges expired docs.
        These are implemented as lightweight daemon threads so they add zero Cloud
        Tasks cost and run even if Cloud Tasks are not configured.
        """

        from django.conf import settings
        from django.contrib.auth.signals import user_logged_in

        from extractor.auth import attach_supabase_subject_after_login

        # The supabase subject must be written after login()'s session flush;
        # connecting unconditionally (not only in production) keeps offline
        # behavior identical since offline users carry no _supabase_subject.
        user_logged_in.connect(attach_supabase_subject_after_login, dispatch_uid="extractor.attach_supabase_subject")

        if not getattr(settings, "ENABLE_PERIODIC_MAINTENANCE", False):
            return

        # Only run in the main process (avoids double-scheduling in gunicorn's
        # prefork model and Django test runner).
        if os.environ.get("RUN_MAIN") == "true" or os.environ.get("GUNICORN_WORKER") or "test" in sys.argv:
            return

        # Gunicorn workers each import the app post-fork, so an env marker set
        # here cannot propagate to siblings. Hold an advisory lock for the
        # process lifetime instead: the first process wins, the rest skip.
        lock_fd = self._acquire_maintenance_lock()
        if lock_fd is None:
            return
        type(self)._maintenance_lock_fd = lock_fd

        self._start_periodic_reaper()
        self._start_periodic_cleanup()
        # Let the daemon loops exit promptly on interpreter shutdown instead of
        # dying mid-iteration; the Event also serves as the cancellable sleep.
        atexit.register(self._shutdown_event.set)

    _maintenance_lock_fd: int | None = None

    @classmethod
    def _acquire_maintenance_lock(cls) -> int | None:
        try:
            import fcntl
            import tempfile

            lock_path = os.path.join(tempfile.gettempdir(), "korda-periodic-maintenance.lock")
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                os.close(fd)
                return None
            return fd
        except ImportError, OSError:
            # Platforms without fcntl (or unwritable temp dirs) keep the
            # previous single-process behaviour rather than disabling maintenance.
            return -1

    # ──────────────────────────────────────────────────────────────────────────

    _shutdown_event = threading.Event()

    def _start_periodic_thread(
        self,
        *,
        name: str,
        initial_delay: float,
        interval: float,
        run_once: Callable[[], None],
        error_label: str,
        started_message: str,
    ) -> None:
        """Run ``run_once`` on a daemon thread after ``initial_delay``, then every ``interval``."""

        def _loop() -> None:
            if self._shutdown_event.wait(initial_delay):
                return
            while not self._shutdown_event.is_set():
                try:
                    run_once()
                except Exception as loop_err:
                    logger.exception("[AppReady] %s encountered error: %s", error_label, loop_err)
                if self._shutdown_event.wait(interval):
                    break

        t = threading.Thread(target=_loop, daemon=True, name=name)
        t.start()
        logger.info("[AppReady] %s", started_message)

    def _start_periodic_reaper(self) -> None:
        """Runs reap_stale_tasks every 5 minutes in a daemon thread."""

        def _reap() -> None:
            from extractor.tasks.tasks_maintenance import reap_stale_tasks

            reaped = reap_stale_tasks()
            if reaped:
                logger.info("[AppReady] Reaped %s stuck document task(s).", reaped)

        self._start_periodic_thread(
            name="stale-task-reaper",
            initial_delay=60,
            interval=300,
            run_once=_reap,
            error_label="reap_stale_tasks",
            started_message="Stale-task reaper thread started (interval: 5 min).",
        )

    def _start_periodic_cleanup(self) -> None:
        """Runs cleanup_expired_documents_task every 60 minutes in a daemon thread."""

        def _cleanup() -> None:
            from extractor.tasks.tasks_maintenance import cleanup_expired_documents_task

            cleanup_expired_documents_task()

        self._start_periodic_thread(
            name="doc-cleanup",
            initial_delay=120,
            interval=3600,
            run_once=_cleanup,
            error_label="cleanup_expired_documents_task",
            started_message="Document cleanup thread started (interval: 60 min).",
        )

        def _embed_backfill() -> None:
            from extractor.tasks.tasks_maintenance import backfill_pending_anchor_embeddings

            backfill_pending_anchor_embeddings()

        self._start_periodic_thread(
            name="anchor-embed-backfill",
            initial_delay=180,
            interval=3600,
            run_once=_embed_backfill,
            error_label="backfill_pending_anchor_embeddings",
            started_message="Anchor embedding backfill thread started (interval: 60 min).",
        )

        def _chunk_embed_backfill() -> None:
            from extractor.tasks.tasks_maintenance import backfill_null_chunk_embeddings

            backfill_null_chunk_embeddings()

        self._start_periodic_thread(
            name="chunk-embed-backfill",
            initial_delay=240,
            interval=3600,
            run_once=_chunk_embed_backfill,
            error_label="backfill_null_chunk_embeddings",
            started_message="Chunk embedding backfill thread started (interval: 60 min).",
        )
