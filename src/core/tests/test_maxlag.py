import requests
import requests_mock
from django.test import TestCase

from core.factories import TokenFactory, UserFactory
from core.models import Client as ApiClient
from core.tests.test_api import ApiMocker

MAXLAG_ERROR = {"error": {"code": "maxlag", "info": "Waiting for wdqs1021: 1308 seconds lagged."}}


# These tests are mocked, so we do not reach the Wikidata or any production database
class MaxlagCheckTests(TestCase):
    def setUp(self):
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
