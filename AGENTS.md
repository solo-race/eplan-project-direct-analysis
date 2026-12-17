# Working on this repository

## Scope

Maintain existing EPLAN projects through a small, local Python library and a JSON CLI. The current version reads selected records. Future tasks may add direct editing of existing projects, including language normalization, shorter descriptions and removal of obsolete circuits. Creating drawings from scratch is outside this project's scope.

## Keep project data private

- This is a public repository. Keep real projects, extracted tables, local paths, names, tags, measurements, reports, screenshots and command output outside the checkout and out of issues, commit messages and pull requests.
- Build synthetic records in temporary directories for tests. Do not publish fragments of a real project, including renamed files, encoded payloads, hashes or regression constants taken from one job.
- Do not send project data to network services. Use explicit file paths when staging changes. Inspect the entire staged diff and file list before publishing. The ignore rules intentionally allow only source, tests, documentation and package metadata. Extend the allowlist deliberately if a new source path is required.

## Implementation map

- `source.py` handles backup streams, CRCs and entry files. Empty folders can consume packed bytes without consuming a filename or checksum. Test this case when changing the pinned archive dependency.
- `records.py` handles index geometry, slot states, overflow fragments, compressed payloads and repeated object headers. Slot numbers include deleted rows. Keep physical layout details here.
- `reader.py` and `model.py` expose selected fields and preserve identifiers and raw multilingual text. Missing fields, empty strings and zero are distinct. Surface unsupported layouts explicitly.
- `analysis.py` produces review candidates. `geometry.py` compares drawing evidence. Keep project-specific naming, page size, wire colors, language rules and pin geometry out of defaults.
- `cli.py` handles options and JSON serialization. Keep stdout machine-readable and diagnostics on stderr.

## When implementing edits

1. Work from an unchanged source and write to a separate destination by default. Keep analysis side-effect free. Do not serialize the partial read model as a replacement project.
2. Locate a target by source revision, table, record ID and field or property key/index. Check the old value before applying a change. IDs are local to a table and revision. A tag or nearby caption alone may refer to several objects.
3. Preserve unrelated bytes, unknown fields, language markers and formatting. For variable-length changes, account for record capacity, compression, overflow, index entries and archive checksums. Report unsupported edits before producing a partial result.
4. For circuit changes, inspect symbols, linked contacts and coils, endpoints, cross-page references and related text. Moving graphics outside a frame leaves records in the database. A review finding alone does not authorize removal or establish that a circuit is unused.
5. Test a no-op and a targeted change on synthetic data. Reopen the output, compare intended changes and unrelated objects, and confirm the source remains unchanged. Distinguish local parse checks from verification in EPLAN. Report any unverified compatibility.

## Validation

Run these from the repository root.

```sh
uv sync --locked
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
```

Update `uv.lock` with `uv lock` when dependency metadata changes. Keep examples synthetic, update the README when public behavior changes, and add a small regression test for each new layout or editing operation.
