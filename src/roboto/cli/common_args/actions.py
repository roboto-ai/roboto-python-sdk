# Copyright (c) 2024 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import argparse
import collections.abc
import enum
import json
import pathlib
import shlex
import typing

from ...domain import actions
from ...sentinels import NotSetType, null
from ..command import KeyValuePairsAction
from ..validation import (
    pydantic_validation_handler,
)


def parse_action_reference_string(value: str) -> actions.ActionReference:
    """Build an :py:class:`~roboto.domain.actions.ActionReference` from an action reference a user wrote.

    Args:
        value: Reference to the action, as ``<name>``, ``<org_id>/<name>``, or either followed by ``@<digest>`` to pin
            one version.
    """
    org_name_parts = value.split("/", maxsplit=1)
    name_part = org_name_parts[-1]
    name_digest_parts = name_part.split("@", maxsplit=1)

    parse_result = dict()

    if len(org_name_parts) == 2:
        # `<org_id>/<name>`: the reference names the organization that owns the action.
        action_owner = org_name_parts[0]
        parse_result["owner"] = action_owner

    if len(name_digest_parts) == 2:
        action_name, action_digest = name_digest_parts
        parse_result["name"] = action_name
        parse_result["digest"] = action_digest
    elif len(name_digest_parts) == 1:
        action_name = name_digest_parts[0]
        parse_result["name"] = action_name

    return actions.ActionReference.model_validate(parse_result)


class ActionReferenceParser(argparse.Action):
    """``argparse`` action that stores an action reference argument as an ``ActionReference``."""

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: typing.Union[str, collections.abc.Sequence[str], None],
        option_string: typing.Optional[str] = None,
    ):
        if not isinstance(values, str):
            raise ValueError("ActionReference must be a string")

        action_reference = parse_action_reference_string(values)
        setattr(namespace, self.dest, action_reference)


def add_action_reference_arg(
    parser: argparse.ArgumentParser,
    positional: bool = True,
    required: bool = True,
    arg_help: str = "Partially or fully qualified reference to Action on which to operate.",
    arg_name="action",
) -> None:
    """Add the argument that selects an action to ``parser``.

    The parsed arguments hold the action as an ``ActionReference``. ``roboto actions show``,
    ``roboto actions list-invocations`` and ``roboto actions invoke`` take it as a positional argument, and
    ``roboto actions create`` as ``--inherits_from``.

    Args:
        positional: Whether the argument is positional. ``False`` adds it as the option ``--<arg_name>``.
        required: Whether the option must be given. Ignored when ``positional`` is true, since argparse requires every
            positional argument.
        arg_name: Name of the argument, under which the parsed arguments hold the reference.
    """
    arg = arg_name if positional else f"--{arg_name}"
    kwargs: dict[str, typing.Any] = {
        "metavar": "<action_name> | <action_name>@<digest> | <org>/<action_name> | <org>/<action_name>@<digest>",  # noqa: E501
        "action": ActionReferenceParser,
        "help": arg_help,
    }
    if not positional and required:
        kwargs["required"] = True

    parser.add_argument(
        arg,
        **kwargs,
    )


class ActionParameterArg(argparse.Action):
    """``argparse`` action that parses each ``--parameter`` value into an action parameter.

    Each parameter is an :py:class:`~roboto.domain.actions.ActionParameter`. A value is ``|``-separated
    ``<key>=<value>`` pairs, as ``METAVAR`` shows. ``required`` is true only when its value is ``true``, ignoring
    case; any other key's value is read as JSON when it parses as JSON, and kept as a string otherwise. Parameters
    from repeated ``--parameter`` options accumulate in one list.

    A pair with no ``=`` raises ``argparse.ArgumentError``. A parameter ``ActionParameter`` rejects prints the first
    validation error and exits with status 1.
    """

    METAVAR: typing.ClassVar[str] = "'name=<name>|required=<true|false>|default=<value>|description=<description>'"  # noqa: E501

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: typing.Union[str, collections.abc.Sequence[str], None],
        option_string: typing.Optional[str] = None,
    ):
        if not values:
            return

        parameters = []
        for parameter_str in values:
            parts = parameter_str.split("|")
            parse_result = {}
            for part in parts:
                trimmed = part.strip()
                if not trimmed:
                    continue

                parts = trimmed.split("=", maxsplit=1)
                if not len(parts) == 2:
                    raise argparse.ArgumentError(
                        self,
                        f"Unable to parse action parameter '{parameter_str}'. "
                        f"Parameter '{part}' is not parsable as a <key>=<value> pair.",
                    )

                key = parts[0].strip()
                value = parts[1].strip()
                parsed_value: typing.Any = value
                if key == "required":
                    parsed_value = parsed_value.lower() == "true"
                else:
                    try:
                        parsed_value = json.loads(parsed_value)
                    except Exception:
                        # Not JSON: keep the string the user wrote.
                        pass
                parse_result[key] = parsed_value

            with pydantic_validation_handler("Action parameter"):
                action_parameter = actions.ActionParameter.model_validate(parse_result)

            parameters.append(action_parameter)

        existing_parameters = getattr(namespace, self.dest, None)
        if not existing_parameters:
            existing_parameters = []
        setattr(namespace, self.dest, [*existing_parameters, *parameters])


class ActionTimeoutArg(argparse.Action):
    """``argparse`` action that stores an action's timeout, in minutes, as a positive integer.

    A value that is not a positive integer, or more than one value, raises ``argparse.ArgumentError``.
    """

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: typing.Union[str, collections.abc.Sequence[str], NotSetType, None],
        option_string: typing.Optional[str] = None,
    ):
        if values is None or isinstance(values, NotSetType):
            setattr(namespace, self.dest, values)
            return

        if not isinstance(values, str):
            raise argparse.ArgumentError(self, "Can only specify one timeout value.")

        timeout: typing.Optional[int] = None
        try:
            timeout = int(values)
        except ValueError:
            raise argparse.ArgumentError(
                self,
                f"Invalid value for timeout: '{values}'. Timeout must be parseable as an integer.",
            )
        if timeout <= 0:
            raise argparse.ArgumentError(
                self,
                f"Invalid value for timeout: {timeout}. Timeout must be greater than 0.",
            )

        setattr(namespace, self.dest, timeout)


class DockerInstructionForm(enum.Enum):
    """Form of a ``--command`` argument, which decides whether it is split into words.

    The names follow the exec and shell forms of a Docker ``CMD`` instruction.
    """

    Exec = "exec"
    """Split into words by POSIX shell quoting rules."""

    Shell = "shell"
    """Kept as one string."""


def parse_compute_requirements(
    args: argparse.Namespace,
    defaults: typing.Optional[actions.ComputeRequirements] = None,
) -> typing.Optional[actions.ComputeRequirements]:
    """Build the compute requirements that the ``--vcpu``, ``--memory`` and ``--storage`` options set.

    A ``--vcpu`` or ``--memory`` left out comes from ``defaults``, because ``ComputeRequirements`` validates the two as
    a pair. Storage is set only when ``--storage`` is given, and otherwise left unset so that a request built from the
    result does not state it: a stated storage runs an invocation on the container runner. ``--gpu`` is accepted and
    ignored. When :py:class:`~roboto.domain.actions.ComputeRequirements` rejects the values, prints the first
    validation error and exits with status 1.

    Args:
        args: Parsed command-line arguments, from a parser that ``add_compute_requirements_args`` added to.
        defaults: Compute requirements to take a ``--vcpu`` or ``--memory`` left out from, such as an action's
            current ones. ``None`` uses the defaults of ``ComputeRequirements``.

    Returns:
        The compute requirements, or ``None`` when none of the three options is given.
    """
    if args.vcpu is None and args.memory is None and args.storage is None:
        return None

    defaults = defaults or actions.ComputeRequirements()
    stated = {"vCPU": args.vcpu or defaults.vCPU, "memory": args.memory or defaults.memory}
    if args.storage:
        stated["storage"] = args.storage

    with pydantic_validation_handler("compute requirements"):
        return actions.ComputeRequirements.model_validate(stated)


def add_compute_requirements_args(parser: argparse.ArgumentParser) -> None:
    """Add the flags that set an action's compute requirements to ``parser``.

    The flags are ``--vcpu``, ``--memory`` and ``--storage``, and ``--gpu``, which is deprecated, accepted and
    ignored, so that scripts that pass it keep working. ``roboto actions create``, ``roboto actions update`` and
    ``roboto actions invoke`` take them.
    """
    resource_requirements_group = parser.add_argument_group(
        "Resource requirements",
        "Specify required compute resources. An invocation of an action that runs only a Python file gets the light "
        "runner's fixed 1 vCPU and 2 GiB unless the action or the invocation asks for more or for any storage, which "
        "runs the invocation on the container runner.",
    )
    resource_requirements_group.add_argument(
        "--vcpu",
        required=False,
        type=int,
        choices=[256, 512, 1024, 2048, 4096, 8192, 16384],
        help="CPU units to dedicate to action invocation. Defaults to 512 (0.5vCPU) for an action that runs an image.",
    )

    resource_requirements_group.add_argument(
        "--memory",
        required=False,
        type=int,
        help=(
            "Memory (in MiB) to dedicate to action invocation. Defaults to 1024 (1 GiB). More than 2048 (2 GiB) runs "
            "the invocation on the container runner. "
            "Supported values range from 512 (0.5 GiB) to 122880 (120 GiB). "
            "Supported values are tied to selected vCPU resources. See documentation for more information."
        ),
    )

    resource_requirements_group.add_argument(
        "--storage",
        required=False,
        type=int,
        help=(
            "Ephemeral storage (in GiB) to dedicate to action invocation; setting it runs the invocation on the "
            "container runner. Defaults to "
            "21 GiB for an action that runs an image. Supported values range from 21 to 200, inclusive."
        ),
    )

    resource_requirements_group.add_argument(
        "--gpu",
        required=False,
        default=False,
        action="store_true",
        help="Deprecated and ignored: Roboto offers no GPU.",
    )


def parse_container_overrides(
    args: argparse.Namespace,
    defaults: typing.Optional[actions.ContainerParameters] = None,
) -> typing.Optional[actions.ContainerParameters]:
    """Build the container parameters that the ``--entrypoint``, ``--command``, ``--workdir`` and ``--env`` options set.

    Each value the options leave out comes from ``defaults``. ``null`` given to ``--entrypoint`` or ``--command``
    clears that override. ``--entrypoint`` becomes a one-item list, and ``--command`` is split into words when
    ``--command-form`` is ``exec``. When :py:class:`~roboto.domain.actions.ContainerParameters` rejects the values,
    prints the first validation error and exits with status 1.

    Args:
        args: Parsed command-line arguments, from a parser that ``add_container_parameters_args`` added to.
        defaults: Container parameters to take each value left out from, such as an action's current ones. ``None``
            takes none.

    Returns:
        The container parameters, or ``None`` when none of the four options is given or every value is ``None``.
    """
    if args.entry_point is None and args.command is None and args.workdir is None and args.env is None:
        return None

    defaults = defaults if defaults else actions.ContainerParameters()

    with pydantic_validation_handler("container parameters"):
        entry_point: typing.Union[list[str], object] = defaults.entry_point
        if args.entry_point is null:
            entry_point = null
        elif args.entry_point is not None:
            entry_point = [args.entry_point]

        command: typing.Union[list[str], object] = defaults.command
        if args.command is null:
            command = null
        elif args.command is not None:
            command_form = DockerInstructionForm(args.command_form)
            command = []
            if command_form == DockerInstructionForm.Exec and len(args.command):
                lexxer = shlex.shlex(args.command, posix=True, punctuation_chars=True)
                lexxer.whitespace_split = True
                command = list(lexxer)
            else:
                command = [args.command]

        kwargs = {
            key: value
            for key, value in [
                ("entry_point", entry_point),
                ("command", command),
                ("workdir", args.workdir if args.workdir else defaults.workdir),
                ("env_vars", args.env if args.env else defaults.env_vars),
            ]
            if value is not None
        }
        if not kwargs:
            return None
        # The filter above drops None but keeps null, so a cleared override reaches the model as None.
        return actions.ContainerParameters.model_validate(
            {key: value if value is not null else None for key, value in kwargs.items()}
        )


def add_container_parameters_args(parser: argparse.ArgumentParser) -> None:
    """Add the flags that set an action's container parameters to ``parser``.

    The flags are ``--entrypoint``, ``--command``, ``--command-form``, ``--workdir`` and ``--env``.
    ``roboto actions create``, ``roboto actions update`` and ``roboto actions invoke`` take them.
    """
    group = parser.add_argument_group(
        "Container parameters",
        "Specify parameters to pass to the action's Docker container at runtime. Creating or updating an action "
        "with them needs --image, and runs every invocation on the container runner.",
    )

    group.add_argument(
        "--entrypoint",
        required=False,
        type=lambda s: s if s != "null" else null,
        dest="entry_point",
        help=(
            "Container ENTRYPOINT override."
            ' Supports passing empty string ("") as an override, which unsets the ENTRYPOINT specified in the docker image.'  # noqa: E501
            " If updating or invoking action which has existing ENTRYPOINT override, specify ``null`` to remove the override."  # noqa: E501
            " Refer to docker documentation for more: "
            "https://docs.docker.com/engine/reference/builder/#entrypoint"
            " and https://docs.docker.com/engine/reference/run/#entrypoint-default-command-to-execute-at-runtime"
        ),
    )

    group.add_argument(
        "--command",
        required=False,
        type=lambda s: s if s != "null" else null,
        dest="command",
        help=(
            "Container CMD override."
            " If updating or invoking action which has existing CMD override, specify ``null`` to remove the override."
            " Refer to docker documentation for more: "
            "https://docs.docker.com/engine/reference/builder/#cmd and"
            " https://docs.docker.com/engine/reference/run/#cmd-default-command-or-options"
        ),
    )

    group.add_argument(
        "--command-form",
        required=False,
        choices=[form.value for form in DockerInstructionForm],
        default=DockerInstructionForm.Exec.value,
        dest="command_form",
        help=(
            "In ``exec`` form, the provided ``--command`` str is split into a list of strings"
            ' (e.g., ``--command "-c \'print(123)\'"`` is parsed as ``["-c", "print(123)"]``).'
            " In ``shell`` form, the provided ``--command`` str is not split"
            " (e.g., ``--command \"python -c 'print(123)'\"`` is parsed as ``[\"python -c 'print(123)'\"]``)."
        ),
    )

    group.add_argument(
        "--workdir",
        required=False,
        type=lambda s: s if s != "null" else null,
        dest="workdir",
        help=(
            "If updating, specify ``null`` to clear existing workdir."
            " Refer to docker documentation for more: https://docs.docker.com/engine/reference/run/#workdir"
        ),
    )

    group.add_argument(
        "--env",
        required=False,
        metavar="KEY=VALUE",
        nargs="*",
        action=KeyValuePairsAction,
        help=(
            "Zero or more ``<key>=<value>`` formatted pairs to set as container ENV vars. "
            "Do not use ENV vars for secrets (such as API keys). "
            "See documentation: https://docs.docker.com/engine/reference/run/#env-environment-variables"
        ),
    )


def add_release_args(parser: argparse.ArgumentParser) -> None:
    """Add the flags that describe an action release beyond its image, compute and container settings to ``parser``.

    The flags are ``--payload``, ``--grant``, ``--egress``, ``--output``, ``--staged-inputs``,
    its deprecated spelling ``--requires-downloaded-inputs``, ``--can-host-python-actions``, and
    ``--release-version``. ``roboto actions create`` and ``roboto actions update`` take them.
    """
    group = parser.add_argument_group(
        "Release",
        "What the published release runs and may do. Roboto runs each invocation of a release that ships only a "
        "Python file on the light runner when the release and the invocation fit there, and every other invocation "
        "on the container runner.",
    )
    group.add_argument(
        "--payload",
        required=False,
        type=pathlib.Path,
        metavar="PYTHON_FILE",
        help="Python file the release runs, at most 1 MiB.",
    )
    group.add_argument(
        "--grant",
        required=False,
        nargs="+",
        action="extend",
        metavar="ENTITY:VERB",
        help=(
            "What the release's runs may do in Roboto, as ``entity:verb`` grants; ``*`` matches any entity or verb. "
            "For example ``*:read`` reads everything, ``*:*`` performs every ordinary operation, and "
            "``credential:read`` reads the organization's secrets. The grants given replace the release's. A new "
            "action defaults to ``*:read``, so one that writes data, such as by creating topics or uploading files, "
            "must name grants that allow it; an update keeps the latest release's grants."
        ),
    )
    group.add_argument(
        "--egress",
        required=False,
        choices=[posture.value for posture in actions.EgressPosture],
        help=(
            "Whether the action's code needs the public internet: ``open`` if it does, ``deny_all`` if it must not "
            "reach it. An invocation cannot change it. A new action without an action.json defaults to ``deny_all``; "
            "an update keeps the latest release's."
        ),
    )
    group.add_argument(
        "--output",
        required=False,
        choices=[channel.value for channel in actions.OutputChannel],
        help=(
            "Where every invocation collects the action's outputs. ``dataset`` uploads them into a dataset: the one "
            "the invocation names as its upload destination, else the dataset it runs on, else the one dataset its "
            "inputs name by ID. ``artifacts`` keeps them as artifacts of the invocation, and ``none`` collects "
            "nothing. ``invocation_chooses`` lets each invocation name a dataset to upload into; an invocation that "
            "names none uploads into the dataset it runs on, else the one dataset its inputs name by ID, else keeps "
            "its outputs as artifacts. An invocation that uploads into a dataset runs on the container runner, so "
            "``dataset`` runs every invocation there. A new action without an action.json defaults to "
            "``invocation_chooses`` when it runs only an image, and to ``artifacts`` when it runs a Python file; an "
            "update keeps the latest release's."
        ),
    )
    group.add_argument(
        "--staged-inputs",
        required=False,
        choices=["true", "false"],
        type=str.lower,
        help=(
            "Whether a run's input files are downloaded before it starts. ``true`` runs every invocation on the "
            "container runner. A new action without an action.json defaults to ``false``. An update keeps the latest "
            "release's, unless --image or --payload adds or removes the image, which resets it to ``false``."
        ),
    )
    group.add_argument(
        "--can-host-python-actions",
        required=False,
        choices=["true", "false"],
        type=str.lower,
        help=(
            "Whether the release's image can run other actions' Python code, which needs python3 3.9 or later on its "
            "PATH. With ``true``, Roboto offers the image to Python actions; the release must have an image. "
            "``--image`` or ``--payload`` sets it to ``false`` unless this flag is given too, whatever action.json or "
            "the version being updated says."
        ),
    )
    group.add_argument(
        "--requires-downloaded-inputs",
        required=False,
        choices=["true", "false"],
        type=str.lower,
        help="Deprecated spelling of ``--staged-inputs``.",
    )
    group.add_argument(
        "--release-version",
        required=False,
        dest="release_version",
        help=(
            "Version number to publish, e.g. ``1.0.0``. Defaults to ``1.0.0`` for a new action and to a patch bump "
            "of the highest version used when publishing a release of an existing one."
        ),
    )
