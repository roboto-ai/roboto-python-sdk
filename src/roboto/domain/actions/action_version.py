# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

import base64
import datetime
import typing

import pydantic

from ...compat import StrEnum
from .action_record import ActionParameter, ContainerParameters
from .launch_requirements import EgressPosture, LaunchRequirements

DEFAULT_RELEASE_GRANTS: tuple[str, ...] = ("*:read",)
"""The grants a release states when its author names none: its runs may read, and change nothing."""


class Runner(StrEnum):
    """The runner a release's runs execute on. Roboto chooses it when the release is published."""

    Light = "light"
    """The light runner: a lightweight virtual machine that runs the release's Python code in Roboto's Python
    environment."""

    Container = "container"
    """The container runner: a container started from the release's image, or from Roboto's Python image for a
    release that ships only Python code."""


class Arch(StrEnum):
    """A CPU architecture."""

    Arm64 = "arm64"
    X86_64 = "x86_64"


class GpuSpec(pydantic.BaseModel):
    """A GPU request. Only runners that can attach a GPU accept one."""

    count: int = 1
    """How many GPUs."""

    kind: str
    """The GPU model, for example ``"l4"``."""


class ComputeShape(pydantic.BaseModel):
    """The resources each run of a release gets by default.

    Roboto rounds a shape up to the nearest one the release's runner offers, or refuses it.
    """

    memory_mib: int = pydantic.Field(gt=0)
    """Memory in MiB."""

    vcpu: typing.Optional[float] = None
    """Whole or fractional vCPUs, for example ``0.25``, ``0.5`` or ``2``. Unset, the runner derives it from
    ``memory_mib``."""

    storage_gib: typing.Optional[int] = None
    """Ephemeral disk in GiB. Only the container runner accepts it."""

    arch: typing.Optional[Arch] = None
    """CPU architecture. Unset means the runner's native one."""

    gpu: typing.Optional[GpuSpec] = None
    """A GPU, on runners that offer one."""


class _OutputTargetBase(pydantic.BaseModel):
    """Base of ``DatasetOutputTarget`` and ``ArtifactOutputTarget``. It counts ``kind`` as set, so a request body that
    holds only the fields its caller set still says which of the two it carries."""

    def model_post_init(self, context: typing.Any, /) -> None:
        self.model_fields_set.add("kind")


class DatasetOutputTarget(_OutputTargetBase):
    """Collect each run's ``$ROBOTO_OUTPUT_DIR`` into a dataset. Only the container runner collects into a dataset."""

    kind: typing.Literal["dataset"] = "dataset"

    dataset_id: str
    """The dataset outputs are uploaded to."""


class ArtifactOutputTarget(_OutputTargetBase):
    """Collect each run's ``$ROBOTO_OUTPUT_DIR`` as artifacts of that invocation. Every runner supports it."""

    kind: typing.Literal["artifacts"] = "artifacts"


OutputTarget = typing.Annotated[
    typing.Union[DatasetOutputTarget, ArtifactOutputTarget],
    pydantic.Field(discriminator="kind"),
]
"""Where a release's runs collect their outputs."""


class ReleaseExecutable(pydantic.BaseModel):
    """What a new release runs: a container image, Python code, or both.

    Code is sent as bytes; the platform stores it and records the reference itself.
    """

    image_ref: typing.Optional[str] = None
    """Container image reference, for example ``"my-registry.com/processor:v1.0"``. An image in Roboto's
    registry is pinned to the digest its tag names when the release is created, so pushing the tag
    again does not change what the release runs."""

    payload: typing.Optional[bytes] = None
    """The release's code, at most 1 MiB. Ship anything larger as an image."""

    payload_content_type: str = "text/x-python"
    """Media type of ``payload``, which picks the interpreter that runs it."""

    @pydantic.model_validator(mode="after")
    def _names_something(self) -> ReleaseExecutable:
        if self.image_ref is None and self.payload is None:
            raise ValueError("a release must ship an executable: an image_ref, a payload, or both")
        return self

    @pydantic.field_serializer("payload", when_used="json")
    def _payload_as_base64(self, payload: typing.Optional[bytes]) -> typing.Optional[str]:
        return base64.b64encode(payload).decode("ascii") if payload is not None else None


class CreateReleaseRequest(pydantic.BaseModel):
    """Request payload to publish an action release: what it runs and with which defaults.

    Releases are immutable and numbered. Publishing one never changes what an existing release runs. Roboto
    chooses the release's :py:class:`Runner`: the light runner for a release that ships only Python code and fits
    it, the container runner otherwise.
    """

    executable: ReleaseExecutable
    """What the release runs."""

    shape: ComputeShape
    """The resources each run gets unless its invocation asks for others."""

    timeout_s_default: typing.Optional[int] = pydantic.Field(default=None, gt=0)
    """How long a run may take, in seconds, unless its invocation sets a timeout. Unset, each run gets its
    organization's default: 30 minutes on the free tier, 12 hours otherwise."""

    grants: list[str] = pydantic.Field(default_factory=lambda: list(DEFAULT_RELEASE_GRANTS), min_length=1)
    """What the release's runs may do in Roboto, as ``entity:verb`` grants. ``*`` matches every entity or
    verb: ``*:read`` reads everything and changes nothing, ``dataset:create`` creates datasets, ``*:*``
    performs every ordinary operation, and ``credential:read`` reads the organization's secrets.

    Defaults to ``["*:read"]``, so an action that writes, such as one that creates topics or uploads
    files, must name grants that allow it. A restricted credential, such as an invocation's, may only
    publish a release whose grants it holds itself."""

    parameters: list[ActionParameter] = pydantic.Field(default_factory=list)
    """Parameters each invocation may set."""

    container: typing.Optional[ContainerParameters] = None
    """How to start the release's container: its entry point, command, environment variables and working
    directory. Setting it runs the release on the container runner."""

    requires_downloaded_inputs: typing.Optional[bool] = None
    """Whether a run's input files are downloaded before it starts. ``True`` runs the release on the container
    runner. ``None``, the default, lets Roboto decide by runner: the container runner downloads them, and the light
    runner, which has no disk to download them onto, does not, so the action's code reads its inputs through the
    SDK. The version Roboto publishes records what it decided."""

    output: typing.Optional[OutputTarget] = None
    """Where runs collect their outputs. Unset, they collect nothing."""

    egress: typing.Optional[EgressPosture] = None
    """Whether runs may reach the public internet. Unset, the runner's default applies. An invocation
    may override it."""

    launch_requirements: typing.Optional[LaunchRequirements] = None
    """What an invocation needs for the code to work. Unset, nothing is enforced."""

    version: typing.Optional[str] = None
    """The version number to publish, for example ``"1.2.0"``. For an action's first release it defaults
    to ``"1.0.0"``; for a later release, to a patch bump of the highest number the action has used."""

    @pydantic.model_validator(mode="before")
    @classmethod
    def _names_no_runner(cls, data: typing.Any) -> typing.Any:
        if isinstance(data, dict):
            named = sorted(key for key in ("substrate", "substrate_config", "runner") if key in data)
            if named:
                raise ValueError(
                    f"{', '.join(named)} cannot be set: Roboto chooses the runner. Container settings go in "
                    "'container'."
                )
        return data


class CreateVersionedActionRequest(pydantic.BaseModel):
    """Request payload to create an action together with its first release."""

    description: typing.Optional[str] = None
    """Detailed description of what the action does."""

    short_description: typing.Optional[str] = None
    """Brief description (max 140 characters) for display purposes."""

    tags: list[str] = pydantic.Field(default_factory=list)
    """Tags for categorizing and searching actions."""

    metadata: dict[str, typing.Any] = pydantic.Field(default_factory=dict)
    """Custom key-value metadata."""

    release: CreateReleaseRequest
    """The action's first release."""


class ActionExecutable(pydantic.BaseModel):
    """What a published release runs."""

    image_ref: typing.Optional[str] = None
    """Container image reference, pinned to a digest when the image is in Roboto's registry."""

    payload_ref: typing.Optional[str] = None
    """Content address of the release's code, ``sha256:<hex>``."""

    payload_content_type: typing.Optional[str] = None
    """Media type of the release's code."""


class ActionVersion(pydantic.BaseModel):
    """One immutable, numbered release of an action."""

    action_id: str
    """The action this release belongs to."""

    version: str
    """The version number, for example ``"1.2.3"``."""

    digest: str
    """Hash of the release's content."""

    runner: Runner
    """The runner the release's runs execute on, as Roboto chose it."""

    grants: list[str]
    """What the release's runs may do; see :py:attr:`CreateReleaseRequest.grants`."""

    executable: ActionExecutable
    """What the release runs."""

    parameters: list[ActionParameter] = pydantic.Field(default_factory=list)
    """Parameters each invocation may set."""

    shape: dict[str, typing.Any] = pydantic.Field(default_factory=dict)
    """Default resources per run, in :py:class:`ComputeShape`'s fields."""

    container: typing.Optional[ContainerParameters] = None
    """How the release's container starts; unset on a release that configures none."""

    timeout_s_default: typing.Optional[int] = None
    """Default run timeout in seconds. Unset, each run gets its organization's default."""

    requires_downloaded_inputs: bool = True
    """Whether a run's input files are downloaded before it starts."""

    output: typing.Optional[dict[str, typing.Any]] = None
    """Where runs collect their outputs, in :py:data:`OutputTarget`'s fields."""

    egress: typing.Optional[EgressPosture] = None
    """Default network posture for runs."""

    launch_requirements: typing.Optional[LaunchRequirements] = None
    """What an invocation needs for the code to work."""

    created: datetime.datetime
    """When the release was published."""

    created_by: str
    """Who published the release."""

    deleted: typing.Optional[datetime.datetime] = None
    """When the release was deleted; unset on a live release."""

    deleted_by: typing.Optional[str] = None
    """Who deleted the release; unset on a live release."""

    replaced_by: typing.Optional[str] = None
    """The version a deleted release's labels moved to."""
