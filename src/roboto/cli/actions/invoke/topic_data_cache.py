# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import dataclasses
import pathlib

from ....env import RobotoEnvKey
from ....storage import CachePolicy
from ....storage.cache import TOPIC_DATA_CACHE_SUBDIR


@dataclasses.dataclass(frozen=True)
class TopicDataCacheMount:
    """This machine's topic data cache, as mounted into the container of a run given ``--keep-topic-data``.

    It is outside the workspace, so topic data in it outlives the run. Only the ``topic-data`` subdirectory is mounted,
    because the cache directory also holds the input files of other runs.
    """

    cache_dir: pathlib.Path
    """Roboto cache directory of this machine, an absolute path, passed to the container as ``ROBOTO_CACHE_DIR``."""

    @property
    def topic_data_dir(self) -> pathlib.Path:
        """``<cache_dir>/topic-data``: directory mounted into the container."""
        return self.cache_dir / TOPIC_DATA_CACHE_SUBDIR

    @classmethod
    def prepare(cls, cache_dir: pathlib.Path) -> "TopicDataCacheMount":
        """Build the mount for a run, creating its directory, which Docker would otherwise create as ``root``.

        Args:
            cache_dir: Roboto cache directory of this machine. Made absolute, because Docker mounts absolute paths only.
        """
        mount = cls(cache_dir=cache_dir.resolve())
        mount.topic_data_dir.mkdir(parents=True, exist_ok=True)
        return mount

    def volume(self) -> str:
        """Return the ``docker run -v`` argument: ``<topic_data_dir>:<topic_data_dir>``."""
        return f"{self.topic_data_dir}:{self.topic_data_dir}"

    def environment(self) -> dict[str, str]:
        """Return the variables that make the SDK in the container use the mounted directory.

        The policy is ``always`` because the default one keeps nothing from a read of a few message paths.
        """
        return {
            RobotoEnvKey.CacheDir.value: str(self.cache_dir),
            RobotoEnvKey.TopicDataCachePolicy.value: CachePolicy.ALWAYS.value,
        }
