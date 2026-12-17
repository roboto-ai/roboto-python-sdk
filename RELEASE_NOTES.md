# 0.70.0
## Breaking Changes
  - `get_data_as_df` on `Topic`, `MessagePath` and `Event` returns different column types for MCAP topics with ROS 1, ROS 2, IDL or protobuf messages. Numeric columns keep their recorded type, such as `uint8` or `float32`, instead of `int64` or `float64`; array cells are numpy arrays instead of lists; and columns follow the message schema's order. Cast narrow columns before arithmetic that can overflow, and test an array cell with `len(cell)` instead of `if cell:`.

## Features Added
  - APIs marked `@experimental` are now called Beta. The notice that the decorator puts at the top of a docstring, which `help()` shows, opens with "**Beta**" where it said "**Experimental**". Anyone can use a Beta API, and it may change or be removed without notice. The decorator and the `roboto.experimental` package keep their names.
  - The docstrings of `SubmitStructuredQueryRequest.include` and `SubmitStructuredQueryRequest.value_counts` call the fields Preview where they said "Experimental". Each field has an effect only for the organizations and users that Roboto has turned its feature on for.
  - `Topic.get_data` and `Topic.get_data_as_df` read MCAP topics with protobuf messages.
  - `HttpRangeReader` and `roboto.formats.mcap.open_for_window` take a `url_refresher`, which supplies a fresh URL when a signed URL expires.
  - The `ROBOTO_MCAP_DECOMPRESSION_THREADS` environment variable sets how many threads decompress MCAP data during a read.

## Behavior Changes
  - `Topic.get_data_as_df` reads MCAP topics with ROS 1, ROS 2, IDL or protobuf messages several times faster and in less memory.
  - MCAP topic reads download data in parallel.

## Bugs Fixed
  - Long MCAP topic reads no longer fail when a signed download URL expires or a download breaks off.
  - `roboto.experimental.topics.Topic.get_data_as_record_batches` (beta) returns correct values for JSON integers beyond 64 bits and for some XCDR2-encoded messages.
  - `Topic.get_data` and `Topic.get_data_as_df` return the columns of a Parquet topic in the file's order, instead of an order that could change between reads.
  - `HttpRangeReader` errors and logs no longer include a signed URL's signature.
  - File uploads, downloads and `HttpRangeReader` reads wait as long as a server's `Retry-After` asks, for up to 15 minutes, instead of failing after a few retries.
  - `HttpRangeReader`s in one process share up to 32 connections per host and keep them open between files.

