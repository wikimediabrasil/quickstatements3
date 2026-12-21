import requests
import requests_mock
from django.test import TestCase
from django.core.cache import cache as django_cache

from core.factories import TokenFactory, UserFactory
from core.models import Client as ApiClient
from core.tests.test_api import ApiMocker

MAXLAG_ERROR = {"error": {"code": "maxlag", "info": "Waiting for wdqs1021: 1308 seconds lagged."}}


# These tests are mocked, so we do not reach the Wikidata or any production database
class MaxlagCheckTests(TestCase):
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