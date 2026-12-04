# Copyright (c) 2026 Roboto Technologies, Inc.
#
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.

import hashlib
import importlib.metadata
import pathlib
import shutil
import subprocess
import tempfile
import typing

import roboto

from ....action_runtime import ActionRuntimeException

_IMAGE_REPOSITORY = "roboto-python-environment"
"""Local repository the image is tagged in; its tag is a hash of everything it is built from."""

_BUILD_INPUTS = pathlib.Path(__file__).parent
_DOCKERFILE = "python_environment.Dockerfile"
_LOCK = "requirements-image.lock"
_SDK_DIR = "roboto_sdk"
"""Directory of the build context holding the SDK, as the Dockerfile copies it into site-packages."""

_FAILED_BUILD_TAIL_LINES = 40


def python_environment_image(platform: typing.Optional[str] = None) -> str:
    """Return the tag of Roboto's Python environment image for the running SDK, building it if Docker lacks it.

    The image holds Python, the analysis packages Roboto's runners carry, pinned by hash, and this very SDK, copied in
    with its metadata, so the code in it sees the same ``roboto`` as the command that runs it. Its tag is a hash of
    all of that and of ``platform``, so a tag Docker already has is reused, and any change to the SDK or the packages
    builds a new image. Building takes a few minutes.

    Args:
        platform: Docker platform to build for, such as ``linux/arm64``; ``None`` builds for this machine.

    Raises:
        ActionRuntimeException: ``docker build`` fails.
    """
    with tempfile.TemporaryDirectory(prefix="roboto-python-environment-") as context_dir:
        context = pathlib.Path(context_dir)
        _stage_build_context(context)
        tag = f"{_IMAGE_REPOSITORY}:{_content_hash(context, platform)}"
        inspect_cmd = ["docker", "image", "inspect", tag]
        inspect = subprocess.run(inspect_cmd, capture_output=True)  # noqa: S603 -- a fixed docker command
        if inspect.returncode == 0:
            return tag

        print(
            f"Building Roboto's Python environment image {tag}. This takes a few minutes; later runs with this SDK "
            "reuse it.",
            flush=True,
        )
        build_cmd = [
            "docker",
            "build",
            "--progress=plain",
            *(["--platform", platform] if platform else []),
            "-f",
            str(context / _DOCKERFILE),
            "-t",
            tag,
            str(context),
        ]
        build = subprocess.run(  # noqa: S603 -- a fixed docker command
            build_cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )
        if build.returncode != 0:
            tail = "\n".join(build.stdout.splitlines()[-_FAILED_BUILD_TAIL_LINES:])
            raise ActionRuntimeException(
                f"Failed to build Roboto's Python environment image (docker build exited {build.returncode}). "
                f"The end of its output:\n{tail}"
            )
        return tag


def _content_hash(context: pathlib.Path, platform: typing.Optional[str]) -> str:
    digest = hashlib.sha256(f"platform={platform or ''}\n".encode())
    for path in sorted(p for p in context.rglob("*") if p.is_file()):
        digest.update(f"{path.relative_to(context).as_posix()}\n".encode())
        digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()[:16]


def _stage_build_context(context: pathlib.Path) -> None:
    """Stage the Dockerfile, the lock, and the running SDK's package and metadata into ``context``."""
    shutil.copyfile(_BUILD_INPUTS / _DOCKERFILE, context / _DOCKERFILE)
    shutil.copyfile(_BUILD_INPUTS / _LOCK, context / _LOCK)
    sdk = context / _SDK_DIR
    shutil.copytree(
        pathlib.Path(roboto.__file__).parent,
        sdk / "roboto",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    try:
        distribution = importlib.metadata.distribution("roboto")
    except importlib.metadata.PackageNotFoundError:
        # SDK code imported from a source directory without being installed has no metadata. It reports no version,
        # and neither does the image.
        return
    for file in distribution.files or []:
        # The metadata directory alone: the package itself is copied above, wherever this install keeps it.
        # direct_url.json records where an editable install's source lives on this machine, which the image lacks.
        if not file.parts[0].endswith(".dist-info") or file.name == "direct_url.json":
            continue
        target = sdk / pathlib.Path(*file.parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(pathlib.Path(str(distribution.locate_file(file))), target)
