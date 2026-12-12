"""Filesystem failure injection shared by installer and migration tests."""

import os
import stat
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

from btctl_core import ConfigError


@contextmanager
def interrupt_publication(store, phase):
    """Fail only the final state write, leaving the attempt journal writable."""
    real_replace, real_fsync, real_load = os.replace, os.fsync, type(store).load
    published = False

    def publish(source, destination):
        nonlocal published
        if Path(destination) != store.path:
            return real_replace(source, destination)
        if phase == "before":
            raise OSError("before replace")
        real_replace(source, destination)
        published = True
        if phase == "missing":
            store.path.unlink()
            raise OSError("publication evidence lost")
        if phase == "replace":
            raise OSError("lost replace response")

    def sync(fd):
        if published and phase == "fsync" and stat.S_ISDIR(os.fstat(fd).st_mode):
            raise OSError("directory sync failed")
        real_fsync(fd)

    def readback(instance):
        if published and phase == "readback" and instance.path == store.path:
            raise ConfigError("state readback unavailable")
        return real_load(instance)

    with (
        mock.patch("os.replace", side_effect=publish),
        mock.patch("os.fsync", side_effect=sync),
        mock.patch.object(type(store), "load", readback),
    ):
        yield
