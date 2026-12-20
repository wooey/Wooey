# TODO: Test for viewing a user's job as an anonymous user (fail case)

import json
import mock

from django.test import TestCase, RequestFactory
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser, Group
from django.contrib.contenttypes.models import ContentType
from django.core.cache import caches
from django.core.exceptions import PermissionDenied
from django.http import Http404
from django.urls import reverse

from . import (
    config,
    factories,
    mixins,
    utils as test_utils,
)
from ..backend import utils
from ..views import wooey_celery
from .. import views as wooey_views
from .. import models
from .. import settings

User = get_user_model()


def load_JSON_dict(d):
    return json.loads(d.decode("utf-8"))


class CeleryViews(mixins.ScriptFactoryMixin, mixins.FileCleanupMixin, TestCase):
    def setUp(self):
        super(CeleryViews, self).setUp()
        self.factory = RequestFactory()
        self.user = factories.UserFactory()
        # the test server doesn't have celery running
        settings.WOOEY_CELERY = False

    def test_celery_results(self):
        request = self.factory.get(reverse("wooey:all_queues_json"))
        request.user = self.user
        response = wooey_celery.all_queues_json(request)
        d = response.content.decode("utf-8")
        self.assertEqual(
            {
                "items": {"global": [], "results": [], "user": []},
                "totals": {"global": 0, "results": 0, "user": 0},
            },
            json.loads(d),
        )

        job = factories.generate_job(self.translate_script)
        job.save()
        response = wooey_celery.all_queues_json(request)
        d = json.loads(response.content.decode("utf-8"))
        self.assertEqual(1, d["totals"]["global"])

        job.status = models.WooeyJob.QUEUED
        job.save()
        response = wooey_celery.all_queues_json(request)
        d = json.loads(response.content.decode("utf-8"))
        self.assertEqual(1, d["totals"]["global"])

        job.status = models.WooeyJob.RETRY
        job.save()
        response = wooey_celery.all_queues_json(request)
        d = json.loads(response.content.decode("utf-8"))
        self.assertEqual(1, d["totals"]["global"])
        self.assertIn("glyphicon-repeat", d["items"]["global"][0]["status"])
        self.assertNotIn("glyphicon-hourglass", d["items"]["global"][0]["status"])

        job.user = self.user
        job.status = models.WooeyJob.RUNNING
        job.save()
        response = wooey_celery.all_queues_json(request)
        d = json.loads(response.content.decode("utf-8"))
        # we now are logged in, make sure the job appears under the user jobs
        self.assertEqual(1, d["totals"]["user"])

        user = AnonymousUser()
        request.user = user
        response = wooey_celery.all_queues_json(request)
        d = json.loads(response.content.decode("utf-8"))
        # test empty response since anonymous users should not see users jobs
        self.assertEqual(d["items"]["results"], [])
        self.assertEqual(d["items"]["user"], [])

    def test_celery_commands(self):
        job = factories.generate_job(self.translate_script)
        job.user = self.user
        job.save()
        celery_command = {"celery-command": ["delete"], "job-id": [job.pk]}
        # test that we cannot modify a users script
        request = self.factory.post(
            reverse("wooey:celery_task_command"), celery_command
        )
        anon = AnonymousUser()
        request.user = anon
        response = wooey_celery.celery_task_command(request)
        d = response.content.decode("utf-8")
        self.assertFalse(json.loads(d).get("valid"))

        # test a nonsense command
        celery_command.update({"celery-command": ["thisshouldfail"]})
        response = wooey_celery.celery_task_command(request)
        d = response.content.decode("utf-8")
        self.assertFalse(json.loads(d).get("valid"))

        # test that the user can interact with it
        # the stop command will break, so currently untested here until I figure it out
        for i in ["resubmit", "rerun", "delete"]:
            celery_command.update({"celery-command": [i]})
            request = self.factory.post(
                reverse("wooey:celery_task_command"),
                celery_command,
            )
            request.user = self.user
            response = wooey_celery.celery_task_command(request)
            d = response.content.decode("utf-8")
            self.assertTrue(json.loads(d).get("valid"))

    def test_deactivated_script_cannot_be_resubmitted_or_rerun(self):
        script_version = self.translate_script
        job = factories.generate_job(script_version)
        job.user = self.user
        job.save()
        script_version.script.is_active = False
        script_version.script.save(update_fields=["is_active"])

        for command in ("resubmit", "rerun"):
            with self.subTest(command=command):
                request = self.factory.post(
                    reverse("wooey:celery_task_command"),
                    {"celery-command": command, "job-id": job.pk},
                )
                request.user = self.user
                response = wooey_celery.celery_task_command(request)

                self.assertFalse(load_JSON_dict(response.content)["valid"])
        self.assertEqual(models.WooeyJob.objects.count(), 1)

    def test_owner_can_stop_and_delete_jobs_after_script_deactivation(self):
        script_version = self.translate_script
        running_job = factories.generate_job(script_version)
        running_job.user = self.user
        running_job.status = models.WooeyJob.RUNNING
        running_job.celery_id = "running-task-id"
        running_job.save()
        completed_job = factories.generate_job(script_version)
        completed_job.user = self.user
        completed_job.status = models.WooeyJob.COMPLETED
        completed_job.save()

        script_version.script.is_active = False
        script_version.script.save(update_fields=["is_active"])

        with mock.patch.object(wooey_celery.celery_app.control, "revoke"):
            stop_response = self._stop_command(running_job)
        delete_request = self.factory.post(
            reverse("wooey:celery_task_command"),
            {"celery-command": "delete", "job-id": completed_job.pk},
        )
        delete_request.user = self.user
        delete_response = wooey_celery.celery_task_command(delete_request)

        self.assertTrue(load_JSON_dict(stop_response.content)["valid"])
        self.assertTrue(load_JSON_dict(delete_response.content)["valid"])
        running_job.refresh_from_db()
        completed_job.refresh_from_db()
        self.assertEqual(running_job.status, models.WooeyJob.REVOKED)
        self.assertEqual(completed_job.status, models.WooeyJob.DELETED)

    def test_anonymous_cannot_resubmit_or_rerun_job_after_script_deactivation(self):
        script_version = self.translate_script
        script_version.script.is_active = False
        script_version.script.save(update_fields=["is_active"])

        for command in ("resubmit", "rerun"):
            with self.subTest(command=command):
                job = factories.generate_job(script_version)
                job.save()
                initial_count = models.WooeyJob.objects.count()
                initial_status = job.status
                request = self.factory.post(
                    reverse("wooey:celery_task_command"),
                    {"celery-command": command, "job-id": job.pk},
                )
                request.user = AnonymousUser()

                response = wooey_celery.celery_task_command(request)

                valid = load_JSON_dict(response.content)["valid"]
                self.assertEqual(models.WooeyJob.objects.count(), initial_count)
                job.refresh_from_db()
                self.assertEqual(job.status, initial_status)
                self.assertFalse(valid)

    def _stop_command(self, job):
        request = self.factory.post(
            reverse("wooey:celery_task_command"),
            {"celery-command": "stop", "job-id": job.pk},
        )
        request.user = self.user
        return wooey_celery.celery_task_command(request)

    def _stop_after_concurrent_update(self, job, **update_fields):
        original_get = models.WooeyJob.objects.get
        injected = []

        def return_stale_snapshot_then_update(*args, **kwargs):
            stale_job = original_get(*args, **kwargs)
            if stale_job.pk == job.pk and not injected:
                models.WooeyJob.objects.filter(pk=job.pk).update(**update_fields)
                injected.append(True)
            return stale_job

        with mock.patch.object(
            models.WooeyJob.objects,
            "get",
            side_effect=return_stale_snapshot_then_update,
        ):
            response = self._stop_command(job)

        self.assertTrue(injected, "concurrent state change was not injected")
        return response

    def test_stop_persists_empty_realtime_channels(self):
        original_realtime_cache = settings.WOOEY_REALTIME_CACHE
        self.addCleanup(
            setattr, settings, "WOOEY_REALTIME_CACHE", original_realtime_cache
        )
        settings.WOOEY_REALTIME_CACHE = "default"
        cache = caches["default"]
        cache.clear()
        self.addCleanup(cache.clear)

        job = factories.generate_job(self.translate_script)
        job.user = self.user
        job.status = models.WooeyJob.RUNNING
        job.celery_id = "empty-output-task"
        job.stdout = "old stdout"
        job.stderr = "old stderr"
        job.save()
        cache.set(
            job.get_realtime_key(),
            json.dumps({"stdout": "", "stderr": ""}),
        )

        with self.mock_stop_revoke() as revoke_mock:
            response = self._stop_command(job)

        self.assertTrue(load_JSON_dict(response.content)["valid"])
        revoke_mock.assert_called_once_with(
            "empty-output-task", signal="SIGKILL", terminate=True
        )
        job.refresh_from_db()
        self.assertEqual(job.status, models.WooeyJob.REVOKED)
        self.assertEqual(job.stdout, "")
        self.assertEqual(job.stderr, "")

    def test_stop_uses_database_logs_when_cache_is_disabled_or_missing(self):
        original_realtime_cache = settings.WOOEY_REALTIME_CACHE
        self.addCleanup(
            setattr, settings, "WOOEY_REALTIME_CACHE", original_realtime_cache
        )
        cache = caches["default"]
        cache.clear()
        self.addCleanup(cache.clear)

        for cache_setting in (None, "default"):
            with self.subTest(cache_setting=cache_setting):
                settings.WOOEY_REALTIME_CACHE = cache_setting
                cache.clear()
                job = factories.generate_job(self.translate_script)
                job.user = self.user
                job.status = models.WooeyJob.RUNNING
                job.celery_id = "database-output-task"
                job.stdout = "stale stdout"
                job.stderr = "stale stderr"
                job.save()

                with self.mock_stop_revoke() as revoke_mock:
                    response = self._stop_after_concurrent_update(
                        job,
                        stdout="latest database stdout",
                        stderr="",
                    )

                self.assertTrue(load_JSON_dict(response.content)["valid"])
                revoke_mock.assert_called_once_with(
                    "database-output-task", signal="SIGKILL", terminate=True
                )
                job.refresh_from_db()
                self.assertEqual(job.status, models.WooeyJob.REVOKED)
                self.assertEqual(job.stdout, "latest database stdout")
                self.assertEqual(job.stderr, "")

    def test_stale_stop_revokes_old_attempt_without_clobbering_rerun(self):
        original_realtime_cache = settings.WOOEY_REALTIME_CACHE
        self.addCleanup(
            setattr, settings, "WOOEY_REALTIME_CACHE", original_realtime_cache
        )
        settings.WOOEY_REALTIME_CACHE = "default"
        cache = caches["default"]
        cache.clear()
        self.addCleanup(cache.clear)

        job = factories.generate_job(self.translate_script)
        job.user = self.user
        job.status = models.WooeyJob.RUNNING
        job.celery_id = "old-task-id"
        job.stdout = "old persisted output"
        job.stderr = "old persisted error"
        job.save()
        cache.set(
            job.get_realtime_key(),
            json.dumps({"stdout": "old cached output", "stderr": "old cached error"}),
        )

        with self.mock_stop_revoke() as revoke_mock:
            response = self._stop_after_concurrent_update(
                job,
                status=models.WooeyJob.QUEUED,
                celery_id="new-task-id",
                stdout="new persisted output",
                stderr="new persisted error",
            )

        self.assertTrue(load_JSON_dict(response.content)["valid"])
        revoke_mock.assert_called_once_with(
            "old-task-id", signal="SIGKILL", terminate=True
        )
        job.refresh_from_db()
        self.assertEqual(job.status, models.WooeyJob.QUEUED)
        self.assertEqual(job.celery_id, "new-task-id")
        self.assertEqual(job.stdout, "new persisted output")
        self.assertEqual(job.stderr, "new persisted error")
        self.assertEqual(job.get_stdout(), "new persisted output")
        self.assertEqual(job.get_stderr(), "new persisted error")

    def test_completed_job_stop_revokes_old_attempt_without_overwriting_job(self):
        job = factories.generate_job(self.translate_script)
        job.user = self.user
        job.status = models.WooeyJob.RUNNING
        job.celery_id = "completed-task-id"
        job.stdout = "old output"
        job.stderr = "old error"
        job.save()

        with self.mock_stop_revoke() as revoke_mock:
            response = self._stop_after_concurrent_update(
                job,
                status=models.WooeyJob.COMPLETED,
                stdout="final output",
                stderr="final error",
            )

        self.assertTrue(load_JSON_dict(response.content)["valid"])
        revoke_mock.assert_called_once_with(
            "completed-task-id", signal="SIGKILL", terminate=True
        )
        job.refresh_from_db()
        self.assertEqual(job.status, models.WooeyJob.COMPLETED)
        self.assertEqual(job.stdout, "final output")
        self.assertEqual(job.stderr, "final error")

    def test_stop_revokes_terminal_attempt_without_changing_job(self):
        original_realtime_cache = settings.WOOEY_REALTIME_CACHE
        self.addCleanup(
            setattr, settings, "WOOEY_REALTIME_CACHE", original_realtime_cache
        )
        settings.WOOEY_REALTIME_CACHE = "default"
        cache = caches["default"]
        cache.clear()
        self.addCleanup(cache.clear)

        terminal_states = (
            models.WooeyJob.COMPLETED,
            models.WooeyJob.FAILED,
            models.WooeyJob.REVOKED,
            models.WooeyJob.DELETED,
            models.WooeyJob.ERROR,
        )
        for status in terminal_states:
            with self.subTest(status=status):
                job = factories.generate_job(self.translate_script)
                job.user = self.user
                job.status = status
                task_id = "terminal-{}".format(status)
                job.celery_id = task_id
                job.stdout = "persisted stdout"
                job.stderr = "persisted stderr"
                job.save()
                original_modified_date = job.modified_date
                cache.set(
                    job.get_realtime_key(),
                    json.dumps({"stdout": "cached stdout", "stderr": "cached stderr"}),
                )

                with self.mock_stop_revoke() as revoke_mock:
                    response = self._stop_command(job)

                self.assertTrue(load_JSON_dict(response.content)["valid"])
                revoke_mock.assert_called_once_with(
                    task_id, signal="SIGKILL", terminate=True
                )
                job.refresh_from_db()
                self.assertEqual(job.status, status)
                self.assertEqual(job.celery_id, task_id)
                self.assertEqual(job.stdout, "persisted stdout")
                self.assertEqual(job.stderr, "persisted stderr")
                self.assertEqual(job.modified_date, original_modified_date)

    def test_stop_without_task_id_does_not_revoke_or_mutate_job(self):
        job = factories.generate_job(self.translate_script)
        job.user = self.user
        job.status = models.WooeyJob.RUNNING
        job.celery_id = ""
        job.stdout = "persisted stdout"
        job.stderr = "persisted stderr"
        job.save()
        original_modified_date = job.modified_date

        with self.mock_stop_revoke() as revoke_mock:
            response = self._stop_command(job)

        self.assertTrue(load_JSON_dict(response.content)["valid"])
        revoke_mock.assert_not_called()
        job.refresh_from_db()
        self.assertEqual(job.status, models.WooeyJob.RUNNING)
        self.assertEqual(job.celery_id, "")
        self.assertEqual(job.stdout, "persisted stdout")
        self.assertEqual(job.stderr, "persisted stderr")
        self.assertEqual(job.modified_date, original_modified_date)

    def test_revoke_error_rolls_back_stop_and_preserves_cached_logs(self):
        original_realtime_cache = settings.WOOEY_REALTIME_CACHE
        self.addCleanup(
            setattr, settings, "WOOEY_REALTIME_CACHE", original_realtime_cache
        )
        settings.WOOEY_REALTIME_CACHE = "default"
        cache = caches["default"]
        cache.clear()
        self.addCleanup(cache.clear)

        job = factories.generate_job(self.translate_script)
        job.user = self.user
        job.status = models.WooeyJob.RUNNING
        job.celery_id = "revoke-error-task"
        job.stdout = "persisted stdout"
        job.stderr = "persisted stderr"
        job.save()
        cached_output = json.dumps(
            {"stdout": "cached stdout", "stderr": "cached stderr"}
        )
        cache.set(job.get_realtime_key(), cached_output)

        with mock.patch(
            "wooey.views.wooey_celery.celery_app.control.revoke",
            side_effect=RuntimeError("broker unavailable"),
        ):
            with self.assertRaisesRegex(RuntimeError, "broker unavailable"):
                self._stop_command(job)

        job.refresh_from_db()
        self.assertEqual(job.status, models.WooeyJob.RUNNING)
        self.assertEqual(job.stdout, "persisted stdout")
        self.assertEqual(job.stderr, "persisted stderr")
        self.assertEqual(cache.get(job.get_realtime_key()), cached_output)

    def mock_stop_revoke(self):
        return mock.patch("wooey.views.wooey_celery.celery_app.control.revoke")

    def test_celery_task_view(self):
        job = factories.generate_job(self.translate_script)
        job.user = self.user
        job.save()

        # test that an anonymous user cannot view a user's job
        view = wooey_celery.JobView.as_view()
        request = self.factory.get(
            reverse("wooey:celery_results", kwargs={"job_id": job.pk})
        )
        request.user = AnonymousUser()
        response = view(request, job_id=job.pk)
        response.render()
        self.assertIn("job_error", response.context_data)
        self.assertNotIn("job_info", response.context_data)

        # test the user can view the job
        request.user = self.user
        response = view(request, job_id=job.pk)
        response.render()
        self.assertNotIn("job_error", response.context_data)
        self.assertIn("job_info", response.context_data)

    def test_celery_nonexistent_task(self):
        # test request for non-existent job, should raise 404
        view = wooey_celery.JobView.as_view()
        request = self.factory.get(
            reverse("wooey:celery_results", kwargs={"job_id": "-1"})
        )
        with self.assertRaises(Http404):
            response = view(request, job_id=-1)
            response.render()

    def test_retry_jobs_render_as_active_in_job_list(self):
        job = factories.generate_job(self.translate_script)
        job.status = models.WooeyJob.RETRY
        job.save()

        response = self.client.get(reverse("wooey:global_queue"))
        content = response.content.decode("utf-8")

        self.assertIn("Retrying", content, "RETRY job should display as Retrying")
        self.assertIn(
            "glyphicon-repeat",
            content,
            "RETRY job should display the repeat-arrow icon",
        )
        self.assertNotIn(
            "glyphicon-question-sign",
            content,
            "RETRY job should not use the unknown-state icon",
        )

    def test_retry_job_detail_shows_status_and_stop_action(self):
        job = factories.generate_job(self.translate_script)
        job.status = models.WooeyJob.RETRY
        job.save()

        response = self.client.get(
            reverse("wooey:celery_results", kwargs={"job_id": job.pk})
        )
        content = response.content.decode("utf-8")

        self.assertGreaterEqual(content.count("status-retry-toggle"), 2)
        self.assertRegex(
            content,
            r'class="[^"]*status-retry-toggle[^"]*" '
            r'name="celery-command" value="stop"',
        )
        self.assertRegex(
            content,
            r'<span class="status-retry-toggle[^>]*>\s*'
            r'<span class="glyphicon glyphicon-repeat"[^>]*></span>\s*Retrying',
        )


class WooeyViews(mixins.ScriptFactoryMixin, mixins.FileCleanupMixin, TestCase):
    def setUp(self):
        super(WooeyViews, self).setUp()
        self.factory = RequestFactory()
        self.script_view_func = wooey_views.WooeyScriptView.as_view()
        self.json_view_func = wooey_views.WooeyScriptJSON.as_view()
        self.user = factories.UserFactory()
        # the test server doesn't have celery running
        settings.WOOEY_CELERY = False

    def test_multiple_choice_clone(self):
        from ..backend import utils

        script_version = self.choice_script
        script = script_version.script
        choices = ["2", "1", "3"]
        choice_param = "two_choices"
        job = utils.create_wooey_job(
            script_version_pk=script_version.pk,
            data={
                "job_name": "abc",
                choice_param: choices,
                "wooey_type": script_version.pk,
            },
        )
        request = self.factory.post(
            reverse(
                "wooey:wooey_script_clone",
                kwargs={"slug": job.script_version.script.slug, "job_id": job.pk},
            ),
            data={
                "wooey_type": script_version.pk,
            },
        )
        request.user = AnonymousUser()
        response = self.json_view_func(request, pk=script.pk, job_id=job.pk)
        self.assertEqual(response.status_code, 200)

    def test_clone_job_into_specific_version(self):
        # Test we can clone a job into a previous script's version

        # Create a job using version2
        job = factories.generate_job(self.version2_script)

        # Get a job using version 1
        job_kwargs = {
            "slug": self.version1_script.script.slug,
            "script_version": self.version1_script.script_version,
            "script_iteration": self.version1_script.script_iteration,
            "job_id": job.pk,
        }
        request = self.factory.get(
            reverse("wooey:wooey_script", kwargs=job_kwargs),
        )
        request.user = AnonymousUser()
        response = self.script_view_func(
            request, pk=self.version1_script.script.pk, **job_kwargs
        )
        self.assertEqual(response.status_code, 200)

        # Test that version1 was returned
        context = response.resolve_context(response.context_data)
        self.assertEqual(
            context["form"]["wooey_form"]["wooey_type"].value(), self.version1_script.pk
        )

    def test_multiple_choice(self):
        script_version = self.choice_script
        script = script_version.script
        two_choices_slug = test_utils.get_subparser_form_slug(
            script_version, "two_choices"
        )
        url = reverse("wooey:wooey_script", kwargs={"slug": script.slug})
        data = {
            "job_name": "abc",
            "wooey_type": script_version.pk,
            "wooey_parser": script_version.scriptparser_set.first().pk,
            two_choices_slug: ["2", "1", "3"],
        }
        filecount = 0
        for i, v in config.SCRIPT_DATA["choices"]["files"].items():
            slug = test_utils.get_subparser_form_slug(script_version, i)
            data[slug] = v
            filecount += len(v)
        request = self.factory.post(url, data=data)
        request.user = self.user
        response = self.json_view_func(request, slug=script.slug)
        d = load_JSON_dict(response.content)
        self.assertTrue(d["valid"], d)
        self.assertEqual(
            sum([len(request.FILES.getlist(i)) for i in request.FILES.keys()]),
            filecount,
        )

        # test submitting this in the 'currently' field
        job = models.WooeyJob.objects.latest("created_date")
        files = [
            i.value.name
            for i in job.get_parameters()
            if i.parameter.slug == "multiple_file_choices"
        ]

        data["multiple_file_choices"] = files
        request = self.factory.post(url, data=data)
        request.user = self.user
        response = self.json_view_func(request, slug=script.slug)
        self.assertEqual(response.status_code, 200)
        d = load_JSON_dict(response.content)
        self.assertTrue(d["valid"], d)

        # check the files are actually with the new model
        job = models.WooeyJob.objects.latest("created_date")
        new_files = [
            i.value.url
            for i in job.get_parameters()
            if i.parameter.slug == "multiple_file_choices"
        ]
        self.assertEqual(len(new_files), len(files))

    def test_deactivated_script_is_rejected_anonymously_via_browser(self):
        script_version = self.without_args
        script_version.script.is_active = False
        script_version.script.save(update_fields=["is_active"])
        url = reverse(
            "wooey:wooey_script", kwargs={"slug": script_version.script.slug}
        )
        data = {
            "job_name": "deactivated script",
            "wooey_type": script_version.pk,
            "wooey_parser": script_version.scriptparser_set.first().pk,
        }

        with mock.patch.object(settings, "WOOEY_ALLOW_ANONYMOUS", True):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(url, data=data)

        submission = response.json()
        self.assertFalse(submission["valid"], submission)
        self.assertEqual(models.WooeyJob.objects.count(), 0)

    def test_deactivated_version_is_rejected_via_browser(self):
        script_version = self.without_args
        script_version.is_active = False
        script_version.save(update_fields=["is_active"])
        self.assertTrue(script_version.script.is_active)
        url = reverse(
            "wooey:wooey_script", kwargs={"slug": script_version.script.slug}
        )
        data = {
            "job_name": "deactivated script version",
            "wooey_type": script_version.pk,
            "wooey_parser": script_version.scriptparser_set.first().pk,
        }

        self.client.force_login(self.user)
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(url, data=data)

        submission = response.json()
        self.assertFalse(submission["valid"], submission)
        self.assertEqual(models.WooeyJob.objects.count(), 0)

    def test_html_submission_rejects_inactive_script_group_member(self):
        script_version = self.without_args
        script_group = script_version.script.script_group
        script_group.is_active = False
        script_group.save()
        access_group = Group.objects.create(name="inactive script group members")
        script_group.user_groups.add(access_group)
        self.user.groups.add(access_group)
        url = reverse(
            "wooey:wooey_script",
            kwargs={"slug": script_version.script.slug},
        )
        data = {
            "job_name": "inactive script group",
            "wooey_type": script_version.pk,
            "wooey_parser": script_version.scriptparser_set.first().pk,
        }

        self.client.force_login(self.user)
        response = self.client.post(url, data=data)

        submission = response.json()
        self.assertFalse(submission["valid"], submission)
        self.assertEqual(models.WooeyJob.objects.count(), 0)

    def test_html_submission_rejects_version_from_a_different_script_slug(self):
        page_script = self.without_args.script
        submitted_version = self.command_order_script
        self.assertNotEqual(page_script.slug, submitted_version.script.slug)
        url = reverse("wooey:wooey_script", kwargs={"slug": page_script.slug})
        data = {
            "job_name": "version from another script",
            "wooey_type": submitted_version.pk,
            "wooey_parser": submitted_version.scriptparser_set.first().pk,
            test_utils.get_subparser_form_slug(submitted_version, "link"):
                "https://example.test",
            test_utils.get_subparser_form_slug(submitted_version, "name"):
                "foreign-script",
        }

        self.client.force_login(self.user)
        response = self.client.post(url, data=data)

        submission = response.json()
        self.assertFalse(submission["valid"], submission)
        self.assertIn("errors", submission)
        self.assertEqual(models.WooeyJob.objects.count(), 0)

    def test_form_groups(self):
        # Make sure forms groups work to validate
        script_version = self.without_args
        script_group = Group.objects.create(name="script viewers")
        parent_group = Group.objects.create(name="parent script group viewers")
        script_version.script.user_groups.add(script_group)
        script_version.script.script_group.user_groups.add(parent_group)
        forms = utils.get_form_groups(script_version=self.without_args)
        data = {}
        data.update(config.SCRIPT_DATA["without_args"].get("data"))
        wooey_form = forms["wooey_form"]
        data.update(wooey_form.initial)
        subparser = list(forms["parsers"].keys())[0][0]
        data["wooey_parser"] = subparser

        url = reverse("wooey:wooey_script", kwargs={"slug": script_version.script.slug})
        request = self.factory.post(url, data=data)
        user = factories.UserFactory()
        user.groups.add(script_group)
        request.user = user
        response = self.json_view_func(request, slug=script_version.script.slug)
        d = load_JSON_dict(response.content)
        self.assertTrue(d["valid"], d)

    def test_root_script_view_requires_explicit_version_without_active_default(self):
        script = self.version2_script.script
        models.ScriptVersion.objects.filter(script=script).update(default_version=False)

        url = reverse("wooey:wooey_script", kwargs={"slug": script.slug})
        request = self.factory.get(url)
        request.user = AnonymousUser()

        with self.assertRaises(Http404):
            self.script_view_func(request, pk=script.pk)

    def test_explicit_script_version_still_loads_without_active_default(self):
        script_version = self.version1_script
        models.ScriptVersion.objects.filter(script=script_version.script).update(
            default_version=False
        )

        url = reverse(
            "wooey:wooey_script",
            kwargs={
                "slug": script_version.script.slug,
                "script_version": script_version.script_version,
                "script_iteration": script_version.script_iteration,
            },
        )
        request = self.factory.get(url)
        request.user = AnonymousUser()

        response = self.script_view_func(
            request,
            pk=script_version.script.pk,
            slug=script_version.script.slug,
            script_version=script_version.script_version,
            script_iteration=script_version.script_iteration,
        )
        self.assertEqual(response.status_code, 200)

    def test_group_restricted_script_is_only_viewable_by_group_members(self):
        script = self.translate_script.script
        group = Group.objects.create(name="script viewers")
        script.user_groups.add(group)
        url = reverse("wooey:wooey_script", kwargs={"slug": script.slug})

        request = self.factory.get(url)
        request.user = self.user
        with self.assertRaises(Http404):
            self.script_view_func(request, slug=script.slug)

        self.user.groups.add(group)
        request = self.factory.get(url)
        request.user = self.user
        response = self.script_view_func(request, slug=script.slug)
        self.assertEqual(response.status_code, 200)

        script_group_members = Group.objects.create(name="script group viewers")
        script.script_group.user_groups.add(script_group_members)
        response = self.script_view_func(request, slug=script.slug)
        self.assertEqual(response.status_code, 200)

    def test_url_parameters_positional(self):
        script_version = self.command_order_script
        url = reverse("wooey:wooey_script", kwargs={"slug": script_version.script.slug})
        request = self.factory.get(
            url,
            data={
                "link": "abc",
            },
        )
        request.user = AnonymousUser()
        response = self.script_view_func(
            request,
            pk=script_version.script.pk,
        )
        self.assertEqual(response.status_code, 200)

        context = response.resolve_context(response.context_data)
        parser = list(context["form"]["parsers"].keys())[0]
        self.assertEqual(
            context["form"]["parsers"][parser][0]["form"]
            .fields[f"{parser[0]}-link"]
            .initial,
            "abc",
        )

    def test_url_parameters_optional(self):
        script_version = self.translate_script
        url = reverse("wooey:wooey_script", kwargs={"slug": script_version.script.slug})
        request = self.factory.get(
            url,
            data={
                "sequence": "abc",
            },
        )
        request.user = AnonymousUser()
        response = self.script_view_func(
            request,
            pk=script_version.script.pk,
        )
        self.assertEqual(response.status_code, 200)

        context = response.resolve_context(response.context_data)
        parser = list(context["form"]["parsers"].keys())[0]
        self.assertEqual(
            context["form"]["parsers"][parser][0]["form"]
            .fields[f"{parser[0]}-sequence"]
            .initial,
            "abc",
        )

    def test_url_parameters_multi_choice(self):
        script_version = self.choice_script
        url = reverse("wooey:wooey_script", kwargs={"slug": script_version.script.slug})
        request = self.factory.get(
            url,
            data={
                "one_choice": "0",
                "two_choices": ["0", "1"],
            },
        )
        request.user = AnonymousUser()
        response = self.script_view_func(
            request,
            pk=script_version.script.pk,
        )
        self.assertEqual(response.status_code, 200)

        context = response.resolve_context(response.context_data)
        parser = list(context["form"]["parsers"].keys())[0]
        self.assertEqual(
            context["form"]["parsers"][parser][1]["form"]
            .fields[f"{parser[0]}-one_choice"]
            .initial,
            "0",
        )
        self.assertEqual(
            context["form"]["parsers"][parser][1]["form"]
            .fields[f"{parser[0]}-two_choices"]
            .initial,
            ["0", "1"],
        )

    def test_url_parameters_subparser(self):
        script_version = self.subparser_script
        url = reverse("wooey:wooey_script", kwargs={"slug": script_version.script.slug})
        request = self.factory.get(url, data={"test_arg": "3.3", "sp1": "2"})
        request.user = AnonymousUser()
        response = self.script_view_func(
            request,
            pk=script_version.script.pk,
        )
        self.assertEqual(response.status_code, 200)

        context = response.resolve_context(response.context_data)
        main_parser, subparser1, subparser2 = list(context["form"]["parsers"].keys())
        self.assertEqual(
            context["form"]["parsers"][main_parser][0]["form"]
            .fields[f"{main_parser[0]}-test_arg"]
            .initial,
            "3.3",
        )
        self.assertEqual(
            context["form"]["parsers"][subparser1][0]["form"]
            .fields[f"{subparser1[0]}-sp1"]
            .initial,
            "2",
        )

    def test_job_view_permissions(self):
        # Make sure users cannot see jobs from other users
        job = factories.generate_job(self.translate_script)
        url = reverse("wooey:celery_results", kwargs={"job_id": job.pk})

        # Make a new user
        user1 = User(username="wooey")
        user1.save()
        user2 = User(username="wooey2")
        user2.save()
        request = self.factory.get(url)
        request.user = user1
        view = wooey_celery.JobView.as_view()
        response = view(request, job_id=job.pk)
        self.assertEqual(response.status_code, 200)

        job.user = user2
        job.save()

        response = view(request, job_id=job.pk)
        response.render()
        self.assertContains(
            response, models.WooeyJob.error_messages["invalid_permissions"]
        )

    def test_validates_chosen_subparser(self):
        # Addresses https://github.com/wooey/Wooey/issues/288
        script_version = self.subparser_script
        script = script_version.script
        sp2_slug = test_utils.get_subparser_form_slug(script_version, "sp2")
        subparser = script_version.scriptparser_set.get(name="subparser2")
        url = reverse("wooey:wooey_script", kwargs={"slug": script.slug})
        data = {
            "job_name": "abc",
            "wooey_type": script_version.pk,
            "wooey_parser": subparser.pk,
            sp2_slug: [1],
        }
        request = self.factory.post(url, data=data)
        request.user = self.user
        response = self.json_view_func(request, slug=script.slug)
        d = load_JSON_dict(response.content)
        self.assertTrue(d["valid"], d)

    def test_fails_if_required_subparser_argument_not_used(self):
        # Addresses https://github.com/wooey/Wooey/issues/288
        script_version = self.subparser_script
        script = script_version.script
        subparser = script_version.scriptparser_set.get(name="subparser2")
        url = reverse("wooey:wooey_script", kwargs={"slug": script.slug})
        data = {
            "job_name": "abc",
            "wooey_type": script_version.pk,
            "wooey_parser": subparser.pk,
        }
        request = self.factory.post(url, data=data)
        request.user = self.user
        response = self.json_view_func(request, slug=script.slug)
        d = load_JSON_dict(response.content)
        self.assertFalse(d["valid"], d)


class WoeeyScriptSearchViews(
    mixins.ScriptFactoryMixin, mixins.FileCleanupMixin, TestCase
):
    def setUp(self):
        super(WoeeyScriptSearchViews, self).setUp()
        self.factory = RequestFactory()
        self.json_view_func = wooey_views.WooeyScriptSearchJSON.as_view()
        self.json_html_view_func = wooey_views.WooeyScriptSearchJSONHTML.as_view()
        # the test server doesn't have celery running
        settings.WOOEY_CELERY = False

        self.script1 = factories.ScriptFactory(
            script_name="test script 1 name",
            script_description="test script 1 description",
        )
        self.script2 = factories.ScriptFactory(
            script_name="test script 2 name",
            script_description="test script 2 description",
        )

    def test_search_json_with_name(self):
        url = reverse("wooey:wooey_search_script_json")
        request = self.factory.get(url, data={"q": "1 name"})
        request.user = AnonymousUser()
        response = self.json_view_func(request)
        d = load_JSON_dict(response.content)
        self.assertEqual(len(d["results"]), 1)
        self.assertEqual(
            set(result["id"] for result in d["results"]), {self.script1.id}
        )

    def test_search_json_with_description(self):
        url = reverse("wooey:wooey_search_script_json")
        request = self.factory.get(url, data={"q": "2 description"})
        request.user = AnonymousUser()
        response = self.json_view_func(request)
        d = load_JSON_dict(response.content)
        self.assertEqual(len(d["results"]), 1)
        self.assertEqual(
            set(result["id"] for result in d["results"]), {self.script2.id}
        )

    def test_search_json_html_with_name(self):
        url = reverse("wooey:wooey_search_script_jsonhtml")
        request = self.factory.get(url, data={"q": "1 name"})
        request.user = AnonymousUser()
        response = self.json_view_func(request)
        d = load_JSON_dict(response.content)
        self.assertEqual(len(d["results"]), 1)
        self.assertEqual(
            set(result["id"] for result in d["results"]), {self.script1.id}
        )

    def test_search_json_html_with_description(self):
        url = reverse("wooey:wooey_search_script_jsonhtml")
        request = self.factory.get(url, data={"q": "2 description"})
        request.user = AnonymousUser()
        response = self.json_view_func(request)
        d = load_JSON_dict(response.content)
        self.assertEqual(len(d["results"]), 1)
        self.assertEqual(
            set(result["id"] for result in d["results"]), {self.script2.id}
        )

    def test_group_restricted_scripts_are_excluded_from_search(self):
        group = Group.objects.create(name="script viewers")
        self.script1.user_groups.add(group)
        url = reverse("wooey:wooey_search_script_json")
        request = self.factory.get(url, data={"q": "test script"})
        request.user = factories.UserFactory(username="non-member")

        response = self.json_view_func(request)

        self.assertEqual(
            {result["id"] for result in load_JSON_dict(response.content)["results"]},
            {self.script2.id},
        )


class TestApiKeyViews(TestCase):
    def setUp(self):
        self.request = RequestFactory()

    def test_requires_authentication_with_json_response(self):
        url = reverse("wooey:create_api_key")
        request = self.request.post(url, data={"name": "test-key"})
        request.user = AnonymousUser()

        response = wooey_views.create_api_key(request)

        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            json.loads(response.content.decode("utf-8")),
            {
                "valid": False,
                "errors": {"__all__": ["Must be authenticated to use this method."]},
            },
        )

    def test_can_create_api_key(self):
        url = reverse("wooey:create_api_key")
        request = self.request.post(url, data={"name": "test-key"})
        request.user = factories.UserFactory()
        response = wooey_views.create_api_key(request)
        data = json.loads(response.content.decode("utf-8"))
        self.assertEqual(data["name"], "test-key")
        self.assertIn("api_key", data)

    def test_can_toggle_api_key(self):
        api_key = factories.APIKeyFactory()
        self.assertTrue(api_key.active)
        url = reverse("wooey:toggle_api_key", kwargs={"id": api_key.id})
        request = self.request.post(url)
        request.user = factories.UserFactory()
        response = wooey_views.toggle_api_key(request, id=api_key.id)
        api_key.refresh_from_db()
        self.assertFalse(api_key.active)
        response = wooey_views.toggle_api_key(request, id=api_key.id)
        api_key.refresh_from_db()
        self.assertTrue(api_key.active)

    def test_cant_toggle_api_key_if_wrong_user(self):
        api_key = factories.APIKeyFactory()
        self.assertTrue(api_key.active)
        url = reverse("wooey:toggle_api_key", kwargs={"id": api_key.id})
        request = self.request.post(url)
        new_profile = factories.ProfileFactory(user__username="foo")
        request.user = new_profile.user
        response = wooey_views.toggle_api_key(request, id=api_key.id)
        self.assertEqual(response.status_code, 404)

    def test_cant_delete_api_key_if_wrong_user(self):
        api_key = factories.APIKeyFactory()
        self.assertEqual(models.APIKey.objects.filter(pk=api_key.id).count(), 1)
        url = reverse("wooey:delete_api_key", kwargs={"id": api_key.id})
        request = self.request.delete(url)
        new_profile = factories.ProfileFactory(user__username="foo")
        request.user = new_profile.user
        response = wooey_views.delete_api_key(request, id=api_key.id)
        self.assertEqual(response.status_code, 404)


class TestProfileView(TestCase):
    def test_doesnt_show_settings_if_not_logged_in_user(self):
        request_factory = RequestFactory()
        other_user = factories.UserFactory(username="someone-else")
        user = factories.UserFactory()
        url = reverse("wooey:profile", kwargs={"username": user.username})

        request = request_factory.get(url)
        request.user = other_user
        view = wooey_views.WooeyProfileView.as_view()
        response = view(request, username=user.username)
        self.assertFalse(response.context_data["is_logged_in_user"])

    def test_show_settings_if_logged_in_user(self):
        request_factory = RequestFactory()
        factories.UserFactory(username="someone-else")
        user = factories.UserFactory()
        url = reverse("wooey:profile", kwargs={"username": user.username})

        request = request_factory.get(url)
        request.user = user
        view = wooey_views.WooeyProfileView.as_view()
        response = view(request, username=user.username)
        self.assertTrue(response.context_data["is_logged_in_user"])

    def test_staff_can_view_script_editor(self):
        request_factory = RequestFactory()
        user = factories.UserFactory()
        user.is_staff = True
        user.save()

        request = request_factory.get(
            reverse(
                "wooey:profile_script_editor",
                kwargs={"slug": "test-script"},
            )
        )
        request.user = user

        response = wooey_views.ScriptEditorView.as_view()(request, slug="test-script")
        response.render()
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context_data["is_new_script"])
        self.assertEqual(response.context_data["script_slug"], "test-script")
        self.assertEqual(
            response.context_data["virtual_environment_defaults"]["python_binary"],
            settings.WOOEY_VIRTUAL_ENVIRONMENT_PYTHON_BINARY,
        )
        self.assertEqual(
            response.context_data["virtual_environment_defaults"]["venv_directory"],
            settings.WOOEY_VIRTUAL_ENVIRONMENT_DIRECTORY,
        )
        self.assertEqual(
            response.context_data["virtual_environment_help_texts"]["python_binary"],
            models.VirtualEnvironment._meta.get_field("python_binary").help_text,
        )

    def test_non_staff_cannot_view_script_editor(self):
        request_factory = RequestFactory()
        user = factories.UserFactory()
        request = request_factory.get(
            reverse(
                "wooey:profile_script_editor",
                kwargs={"slug": "test-script"},
            )
        )
        request.user = user

        with self.assertRaises(PermissionDenied):
            wooey_views.ScriptEditorView.as_view()(request, slug="test-script")


class TestFavoriteViews(mixins.ScriptFactoryMixin, mixins.FileCleanupMixin, TestCase):
    def setUp(self):
        super().setUp()
        self.factory = RequestFactory()
        self.user = factories.UserFactory(username="favorite-user")
        self.other_user = factories.UserFactory(username="favorite-other-user")

    def create_user_file(self, user, filename):
        job = factories.generate_job(self.translate_script)
        job.user = user
        job.save()
        system_file = models.WooeyFile.objects.create(
            filepath=f"outputs/{filename}",
            filetype="image",
            size_bytes=1,
        )
        return models.UserFile.objects.create(
            filename=filename,
            job=job,
            system_file=system_file,
        )

    def toggle_favorite(self, user, obj):
        content_type = ContentType.objects.get_for_model(obj)
        request = self.factory.post(
            reverse("wooey:toggle_favorite"),
            data={
                "app": content_type.app_label,
                "model": content_type.model,
                "pk": obj.pk,
            },
        )
        request.user = user
        request.is_ajax = lambda: True
        return wooey_views.toggle_favorite(request)

    def test_cannot_favorite_another_users_file(self):
        user_file = self.create_user_file(self.other_user, "private-output.txt")

        response = self.toggle_favorite(self.user, user_file)

        self.assertEqual(response.status_code, 404)
        self.assertFalse(
            models.Favorite.objects.filter(
                user=self.user,
                content_type=ContentType.objects.get_for_model(models.UserFile),
                object_id=user_file.pk,
            ).exists()
        )

    def test_can_favorite_a_viewable_file(self):
        user_file = self.create_user_file(self.user, "owned-output.txt")

        response = self.toggle_favorite(self.user, user_file)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            models.Favorite.objects.filter(
                user=self.user,
                content_type=ContentType.objects.get_for_model(models.UserFile),
                object_id=user_file.pk,
            ).exists()
        )

    def test_can_favorite_a_public_file(self):
        user_file = self.create_user_file(None, "public-output.txt")

        response = self.toggle_favorite(self.user, user_file)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            models.Favorite.objects.filter(
                user=self.user,
                content_type=ContentType.objects.get_for_model(models.UserFile),
                object_id=user_file.pk,
            ).exists()
        )

    def test_scrapbook_omits_favorited_files_user_cannot_view(self):
        owned_file = self.create_user_file(self.user, "owned-output.txt")
        private_file = self.create_user_file(
            self.other_user, "private-other-user-output.txt"
        )
        public_file = self.create_user_file(None, "public-output.txt")
        content_type = ContentType.objects.get_for_model(models.UserFile)
        for user_file in (owned_file, private_file, public_file):
            models.Favorite.objects.create(
                user=self.user,
                content_type=content_type,
                object_id=user_file.pk,
            )

        request = self.factory.get(reverse("wooey:scrapbook"))
        request.user = self.user
        response = wooey_views.WooeyScrapbookView.as_view()(request)
        response.render()

        self.assertContains(response, "owned-output.txt")
        self.assertContains(response, "public-output.txt")
        self.assertNotContains(response, "private-other-user-output.txt")


class TestHomeView(mixins.ScriptFactoryMixin, mixins.FileCleanupMixin, TestCase):
    def test_sorts_scripts_by_name_and_favorite(self):
        request_factory = RequestFactory()
        user = factories.UserFactory()
        url = reverse("wooey:wooey_home")
        request = request_factory.get(url)
        request.user = user

        # by default, we sort by name
        view = wooey_views.WooeyHomeView.as_view()
        response = view(request)

        sorted_scripts = sorted(
            models.Script.objects.all(), key=lambda x: x.script_name
        )
        self.assertEqual(response.context_data["scripts"], sorted_scripts)

        ctype = ContentType.objects.get_for_model(models.Script)
        models.Favorite(
            content_type=ctype, user=user, object_id=self.translate_script.script.id
        ).save()

        # assert this script isn't naturally the first one
        self.assertNotEqual(sorted_scripts[0].id, self.translate_script.script.id)

        view = wooey_views.WooeyHomeView.as_view()
        response = view(request)

        self.assertTrue(
            response.context_data["scripts"][0].id, self.translate_script.script.id
        )

        # the rest after the favorite are sorted alphabetically
        self.assertEqual(
            response.context_data["scripts"][1:],
            [i for i in sorted_scripts if i.id != self.translate_script.script.id],
        )

    def test_group_restricted_scripts_are_only_listed_for_group_members(self):
        request_factory = RequestFactory()
        user = factories.UserFactory()
        script = self.translate_script.script
        group = Group.objects.create(name="script viewers")
        script.user_groups.add(group)
        request = request_factory.get(reverse("wooey:wooey_home"))
        request.user = user

        response = wooey_views.WooeyHomeView.as_view()(request)
        self.assertNotIn(script, response.context_data["scripts"])

        user.groups.add(group)
        response = wooey_views.WooeyHomeView.as_view()(request)
        self.assertIn(script, response.context_data["scripts"])
