<p align="center">
  <img src="assets/icons/wordmark.png" width="520" alt="SDI Publisher"/>
</p>

<h1 align="center">SDI Publisher (QGIS plugin)</h1>

<p align="center">
  <a href="LICENSE"><img alt="License: GPL v3" src="https://img.shields.io/badge/License-GPLv3-blue.svg"></a>
  <img alt="QGIS" src="https://img.shields.io/badge/QGIS-%E2%89%A5%203.16-589632">
  <img alt="Status" src="https://img.shields.io/badge/status-experimental-orange">
</p>

Publish the layers of your QGIS project across a full spatial data
infrastructure (SDI): upload vectors to a PostgreSQL/PostGIS database,
publish the resulting tables and your rasters to GeoServer, describe them
in GeoNetwork with ISO 19139 metadata (INSPIRE or NEM), and keep an
inventory of what is where.

This plugin shares patterns — and the same UI design — with its sibling
[style-reloader-qgis](https://github.com/pepquemen/style-reloader-qgis)
(encrypted credential storage, `core/` + `gui/` layout, shared theme
module).

## Current status

Nine-page window sharing the design system of `style-reloader-qgis`:

- **Connection page** — three service blocks (Postgres / GeoServer /
  GeoNetwork). Each has a list of saved named connections, a **Manage…**
  dialog (add/edit/delete/set-default) and a **Connect** button.
  Connecting to one service doesn't require the others. All credentials
  are stored encrypted in the QGIS Authentication Manager
  (`QgsAuthManager`), never in plain text.
- **Postgres page** — schema selector (in the header), list of the QGIS
  project's layers with checkboxes, a contextual table name field, and a
  **Configure** dialog (SRID, geometry column, primary key, GIST spatial
  index, promote to multi, ignore precision, behaviour when the table
  already exists). Upload runs via GDAL's `VectorTranslate` (the ogr2ogr
  engine, in-process — no external `.exe`), with a progress dialog and
  Cancel.
- **GeoServer page** — lists the selected Postgres schema's tables, flags
  which are already published (comparing the featuretype's `nativeName`),
  filter by status, and publishes with per-layer, multilingual
  (user-configurable languages) title/abstract metadata. Optional
  translation assistance via a self-hosted LibreTranslate server
  (configured in Preferences, never required).
- **Styles page** — GeoServer styles in three views:
  - *Publish* — the styles of the project's layers (exported to SLD by QGIS)
    and/or `.sld` files go to a workspace, or to global styles, under the
    name you give them (by default the table code). They can be set on the
    published layer of the same name, as default or alternative style.
  - *To QGIS* — a GeoServer style is loaded into layers of the QGIS project.
    The current QGIS style is kept: the GeoServer one is added to the
    layer's style manager as `GeoServer: <style>`. Styles that can't fit
    the layer (a vector style on a raster, a point style on polygons…) are
    refused or flagged.
  - *Assign* — styles of one workspace (or global) are set on published
    layers of the same or another workspace: one style to many layers, or
    each layer the style with its own name. A style from another workspace
    is first copied into the layer's workspace (never overwriting a
    different style with that name). One click checks the layers still on
    a built-in style; from the Inventory, *Assign a style…* opens this view
    with the selected layers checked.

  Every view shows a legend preview drawn by GeoServer and writes each
  result to the log — with QGIS's or GeoServer's own explanation when
  something fails — and to *View → Panels → Log Messages → SDI Publisher*.
- **Rasters page** — publishes raster layers of the project, or GeoTIFF
  files added by hand (e.g. from a NAS), to a chosen GeoServer workspace:
  - optional conversion to **Cloud Optimized GeoTIFF** with GDAL
    (DEFLATE / LZW / ZSTD / JPEG, internal overviews, predictor chosen from
    the data type); unchecked, the original GeoTIFF is uploaded as is;
  - upload through GeoServer's REST API (`coveragestores/…/file.geotiff`):
    the file is stored in GeoServer's data directory and the store + layer
    are created in one call — no SSH access to the server needed. Publishing
    a raster that already exists replaces it, after confirmation;
  - title/abstract per configured language and keywords (default: the
    workspace name);
  - optional **PostGIS catalog** in the schema you choose
    (`<schema>.cataleg_rasters`, created on first use): footprint polygon
    with a GIST index, original file path/size/date, CRS, resolution,
    size, bands, data type, nodata, min/max, compression, titles, keywords,
    user and date. Every republication adds a new version; only the latest
    is flagged `actual`. Pixels are never stored in the database;
  - runs as a background `QgsTask` with progress and Cancel.

  Large files go through the server's nginx, so `client_max_body_size` may
  need raising; for multi-GB rasters copy them to the server (e.g. `rsync`
  from the NAS) instead.
- **GeoNetwork page** — ISO 19139 metadata records for every published
  layer (vector and raster), with **INSPIRE** (default) or **NEM**
  templates. The plugin acts as its own harvester: titles and abstracts
  per language, keywords, geographic extent, CRS, spatial representation,
  WMS/WFS/WCS links and dates are read from GeoServer; the rest (lineage,
  INSPIRE theme, topic categories, temporal extent, resolution, conditions
  of use) is completed in the form, which lists the mandatory fields still
  missing. Organisation defaults (contact, licence, identifier namespace,
  GeoNetwork group, publish to everyone) live in an **Organisation
  profile**. Bulk actions create the missing records or refresh the
  automatic fields of existing ones, and **Validate** runs GeoNetwork's
  own validation. The GeoServer layer can be linked to its record
  (`metadataLink`, shown in the WMS/WFS capabilities).
  The page also has an **Import XML** view, for records generated by
  another tool: ISO 19139 or ISO 19115-3 files (one per table code, e.g.
  `inc_ext_zon_001.xml`) are checked first — well-formed, format, resource
  identifier and code, mandatory INSPIRE / NEM elements, title languages,
  the GeoServer layer, duplicate codes and UUID conflicts — and then
  uploaded as they are, without merging. A file whose code already has a
  record overwrites it (after a confirmation that lists them, and a warning
  when the record was edited in GeoNetwork after the file was generated),
  keeping that record's UUID; only that value is written into the file.
  Records can be linked to their GeoServer layer and validated right after.
  ISO 19115-3 records are shown read-only in the form and skipped by the
  automatic updates, which only handle ISO 19139.

  **UUIDs** of new records are deterministic: a version-5 UUID of the
  resource identifier (`uuid5(NAMESPACE_URL, "<namespace><code>")`), so any
  tool that follows the same rule gets the same UUID for the same code.
- **Sync page** — after a change in Postgres or a replaced raster:
  recalculate bbox / reset attributes in GeoServer, **check** which
  GeoNetwork records are out of date (extent, service links) and
  **update** their automatic fields.
- **Inventory page** — read-only overview of the whole SDI, in five views:
  - *Chain* — one row per table code: PostGIS → GeoServer → GeoNetwork,
    with GeoServer title/abstract translations per language, the record's
    standard, languages and validity, and every problem found (*Table
    deleted*, *Orphan record*, *Not in GeoServer*, *Name ≠ code*, *No
    metadata*, *Invalid metadata*, *Untranslated*…);
  - *Postgres* by schema, *GeoServer* by workspace (with translations,
    default and alternative styles, the OGC services that offer each layer
    — WMS, WFS, WCS, WMTS — and whether each one is public or needs a
    login, and whether the layer links to its record), *GeoNetwork* records
    (code, standard, languages, validity, layer, last change);

    *Public* means the layer appears in the service's GetCapabilities
    requested anonymously; *private* that it only appears when logged in.
    Layers still on a built-in GeoServer style (*polygon*, *line*, *point*,
    *raster*, *generic*) are flagged *Generic style*.
  - *Rasters* — original repository folder ↔ PostGIS raster catalog ↔
    GeoServer (*Not published*, *Original modified*, *Original missing*,
    *Missing in GeoServer*, *Not catalogued*).

  Search, status filter chips, **Ctrl+C** / right-click copy of any cell
  or row, export of the filtered view to CSV or of every view to an
  **Excel** workbook (one sheet per view). Reading runs in a background
  `QgsTask`.
- **About page** — plugin info, authors and links.

### How the pieces are tied together

- The **table code** is the key of everything: codes are unique in the
  database, the GeoServer layer is named like its table, and the
  GeoNetwork record carries `<namespace><code>` as resource identifier
  (default namespace `https://ide.riscbal.uib.cat/id/`).
- **GeoNetwork is the single source of metadata.** The plugin keeps no copy
  of the records: it reads the current XML before editing, checks
  `changeDate` before saving (and warns if someone changed the record in
  the meantime), and only replaces the elements it manages — edits made in
  GeoNetwork's web editor are kept. Automatic updates touch only extent,
  CRS, links, identifier and dates.

## Requirements

- **QGIS ≥ 3.16** (uses the GDAL/OGR Python bindings bundled with QGIS; no
  extra Python packages needed — `requests` ships with QGIS).
- **PostgreSQL + PostGIS** reachable from the QGIS machine.
- **GeoServer** with REST API access (an administrator account, or a user
  with REST rights on the target workspaces). The *Sync ▸ attributes* reset
  needs **GeoServer ≥ 2.21.2**.
- **GeoNetwork 4.x** with an account that can edit records (Editor in the
  target group, or Reviewer to publish them to everyone).
- Optional: a self-hosted [LibreTranslate](https://libretranslate.com/)
  server for metadata translation.

## Security notes

- Passwords and the LibreTranslate API key are stored encrypted in the
  QGIS Authentication Manager (protected by your QGIS master password);
  only non-sensitive parameters go to QGIS settings.
- GeoServer and GeoNetwork use HTTP Basic Auth — **use `https://` URLs**. The
  plugin warns you before saving a connection over plain `http://`.
- TLS certificates are always verified.

## Structure

```
sdi_publisher/
├── core/                        # logic
│   ├── connection_store.py       # generic multi-connection store (+ QgsAuthManager)
│   ├── pg_connection.py
│   ├── geoserver_connection.py   # REST client (requests + Basic Auth)
│   ├── geonetwork_connection.py  # GeoNetwork 4 REST client (Basic Auth + XSRF token)
│   ├── metadata_profile.py        # organisation profile, INSPIRE themes, topic categories
│   ├── metadata_builder.py        # GeoServer → record fields ("harvester")
│   ├── iso_metadata.py            # ISO 19139 build / read / partial patch (INSPIRE, NEM)
│   ├── xml_import.py              # checks and UUID handling of imported XML records
│   ├── upload_config.py
│   ├── uploader.py                # GDAL VectorTranslate upload (+ native fallback)
│   ├── style_tools.py             # SLD export/import, style checks
│   ├── ide_inventory.py           # Postgres ↔ GeoServer ↔ GeoNetwork (+ rasters) cross-check
│   ├── raster_tools.py            # COG conversion, raster inspection, Rasters page settings
│   ├── raster_catalog.py          # PostGIS raster catalog (cataleg_rasters)
│   ├── language_config.py         # user-configurable metadata languages
│   ├── available_languages.py     # languages offered in the "add language" menu
│   ├── translation_glossary.py    # cached translations, consulted before the API
│   ├── libretranslate_client.py / libretranslate_config.py
│   └── settings_migration.py      # one-off QSettings migration from the old plugin name
├── gui/                         # interface: main window and pages
│   ├── main_dialog.py            # sidebar + header-stack + content-stack
│   ├── connection_panel.py       # 3 service blocks
│   ├── connection_manager_dialog.py  # reusable manage-connections dialog
│   ├── postgres_panel.py
│   ├── geoserver_panel.py
│   ├── styles_panel.py           # Publish / To QGIS / Assign styles
│   ├── geonetwork_panel.py       # metadata records
│   ├── xml_import_view.py        # GeoNetwork → Import XML
│   ├── metadata_profile_dialog.py
│   ├── task_helpers.py           # run a function in a QgsTask
│   ├── sync_panel.py
│   ├── raster_panel.py
│   ├── inventory_panel.py
│   ├── about_panel.py
│   ├── config_dialog.py
│   ├── preferences_dialog.py     # optional LibreTranslate settings
│   ├── check_helpers.py          # "Select all / Deselect all" toggle
│   ├── styles.py                 # shared theme (colors, stylesheet)
│   └── icons.py                  # themed SVG icon loader
├── assets/icons/
├── LICENSE
├── metadata.txt
├── sdi_publisher.py             # main plugin class
└── __init__.py                  # classFactory
```

## Installation

1. Download `sdi_publisher.zip` from the
   [latest release](https://github.com/pepquemen/sdi-publisher/releases).
2. In QGIS: *Plugins ▸ Manage and Install Plugins… ▸ Install from ZIP*.
3. Select the ZIP and install.

> Don't use GitHub's green **Code ▸ Download ZIP** button: it wraps the
> files in a `sdi-publisher-main/` folder, and QGIS needs the plugin folder
> to be called `sdi_publisher`.

### From source

```bash
git clone https://github.com/pepquemen/sdi-publisher.git sdi_publisher
```

Clone (or symlink) it into your QGIS profile's plugins directory — e.g.
`%APPDATA%\QGIS\QGIS3\profiles\default\python\plugins\` on Windows or
`~/.local/share/QGIS/QGIS3/profiles/default/python/plugins/` on Linux —
and enable it from the Plugin Manager.

To build a release ZIP, zip the `sdi_publisher` folder itself (without
`.git/` or `__pycache__/`):

```bash
git archive --format=zip --prefix=sdi_publisher/ -o sdi_publisher.zip HEAD
```

> Renamed from **PostGIS Uploader**. If you're upgrading an existing
> install, saved connections and settings are migrated automatically on
> first load (`core/settings_migration.py`); the plugin will need to be
> re-enabled in the Plugin Manager since it now lives in a differently
> named folder.

## Roadmap

- [x] Multi-service connection model (Postgres / GeoServer / GeoNetwork) with
      saved named connections and encrypted credentials
- [x] Fast PostGIS upload (GDAL VectorTranslate) with progress/cancel
- [x] GeoServer publish with already-published detection and multilingual
      metadata
- [x] Sync tab for bbox/attributes refresh
- [x] Inventory tab (Postgres ↔ GeoServer ↔ GeoNetwork cross-check)
- [x] Rasters tab: COG conversion, GeoServer upload, PostGIS catalog,
      raster inventory (repository ↔ catalog ↔ GeoServer)
- [x] Import of ISO 19139 / ISO 19115-3 XML records (0.4.0)
- [x] Styles page (0.3.0): publish from QGIS layers or .sld files, load into
      QGIS, assign across workspaces
- [x] GeoNetwork (0.2.0, replaces GeoNode): ISO 19139 INSPIRE/NEM records
      generated from GeoServer, validation, stale-record detection, chain
      inventory with Excel export
- [ ] Publish the QGIS raster style to GeoServer (meanwhile, use
      [Style Reloader](https://github.com/pepquemen/style-reloader-qgis) ≥ 0.1.3)
- [ ] Move uploads/publishing to a background `QgsTask` so the UI never
      blocks on very large layers

## Contributing

Bug reports and feature requests are welcome in the
[issue tracker](https://github.com/pepquemen/sdi-publisher/issues).

## Authors

Josep Quevedo & Pau Morell — Natural Hazards and Emergencies Observatory,
Balearic Islands.

## License

Copyright © 2026 Josep Quevedo & Pau Morell.

This program is free software: you can redistribute it and/or modify it
under the terms of the GNU General Public License as published by the Free
Software Foundation, either version 3 of the License, or (at your option)
any later version. See [LICENSE](LICENSE) for the full text.
