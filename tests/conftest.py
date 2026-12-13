import errno
from pathlib import Path

import pytest

from ouro.auth.drivers.openai_callback import CallbackReceiver


@pytest.fixture(autouse=True)
def user_profile(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Discover user resources from a test profile, independent of the developer's home."""
    profile = tmp_path_factory.mktemp("user-profile")
    monkeypatch.setenv("HOME", str(profile))
    monkeypatch.setenv("USERPROFILE", str(profile))
    return profile


@pytest.fixture
def make_symlink():
    """Skip only when the filesystem or account cannot create symbolic links."""

    def create(link: Path, target: Path, *, directory: bool = False) -> None:
        try:
            link.symlink_to(target, target_is_directory=directory)
        except OSError as exc:
            if getattr(exc, "winerror", None) == 1314:
                pytest.skip("Creating symbolic links requires a Windows privilege")
            if exc.errno in {errno.EACCES, errno.EPERM, errno.ENOSYS, errno.ENOTSUP}:
                pytest.skip(f"Symbolic links unavailable: {exc.strerror}")
            raise

    return create


@pytest.fixture
def openai_callback(monkeypatch):
    """Isolate the real listener while retaining the driver's fixed protocol URI.

    The first bind reserves an OS-assigned port. Subsequent binds in this test
    reuse it, so cleanup and deliberate port-conflict tests still exercise real
    socket ownership without racing other pytest workers on port 1455.
    """
    start = CallbackReceiver.start
    port = None

    async def isolated_start(receiver, requested_port):
        nonlocal port
        assert requested_port == 1455
        await start(receiver, 0 if port is None else port)
        port = receiver.port

    monkeypatch.setattr(CallbackReceiver, "start", isolated_start)

    def callback_url():
        assert port is not None
        return f"http://127.0.0.1:{port}/auth/callback"

    return callback_url
