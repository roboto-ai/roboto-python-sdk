# 0.67.0
## Breaking Changes
  - Roboto chooses the runner a release runs on, and a release no longer names it. A release that ships only a Python payload runs on the light runner when it fits there (no `container`, no downloaded inputs, no dataset output, and a shape, timeout and `egress` the light runner offers); every other release runs on the container runner. `CreateReleaseRequest.substrate` and `CreateReleaseRequest.substrate_config` are removed, and a request or `action.json` release that sets `substrate`, `substrate_config` or `runner` is refused. Container settings move to `CreateReleaseRequest.container`, a `ContainerParameters`.
  - `ActionVersion.substrate` is replaced by `ActionVersion.runner`, a `Runner` (`Runner.Light` or `Runner.Container`), and `ActionVersion.substrate_config` by `ActionVersion.container`, a `ContainerParameters` or `None`. The `Substrate`, `FargateSubstrateConfig`, `MicrovmSubstrateConfig` and `SubstrateConfig` types are removed. `Runner` can be imported from `roboto` and `roboto.domain.actions`.
  - `roboto actions create` and `roboto actions update` drop `--substrate`. `--entrypoint`, `--command`, `--workdir` and `--env` now need an image, from `--image` or the release being updated. `roboto actions create --payload` without an image used to create an action on the container runner with 0.5 vCPU, 1024 MiB and 21 GiB; it now asks for 1024 MiB only, so the action runs on the light runner unless `--vcpu`, `--memory`, `--storage` or another flag asks for more than the light runner offers.
  - `CreateReleaseRequest.requires_downloaded_inputs` defaults to `None`: Server defaults decide.

## Features Added
  - `InvocationRecord.runner` names the runner an invocation ran on, a `Runner`: `Runner.Light` or `Runner.Container`. It is `None` on records from Roboto deployments that predate it.
  - `InvocationContext` takes `parameter_values` and `secret_values`, the invocation's parameter values and the values of the secrets they name, by parameter name, as an alternative to `parameters_file` and `secrets_file`, for example to test an action's code. `RobotoEnvKey.ActionParametersInEnv` (`ROBOTO_ACTION_PARAMETERS_IN_ENV`) and `RobotoEnvKey.for_secret_parameter(name)` (`ROBOTO_SECRET_<name>`) name the variables Roboto sets where it delivers parameters in the environment.
  - Experimental: `SubmitStructuredQueryRequest.include` names fields to add to each result. `["preview"]` adds a `preview` to each sessions, events or collections result, which is `null` where previews are not enabled for the organization. A field the target does not support is refused.

## Behavior Changes
  - `include_patterns` and `exclude_patterns` select files by the gitignore rules their docstrings describe, the rules a trigger's `required_inputs` already follow. This applies to `Dataset.list_files`, `Dataset.delete_files`, `Dataset.download_files`, the same three methods on `FileSystem`, the `--include` and `--exclude` options of `roboto datasets list-files`, `delete-files` and `download-files`, and the files an invocation's `FileSelector.paths` select. A script written against the earlier matching can now select, and so delete or download, different files:

    | Call | Before | Now |
    |---|---|---|
    | `delete_files(include_patterns=["report.csv"])` | deletes only `report.csv` at the dataset root | deletes every `report.csv`, at any depth |
    | `delete_files(exclude_patterns=["data/*.csv"])` | keeps `data/sub/x.csv` | deletes `data/sub/x.csv`, because `*` does not match `/` |
    | `delete_files(include_patterns=["a_b.txt"])` | also deletes `aXb.txt` | deletes only `a_b.txt` |

    In full: `[0-9]` matches one character from a set and `[!a]` one character outside it, `?` matches any one character except `/`, `**/x` also matches `x` at the dataset root, a pattern with no `/` matches at any depth, `*` does not match `/`, `_` and `%` match only themselves, a pattern that names a directory selects every file under it, and an exclude pattern matches at any depth, so `.**` also leaves out `logs/.cache/a.bag`. To select one file by its exact path, pass the path through `roboto.paths.path_to_pattern`.
  - `roboto.paths.path_to_pattern` escapes every glob character, a leading `!` or `#`, and leading or trailing whitespace, and anchors a path with no `/` at the dataset root, so the pattern it returns selects only that path: `path_to_pattern("report.csv")` returns `/report.csv`. It used to escape only `[` and `]`.

## Bugs Fixed
  - `InvocationContext.get_parameter`, `get_optional_parameter` and `get_secret_parameter` work on the light runner, and for a Python action on the container runner's pre-started tasks. Neither writes a parameters or a secrets file, so `get_parameter` used to raise there and `get_optional_parameter` returned the default. Roboto now sets `ROBOTO_ACTION_PARAMETERS_IN_ENV=1` there, delivers each secret parameter's value in `ROBOTO_SECRET_<name>`, and `InvocationContext.from_env` reads both from the environment. An invocation there that names a secret its organization does not have is refused when it is submitted.
  - A trigger whose globs accept a file hands its invocation that file. An invocation that selects files with `FileSelector.paths`, such as `**/clinvis_[0-9]*.mp4`, used to receive no files, or different ones, while the trigger accepted the upload.
  - The docstrings of `roboto.paths.pattern_to_like_value` and `roboto.paths.patterns_to_condition_group` say they approximate a glob and do not follow gitignore rules, and `FileSelector.paths` says its patterns follow the same rules as a trigger's `required_inputs`.

