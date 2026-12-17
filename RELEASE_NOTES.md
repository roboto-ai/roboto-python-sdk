# 0.71.0
## Breaking Changes
  - Removed modules that were deleted from the SDK's source in 2024 but were still shipped in the package. Code that imports them stops importing. Import `RobotoCommand` and `RobotoCommandSet` from `roboto.cli.command` instead of `roboto.cli.command.model`; `QuerySpecification` and `SortDirection` from `roboto.query` instead of `roboto.query.query`; `RobotoSearch` from `roboto` instead of `roboto.query.roboto_search`; and `Match` from `roboto.analytics.signal_similarity` instead of `roboto.query.signal_similarity`. `roboto.serde`, `roboto.query.precanned` and `QuerySignal` have no replacement.

## Features Added
  - `TransformationKind.RESIZE` (`"resize:<factor>"`) marks a representation whose images, or other pictures, were scaled by a factor in `(0, 1]` with every row kept. A read of a topic declared over a `data_range` can use such a representation, as it can one that is only re-encoded (`encode`). Such a read never uses a `downsample` representation, which may have dropped rows, so a representation that only makes each image smaller should list `resize` instead of `downsample`. Older Roboto deployments reject a read plan whose selector names `resize`, and treat a `resize` representation as they treat a `downsample` one.
  - Topics and schemas still load when Roboto returns a `canonical_data_type` this SDK version doesn't list: `MessagePathRecord` and `SchemaFieldRecord` read it as `CanonicalDataType.Unknown` instead of raising `pydantic.ValidationError`. A request that names such a type, such as `AddMessagePathRequest`, still raises `pydantic.ValidationError`.

## Behavior Changes
  - `HttpClient`, and so every SDK and CLI request to Roboto, reuses connections. A request to a host that an earlier request in the same process reached in the last 15 seconds is sent on that request's connection, with no new TCP connection or TLS handshake: `Dataset.from_id`, `list_files` and `get_topics` called in a row open one connection instead of three. Responses, errors, retries, timeouts and proxy settings are unchanged, and a request is never sent a second time because its connection was reused. Set the `ROBOTO_HTTP_CONNECTION_REUSE` environment variable to `0` to open a new connection for every request.

## Bugs Fixed
  - The `roboto` CLI's check for a newer release no longer makes every command exit with a traceback after `~/.roboto/tmp/cli_state.json` is left empty or cut off, as commands running at the same time could leave it. The CLI replaces a state file it cannot read, saves the file in one step, and a failed check no longer replaces a command's own error or exit status.
  - `Topic.set_default_representation` called without a `format` records no format, instead of keeping the format the representation already had, such as one registered for a single message path.
  - `S3IntegrationService.register_bucket` and `roboto orgs register-bucket` register a bucket in `us-east-1`, instead of raising `pydantic.ValidationError`, and register a bucket whose location S3 reports as `EU` under `eu-west-1`.
  - `Dataset.upload_files` and `FileSystem.upload_files` upload every file a generator yields, such as `path.glob("*.bag")`. They uploaded nothing, and raised no error.
  - `roboto users delete` deletes the caller's own user. It raised `TypeError` after the confirmation prompt and deleted nothing.

