# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

from __future__ import annotations

import base64
import datetime
import typing
import warnings

import pydantic

from ...compat import StrEnum
from .action_record import ActionParameter, ContainerParameters
from .launch_requirements import EgressPosture, LaunchRequirements, OutputChannel

DEFAULT_RELEASE_GRANTS: tuple[str, ...] = ("*:read",)
"""The grants a release states when its author names none: its runs may read, and change nothing."""


class Runner(StrEnum):
    """A runner an invocation of an action can execute on. Roboto chooses one for each invocation."""

    Light = "light"
    """The light runner: a lightweight virtual machine that runs the version's Python code in Roboto's Python
    environment."""

    Container = "container"
    """The container runner: a container started from the version's image, or from Roboto's Python image for a
    version that ships only Python code."""


class Arch(StrEnum):
    """A CPU architecture."""

    Arm64 = "arm64"
    X86_64 = "x86_64"


class ComputeShape(pydantic.BaseModel):
    """The resources each invocation of a version of an action gets by default.

    Roboto rounds a shape up to the nearest one the invocation's runner offers, or refuses it.

    Constructing a shape that sets ``gpu`` raises ``pydantic.ValidationError``: Roboto offers no GPU, and a version
    states a GPU need as :py:attr:`~roboto.domain.actions.LaunchRequirements.requires_gpu`.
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

    @pydantic.model_validator(mode="before")
    @classmethod
    def _names_no_gpu(cls, data: typing.Any) -> typing.Any:
        if isinstance(data, dict) and data.get("gpu") is not None:
            raise ValueError(_GPU_IN_SHAPE)
        return data


CONTAINER_RUNNER_SIZES: tuple[tuple[float, tuple[int, ...]], ...] = (
    (0.25, (512, 1024, 2048)),
    (0.5, tuple(range(1024, 5 * 1024, 1024))),
    (1, tuple(range(2 * 1024, 9 * 1024, 1024))),
    (2, tuple(range(4 * 1024, 17 * 1024, 1024))),
    (4, tuple(range(8 * 1024, 31 * 1024, 1024))),
    (8, tuple(range(16 * 1024, 61 * 1024, 4 * 1024))),
    (16, tuple(range(32 * 1024, 121 * 1024, 8 * 1024))),
)
"""Every size a run on the container runner gets: each vCPU count, smallest first, with the memory sizes in MiB it
comes with, smallest first."""


def container_runner_size(memory_mib: int, vcpu: typing.Optional[float] = None) -> typing.Optional[tuple[float, int]]:
    """Return the ``(vcpu, memory_mib)`` a run on the container runner gets for a shape, or ``None`` when none is
    that large.

    Roboto rounds the shape up to the smallest size in :py:data:`CONTAINER_RUNNER_SIZES` with at least ``vcpu``
    vCPUs, then to its smallest memory of at least ``memory_mib``.

    Args:
        memory_mib: Memory the shape asks for, in MiB.
        vcpu: vCPUs the shape asks for, or ``None`` when it names none.
    """
    for size_vcpu, size_memories_mib in CONTAINER_RUNNER_SIZES:
        if vcpu is not None and size_vcpu < vcpu:
            continue
        size_memory_mib = next((memory for memory in size_memories_mib if memory >= memory_mib), None)
        if size_memory_mib is not None:
            return size_vcpu, size_memory_mib
    return None


_GPU_IN_SHAPE = (
    "'gpu' cannot be set in a shape: Roboto offers no GPU. A version states a GPU need as "
    "'launch_requirements.requires_gpu'"
)
"""Why a shape that names a GPU is refused."""


class ReleaseExecutable(pydantic.BaseModel):
    """What a new release runs: a container image, Python code, or both.

    Code is sent as bytes; Roboto stores it and records the reference itself.

    Code without an image runs in Roboto's Python environment. Code with an image runs in that image, which must be
    one of these, or Roboto raises ``RobotoInvalidRequestException``:

    - The image of a live version that sets ``can_host_python_actions``, of one of the organization's actions or of
      one on the Action Hub.
    - The image of this version, when it sets ``can_host_python_actions`` itself.
    - The image that the action's latest version already runs its Python code in.
    - One of Roboto's own Python images.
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

    Versions are immutable and numbered. Publishing one never changes what an existing version runs. Roboto chooses
    the :py:class:`Runner` of each invocation; :py:attr:`ActionVersion.runners` lists the runners a version's
    invocations may run on.

    Constructing a request that sets ``egress``, ``requires_downloaded_inputs`` or ``output`` raises
    ``pydantic.ValidationError``: whether runs reach the internet, whether their inputs are downloaded first, and where
    their outputs go are stated in ``launch_requirements``, and a version has no default output.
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
    directory. Setting it runs every invocation of the version on the container runner."""

    launch_requirements: LaunchRequirements
    """What the code needs for an invocation to work: where its outputs go, whether it reaches the internet, and
    whether it needs a GPU, which Roboto does not offer; optionally, which inputs it reads and whether they are
    downloaded first."""

    can_host_python_actions: bool = False
    """Whether the version's image can run other actions' Python code: it has ``python3``, version 3.9 or later, on
    its ``PATH``. Setting it without an ``executable.image_ref`` raises
    :py:class:`~roboto.exceptions.RobotoContradictoryActionVersionException`. Roboto lists the image of a version that
    sets it among the images a Python action can run in."""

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
            moved = [f"'{key}' {where}" for key, where in _MOVED_RELEASE_FIELDS.items() if key in data]
            if moved:
                raise ValueError("; ".join(moved))
        return data


_MOVED_RELEASE_FIELDS = {
    "egress": "cannot be set here: state it as 'launch_requirements.egress'",
    "requires_downloaded_inputs": "cannot be set here: state it as 'launch_requirements.staged_inputs'",
    "output": (
        "cannot be set: a version of an action has no default output. State where outputs go as "
        "'launch_requirements.output'"
    ),
}
"""Each field that ``CreateReleaseRequest`` refuses, mapped to the error text that names where to state it."""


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

    runners: list[Runner]
    """The runners an invocation of this version may run on: ``[Runner.Light, Runner.Container]`` or
    ``[Runner.Container]``.

    Roboto lists the light runner, where it offers one, for a version that meets every condition below:

    - It ships Python code and no image, and sets no ``container``.
    - It needs no inputs downloaded before it starts, and does not require its outputs in a dataset.
    - It needs nothing the light runner lacks, such as internet access.
    - Its default shape and timeout fit the light runner.

    Roboto then runs each invocation on the light runner unless the invocation asks for more than it offers: more
    vCPU, memory or disk, a timeout longer than the light runner allows, or outputs uploaded into a dataset. Such an
    invocation runs on the container runner, so one version may run on arm64 for one invocation and on x86_64 for
    another."""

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

    launch_requirements: LaunchRequirements
    """What an invocation needs for the code to work."""

    can_host_python_actions: bool = False
    """Whether the version's image can run other actions' Python code; see
    ``CreateReleaseRequest.can_host_python_actions``. ``executable.image_ref`` is pinned to the image's digest
    when the image is in Roboto's registry. An image in another registry keeps the tag it was published with, and
    that registry may later point the tag at other content."""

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

    @property
    def runner(self) -> Runner:
        """Deprecated. The first of :py:attr:`runners`.

        An invocation runs on this runner unless it asks for more than the runner offers. Read :py:attr:`runners`
        instead. Reading it issues a ``DeprecationWarning``.
        """
        _warn_deprecated("ActionVersion.runner", "ActionVersion.runners")
        return self.runners[0]

    @property
    def egress(self) -> EgressPosture:
        """Deprecated. Whether the version's runs reach the public internet.

        Read ``launch_requirements.egress`` instead. Reading it issues a ``DeprecationWarning``.
        """
        _warn_deprecated("ActionVersion.egress", "ActionVersion.launch_requirements.egress")
        return self.launch_requirements.egress

    @property
    def requires_downloaded_inputs(self) -> bool:
        """Deprecated. Whether a run's input files are downloaded before it starts.

        Read ``launch_requirements.staged_inputs`` instead. Reading it issues a ``DeprecationWarning``.
        """
        _warn_deprecated("ActionVersion.requires_downloaded_inputs", "ActionVersion.launch_requirements.staged_inputs")
        return bool(self.launch_requirements.staged_inputs)

    @property
    def output(self) -> typing.Optional[dict[str, typing.Any]]:
        """Deprecated. ``{"kind": "artifacts"}`` when the version requires its outputs kept as artifacts, else ``None``.

        Read ``launch_requirements.output`` instead. Reading it issues a ``DeprecationWarning``.
        """
        _warn_deprecated("ActionVersion.output", "ActionVersion.launch_requirements.output")
        if self.launch_requirements.output is OutputChannel.Artifacts:
            return {"kind": OutputChannel.Artifacts.value}
        return None


def _warn_deprecated(name: str, replacement: str) -> None:
    warnings.warn(f"{name} is deprecated; read {replacement} instead.", DeprecationWarning, stacklevel=3)
