# Copyright (c) 2025 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import argparse
import os
import pathlib
import typing

from ....action_runtime import (
    ActionRuntimeException,
    prepare_invocation_input_data,
    prepare_invocation_parameters,
    prepare_metadata_changeset_manifest,
)
from ....domain import actions
from ....roboto_search import RobotoSearch
from ...command import RobotoCommand
from ...common_args import add_org_arg
from ...context import CLIContext
from .action_resolution import (
    resolve_action_source,
)
from .cli_args import (
    OUTPUT_METAVAR,
    add_input_specification_args,
    add_parameter_args,
    upload_destination_from_output,
)
from .docker_action_runner import (
    DockerActionRunner,
)
from .input_parsing import (
    parse_input_spec,
    validate_input_specification,
)
from .python_action_runner import (
    NETWORKS,
    LightRunnerLimits,
    PythonActionRunner,
    run_limits,
)
from .topic_data_cache import TopicDataCacheMount
from .validation import (
    resolve_organization,
    validate_parameters,
)
from .workspace import (
    Workspace,
    resolve_workspace,
)

SECTION_TEMPLATE = f"{'#' * 10} {{SECTION_NAME}} {'#' * 10}"


def invoke_local(args: argparse.Namespace, context: CLIContext, parser: argparse.ArgumentParser) -> None:
    """Run an action on this machine, and print the setup steps and the action's output.

    An action runs in a Docker container. A local action whose ``action.json`` ``release`` names a Python file and no
    image or container settings runs in Roboto's Python environment image, as a script whose working directory is the
    workspace's output directory. The image holds the Python, analysis packages and SDK a Python action finds on
    Roboto. The first run builds it on this machine, for its architecture unless ``--platform`` names another, with the
    SDK running this command, which takes a few minutes; later runs with the same SDK reuse it. A script that exits
    non-zero, runs past its timeout (exit code 124), or is stopped with Ctrl-C ends the command with that exit code.

    The ``action_or_path`` argument and ``--workspace-dir`` decide which action runs and in which workspace
    directory:

    1. Omitted: the action that the nearest ``action.json`` in the current directory or its parents defines, run in
       ``.workspace`` under that directory.
    2. A path: the action that ``action.json`` in that directory defines, run in ``.workspace`` under it.
    3. An action reference: the action fetched from Roboto, run in a temporary directory that is deleted after the run.
    4. An action reference with ``--workspace-dir``: the action fetched from Roboto, run in that directory, which is
       kept after the run.

    Each run first empties the workspace directory, which deletes any topic data an earlier run downloaded there. With
    ``--keep-topic-data``, topic data stored as Parquet is kept outside the workspace instead, in the ``topic-data``
    subdirectory of the Roboto cache directory, which the container then shares with this machine. A later run given
    the flag reads it from there, unless Roboto reports another size for the file.

    An invalid input specification, such as ``--file-path`` without ``--dataset``, exits with status 2 after
    ``parser.error`` prints the usage text and the reason to stderr. Ctrl-C while the action runs stops the container,
    killing it if it has not stopped within 5 seconds. For an action in its own image, the command then ends normally
    after the same cleanup as a finished run.

    Raises:
        ActionRuntimeException: No ``action.json`` is found for a local action, or the Python file its ``release``
            names does not exist.
        ValueError: A ``--parameter`` names a parameter the action does not define.
    """
    print(SECTION_TEMPLATE.format(SECTION_NAME="setup"))

    validate_input_specification(args, parser)

    action_or_path = getattr(args, "action_or_path", None)
    action_source = resolve_action_source(action_or_path, args, context)
    python_file = action_source.local_python_file
    # Checked before any setup: Docker would otherwise mount the missing path by creating a directory there.
    if python_file is not None and not python_file.is_file():
        raise ActionRuntimeException(
            f"action.json names {python_file} in `release.executable.python`, but that file does not exist."
        )

    if action_source.is_local and args.workspace_dir is not None:
        print(
            "Warning: --workspace-dir is ignored for local actions. "
            "It is only applicable when invoking actions fetched from the platform."
        )

    workdir, is_temp_workdir = resolve_workspace(action_source, args.workspace_dir)

    workspace = Workspace.setup_within(workdir)

    org_id = resolve_organization(args.org, context.roboto_client)

    provided_params = getattr(args, "params", {})
    validate_parameters(action_source.action_params, provided_params)

    invocation_input = parse_input_spec(args)

    prepare_invocation_parameters(
        action_parameters=action_source.action_params,
        provided_parameter_values=provided_params,
        parameters_values_file=workspace.parameters_file,
        secrets_file=workspace.secrets_file,
        org_id=org_id,
        roboto_client=context.roboto_client,
    )

    roboto_cache_dir = context.roboto_config.get_cache_dir()
    cache_download_path = roboto_cache_dir / "files"
    prepare_invocation_input_data(
        requires_downloaded_inputs=action_source.requires_downloaded_inputs,
        input_data=invocation_input,
        # Downloaded files go to the Roboto cache directory, which outlives the emptied workspace, so a later run skips
        # files already saved there; each is then hard-linked into the workspace's input directory.
        target_directory=workspace.input_dir,
        download_directory=cache_download_path,
        inputs_data_manifest_file=workspace.input_data_manifest_file,
        roboto_client=context.roboto_client,
        roboto_search=RobotoSearch.for_roboto_client(context.roboto_client, org_id),
    )

    prepare_metadata_changeset_manifest(
        dataset_metadata_changeset_path=workspace.dataset_metadata_changeset_file,
    )

    dataset_id = getattr(args, "dataset_id", None) or actions.InvocationDataSource.unspecified().data_source_id

    topic_data_cache: typing.Optional[TopicDataCacheMount] = None
    if args.keep_topic_data:
        topic_data_cache = TopicDataCacheMount.prepare(roboto_cache_dir)
        print(
            f"Parquet topic data that the action downloads is kept in {topic_data_cache.topic_data_dir} across runs. "
            "Delete that directory to free its space."
        )

    release = action_source.action_config.release if action_source.action_config else None
    # local_python_file is set only with a release; checking both narrows release's type.
    if python_file is not None and release is not None:
        _run_python_action(args, context, release, python_file, workspace, org_id, dataset_id, topic_data_cache)
        return

    runner = DockerActionRunner(
        workspace=workspace,
        action_source=action_source,
        org_id=org_id,
        dataset_id=dataset_id,
        provided_params=provided_params,
        cleanup_workdir=is_temp_workdir,
        roboto_config=context.roboto_config,
        topic_data_cache=topic_data_cache,
        dry_run=getattr(args, "dry_run", False),
        log_level=args.log_level,
    )

    print(SECTION_TEMPLATE.format(SECTION_NAME="action"))
    runner.run()


def _run_python_action(
    args: argparse.Namespace,
    context: CLIContext,
    release: actions.ActionConfigRelease,
    python_file: pathlib.Path,
    workspace: Workspace,
    org_id: str,
    dataset_id: str,
    topic_data_cache: typing.Optional[TopicDataCacheMount],
) -> None:
    """Run a local action's Python file in Roboto's Python environment, limited as its runner would limit it.

    Args:
        args: Parsed command-line arguments, whose Python-action flags override the limits.
        context: CLI context whose client fetches the light runner's limits and whose configuration the run uses.
        release: ``release`` from the action's ``action.json``.
        python_file: Python file the ``release`` names.
        workspace: Workspace already holding the run's parameters and input data.
        org_id: ID of the organization the action runs in.
        dataset_id: ID of the dataset passed to the action in ``ROBOTO_DATASET_ID``.
        topic_data_cache: Topic data cache of this machine for the container to share, or ``None`` for a run
            without ``--keep-topic-data``.

    Raises:
        SystemExit: The run ends with a non-zero exit code, which the command then ends with.
    """
    limits = run_limits(
        light_runner=LightRunnerLimits.fetch(context.roboto_client, org_id),
        release=release,
        dataset_id=getattr(args, "dataset_id", None),
        upload_destination=args.output,
        cpus=args.cpus,
        memory_mib=args.memory,
        resource_limits=not args.no_resource_limits,
        timeout_s=args.run_timeout,
        network=args.network,
    )
    if limits.network != "none" and release.launch_requirements.egress is not actions.EgressPosture.Open:
        print(
            "Note: on Roboto this action reaches only Roboto's API and storage unless action.json sets "
            "`release.launch_requirements.egress` to `open`; here it can reach the internet too. Pass --network none "
            "to run it with no network.",
            flush=True,
        )
    print(SECTION_TEMPLATE.format(SECTION_NAME="action"))
    exit_code = PythonActionRunner(
        workspace=workspace,
        python_file=python_file,
        org_id=org_id,
        dataset_id=dataset_id,
        roboto_config=context.roboto_config,
        limits=limits,
        topic_data_cache=topic_data_cache,
        dry_run=getattr(args, "dry_run", False),
        log_level=args.log_level,
        platform=args.platform,
    ).run()
    if exit_code != 0:
        raise SystemExit(exit_code)


def _positive_mib(arg: str) -> int:
    """Read ``--memory`` as an argparse ``type``: a whole number of MiB above zero.

    Raises:
        argparse.ArgumentTypeError: ``arg`` is not a whole number above zero.
    """
    try:
        mib = int(arg)
    except ValueError:
        raise argparse.ArgumentTypeError("must be a whole number of MiB above 0") from None
    if mib <= 0:
        raise argparse.ArgumentTypeError("must be a whole number of MiB above 0")
    return mib


def invoke_local_parser(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "action_or_path",
        nargs="?",
        help=(
            f"Action to invoke locally. Can be:{os.linesep}"
            f"  - A path to local action directory (e.g., '.', './my-action', '/abs/path'){os.linesep}"
            f"  - An action reference (e.g., 'my-action', 'org/my-action', 'action@digest'){os.linesep}"
            f"  - Omitted to use current directory{os.linesep}"
            f"{os.linesep}"
            f"Examples:{os.linesep}"
            f"  roboto actions invoke-local                    # Use current directory (implied){os.linesep}"
            f"  roboto actions invoke-local .                  # Use current directory (explicit){os.linesep}"
            f"  roboto actions invoke-local ./my-action        # Use local action{os.linesep}"
            f"  roboto actions invoke-local my-action          # Fetch from platform{os.linesep}"
            f"  roboto actions invoke-local org/my-action      # Fetch from specific org{os.linesep}"
        ),
    )

    # Shared with `roboto actions invoke`.
    add_org_arg(parser)
    add_input_specification_args(parser)
    add_parameter_args(parser)

    parser.add_argument(
        "--workspace-dir",
        type=pathlib.Path,
        help=(
            "Workspace directory for local execution. "
            "Only applicable when invoking a platform action (not an action defined in a local directory). "
            "If not specified, a temporary directory is created."
        ),
    )
    python_group = parser.add_argument_group(
        "Python actions",
        "How a local action that ships only a Python file runs. It runs in Roboto's Python environment image: Python, "
        "the analysis packages Roboto's runners carry, and this SDK. The first run builds the image on this machine, "
        "which takes a few minutes; later runs with the same SDK reuse it. By default the run gets the limits of the "
        "runner that Roboto would run the same invocation on: the light runner when ``release`` in action.json, these "
        "flags and --dataset all fit it, else the container runner, and the command prints why. These flags are "
        "ignored for an action that runs its own image.",
    )
    python_group.add_argument(
        "--platform",
        help=(
            "Docker platform to build Roboto's Python environment image for and run in, such as ``linux/amd64`` or "
            "``linux/arm64``. Defaults to this machine's."
        ),
    )
    python_group.add_argument(
        "--cpus",
        type=float,
        help=(
            "CPUs the run may use. Defaults to the light runner's or, when the run would use the container runner, "
            "to those of the smallest container runner size that holds ``release.shape`` in action.json and --memory."
        ),
    )
    python_group.add_argument(
        "--memory",
        type=_positive_mib,
        metavar="MIB",
        help=(
            "Memory the run may use, in MiB; a run that uses more is killed. Defaults to the light runner's or, when "
            "the run would use the container runner, to that of the smallest container runner size that holds "
            "``release.shape`` in action.json and --cpus."
        ),
    )
    python_group.add_argument(
        "--no-resource-limits",
        action="store_true",
        help="Let the run use every CPU and all the memory Docker has, ignoring --cpus and --memory.",
    )
    python_group.add_argument(
        "--run-timeout",
        type=int,
        metavar="SECONDS",
        help=(
            "Kill the run after this many seconds, ending the command with exit code 124. Defaults to "
            "``release.timeout_s_default`` in action.json, else the light runner's longest run, or none when the run "
            "would use the container runner; ``0`` sets none."
        ),
    )
    python_group.add_argument(
        "--output",
        type=upload_destination_from_output,
        metavar=OUTPUT_METAVAR,
        help=(
            "Where the outputs would go on Roboto, as ``roboto actions invoke --output`` states it: ``artifacts``, "
            "``none``, or the ID of a dataset to upload into. A local run uploads nothing either way. For an action "
            "whose version lets each invocation choose (``invocation_chooses``), a dataset ID gives the run the "
            "container runner's limits, and ``artifacts`` or ``none`` keep a run with --dataset on the light "
            "runner's limits, as Roboto would."
        ),
    )
    python_group.add_argument(
        "--network",
        choices=NETWORKS,
        help=(
            "Docker network to run in. Defaults to ``bridge``, the closest a local run gets to Roboto, where an action "
            "reaches Roboto's API and storage, and the internet too only when "
            "``release.launch_requirements.egress`` is ``open``. ``none`` cuts off every request, Roboto's included."
        ),
    )
    parser.add_argument(
        "--keep-topic-data",
        action="store_true",
        help=(
            "Keep the topic data the action reads, and reuse it in later runs given this flag. The first run "
            "downloads the topic data to a local cache; later runs read from the cache. Best for repeated runs that "
            "read much of a topic's data. ``roboto cache clear`` deletes the cached data. The action's image needs "
            "the Roboto SDK of this version or later."
        ),
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Run in dry-run mode. "
            "Actions should use this flag to gate side effects such as uploading files, "
            "modifying metadata, or making non-idempotent API calls."
        ),
    )


invoke_local_command = RobotoCommand(
    name="invoke-local",
    logic=invoke_local,
    setup_parser=invoke_local_parser,
    command_kwargs={"help": "Invoke an action locally using Docker."},
)
