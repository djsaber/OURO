from contextlib import contextmanager

import pytest

from ouro.adapters.sqlite import SQLiteStore

from .support import Harness, Host, Runtime


@pytest.fixture
def home(tmp_path):
    @contextmanager
    def opened(provider, runtime=None):
        with SQLiteStore(tmp_path) as store:
            host = Host(provider)
            yield Harness(store, host, runtime or Runtime())
            assert host.leases == 0

    return opened
