from __future__ import annotations

import pytest

from ouro import bootstrap
from ouro.auth.contracts import AuthError
from ouro.kernel.errors import ConfigError


@pytest.mark.parametrize("body_failure", [False, True])
async def test_lightweight_provider_auth_closes_cleanly_without_touching_storage(
    tmp_path, body_failure
):
    service = None

    async def use():
        nonlocal service
        async with bootstrap.open_provider_auth(tmp_path) as opened:
            service = opened
            assert await opened.methods("faux") == ()
            if body_failure:
                raise ConfigError("fixture body failure")

    if body_failure:
        with pytest.raises(ConfigError, match="fixture body"):
            await use()
    else:
        await use()

    assert service is not None
    with pytest.raises(AuthError, match="closed"):
        await service.begin("faux", "unsupported")
    assert list(tmp_path.iterdir()) == []
