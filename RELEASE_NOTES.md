# 0.73.0
## Features Added
  - `roboto actions invoke-local --keep-topic-data` caches the topic data an action reads, so later runs given the flag read it from the local cache. Best for iterating locally on actions that read a fair amount of topic data per invocation. Topics stored as MCAP are not cached. The action's image needs this SDK version or later. `roboto cache clear` deletes cached topic data and any downloaded input files.
  - A read-only S3 bucket can be registered with `allowed_prefixes`, which limits Roboto to those key prefixes. `S3IntegrationService.register_bucket` and `RegisterS3IntegrationRequest` take it, and `S3BucketIntegrationRecord` reports it. Roboto refuses to import an object outside a bucket's allowed prefixes.

## Behavior Changes
  - `get_data` and `get_data_as_df` on topics, message paths and events now cache topic data under the directory `ROBOTO_CACHE_DIR` names, or the operating system's per-user cache directory, in its `topic-data` subdirectory, where `roboto cache size` and `roboto cache clear` reach it unless your config profile sets another `cache_dir`. They used `~/.cache/roboto/topic-data` whatever `ROBOTO_CACHE_DIR` said. On Linux with `ROBOTO_CACHE_DIR` and `XDG_CACHE_HOME` unset the directory is the same. Elsewhere, files already in `~/.cache/roboto/topic-data` are no longer read, so each topic is downloaded once more; delete that directory to free its space. A `cache_dir` argument is used as before.
  - `TopicDataService.DEFAULT_CACHE_DIR` is deprecated, and nothing reads it.

