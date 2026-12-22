# Copyright (c) 2025 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

from ..compat import StrEnum


class ApiScope(StrEnum):
    """API scope of an access token: a group of requests the token can make.

    A token with some scopes can make only the requests they cover. A token created with no scopes, or with the scopes
    ``all`` returns, is not limited by scope. Set a token's scopes with
    :py:meth:`~roboto.domain.tokens.Token.create` or :py:meth:`~roboto.domain.devices.Device.create_token`, and change
    them with :py:meth:`~roboto.domain.tokens.Token.set_api_scopes`. ``FilesImport`` and ``FilesUpload`` cover the same
    requests: either one lets a token both upload and import files.
    """

    ApiEverythingElse = "api.everything_else"
    """Every request except creating datasets, adding files, and requests that need a token not limited by scope.

    It covers creating devices and managing tokens. Requests to Roboto's AI are among those that need a token not
    limited by scope.

    A developer's token usually holds it. A device token that only uploads data can leave it out, which limits what
    someone holding a leaked secret can do."""

    DatasetsCreate = "datasets.create"
    """Creating datasets."""

    DevicesCreate = "devices.create"
    """Creating devices, but not reading, updating or deleting them.

    ``ApiEverythingElse`` also covers creating devices. An uploader needs one of the two to register new devices, as
    :py:meth:`~roboto.domain.datasets.Dataset.create` does with ``create_device_if_missing=True``."""

    FilesImport = "files.import"
    """Importing files from an external object store into a dataset."""

    FilesUpload = "files.upload"
    """Uploading files to a dataset."""

    @classmethod
    def all(cls) -> set[ApiScope]:
        """Return the scopes that, held together, leave a token not limited by scope.

        ``DevicesCreate`` is not among them, because ``ApiEverythingElse`` covers it.
        """
        return {scope for scope in cls if scope is not cls.DevicesCreate}

    @classmethod
    def minimal_uploader(cls) -> set[ApiScope]:
        """Return the scopes that let a token create datasets and add files to them, and nothing else."""
        return {cls.FilesImport, cls.FilesUpload, cls.DatasetsCreate}
