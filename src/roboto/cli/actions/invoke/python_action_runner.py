# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import dataclasses
import json
import os
import pathlib
import subprocess
import sys
import typing
import uuid

from ....config import RobotoConfig
from ....domain.actions import Runner
from ....env import RobotoEnvKey
from ....exceptions import RobotoNotFoundException
from ....http import RobotoClient
from .docker_action_runner import action_environment
from .python_environment import python_environment_image
from .workspace import Workspace

_SCRIPT_PATH = "/roboto/action/main.py"
"""Where the action's Python file is mounted, read-only, in the container."""

_PYTHON = "/usr/local/bin/python3"
"""Interpreter of Roboto's Python environment, which Roboto runs a Python action's file with."""

TIMED_OUT_EXIT_CODE = 124
"""Exit code of a run killed at its timeout, the one ``timeout(1)`` uses."""

NETWORKS: tuple[str, ...] = ("bridge", "none", "host")
"""Docker networks ``--network`` accepts."""


@dataclasses.dataclass(frozen=True)
class LightRunnerLimits:
    """Light runner's largest size and longest run, as the Roboto deployment the CLI talks to reports them."""

    vcpu: typing.Optional[float]
    """Most vCPUs a run gets, or ``None`` where the deployment reports no CPU bound."""

    memory_mib: int
    """Most memory a run gets, in MiB."""

    timeout_s: int
    """Longest a run may take, in seconds."""

    @staticmethod
    def fetch(roboto_client: RobotoClient, org_id: str) -> typing.Optional["LightRunnerLimits"]:
        """Fetch the light runner's limits from Roboto.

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
                    vcpu=shape.get("vcpu_max"), memory_mib=shape["memory_max_mib"], timeout_s=runner["timeout_max_s"]
                )
        return None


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


def run_limits(
    light_runner: typing.Optional[LightRunnerLimits],
    release_timeout_s: typing.Optional[int],
    cpus: typing.Optional[float] = None,
    memory_mib: typing.Optional[int] = None,
    resource_limits: bool = True,
    timeout_s: typing.Optional[int] = None,
    network: typing.Optional[str] = None,
) -> RunLimits:
    """Decide the container's limits: each flag the caller gave, else what the run would get on Roboto.

    On Roboto a Python action runs on the light runner when it fits, so the defaults are the light runner's largest
    size and the action's own timeout, or the light runner's longest run when the action sets none. ``timeout_s`` of
    ``0``, like ``resource_limits=False`` for CPU and memory, lifts that limit.

    The network defaults to Docker's ``bridge`` whatever the action's egress, since it is the closest a local run can
    come to either posture: a run on Roboto reaches Roboto's API and storage even with ``deny_all``, and Docker's
    ``none`` would cut those off too, failing every SDK call. ``none`` remains available to check that the code makes
    no network requests at all.

    Args:
        light_runner: Light runner's limits, or ``None`` where Roboto reports none.
        release_timeout_s: ``release.timeout_s_default`` from ``action.json``.
        cpus: ``--cpus``.
        memory_mib: ``--memory``.
        resource_limits: ``False`` for ``--no-resource-limits``.
        timeout_s: ``--run-timeout``.
        network: ``--network``.
    """
    if resource_limits:
        cpus = cpus if cpus is not None else (light_runner.vcpu if light_runner else None)
        memory_mib = memory_mib if memory_mib is not None else (light_runner.memory_mib if light_runner else None)
    else:
        cpus = memory_mib = None
    if timeout_s is None:
        timeout_s = (
            release_timeout_s if release_timeout_s is not None else (light_runner.timeout_s if light_runner else None)
        )
    return RunLimits(
        cpus=cpus,
        memory_mib=memory_mib,
        timeout_s=timeout_s or None,
        network=network or "bridge",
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
    ):
        self.workspace = workspace
        """Local directories and files the action reads and writes, mounted into the container."""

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

        The container runs as the current user and group, so files the action writes are owned by that user, and the
        workspace is mounted at its own path, so the paths in the ``ROBOTO_*`` variables resolve inside it. Secrets
        are named with ``-e NAME`` and no value, which Docker takes from its own environment.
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
