## Agent skills

### Issue tracker

Issues and specs live in GitHub Issues for `agrc/tilewarden`; use the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Domain docs

Read `CONTEXT.md` and relevant ADRs under `docs/adr/` before exploring when those files exist. See `docs/agents/domain.md`.

## Development guidance

- Python 3.13 is the minimum supported version. `pyproject.toml` is the source of truth for dependencies, entry points, and tool configuration.
- For local work, activate the existing `tilewarden` conda environment before running tests or Ruff. If dependencies are missing, install the development extras with `python -m pip install -e '.[dev]'`.
- Keep tests offline. Use fakes for Cloud Storage; do not run inventory or cleanup apply against a real bucket as part of routine validation.
- Run `python -m pytest`, `node --test tests/viewer.test.cjs`, `ruff check .`, and `ruff format --check .` for relevant changes.

## Architecture and invariants

- `cli.py` wires commands; `gcs.py` handles Cloud Storage; `parsing.py` interprets object paths; `inventory.py` aggregates tiles; `footprints.py` computes bounds; `geopackage.py` and `output.py` write inventory outputs; `cleanup.py` plans and applies cleanup; `viewer.py` serves the local map.
- The supported tile model is XYZ Web Mercator (EPSG:3857). Do not imply support for custom matrix sets, TMS row origins, or other coordinate systems without implementing and testing them.
- Inventory, viewer, and cleanup planning must not mutate bucket contents. Cleanup apply may delete only objects named by the reviewed manifest, and must retain generation-match protection and explicit user confirmation.
- Cleanup extents must be Polygon or MultiPolygon data in EPSG:3857. Tiles intersecting or touching the keep extent are retained; only disjoint tiles are candidates.
