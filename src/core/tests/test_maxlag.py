from unittest import mock

import requests
import requests_mock
from django.core.cache import cache as django_cache
from django.test import TestCase

from core.factories import BatchFactory, TokenFactory, UserFactory
from core.models import Batch, BatchCommand
from core.models import Client as ApiClient
from core.parsers.v1 import V1CommandParser
from core.tests.test_api import ApiMocker

MAXLAG_ERROR = {"error": {"code": "maxlag", "info": "Waiting for wdqs1021: 1308 seconds lagged."}}


class MaxlagCheckTests(TestCase):
    # Use the real maxlag code instead of the conftest.py mock.
    # HTTP calls are still intercepted by requests_mock.
    real_maxlag = True

    def setUp(self):
        django_cache.delete(ApiClient.MAXLAG_CACHE_KEY)
        self.api_mocker = ApiMocker()
        token = TokenFactory(user=UserFactory(username="user"))
        self.api = ApiClient(token=token, wikibase=self.api_mocker.wikibase)

    @requests_mock.Mocker()
    def test_not_lagged(self, mocker):
        mocker.post(self.api.action_api_url, json={"batchcomplete": ""})
        self.assertEqual(self.api.check_maxlag(), (False, 0))

    @requests_mock.Mocker()
    def test_lagged(self, mocker):
        mocker.post(self.api.action_api_url, json=MAXLAG_ERROR, headers={"Retry-After": "5"})
        self.assertEqual(self.api.check_maxlag(), (True, 30))

    @requests_mock.Mocker()
    def test_network_error(self, mocker):
        mocker.post(self.api.action_api_url, exc=requests.ConnectionError)
        self.assertEqual(self.api.check_maxlag(), (True, 30))

    @requests_mock.Mocker()
    def test_ok_is_cached(self, mocker):
        mocker.post(self.api.action_api_url, json={"batchcomplete": ""})
        self.assertEqual(self.api.maxlag_wait_seconds(), 0)
        self.assertEqual(self.api.maxlag_wait_seconds(), 0)
        self.assertEqual(mocker.call_count, 1)

    @requests_mock.Mocker()
    def test_lagged_is_cached_and_capped(self, mocker):
        mocker.post(self.api.action_api_url, json=MAXLAG_ERROR, headers={"Retry-After": "600"})
        first = self.api.maxlag_wait_seconds()
        self.api.maxlag_wait_seconds()
        self.assertEqual(mocker.call_count, 1)
        self.assertGreater(first, 0)
        self.assertLessEqual(first, 60)


class MaxlagBatchTests(TestCase):
    def setUp(self):
        self.api_mocker = ApiMocker()
        TokenFactory(user=UserFactory(username="user"))

    def run_batch(self, mocker):
        self.api_mocker.is_autoconfirmed(mocker)
        self.api_mocker.wikidata_property_data_types(mocker)
        self.api_mocker.property_data_type(mocker, "P65", "quantity")
        self.api_mocker.item_empty(mocker, "Q1234")
        self.api_mocker.add_statement_successful(mocker, "Q1234")
        batch = BatchFactory.load_from_parser(
            V1CommandParser(), "Test", "user", "Q1234|P65|32", wikibase=self.api_mocker.wikibase
        )
        batch.run()
        return batch

    @requests_mock.Mocker()
    def test_pauses_then_resumes(self, mocker):
        with (
            mock.patch("core.models.Client.maxlag_wait_seconds", side_effect=[40, 0]),
            mock.patch.object(Batch, "pause_for_maxlag", autospec=True) as pause,
        ):
            batch = self.run_batch(mocker)

        pause.assert_called_once_with(batch, 40)
        self.assertEqual(batch.status, Batch.STATUS_DONE)
        self.assertEqual(batch.commands()[0].status, BatchCommand.STATUS_DONE)

    @requests_mock.Mocker()
    def test_can_be_stopped_while_paused(self, mocker):
        def stop_during_pause(batch, seconds):
            Batch.objects.filter(pk=batch.pk).update(status=Batch.STATUS_STOPPED)

        with (
            mock.patch("core.models.Client.maxlag_wait_seconds", return_value=40),
            mock.patch.object(Batch, "pause_for_maxlag", autospec=True,
                              side_effect=stop_during_pause),
        ):
            batch = self.run_batch(mocker)

        batch.refresh_from_db()
        self.assertEqual(batch.status, Batch.STATUS_STOPPED)
        self.assertEqual(batch.commands()[0].status, BatchCommand.STATUS_INITIAL)

    def make_batch(self):
        return BatchFactory.load_from_parser(V1CommandParser(), "Test", "user", "Q1234|P65|32", wikibase=self.api_mocker.wikibase)

    def test_pause_message_does_not_overwrite_stop(self):
        batch = self.make_batch()
        Batch.objects.filter(pk=batch.pk).update(status=Batch.STATUS_STOPPED)

        with mock.patch("core.models.time.sleep") as sleep:
            batch.pause_for_maxlag(40)

        sleep.assert_called_once_with(40)
        batch.refresh_from_db()
        self.assertEqual(batch.status, Batch.STATUS_STOPPED)
        self.assertTrue(batch.is_paused_by_maxlag)

    def test_resume_clears_paused_flag(self):
        batch = self.make_batch()
        with mock.patch("core.models.time.sleep"):
            batch.pause_for_maxlag(40)
        self.assertTrue(batch.is_paused_by_maxlag)

        batch.resume_after_maxlag()
        batch.refresh_from_db()
        self.assertFalse(batch.is_paused_by_maxlag)
