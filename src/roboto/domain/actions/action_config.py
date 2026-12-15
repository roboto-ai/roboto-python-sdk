# Copyright (c) 2025 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import pathlib
import typing
import warnings

import pydantic
from pydantic import ConfigDict

from .action_record import (
    ActionParameter,
    ActionReference,
    ComputeRequirements,
    ContainerParameters,
)
from .action_version import (
    ComputeShape,
    CreateReleaseRequest,
    CreateVersionedActionRequest,
    ReleaseExecutable,
)
from .launch_requirements import (
    EgressPosture,
    LaunchRequirements,
    OutputChannel,
    fill_unstated_launch_requirements,
)

CPU_UNITS_PER_VCPU = 1024
"""A v1 file's ``compute_requirements.vCPU`` counts CPU units; a release counts vCPUs."""

V1_GRANTS = ("*:*", "credential:read")
"""What runs of an action created from a v1 file may do unless the file names ``grants``: every ordinary
operation, and reading the organization's secrets. Every action had these grants before releases named their own."""

V1_FIELDS = (
    "compute_requirements",
    "container_parameters",
    "docker_config",
    "grants",
    "image_uri",
    "inherits",
    "parameters",
    "requires_downloaded_inputs",
    "timeout",
)
"""Fields only a v1 file may set. Every later schema states what its action runs inside ``release`` instead."""

SUPPORTED_SCHEMA_VERSIONS = (1, 2, 3)
"""Values of ``schema_version`` the SDK reads. ``3`` is the current schema."""

CURRENT_SCHEMA_VERSION = SUPPORTED_SCHEMA_VERSIONS[-1]
"""The ``schema_version`` of the current schema, which ``roboto actions init`` templates and new files should use."""

_SUBSTRATES = ("fargate", "microvm")
_CONTAINER_FIELDS = ("entry_point", "command", "env_vars", "workdir")


class ActionConfigExecutable(ReleaseExecutable):
    """What a file's release runs: a container ``image_ref``, or a Python file named by its path.

    The Python file is read when the action is created and sent as the release's ``payload``. The executable
    may name neither when ``roboto actions create --image`` or ``--payload`` supplies the code, as it must
    for a template whose image is pushed at deploy time.
    """

    python: typing.Optional[str] = None
    """Path to a Python file, relative to the ``action.json`` that names it."""

    # Named like ReleaseExecutable's validator so that it replaces that one, which would refuse an executable
    # naming neither an image nor a payload.
    @pydantic.model_validator(mode="after")
    def _names_something(self) -> "ActionConfigExecutable":
        if self.payload is not None:
            raise ValueError("an action.json names its code with 'python', a path to the file, not 'payload'")
        return self


class ActionConfigRelease(CreateReleaseRequest):
    """A file's ``release``: :py:class:`CreateReleaseRequest`, with ``grants`` required and the executable allowed to
    name a Python file."""

    grants: list[str] = pydantic.Field(min_length=1)
    """What the release's runs may do, as ``entity:verb`` grants. Required in a file, so that what an
    action may do is always written down beside it; see :py:attr:`CreateReleaseRequest.grants`."""

    executable: ActionConfigExecutable = pydantic.Field(default_factory=ActionConfigExecutable)
    """What the release runs. Omitted, or naming neither ``image_ref`` nor ``python``, the code must come
    from the command line."""


class DockerImageConfig(pydantic.BaseModel):
    """Settings for building an action's container image from a Dockerfile.

    Carried in ``ActionConfig.docker_config``. Import it from ``roboto.domain.actions.action_config``.
    """

    dockerfile: pathlib.Path = pathlib.Path.cwd() / "Dockerfile"
    """Path to the Dockerfile.

    Defaults to ``Dockerfile`` in the directory the process was in when ``roboto`` was imported.
    """

    context: pathlib.Path = pathlib.Path.cwd()
    """Build context directory. Defaults to the directory the process was in when ``roboto`` was imported."""

    build_args: dict[str, str] = pydantic.Field(default_factory=dict)
    """Build arguments, keyed by name, as ``docker build --build-arg`` takes them."""


class ActionConfig(pydantic.BaseModel):
    """An ``action.json`` file: what ``roboto actions create --from-file`` creates an action from, what
    ``roboto actions invoke-local`` runs, and what ``roboto actions init`` templates.

    Three schemas share the file, told apart by ``schema_version``:

    - v3 (``"schema_version": 3``), the current schema, is the body of ``POST /v1/actions/<name>``
      (:py:class:`CreateVersionedActionRequest`) as a file: ``name``, ``description``, ``short_description``,
      ``tags``, ``metadata``, and ``release``, an :py:class:`ActionConfigRelease`. The field names and units
      are the API's. A release that names ``substrate``, ``substrate_config`` or ``runner`` is refused: Roboto
      chooses the runner. The release's launch requirements read as follows:

      - ``staged_inputs`` and ``egress`` may be stated in ``launch_requirements``, or beside it as
        ``requires_downloaded_inputs`` and ``egress``, as SDK 0.68 wrote them. Stating one both ways with different
        values is refused.
      - ``launch_requirements.staged_inputs``, ``.output``, ``.egress`` and ``.requires_gpu`` may be left out.
        ``staged_inputs`` is then ``false``, ``output`` is ``invocation_chooses``, ``egress`` is ``deny_all``, and
        ``requires_gpu`` is ``false``.
      - A ``shape`` that sets ``gpu`` is refused: Roboto offers no GPU, and a GPU need is stated as
        ``launch_requirements.requires_gpu``.
      - An ``output`` beside ``launch_requirements``, as SDK 0.68 wrote it, is dropped with a ``UserWarning``, since a
        version has no default output. ``{"kind": "artifacts"}`` becomes ``launch_requirements.output``
        ``artifacts`` when the release states no ``launch_requirements.output``; one that names a dataset is
        refused. ``launch_requirements.payload`` is dropped with a ``UserWarning`` too.
    - v2 (``"schema_version": 2``) reads as v3 does, and also accepts a release written for SDK 0.66, which
      named ``substrate`` (``"fargate"`` or ``"microvm"``) and ``substrate_config``. Reading such a file emits a
      ``UserWarning`` and translates the release: ``substrate`` is ignored, the ``entry_point``, ``command``,
      ``env_vars`` and ``workdir`` of a ``"fargate"`` ``substrate_config`` become ``container``, and a
      ``"fargate"`` release that leaves ``requires_downloaded_inputs`` out gets ``True``, as SDK 0.66 sent
      for it, and one that leaves ``egress`` out gets ``open``, the internet access it ran with. A ``"microvm"``
      release that leaves them out gets ``false`` and ``deny_all``, as a v3 release does. A release that names
      both ``container`` and ``substrate_config`` is refused, and so is ``runner``.
    - v1 (no ``schema_version``, or ``1``) is the legacy schema, which describes a container. The SDK
      translates it as Roboto translates an action created through ``POST /v1/actions``, so a v1 file
      creates the action it always did, internet access and downloaded inputs included.

    A field from another schema is refused. Unknown fields are ignored.
    """

    schema_version: typing.Optional[int] = None
    """``3`` for the current schema, ``2`` for the one SDK 0.66 and 0.67 wrote, and absent or ``1`` for the legacy
    one."""

    # Required
    name: str
    """Human-readable name of the action, unique within its organization."""

    # Optional, every schema
    description: typing.Optional[str] = None
    """Human-readable description of the action."""

    short_description: typing.Optional[str] = None
    """Brief description of the action.

    At most 140 characters (:py:const:`~roboto.domain.actions.action.SHORT_DESCRIPTION_LENGTH`).
    """

    tags: list[str] = pydantic.Field(default_factory=list)
    """Tags to set on the action. Defaults to none."""

    metadata: dict[str, typing.Any] = pydantic.Field(default_factory=dict)
    """Key-value metadata to set on the action."""

    # v2 and v3 only
    release: typing.Optional[ActionConfigRelease] = None
    """The release to publish. Required in a v2 or v3 file."""

    # v1 only
    compute_requirements: typing.Optional[ComputeRequirements] = None
    """CPU, memory and storage for each invocation of the action.

    ``None`` uses the defaults of :py:class:`~roboto.domain.actions.ComputeRequirements`.
    """

    container_parameters: typing.Optional[ContainerParameters] = None
    """Command, entry point, environment variables and working directory for the action's container.

    ``None`` sets none of them.
    """

    grants: typing.Optional[list[str]] = None
    """What the action's runs may do in Roboto, as ``entity:verb`` grants. Unset, they may perform every ordinary
    operation and read the organization's secrets: ``["*:*", "credential:read"]``."""

    inherits: typing.Optional[ActionReference] = None
    """Deprecated. Action this action inherits its configuration from.

    Roboto rejects a request to create or update an action that sets it.
    """

    parameters: list[ActionParameter] = pydantic.Field(default_factory=list)
    """Parameters that an invocation of the action can give values for. Defaults to none."""

    requires_downloaded_inputs: typing.Optional[bool] = None
    """Whether Roboto downloads an invocation's input files before the action runs. ``None`` means ``True``."""

    timeout: typing.Optional[int] = None
    """Default run timeout in minutes. Unset, each run gets its organization's default."""

    # Mutually exclusive, v1 only
    docker_config: typing.Optional[DockerImageConfig] = None
    """How to build the action's container image from a local Dockerfile. Cannot be set with ``image_uri``.

    ``roboto actions create`` does not build images, and exits with an error when this is set. Build the image with
    ``docker``, push it with ``roboto images push``, and set ``image_uri`` instead. ``roboto actions invoke-local``
    ignores this field and builds the ``Dockerfile`` in the action's directory.
    """

    image_uri: typing.Optional[str] = None
    """URI of the container image the action runs, already pushed to a registry Roboto can pull from.

    Becomes the action's :py:attr:`~roboto.domain.actions.ActionRecord.uri`. Cannot be set with ``docker_config``.
    """

    @classmethod
    def from_file(cls, path: pathlib.Path) -> "ActionConfig":
        """Read an action configuration from a JSON file, such as ``action.json``.

        Reading a file emits a ``UserWarning`` for each field of its release that is dropped, and for a
        ``schema_version`` 2 release written for SDK 0.66.

        Args:
            path: Path to the JSON file.

        Raises:
            FileNotFoundError: No file exists at ``path``.
            pydantic.ValidationError: The file is not valid JSON, does not match this model, or sets both
                ``docker_config`` and ``image_uri``.
        """
        if not path.exists():
            raise FileNotFoundError(f"{path.name} not found: {path}")
        return cls.model_validate_json(path.read_text())

    @property
    def effective_schema_version(self) -> int:
        """The schema the file is written in: ``1``, ``2`` or ``3``."""
        return self.schema_version if self.schema_version is not None else 1

    @pydantic.model_validator(mode="before")
    def enforce_invariants(cls, values: typing.Any) -> typing.Any:
        """Reject a file that mixes schemas, names an unknown schema, or sets both ``docker_config`` and
        ``image_uri``, and state a v2 or v3 release's launch requirements in ``launch_requirements``."""
        if not isinstance(values, dict):
            return values
        schema_version = values.get("schema_version")
        if schema_version is not None and schema_version not in SUPPORTED_SCHEMA_VERSIONS:
            raise ValueError(
                f"schema_version {schema_version!r} is not one this SDK reads; it reads 1, 2 and 3. Use 3, or omit "
                "it for the legacy schema"
            )
        if schema_version in (2, 3):
            # A key holding None or an empty collection is unset: a dumped and re-validated config carries
            # every field, at its default.
            v1_fields = sorted(field for field in V1_FIELDS if values.get(field) not in (None, [], {}))
            if v1_fields:
                raise ValueError(
                    f"a schema_version {schema_version} action.json states what it runs inside 'release', so "
                    f"{v1_fields} do not belong at its top level"
                )
            if values.get("release") is None:
                raise ValueError(f"a schema_version {schema_version} action.json must have a 'release'")
            if schema_version == 2 and isinstance(values["release"], dict):
                values = {**values, "release": _release_without_substrate(values["release"])}
            if isinstance(values["release"], dict):
                values = {**values, "release": _release_with_launch_requirements(values["release"])}
        elif values.get("release") is not None:
            raise ValueError(
                f"'release' needs \"schema_version\": {CURRENT_SCHEMA_VERSION}; a legacy action.json has none"
            )
        if values.get("docker_config") and values.get("image_uri"):
            raise ValueError(
                "'docker_config' and 'image_uri' are mutually exclusive configuration options. "
                "Use 'docker_config' to build a Docker image from a local Dockerfile, "
                "or 'image_uri' to reference a Docker image already pushed to a registry "
                "accessible by the Roboto Platform."
            )
        return values

    def to_create_request(self, base_dir: pathlib.Path) -> CreateVersionedActionRequest:
        """Return the ``POST /v1/actions/<name>`` body this file describes.

        Args:
            base_dir: The directory holding the file, which a release executable's ``python`` path is relative to.

        Raises:
            ValueError: A v1 file names no ``image_uri``, or another file's release names no executable;
                Roboto needs one to create an action.
            OSError: The file's release names a Python file that cannot be read.
        """
        return CreateVersionedActionRequest(
            description=self.description,
            short_description=self.short_description,
            tags=self.tags,
            metadata=self.metadata,
            release=self.__release_request(self.release, base_dir) if self.release is not None else self.__v1_release(),
        )

    def __v1_release(self) -> CreateReleaseRequest:
        """Translate the legacy fields as Roboto translates an action created through ``POST /v1/actions``.

        CPU units become vCPUs, minutes become seconds, parameters are sorted by name, and the container settings
        become the release's ``container``. The launch requirements are those Roboto gives such an action: inputs
        downloaded unless ``requires_downloaded_inputs`` is ``False``, each invocation choosing where its outputs go,
        the public internet reachable, and no GPU.
        """
        if self.image_uri is None:
            raise ValueError("this action.json names no image_uri; an action needs an image to be created from it")
        compute = self.compute_requirements or ComputeRequirements()
        container = self.container_parameters or ContainerParameters()
        return CreateReleaseRequest(
            executable=ReleaseExecutable(image_ref=self.image_uri),
            shape=ComputeShape(
                vcpu=compute.vCPU / CPU_UNITS_PER_VCPU, memory_mib=compute.memory, storage_gib=compute.storage
            ),
            timeout_s_default=self.timeout * 60 if self.timeout is not None else None,
            grants=list(self.grants) if self.grants is not None else list(V1_GRANTS),
            parameters=sorted(self.parameters, key=lambda parameter: parameter.name),
            container=ContainerParameters(
                entry_point=container.entry_point,
                command=container.command,
                workdir=container.workdir,
                env_vars=container.env_vars or {},
            ),
            launch_requirements=LaunchRequirements(
                staged_inputs=self.requires_downloaded_inputs is not False,
                output=OutputChannel.InvocationChooses,
                egress=EgressPosture.Open,
                requires_gpu=False,
            ),
        )

    @staticmethod
    def __release_request(release: ActionConfigRelease, base_dir: pathlib.Path) -> CreateReleaseRequest:
        executable = release.executable
        if executable.image_ref is None and executable.python is None:
            raise ValueError(
                "this action.json's release names no executable; set release.executable.image_ref or "
                "release.executable.python"
            )
        return CreateReleaseRequest.model_validate(
            {
                # A field the file leaves out stays out of the request, so Roboto picks its default.
                **release.model_dump(exclude={"executable"}, exclude_unset=True),
                "executable": ReleaseExecutable(
                    image_ref=executable.image_ref,
                    payload=(base_dir / executable.python).read_bytes() if executable.python is not None else None,
                    payload_content_type=executable.payload_content_type,
                ),
            }
        )

    model_config = ConfigDict(extra="ignore")


def _release_without_substrate(release: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Return a v2 file's release with SDK 0.66's ``substrate`` and ``substrate_config`` translated away.

    ``ActionConfig`` describes the translation. A release that names neither is returned as it is; any other emits
    a ``UserWarning`` describing what was translated.
    """
    named = [key for key in ("substrate", "substrate_config") if key in release]
    if not named:
        return release
    substrate = release.get("substrate")
    if substrate is not None and substrate not in _SUBSTRATES:
        raise ValueError(f"release.substrate must be 'fargate' or 'microvm', not {substrate!r}")
    substrate_config = release.get("substrate_config")
    if substrate_config is not None and release.get("container") is not None:
        raise ValueError(
            "release sets both 'container' and 'substrate_config'; put the container settings in 'container' only"
        )

    translated = {key: value for key, value in release.items() if key not in named}
    moved_container = False
    if substrate_config is not None:
        if not isinstance(substrate_config, dict):
            raise ValueError("release.substrate_config must be an object")
        kind = substrate_config.get("substrate", substrate)
        if kind not in _SUBSTRATES:
            raise ValueError("release.substrate_config.substrate must be 'fargate' or 'microvm'")
        # A "microvm" substrate_config has no settings, so it is dropped.
        if kind == "fargate":
            translated["container"] = {
                key: substrate_config[key] for key in _CONTAINER_FIELDS if key in substrate_config
            }
            moved_container = True
    # A "microvm" release that left this out is filled with false, as a v3 release is, so Roboto may run it on the
    # light runner.
    downloads_inputs = substrate == "fargate" and release.get("requires_downloaded_inputs") is None
    if downloads_inputs:
        translated["requires_downloaded_inputs"] = True
    # A "fargate" release ran with internet access under SDK 0.66. A "microvm" one is filled with deny_all, as a v3
    # release is.
    stated_requirements = release.get("launch_requirements") or {}
    opens_egress = (
        substrate == "fargate" and release.get("egress") is None and stated_requirements.get("egress") is None
    )
    if opens_egress:
        translated["egress"] = EgressPosture.Open.value

    named_text = " and ".join(f"'{key}'" for key in named)
    message = [
        f"{named_text} in this schema_version 2 action.json's release {'are' if len(named) > 1 else 'is'} "
        "ignored: Roboto chooses the runner."
    ]
    if moved_container:
        message.append("The container settings in 'substrate_config' are sent as 'container'.")
    if downloads_inputs:
        message.append("'requires_downloaded_inputs' is sent as true, which SDK 0.66 assumed when a file left it out.")
    if opens_egress:
        message.append("'egress' is sent as open, the internet access such a release ran with under SDK 0.66.")
    fixes = [f'set "schema_version": {CURRENT_SCHEMA_VERSION}', f"remove {named_text}"]
    if moved_container:
        fixes.append("move the container settings into 'container'")
    if downloads_inputs:
        fixes.append("set 'launch_requirements.staged_inputs': true")
    if opens_egress:
        fixes.append("set 'launch_requirements.egress': \"open\"")
    message.append(f"To stop this warning, {', '.join(fixes[:-1])} and {fixes[-1]}.")
    warnings.warn(" ".join(message), UserWarning, stacklevel=2)
    return translated


def _release_with_launch_requirements(release: dict[str, typing.Any]) -> dict[str, typing.Any]:
    """Return a v2 or v3 file's release with every launch requirement stated in ``launch_requirements``.

    ``ActionConfig`` describes how each is read and filled. A ``UserWarning`` names each field that is dropped.
    """
    requirements = dict(release.get("launch_requirements") or {})
    translated = {key: value for key, value in release.items() if key not in ("requires_downloaded_inputs", "egress")}
    # Each dropped field, mapped to the reason the warning gives for dropping it.
    dropped: dict[str, str] = {}
    if requirements.pop("payload", None) is not None:
        dropped["launch_requirements.payload"] = "Roboto reads it from the executable"

    for beside, requirement in (("requires_downloaded_inputs", "staged_inputs"), ("egress", "egress")):
        value = release.get(beside)
        if value is None:
            continue
        if requirements.get(requirement) is not None and requirements[requirement] != value:
            raise ValueError(
                f"release sets '{beside}' to {value!r} and 'launch_requirements.{requirement}' to "
                f"{requirements[requirement]!r}; state it once, as 'launch_requirements.{requirement}'"
            )
        requirements[requirement] = value

    output = release.get("output")
    if isinstance(output, dict) and output.get("kind") == "dataset":
        raise ValueError(
            "release.output names a dataset, and a version of an action cannot collect into a fixed dataset; remove "
            "'output' and set 'launch_requirements.output' to \"dataset\", which collects into the dataset each "
            "invocation names"
        )

    fixes: list[str] = []
    if output is not None:
        if isinstance(output, dict) and output.get("kind") == "artifacts" and requirements.get("output") is None:
            requirements["output"] = OutputChannel.Artifacts.value
            dropped["output"] = "it is sent as the requirement 'launch_requirements.output': \"artifacts\""
            fixes.append("set 'launch_requirements.output' to \"artifacts\"")
        else:
            dropped["output"] = "a version has no default output"
    translated.pop("output", None)

    translated["launch_requirements"] = fill_unstated_launch_requirements(requirements)

    if dropped:
        fixes.insert(0, f"remove {' and '.join(repr(field) for field in dropped)}")
        warnings.warn(
            "This action.json's release states "
            + "; ".join(f"'{field}', which is dropped: {reason}" for field, reason in dropped.items())
            + f". To stop this warning, {' and '.join(fixes)}.",
            UserWarning,
            stacklevel=2,
        )
    return translated
