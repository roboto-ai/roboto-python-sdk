# Copyright (c) 2025 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import argparse
import typing

from ....domain import actions
from ....env import RobotoEnvKey
from ...command import RobotoCommand
from ...common_args import (
    ActionTimeoutArg,
    add_action_reference_arg,
    add_compute_requirements_args,
    add_container_parameters_args,
    add_org_arg,
    parse_compute_requirements,
    parse_container_overrides,
)
from ...context import CLIContext
from .cli_args import (
    OUTPUT_METAVAR,
    add_input_specification_args,
    add_parameter_args,
    upload_destination_from_output,
)
from .input_parsing import (
    parse_input_spec,
    validate_input_specification,
)


def invoke_hosted(args: argparse.Namespace, context: CLIContext, parser: argparse.ArgumentParser) -> None:
    """Queue an invocation of an action in Roboto's compute environment and print the new invocation's ID.

    It returns once Roboto accepts the invocation, not when the action finishes running. Input flags that conflict,
    ``--file-path`` without ``--dataset``, or ``--output-dataset-id`` with an ``--output`` that names another
    destination, abort with a usage error before anything is submitted.
    """
    validate_input_specification(args, parser)

    owner_org_id = args.action.owner if args.action.owner else args.org
    action = actions.Action.from_name(
        name=args.action.name,
        digest=args.action.digest,
        owner_org_id=owner_org_id,
        roboto_client=context.roboto_client,
    )

    compute_requirements = parse_compute_requirements(args, action.compute_requirements)
    container_parameters = parse_container_overrides(args, action.container_parameters)

    # Every invocation carries the CLI's `--log-level` (default ERROR) into the action container as
    # ROBOTO_LOG_LEVEL, overwriting whatever the action or `--env` set. parse_container_overrides returns
    # None when no container flag was given, so there may be no ContainerParameters yet to hold it.
    if container_parameters is None:
        container_parameters = actions.ContainerParameters()

    env_vars = container_parameters.env_vars or {}
    env_vars[RobotoEnvKey.LogLevel.value] = args.log_level
    container_parameters.env_vars = env_vars

    upload_destination = parse_upload_destination(args, parser)

    invocation_input = parse_input_spec(args)

    # `--dataset` is also recorded in the data source fields, which are the invocation's only record of
    # the dataset when `--file-path` is omitted and parse_input_spec returns None.
    data_source_id: typing.Optional[str] = None
    data_source_type: typing.Optional[actions.InvocationDataSourceType] = None
    if args.dataset_id:
        data_source_id = args.dataset_id
        data_source_type = actions.InvocationDataSourceType.Dataset

    invocation = action.invoke(
        input_data=invocation_input,
        data_source_id=data_source_id,
        data_source_type=data_source_type,
        invocation_source=actions.InvocationSource.Manual,
        parameter_values=args.params,
        compute_requirement_overrides=compute_requirements,
        container_parameter_overrides=container_parameters,
        idempotency_id=args.idempotency_id,
        timeout=args.timeout,
        upload_destination=upload_destination,
        caller_org_id=args.org,
    )

    print(f"Queued invocation of '{action.record.reference}'. Invocation ID: '{invocation.id}'")


def parse_upload_destination(
    args: argparse.Namespace, parser: argparse.ArgumentParser
) -> typing.Optional[actions.InvocationUploadDestination]:
    """Build the upload destination ``--output-dataset-id`` or ``--output`` states, or ``None`` when neither is given.

    Raises:
        SystemExit: Both flags are given and ``--output`` does not name the same dataset. ``parser.error`` prints the
            usage text and the reason to stderr.
    """
    output: typing.Optional[actions.InvocationUploadDestination] = args.output
    if args.output_dataset_id is None:
        return output
    dataset_destination = actions.InvocationUploadDestination.dataset(args.output_dataset_id)
    if output is not None and output != dataset_destination:
        parser.error(
            f"--output-dataset-id {args.output_dataset_id} cannot be combined with --output {_output_value(output)}: "
            "each states where the outputs go"
        )
    return dataset_destination


def _output_value(destination: actions.InvocationUploadDestination) -> str:
    """Return the ``--output`` value that states ``destination``."""
    if destination.destination_type is actions.UploadDestinationType.Artifacts:
        return actions.OutputChannel.Artifacts.value
    if destination.destination_type is actions.UploadDestinationType.NoneCollected:
        return actions.OutputChannel.NoneCollected.value
    return str(destination.destination_id)


def invoke_parser(parser: argparse.ArgumentParser) -> None:
    add_action_reference_arg(parser, required=True)

    # Arguments shared with `roboto actions invoke-local`.
    add_input_specification_args(parser)
    add_org_arg(parser)
    add_parameter_args(parser)

    # Arguments only an invocation in Roboto's compute environment takes.
    parser.add_argument(
        "--timeout",
        required=False,
        action=ActionTimeoutArg,
        help="Optional timeout for an action in minutes, defaults to 30 minutes or 12 hours depending on tier.",
    )

    parser.add_argument(
        "--idempotency_id",
        dest="idempotency_id",
        type=str,
        help="Optional unique ID which ensures that an invocation is run exactly once.",
    )

    parser.add_argument(
        "--output-dataset-id",
        help=(
            "Unique identifier for a dataset to which any files written to the "
            "invocation's output directory will be uploaded."
        ),
    )

    parser.add_argument(
        "--output",
        type=upload_destination_from_output,
        metavar=OUTPUT_METAVAR,
        help=(
            "Where the invocation's outputs go. ``artifacts`` keeps them as artifacts of the invocation. ``none`` "
            "collects nothing. Any other value is the ID of a dataset to upload them into, as with "
            "--output-dataset-id. It applies when the action's version lets each invocation choose "
            "(``invocation_chooses``); Roboto refuses a destination that contradicts the version's output "
            "requirement. Keeping artifacts or collecting nothing lets the invocation stay on the light runner, which "
            "uploading into a dataset rules out. Cannot be combined with --output-dataset-id unless both name the "
            "same dataset. With neither flag, the version's output requirement decides where the outputs go."
        ),
    )

    add_compute_requirements_args(parser)
    add_container_parameters_args(parser)


invoke_hosted_command = RobotoCommand(
    name="invoke",
    logic=invoke_hosted,
    setup_parser=invoke_parser,
    command_kwargs={"help": "Invoke an action on the hosted platform."},
)
