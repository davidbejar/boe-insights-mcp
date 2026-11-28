# Cassette

Recorded BOE API responses, served by `evals.replay.ReplayTransport` so that evaluation runs
send nothing to the BOE. Written by `uv run python -m evals.record CALLS.json`.

- `cassette.json`: a list of entries `{method, url, accept, status, content_type, body_file,
  recorded_at}`. `url` is the full URL with the query parameters sorted; a request matches on
  method, `url` and the `Accept` header (the BOE picks the format by `Accept`).
- `<hash>.body`: one file per entry, the response body byte for byte. The name is a hash of the
  canonical request.

This directory stays empty until the owner approves a real recording run.
