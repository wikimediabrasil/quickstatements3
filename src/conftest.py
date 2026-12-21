from unittest import mock

import pytest


@pytest.fixture(autouse=True)
def no_maxlag_wait(request):
    """
    No test should call the real action API to check maxlag.
    Test classes that test the maxlag logic itself set `real_maxlag = True`.
    """
    if getattr(request.cls, "real_maxlag", False):
        yield
        return
    with mock.patch("core.models.Client.maxlag_wait_seconds", return_value=0):
        yield