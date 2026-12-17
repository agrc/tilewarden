# TileWarden

TileWarden inventories map tiles in Google Cloud Storage, creates a local map for reviewing them, and can plan and apply cleanup of tiles outside a keep area.

## Setup

Requires Python 3.13 or newer. From a checkout:

```bash
python -m pip install -e '.[dev]'
gcloud auth application-default login
```

Google Cloud credentials are needed for inventory and cleanup apply. Inventory requests list object metadata and may incur Cloud Storage API charges; it does not download tile contents. Local tests do not contact Google Cloud.

## Common commands

Create an inventory:

```bash
tilewarden inventory my-bucket --output ./inventory
```

Inventory requests only the metadata it needs and fetches the next page while processing the current one. Use `--levels` to limit the listing to selected levels when the tile layout and prefix are known or can be inferred.

Open the inventory in the local map:

```bash
tilewarden viewer ./inventory/my-bucket-tile-footprints.gpkg
```

Plan cleanup using a keep-area GeoPackage in Web Mercator (EPSG:3857), review the plan in the map, then apply its manifest:

```bash
tilewarden cleanup plan ./inventory/my-bucket-tile-footprints.gpkg \
  --level 5 --extent ./keep.gpkg/keep --output ./cleanup
tilewarden viewer ./cleanup/my-bucket-cleanup-l05-plan.gpkg
tilewarden cleanup apply ./cleanup/my-bucket-cleanup-l05-manifest.json
```

Planning is local and does not change the bucket. Applying a reviewed manifest deletes objects and cannot be reliably undone. Each deletion checks the object's generation so a newer replacement is preserved; review the plan and bucket retention settings before confirming. Before deleting, cleanup checks and refreshes credentials if needed. If local Application Default Credentials need reauthentication, run `gcloud auth application-default login` and retry; this check does not verify bucket permissions.

Cleanup retains all existing tiles in each 16-by-16 tile supertile that intersects or touches the keep area. It uses a conservative 2 cm tolerance for observed differences between Esri and XYZ grid coordinates. Supertiles align to the Web Mercator tile origin and are clipped to the world at low zoom levels.

This matches the inspected Honeycomb cache with antialiasing disabled; other cache settings may produce different supertiles. Inventory output is unchanged. Existing manifests retain their original deletion candidates and must be replanned to use this rule.

For command options and additional examples, run `tilewarden --help` or `tilewarden <command> --help`.

## Development

```bash
python -m pytest
ruff check .
ruff format --check .
node --test tests/viewer.test.cjs
```
