# Copyright (c) 2024 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

import typing
import warnings

import pydantic

from ...compat import StrEnum


class InputKind(StrEnum):
    """Kind of input an action can be invoked over."""

    Dataset = "dataset"
    """Datasets (:py:class:`~roboto.domain.datasets.Dataset`).

    An invocation names a dataset as its data source, by ``data_source_id``; it chooses files, sessions and topics
    with selectors instead.
    """

    Files = "files"
    """Files (:py:class:`~roboto.domain.files.File`)."""

    Sessions = "sessions"
    """Sessions (:py:class:`~roboto.experimental.sessions.Session`)."""

    Topics = "topics"
    """Topics (:py:class:`~roboto.domain.topics.Topic`)."""


class EgressPosture(StrEnum):
    """Whether an invocation can reach the public internet.

    Roboto's own API, object storage, and container registry stay reachable either way.
    """

    DenyAll = "deny_all"
    """No access to the public internet.

    Such a run pulls its container image only from Roboto's own registry. An image in a public registry, such as
    Docker Hub or ``public.ecr.aws``, cannot be pulled, so every run of a version that names one fails before its code
    starts."""

    Open = "open"
    """Access to the public internet."""


class OutputChannel(StrEnum):
    """Where a version of an action requires each invocation to collect the action's outputs.

    Both runners collect into the invocation's artifacts; only the container runner uploads into a dataset, so an
    invocation whose outputs go into a dataset runs on the container runner.
    """

    Dataset = "dataset"
    """Upload of the outputs into a dataset."""

    Artifacts = "artifacts"
    """Storage of the outputs as artifacts of the invocation.

    An invocation keeps at most 10 files as artifacts, each at most 5 MB, and 20 MB in total, and uploading them may
    take at most 20 seconds. Hidden files and empty files are not kept. A file beyond a limit is not kept, and the
    invocation still completes; the invocation's log ends with a "Run artifacts" block that counts the files kept and
    names each file not kept with the limit it exceeded."""

    NoneCollected = "none"
    """No collection of outputs."""

    InvocationChooses = "invocation_chooses"
    """No requirement: each invocation may state where its outputs go in
    :py:attr:`~roboto.domain.actions.CreateInvocationRequest.upload_destination`: a dataset, the invocation's artifacts
    (``UploadDestinationType.Artifacts``), or nowhere (``UploadDestinationType.NoneCollected``).
    An invocation that states none uploads them into its data source, when that is a dataset; else into the one
    dataset its inputs name by ID; else it keeps them as artifacts of the invocation. An invocation that uploads into
    a dataset runs on the container runner."""


class InputRequirement(pydantic.BaseModel):
    """Kinds of input an action's code can read, and whether an invocation must supply one.

    Carried in ``LaunchRequirements.inputs``.

    Constructing a requirement with ``required=True`` and an empty ``kinds`` raises ``pydantic.ValidationError``.
    """

    model_config = pydantic.ConfigDict(frozen=True)

    kinds: frozenset[InputKind]
    """Kinds of input the action's code can read.

    An empty set declares that the action takes no inputs. To declare nothing about inputs, leave
    ``LaunchRequirements.inputs`` unset instead.
    """

    required: bool = True
    """Whether an invocation must supply at least one input of a kind in ``kinds``. Defaults to ``True``."""

    @pydantic.model_validator(mode="after")
    def _required_needs_something_to_require(self) -> InputRequirement:
        if self.required and not self.kinds:
            raise ValueError(
                "an input requirement cannot require an input and accept no kind of input; "
                "set required=False to declare an action that takes no inputs"
            )
        return self


class LaunchRequirements(pydantic.BaseModel):
    """Requirements that a version of an action declares its code needs for an invocation to work.

    Every version of an action carries them. An invocation that contradicts one, or whose runner cannot meet one,
    raises ``RobotoInvalidRequestException``. No invocation can change ``egress`` or ``requires_gpu``.
    """

    model_config = pydantic.ConfigDict(frozen=True)

    inputs: typing.Optional[InputRequirement] = None
    """Kinds of input the code can read, and whether an invocation must supply one. ``None`` accepts every kind and
    requires none."""

    staged_inputs: typing.Optional[bool] = None
    """Whether the code needs its input files downloaded to local disk before it starts.

    ``True`` if it does; ``False`` if it reads them through the SDK instead. Only files are downloaded; the code reads
    sessions and topics through the SDK either way. ``True`` runs every invocation on the container runner, since the
    light runner has no disk to download onto. A new version that leaves it unset gets ``False``. Every published
    version has it set.
    """

    output: OutputChannel
    """Where the code's outputs must be collected, or ``OutputChannel.InvocationChooses`` when each invocation may
    choose."""

    egress: EgressPosture
    """Network access the code needs: ``EgressPosture.Open`` when it reaches the public internet,
    ``EgressPosture.DenyAll`` when it must not. An invocation cannot change it."""

    requires_gpu: bool
    """Whether the code needs a GPU. Roboto offers no GPU, so creating a version with ``True`` raises
    :py:class:`~roboto.exceptions.RobotoNoRunnerMeetsLaunchRequirementsException`."""

    @property
    def payload(self) -> typing.Optional[bool]:
        """Deprecated. Always ``None``; a ``payload`` passed at construction is ignored.

        Read the version's ``executable`` instead: its ``payload_ref`` names the code sent with each invocation, and
        its ``image_ref`` names the image. Reading it issues a ``DeprecationWarning``.
        """
        warnings.warn(
            "LaunchRequirements.payload is deprecated and always None; read the version's executable instead.",
            DeprecationWarning,
            stacklevel=2,
        )
        return None


def fill_unstated_launch_requirements(stated: typing.Mapping[str, typing.Any]) -> dict[str, typing.Any]:
    """Return a copy of ``stated`` with every launch requirement it leaves unset filled, for a version of an action.

    This is the rule Roboto and the SDK share, and it is not meant for callers. The SDK applies it when it reads an
    ``action.json`` of ``schema_version`` 2 or 3. Roboto applies it to a version that an earlier SDK sends without
    every launch requirement, and to a version published before every launch requirement was required, after first
    filling ``staged_inputs`` and ``egress`` by what such a version ran with. The requirements get these values:

    - ``staged_inputs``, when unset: ``False``.
    - ``output``, when unset: ``OutputChannel.InvocationChooses``.
    - ``egress``, when unset: ``EgressPosture.DenyAll``.
    - ``requires_gpu``, when unset: ``False``.

    Every other key of ``stated`` is kept as it is.

    Args:
        stated: Launch requirements as a mapping, any of them unset or ``None``.

    Returns:
        A new mapping, in which a requirement this function sets is a JSON value: an enum member's string value or a
        boolean.
    """
    filled = dict(stated)
    if filled.get("staged_inputs") is None:
        filled["staged_inputs"] = False
    if filled.get("output") is None:
        filled["output"] = OutputChannel.InvocationChooses.value
    if filled.get("egress") is None:
        filled["egress"] = EgressPosture.DenyAll.value
    if filled.get("requires_gpu") is None:
        filled["requires_gpu"] = False
    return filled
