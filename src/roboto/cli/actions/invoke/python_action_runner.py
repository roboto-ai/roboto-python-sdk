# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import dataclasses
import enum
import json
import os
import pathlib
import subprocess
import sys
import typing
import uuid

from ....config import RobotoConfig
from ....domain.actions import (
    ActionConfigRelease,
    Arch,
    ComputeShape,
    EgressPosture,
    InvocationUploadDestination,
    OutputChannel,
    Runner,
)
from ....domain.actions.action_version import container_runner_size
from ....env import RobotoEnvKey
from ....exceptions import RobotoNotFoundException
from ....http import RobotoClient
from .docker_action_runner import action_environment
from .python_environment import python_environment_image
from .topic_data_cache import TopicDataCacheMount
from .workspace import Workspace

_SCRIPT_PATH = "/roboto/action/main.py"
"""Where the action's Python file is mounted, read-only, in the container."""

_PYTHON = "/usr/local/bin/python3"
"""Interpreter of Roboto's Python environment, which Roboto runs a Python action's file with."""

TIMED_OUT_EXIT_CODE = 124
"""Exit code of a run killed at its timeout, the one ``timeout(1)`` uses."""

NETWORKS: tuple[str, ...] = ("bridge", "none", "host")
"""Docker networks ``--network`` accepts."""


_ARM64_ONLY = frozenset({Arch.Arm64})
_NO_INTERNET_ACCESS = frozenset({EgressPosture.DenyAll})
_ARTIFACTS_ONLY = frozenset(channel for channel in OutputChannel if channel is not OutputChannel.Dataset)

_E = typing.TypeVar("_E", bound=enum.Enum)


def _known(kind: type[_E], values: typing.Optional[list[str]], fallback: frozenset[_E]) -> frozenset[_E]:
    """Read a published list of enum values, skipping any this SDK does not know, or ``fallback`` when it is absent."""
    if values is None:
        return fallback
    known = {member.value: member for member in kind}
    return frozenset(known[value] for value in values if value in known)


@dataclasses.dataclass(frozen=True)
class LightRunnerLimits:
    """What the light runner offers, as the Roboto deployment the CLI talks to reports it in ``launch-capabilities``.

    A field the deployment does not report takes its default here, which describes the light runner of Roboto's
    cloud: arm64 only, no storage, no GPU, no internet access, and outputs kept only as run artifacts.
    """

    vcpu: typing.Optional[float]
    """Most vCPUs a run gets, or ``None`` where the deployment reports no vCPU setting, which refuses any stated
    vCPU."""

    memory_mib: int
    """Most memory a run gets, in MiB."""

    timeout_s: int
    """Longest a run may take, in seconds."""

    architectures: frozenset[Arch] = _ARM64_ONLY
    """Every architecture a run may ask for."""

    storage_max_gib: typing.Optional[int] = None
    """Most storage a run may ask for, in GiB, or ``None`` where the light runner has no storage setting, which
    refuses any stated storage."""

    supports_gpu: bool = False
    """Whether a run may have a GPU."""

    egress_postures: frozenset[EgressPosture] = _NO_INTERNET_ACCESS
    """Every internet access posture a run may ask for."""

    output_channels: frozenset[OutputChannel] = _ARTIFACTS_ONLY
    """Every output requirement a release may state and still run here."""

    @staticmethod
    def fetch(roboto_client: RobotoClient, org_id: str) -> typing.Optional["LightRunnerLimits"]:
        """Fetch what the light runner offers from Roboto.

        Returns ``None`` where the deployment offers no light runner or cannot launch actions at all.

        Args:
            roboto_client: Client the request is made with.
            org_id: ID of the organization the request is made in.
        """
        try:
            capabilities = roboto_client.get("v1/actions/launch-capabilities", caller_org_id=org_id).to_dict(
                json_path=["data"]
            )
        except RobotoNotFoundException:
            return None
        for runner in capabilities.get("runners", []):
            if runner.get("runner") == Runner.Light.value:
                shape = runner["shape"]
                return LightRunnerLimits(
                    vcpu=shape.get("vcpu_max"),
                    memory_mib=shape["memory_max_mib"],
                    timeout_s=runner["timeout_max_s"],
                    architectures=_known(Arch, shape.get("architectures"), _ARM64_ONLY),
                    storage_max_gib=shape.get("storage_max_gib"),
                    supports_gpu=shape.get("supports_gpu", False),
                    egress_postures=_known(EgressPosture, runner.get("egress_postures"), _NO_INTERNET_ACCESS),
                    output_channels=_known(OutputChannel, runner.get("output_channels"), _ARTIFACTS_ONLY),
                )
        return None


def release_light_runner_refusals(release: ActionConfigRelease, light_runner: LightRunnerLimits) -> list[str]:
    """Name every reason the light runner may run no invocation of this release, or none.

    Decides as Roboto decides when it chooses a runner, from the light runner as ``launch-capabilities`` reports it.
    A release that ships an image gets that one reason. Otherwise staged inputs, a dataset output requirement and
    container settings each rule the light runner out, and so do a default shape or default timeout larger than the
    light runner's, and internet access or a GPU it does not offer. A release refused here runs every invocation on
    the container runner, whatever the invocation asks for. Each reason completes "The light runner can't run this
    release because", in Roboto's words.

    Args:
        release: ``release`` from ``action.json``.
        light_runner: What the light runner offers.
    """
    if release.executable.image_ref is not None:
        return ["it runs a custom container"]
    requirements = release.launch_requirements
    reasons: list[str] = []
    if requirements.staged_inputs is True:
        reasons.append("it downloads its inputs before it starts")
    if requirements.output is OutputChannel.Dataset:
        reasons.append("it uploads its outputs into a dataset")
    if release.container is not None:
        reasons.append("it sets container settings (entry point, command, environment variables or working directory)")
    reasons.extend(_size_refusals(release.shape, light_runner, by_default=True))
    if release.timeout_s_default is not None and release.timeout_s_default > light_runner.timeout_s:
        reasons.append(
            f"its default timeout of {_duration(release.timeout_s_default)} is longer than the light runner's "
            f"{_duration(light_runner.timeout_s)}"
        )
    if requirements.requires_gpu and not light_runner.supports_gpu:
        reasons.append("it needs a GPU but the light runner has none")
    if requirements.egress not in light_runner.egress_postures:
        if requirements.egress is EgressPosture.Open:
            reasons.append("it needs internet access but the light runner offers none on this deployment")
        else:
            reasons.append(
                "it must run without internet access but the light runner always has internet access on this deployment"
            )
    return reasons


def invocation_light_runner_refusals(
    shape: ComputeShape,
    stated_timeout_s: typing.Optional[int],
    uploads_into_dataset: bool,
    light_runner: LightRunnerLimits,
) -> list[str]:
    """Name every reason one run's own settings do not fit the light runner, or none.

    Decides as Roboto decides when it chooses a runner. It judges only a release that
    :py:func:`release_light_runner_refusals` lets the light runner run. Each reason completes "It runs on
    the container runner because", in Roboto's words.

    Args:
        shape: The run's shape: the release's default with ``--cpus`` and ``--memory`` laid over it.
        stated_timeout_s: ``--run-timeout``, or ``None`` when it is not given. An unstated timeout never rules the
            light runner out, since Roboto shortens the default to the light runner's longest run.
        uploads_into_dataset: Whether the run's outputs go into a dataset.
        light_runner: What the light runner offers.
    """
    reasons = _size_refusals(shape, light_runner, by_default=False)
    if stated_timeout_s is not None and stated_timeout_s > light_runner.timeout_s:
        reasons.append(
            f"its timeout of {_duration(stated_timeout_s)} is longer than the light runner's "
            f"{_duration(light_runner.timeout_s)}"
        )
    if uploads_into_dataset and OutputChannel.Dataset not in light_runner.output_channels:
        reasons.append("it uploads its outputs into a dataset")
    return reasons


def _size_refusals(shape: ComputeShape, light_runner: LightRunnerLimits, *, by_default: bool) -> list[str]:
    """Name each way ``shape`` asks for more than the light runner has, in Roboto's words."""
    by = " by default" if by_default else ""
    reasons: list[str] = []
    if shape.vcpu is not None and (light_runner.vcpu is None or shape.vcpu > light_runner.vcpu):
        has = "no vCPU setting" if light_runner.vcpu is None else f"{light_runner.vcpu:g} vCPU"
        reasons.append(f"it asks for {shape.vcpu:g} vCPU{by} but the light runner has {has}")
    if shape.memory_mib > light_runner.memory_mib:
        reasons.append(
            f"it asks for {_memory(shape.memory_mib)} of memory{by} but the light runner has "
            f"{_memory(light_runner.memory_mib)}"
        )
    storage_max_gib = light_runner.storage_max_gib
    if shape.storage_gib is not None and (storage_max_gib is None or shape.storage_gib > storage_max_gib):
        has = "no storage setting" if storage_max_gib is None else f"at most {storage_max_gib} GiB"
        reasons.append(f"it asks for {shape.storage_gib} GiB of storage{by} but the light runner has {has}")
    if shape.arch is not None and shape.arch not in light_runner.architectures:
        offered = " or ".join(sorted(arch.value for arch in light_runner.architectures))
        reasons.append(f"it needs the {shape.arch.value} architecture but the light runner has {offered} only")
    return reasons


def _duration(seconds: int) -> str:
    """Word a timeout in whole minutes, or in seconds when it is not a whole number of minutes, as Roboto does."""
    if seconds % 60:
        return f"{seconds} seconds"
    minutes = seconds // 60
    return f"{minutes} minute" if minutes == 1 else f"{minutes} minutes"


def _memory(memory_mib: int) -> str:
    """Word memory in GiB, or in MiB when it is not a whole quarter of a GiB, as Roboto does."""
    if memory_mib % 256:
        return f"{memory_mib} MiB"
    return f"{memory_mib / 1024:g} GiB"


def _joined(reasons: typing.Sequence[str]) -> str:
    """Join reasons into one clause, with commas and a final "and", as Roboto lists them."""
    if len(reasons) < 2:
        return "".join(reasons)
    return f"{', '.join(reasons[:-1])} and {reasons[-1]}"


@dataclasses.dataclass(frozen=True)
class RunLimits:
    """Limits on the container, as close to a run on Roboto as the command-line flags leave them."""

    cpus: typing.Optional[float] = None
    """CPUs the container may use; ``None`` leaves Docker's default, every CPU."""

    memory_mib: typing.Optional[int] = None
    """Memory the container may use; ``None`` leaves it unlimited."""

    timeout_s: typing.Optional[int] = None
    """How long the run may take before it is killed; ``None`` lets it run until it exits."""

    network: str = "bridge"
    """Docker network the container joins."""

    container_runner_reasons: tuple[str, ...] = ()
    """Why the run gets the container runner's limits rather than the light runner's, in Roboto's words. Empty when
    it gets the light runner's, or when the deployment reports no light runner."""


def run_limits(
    light_runner: typing.Optional[LightRunnerLimits],
    release: ActionConfigRelease,
    dataset_id: typing.Optional[str] = None,
    upload_destination: typing.Optional[InvocationUploadDestination] = None,
    cpus: typing.Optional[float] = None,
    memory_mib: typing.Optional[int] = None,
    resource_limits: bool = True,
    timeout_s: typing.Optional[int] = None,
    network: typing.Optional[str] = None,
) -> RunLimits:
    """Decide the container's limits: each flag the caller gave, else what the run would get on Roboto.

    The run gets the limits of the runner that Roboto would run the same invocation on, chosen as Roboto chooses it:
    the light runner when the release passes :py:func:`release_light_runner_refusals` and the run's own settings pass
    :py:func:`invocation_light_runner_refusals`, else the container runner. No flag moves a release that the light
    runner refuses onto it. The run's own settings are:

    - ``--cpus`` and ``--memory``, laid over ``release.shape``.
    - ``--run-timeout``, when it is above ``0``.
    - For an ``invocation_chooses`` output requirement, whether the outputs go into a dataset: the one ``--output``
      names, or, when ``--output`` is not given, the ``--dataset`` the run is on.

    On the light runner the defaults are its largest size and the release's own timeout, or its longest run when the
    release sets none. On the container runner they are the smallest container runner size that holds
    ``release.shape`` with ``--cpus`` and ``--memory`` laid over it
    (:py:func:`~roboto.domain.actions.action_version.container_runner_size`), and the release's own timeout, or none.
    ``timeout_s`` of ``0``, like ``resource_limits=False`` for CPU and memory, lifts that limit.

    The network defaults to Docker's ``bridge`` whatever the action's egress, since it is the closest a local run can
    come to either posture: a run on Roboto reaches Roboto's API and storage even with ``deny_all``, and Docker's
    ``none`` would cut those off too, failing every SDK call. ``none`` remains available to check that the code makes
    no network requests at all.

    Args:
        light_runner: What the light runner offers, or ``None`` where Roboto reports none.
        release: ``release`` from ``action.json``.
        dataset_id: ``--dataset``, or ``None`` when it is not given.
        upload_destination: ``--output``, or ``None`` when it is not given.
        cpus: ``--cpus``.
        memory_mib: ``--memory``.
        resource_limits: ``False`` for ``--no-resource-limits``.
        timeout_s: ``--run-timeout``.
        network: ``--network``.
    """
    reasons: list[str] = []
    if light_runner is not None:
        reasons = release_light_runner_refusals(release, light_runner)
        if not reasons:
            shape = release.shape.model_copy(
                update={
                    "memory_mib": memory_mib if memory_mib is not None else release.shape.memory_mib,
                    "vcpu": cpus if cpus is not None else release.shape.vcpu,
                }
            )
            uploads_into_dataset = release.launch_requirements.output is OutputChannel.InvocationChooses and (
                upload_destination.is_dataset if upload_destination is not None else dataset_id is not None
            )
            reasons = invocation_light_runner_refusals(shape, timeout_s or None, uploads_into_dataset, light_runner)
    on_light_runner = light_runner if light_runner is not None and not reasons else None

    if resource_limits:
        if on_light_runner is not None:
            default_cpus, default_memory_mib = on_light_runner.vcpu, on_light_runner.memory_mib
        else:
            shape_memory_mib = memory_mib if memory_mib is not None else release.shape.memory_mib
            shape_cpus = cpus if cpus is not None else release.shape.vcpu
            default_cpus, default_memory_mib = container_runner_size(shape_memory_mib, shape_cpus) or (
                shape_cpus,
                shape_memory_mib,
            )
        cpus = cpus if cpus is not None else default_cpus
        memory_mib = memory_mib if memory_mib is not None else default_memory_mib
    else:
        cpus = memory_mib = None
    if timeout_s is None:
        timeout_s = release.timeout_s_default or (on_light_runner.timeout_s if on_light_runner else None)
    return RunLimits(
        cpus=cpus,
        memory_mib=memory_mib,
        timeout_s=timeout_s or None,
        network=network or "bridge",
        container_runner_reasons=tuple(reasons),
    )


class PythonActionRunner:
    """Runner that runs a local Python action's file in Docker, in Roboto's Python environment image.

    ``roboto actions invoke-local`` uses it for an action whose ``action.json`` ``release`` names a Python file and no
    image or container settings. The image holds what such an action finds on Roboto: Python, the Roboto SDK, and
    the analysis packages Roboto's runners carry. It is built on this machine, for its architecture unless
    ``platform`` names another, with the SDK running the command, and reused by later runs
    (:py:func:`~roboto.cli.actions.invoke.python_environment.python_environment_image`).

    The run is as close to one on Roboto as a local Docker container gets. The file runs as a script, as the current
    user, in the workspace's output directory, which is also its working directory. Parameters arrive as on Roboto:
    ``ROBOTO_ACTION_PARAMETERS_IN_ENV=1``, each value in ``ROBOTO_PARAM_<name>`` and each secret's value, resolved
    on this machine, in ``ROBOTO_SECRET_<name>``. The container is limited as :py:func:`run_limits` decides, and
    killed at its timeout.
    """

    def __init__(
        self,
        workspace: Workspace,
        python_file: pathlib.Path,
        org_id: str,
        dataset_id: str,
        roboto_config: RobotoConfig,
        limits: RunLimits,
        dry_run: bool = False,
        log_level: typing.Optional[str] = None,
        platform: typing.Optional[str] = None,
        topic_data_cache: typing.Optional[TopicDataCacheMount] = None,
    ):
        self.workspace = workspace
        """Local directories and files the action reads and writes, mounted into the container."""

        self.topic_data_cache = topic_data_cache
        """Topic data cache of this machine, mounted into the container beside the workspace.

        ``None`` mounts none, so topic data the action downloads stays in the workspace and is deleted with it.
        """

        self.python_file = python_file
        """Python file that ``release.executable.python`` in ``action.json`` names, run as a script."""

        self.limits = limits
        """CPU, memory, timeout and network of the container."""

        self.platform = platform
        """Docker platform to build and run, such as ``linux/amd64``; ``None`` is this machine's."""

        self.container_name = f"roboto-invoke-local-{uuid.uuid4().hex[:12]}"
        """Name of the container, by which a timed-out run is killed."""

        self.env_vars = action_environment(
            workspace=workspace,
            org_id=org_id,
            dataset_id=dataset_id,
            provided_params={},
            roboto_config=roboto_config,
            dry_run=dry_run,
            log_level=log_level,
            topic_data_cache=topic_data_cache,
        )
        """Environment variables set in the container, written on the ``docker run`` command line."""
        # As on Roboto, parameters are in the environment, not in a file.
        del self.env_vars[RobotoEnvKey.ActionParametersFile.value]
        self.env_vars[RobotoEnvKey.ActionParametersInEnv.value] = "1"
        # The image's matplotlib cache belongs to root, and the container runs as the current user.
        self.env_vars["MPLCONFIGDIR"] = str(workspace.root / ".matplotlib")
        for name, value in self.__read_json(workspace.parameters_file).items():
            self.env_vars[RobotoEnvKey.for_parameter(name)] = value if isinstance(value, str) else json.dumps(value)

        self.secret_env: dict[str, str] = {
            RobotoEnvKey.for_secret_parameter(name): str(value)
            for name, value in self.__read_json(workspace.secrets_file).items()
        }
        """Secrets' values by variable name. They reach the container through ``docker run``'s own environment, named
        but never valued on its command line, so no process listing or log shows them."""
        # The values are in memory now, and the file must not stay on disk.
        workspace.secrets_file.unlink(missing_ok=True)

    def run_command(self, image_uri: str) -> list[str]:
        """Return the ``docker run`` command that runs the file in ``image_uri``.

        The container runs as the current user and group, so files the action writes are owned by that user. The
        workspace and, when the run has one, the topic data cache are mounted at the paths they have on this machine,
        so the paths in the ``ROBOTO_*`` variables resolve inside the container. Secrets are named with ``-e NAME`` and
        no value, which Docker takes from its own environment.
        """
        cmd = ["docker", "run", "--rm", "-i", "--name", self.container_name]
        # A terminal only when there is one: `docker run -t` refuses to start with stdin or stdout redirected.
        if sys.stdin.isatty() and sys.stdout.isatty():
            cmd.append("-t")
        if self.platform is not None:
            cmd += ["--platform", self.platform]
        if self.limits.cpus is not None:
            cmd += ["--cpus", f"{self.limits.cpus:g}"]
        if self.limits.memory_mib is not None:
            # No swap beyond the limit, as on Roboto, where the run is stopped when it runs out of memory.
            cmd += ["--memory", f"{self.limits.memory_mib}m", "--memory-swap", f"{self.limits.memory_mib}m"]
        cmd += [
            "--network",
            self.limits.network,
            "--entrypoint",
            _PYTHON,
            "-u",
            f"{os.getuid()}:{os.getgid()}",
            "-v",
            f"{self.workspace.root}:{self.workspace.root}",
            "-v",
            f"{self.python_file.resolve()}:{_SCRIPT_PATH}:ro",
            "-w",
            str(self.workspace.output_dir),
        ]
        if self.topic_data_cache is not None:
            cmd += ["-v", self.topic_data_cache.volume()]
        for key, value in self.env_vars.items():
            cmd += ["-e", f"{key}={value}"]
        for key in self.secret_env:
            cmd += ["-e", key]
        cmd += [image_uri, _SCRIPT_PATH]
        return cmd

    def run(self) -> int:
        """Build the image unless Docker has it, run the file until it exits or times out, and return the exit code.

        The exit code is the one the command ends with. A run killed at its timeout returns
        :py:data:`TIMED_OUT_EXIT_CODE`. Ctrl-C stops the container, killing it if it has not exited within 5 seconds.

        Raises:
            ActionRuntimeException: The image cannot be built.
        """
        image_uri = python_environment_image(self.platform)
        limits = self.limits
        described = ", ".join(
            part
            for part in (
                f"{limits.cpus:g} vCPU" if limits.cpus is not None else "",
                f"{limits.memory_mib} MiB" if limits.memory_mib is not None else "",
                f"{limits.timeout_s} s timeout" if limits.timeout_s is not None else "no timeout",
                f"network {limits.network}",
            )
            if part
        )
        # Flushed, so this command's output comes before the container's when both go to a pipe.
        if limits.container_runner_reasons:
            print(f"Using the container runner's limits: {_joined(limits.container_runner_reasons)}", flush=True)
        print(f"Running {self.python_file} in Roboto's Python environment ({described})", flush=True)
        environment = {**os.environ, **self.secret_env}
        with subprocess.Popen(self.run_command(image_uri), env=environment) as run_proc:  # noqa: S603
            try:
                return run_proc.wait(timeout=limits.timeout_s)
            except subprocess.TimeoutExpired:
                print(f"The run took longer than its {limits.timeout_s} s timeout; stopping it.", flush=True)
                self.__kill_container()
                run_proc.wait()
                return TIMED_OUT_EXIT_CODE
            except KeyboardInterrupt:
                run_proc.terminate()
                try:
                    return run_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.__kill_container()
                    run_proc.kill()
                    return run_proc.wait()

    def __kill_container(self) -> None:
        kill_cmd = ["docker", "kill", self.container_name]
        subprocess.run(kill_cmd, capture_output=True)  # noqa: S603 -- a fixed docker command

    @staticmethod
    def __read_json(path: pathlib.Path) -> dict[str, typing.Any]:
        # The workspace creates both files empty, and a run with no secrets leaves the secrets file so.
        text = path.read_text() if path.exists() else ""
        return json.loads(text) if text.strip() else {}
