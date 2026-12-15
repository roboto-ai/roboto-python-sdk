# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import argparse
import sys
import typing

from ...domain import actions
from ...domain.actions.action_config import CPU_UNITS_PER_VCPU
from ..common_args import parse_container_overrides
from ..terminal import print_error_and_exit
from ..validation import pydantic_validation_handler


def overlay_release_flags(args: argparse.Namespace, base: dict[str, typing.Any]) -> actions.CreateReleaseRequest:
    """Return the release ``base`` describes with the command line's release flags laid over it.

    ``base`` holds :py:class:`~roboto.domain.actions.CreateReleaseRequest` fields, from a config file, the
    action's latest release, or the defaults of a new action. A flag replaces what ``base`` says; container
    flags are merged into its ``container``. Roboto chooses the runner of each invocation of the result. Exits with
    an error, before anything is sent, for a release that runs nothing, that sets container flags without an image,
    or whose ``--staged-inputs`` and ``--requires-downloaded-inputs`` disagree.

    Args:
        args: The parsed command line of ``roboto actions create`` or ``roboto actions update``.
        base: The release before the flags.
    """
    release = dict(base)
    requirements = dict(release.get("launch_requirements") or {})

    had_image = _image_ref(release.get("executable")) is not None
    if args.image is not None or args.payload is not None:
        if (args.image is not None) is not had_image:
            # The release moves between shipping an image and shipping only code, so whether the old executable's
            # code read its inputs from disk says nothing about the new one: inputs are not staged unless
            # --staged-inputs says so.
            requirements["staged_inputs"] = False
        release["executable"] = {
            "image_ref": args.image,
            "payload": args.payload.read_bytes() if args.payload is not None else None,
        }
        # Whether an image can run Python actions is a fact about that image, so a new executable claims it only
        # when --can-host-python-actions says so again.
        release["can_host_python_actions"] = False
    if not release.get("executable"):
        print_error_and_exit("A release must run something: pass --image or --payload.")

    if args.timeout is not None:
        release["timeout_s_default"] = args.timeout * 60

    shape = dict(release.get("shape") or {})
    if args.vcpu is not None:
        shape["vcpu"] = args.vcpu / CPU_UNITS_PER_VCPU
    if args.memory is not None:
        shape["memory_mib"] = args.memory
    if args.storage is not None:
        shape["storage_gib"] = args.storage
    release["shape"] = shape

    replaced = {parameter.name for parameter in getattr(args, "parameter", None) or []}
    replaced |= {parameter.name for parameter in getattr(args, "put_parameters", None) or []}
    replaced |= set(getattr(args, "remove_parameters", None) or [])
    release["parameters"] = [
        *(
            parameter
            for parameter in (actions.ActionParameter.model_validate(p) for p in release.get("parameters") or [])
            if parameter.name not in replaced
        ),
        *(getattr(args, "parameter", None) or []),
        *(getattr(args, "put_parameters", None) or []),
    ]

    if _image_ref(release["executable"]) is not None:
        current = actions.ContainerParameters.model_validate(release.get("container") or {})
        container = parse_container_overrides(args, defaults=current) or current
        release["container"] = actions.ContainerParameters(
            entry_point=container.entry_point,
            command=container.command,
            workdir=container.workdir,
            env_vars=container.env_vars or {},
        )
    elif parse_container_overrides(args) is not None:
        print_error_and_exit(
            "--entrypoint, --command, --workdir and --env configure a container image; pass --image as well."
        )
    elif not _configures_anything(release.get("container")):
        release["container"] = None

    if args.grant:
        release["grants"] = args.grant
    if args.egress is not None:
        requirements["egress"] = args.egress
    if args.output is not None:
        requirements["output"] = args.output
    staged_inputs = _staged_inputs_flag(args)
    if staged_inputs is not None:
        requirements["staged_inputs"] = staged_inputs
    if requirements:
        release["launch_requirements"] = requirements
    if args.can_host_python_actions is not None:
        release["can_host_python_actions"] = args.can_host_python_actions == "true"
    if args.release_version is not None:
        release["version"] = args.release_version

    with pydantic_validation_handler("Action release"):
        return actions.CreateReleaseRequest.model_validate(release)


def _staged_inputs_flag(args: argparse.Namespace) -> typing.Optional[bool]:
    """Return what ``--staged-inputs``, or its deprecated spelling ``--requires-downloaded-inputs``, asks for.

    ``None`` when neither is given. Warns when the deprecated spelling is given, and exits with an error when the two
    spellings disagree.
    """
    if args.requires_downloaded_inputs is not None:
        print("[warning] --requires-downloaded-inputs is deprecated; use --staged-inputs.", file=sys.stderr)
        if args.staged_inputs is not None and args.staged_inputs != args.requires_downloaded_inputs:
            print_error_and_exit(
                "--staged-inputs and --requires-downloaded-inputs disagree; pass --staged-inputs only."
            )
    given = args.staged_inputs if args.staged_inputs is not None else args.requires_downloaded_inputs
    return given == "true" if given is not None else None


def _image_ref(executable: typing.Any) -> typing.Optional[str]:
    """The image a release's executable names, whether it is a model or its fields."""
    if executable is None:
        return None
    if isinstance(executable, dict):
        return executable.get("image_ref") or None
    return getattr(executable, "image_ref", None) or None


def _configures_anything(container: typing.Any) -> bool:
    """Whether a release's ``container`` sets any setting, as opposed to holding only defaults."""
    if container is None:
        return False
    parameters = actions.ContainerParameters.model_validate(container)
    return any((parameters.entry_point, parameters.command, parameters.env_vars, parameters.workdir))
