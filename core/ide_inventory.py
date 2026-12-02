"""
SDI inventory: what is in PostGIS, what GeoServer publishes, what GeoNetwork
describes, and how the three line up.

Pure logic, no Qt widgets, so it can run inside a QgsTask (background
thread). The Inventory page (gui/inventory_panel.py) only renders the result.

    build_ide_inventory(pg_conn, gs_conn, gn_conn, langs2, namespace,
                        progress, canceled, raster_cfg) -> dict

Any connection may be None; the parts that need it are then skipped and the
matching values read "not checked" (None).

Matching rules
--------------
* The common key is the **table code**. Codes are unique in the database,
  the GeoServer layer must be named like the table it reads, and the
  GeoNetwork record carries ``<namespace><code>`` as resource identifier.
* A GeoServer featuretype points at a Postgres table through its datastore's
  ``schema`` parameter plus the featuretype ``nativeName``. If the published
  layer name differs it is flagged *name ≠ code*.
* Only PostGIS datastores pointing at the same database name as the Postgres
  connection are matched. Other stores are "External source".
* Rasters (coverages) are keyed by their layer name.
"""

from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime

from . import metadata_builder as mb

# ── Statuses ────────────────────────────────────────────────────────────
# Shared issue labels (the chain view lists every issue, the status is the
# worst one).
ST_OK = "OK"
ST_TABLE_DELETED = "Table deleted"
ST_ORPHAN_RECORD = "Orphan record"
ST_NOT_IN_GS = "Not in GeoServer"
ST_NAME = "Name ≠ code"
ST_NO_MD = "No metadata"
ST_INVALID = "Invalid metadata"
ST_UNTRANSLATED = "Untranslated"
ST_NOT_VALIDATED = "Not validated"
ST_DISABLED = "Disabled"
ST_SQL_VIEW = "SQL view"
ST_EXTERNAL = "External source"
ST_DUPLICATE = "Duplicate record"
ST_NO_CODE = "No code"
ST_UNCHECKED = "Not checked"
ST_GENERIC_STYLE = "Generic style"

# GeoServer's built-in styles: a layer still using one has no style of its own.
GENERIC_STYLES = {"generic", "point", "line", "polygon", "raster", "default_point",
                  "default_line", "default_polygon", "default_raster"}
SERVICES = ["WMS", "WFS", "WCS", "WMTS"]

# Order = severity (first match is the row's status).
CHAIN_STATUSES = [ST_TABLE_DELETED, ST_ORPHAN_RECORD, ST_NOT_IN_GS, ST_NAME, ST_NO_MD,
                  ST_INVALID, ST_UNTRANSLATED, ST_GENERIC_STYLE, ST_DISABLED, ST_EXTERNAL,
                  ST_SQL_VIEW, ST_OK]
PG_STATUSES = [ST_NOT_IN_GS, ST_NAME, ST_NO_MD, ST_OK, ST_UNCHECKED]
GS_STATUSES = [ST_TABLE_DELETED, ST_NAME, ST_NO_MD, ST_INVALID, ST_UNTRANSLATED,
               ST_GENERIC_STYLE, ST_DISABLED, ST_SQL_VIEW, ST_EXTERNAL, ST_OK]
GN_STATUSES = [ST_ORPHAN_RECORD, ST_DUPLICATE, ST_NO_CODE, ST_INVALID, ST_UNTRANSLATED,
               ST_NOT_VALIDATED, ST_OK]

_KIND = {"r": "table", "p": "table", "v": "view", "m": "mat. view", "f": "foreign"}

# Parallel REST calls for featuretype/coverage details (N+1 problem).
_MAX_WORKERS = 6


class InventoryCanceled(Exception):
    pass


def first_line(text, limit=None):
    """First non-empty line of a comment (shortened only if limit is given)."""
    if not text:
        return ""
    for line in str(text).splitlines():
        line = line.strip()
        if line:
            if limit and len(line) > limit:
                return line[:limit - 1].rstrip() + "…"
            return line
    return ""


def _clean(value):
    """Turn QVariant NULLs / None / empty strings into None."""
    if value is None:
        return None
    try:
        if hasattr(value, "isNull") and value.isNull():
            return None
    except Exception:
        pass
    text = str(value)
    return value if text.strip() and text != "NULL" else None


def _worst(issues, order):
    for s in order:
        if s in issues:
            return s
    return ST_OK


# ── Postgres ────────────────────────────────────────────────────────────
PG_SPATIAL_SQL = """
SELECT gc.f_table_schema,
       gc.f_table_name,
       string_agg(DISTINCT gc.type, ', ') AS geom_types,
       max(gc.srid) AS srid,
       obj_description(c.oid, 'pg_class') AS comment,
       c.reltuples::bigint AS approx_rows,
       c.relkind::text AS relkind
FROM geometry_columns gc
JOIN pg_namespace n ON n.nspname = gc.f_table_schema
JOIN pg_class c ON c.relname = gc.f_table_name AND c.relnamespace = n.oid
GROUP BY gc.f_table_schema, gc.f_table_name, c.oid, c.reltuples, c.relkind
ORDER BY 1, 2
"""


def read_postgres(pg_conn):
    """Return one dict per spatial table/view (from geometry_columns)."""
    rows = pg_conn.execute_sql(PG_SPATIAL_SQL) or []
    out = []
    for r in rows:
        schema, table, geom, srid, comment, approx, relkind = (list(r) + [None] * 7)[:7]
        comment = _clean(comment)
        comment = str(comment).strip() if comment else None
        try:
            approx = int(approx)
        except (TypeError, ValueError):
            approx = -1
        kind = _KIND.get(str(relkind or ""), str(relkind or ""))
        out.append({
            "schema": str(schema),
            "table": str(table),
            "comment": comment,
            "display_name": first_line(comment) or str(table),
            "geom_types": str(_clean(geom) or ""),
            "srid": int(srid) if _clean(srid) is not None else None,
            # reltuples is -1 (never analysed) or meaningless for views
            "approx_rows": approx if (approx >= 0 and kind in ("table", "mat. view")) else None,
            "kind": kind,
            "publications": [],
            "record": None,
            "issues": [],
            "status": ST_UNCHECKED,
            "renamed": False,
        })
    return out


# ── GeoServer ───────────────────────────────────────────────────────────
def _is_sql_view(detail):
    entries = ((detail or {}).get("metadata") or {}).get("entry") or []
    if isinstance(entries, dict):
        entries = [entries]
    return any(isinstance(e, dict) and e.get("@key") == "JDBC_VIRTUAL_TABLE"
               for e in entries)


def _texts(gs_conn, detail, intl_key, plain_key):
    return gs_conn.intl_texts(detail, intl_key, plain_key)


def lang_coverage(texts, langs2):
    """{lang2: bool} — is there text in each language? Untranslated plain
    text ('' key) counts for the main language only."""
    out = {}
    for i, l in enumerate(langs2):
        out[l] = bool(texts.get(l)) or (i == 0 and bool(texts.get("")))
    return out


def read_geoserver(gs_conn, pg_dbname=None, langs2=None, progress=None, canceled=None):
    """
    Return (workspaces, layers): sorted workspace names (also empty ones) and
    one dict per published featuretype or coverage.
    """
    progress = progress or (lambda p: None)
    canceled = canceled or (lambda: False)
    langs2 = langs2 or ["ca", "es", "en"]

    workspaces = sorted(gs_conn.list_workspaces())
    vstores, cstores = [], []
    for i, ws in enumerate(workspaces):
        if canceled():
            raise InventoryCanceled()
        for ds in gs_conn.list_datastores(ws):
            vstores.append((ws, ds, gs_conn.get_datastore_info(ws, ds)))
        try:
            for cs in gs_conn.list_coveragestores(ws):
                cstores.append((ws, cs))
        except Exception:
            pass
        progress(5 + 20 * (i + 1) / max(1, len(workspaces)))

    jobs = []
    for ws, ds, info in vstores:
        if canceled():
            raise InventoryCanceled()
        for name in gs_conn.list_featuretypes(ws, ds):
            jobs.append(("vector", ws, ds, info, name))
    for ws, cs in cstores:
        if canceled():
            raise InventoryCanceled()
        try:
            for name in gs_conn.list_coverages(ws, cs):
                jobs.append(("raster", ws, cs, {"type": "Coverage"}, name))
        except Exception:
            pass
    progress(30)

    def fetch(kind, ws, store, name):
        if kind == "raster":
            detail = gs_conn.get_coverage_detail(ws, store, name)
        else:
            detail = gs_conn.get_featuretype_detail(ws, store, name)
        try:
            pub = gs_conn.get_layer_publishing(ws, name)
        except Exception:
            pub = None
        return detail, pub

    # What each OGC service advertises, logged in and anonymously (8 requests
    # in the background while the layer details are read).
    def caps(service, anonymous):
        try:
            return gs_conn.service_layer_names(service, anonymous)
        except Exception:
            return None

    layers = []
    pool = ThreadPoolExecutor(max_workers=_MAX_WORKERS)
    try:
        caps_futures = {(svc, anon): pool.submit(caps, svc, anon)
                        for svc in SERVICES for anon in (False, True)}
        futures = {pool.submit(fetch, kind, ws, st, name): (kind, ws, st, info, name)
                   for kind, ws, st, info, name in jobs}
        for n, fut in enumerate(as_completed(futures), 1):
            if canceled():
                raise InventoryCanceled()
            kind, ws, store, info, name = futures[fut]
            try:
                detail, pub = fut.result()
                detail = detail or {}
                error = None if detail else "layer detail not found"
            except Exception as e:
                detail, pub, error = {}, None, str(e)
            db = info.get("database")
            same_db = (not db or not pg_dbname or str(db).lower() == str(pg_dbname).lower())
            is_postgis = kind == "vector" and "postgis" in str(info.get("type") or "").lower()
            title = _clean(detail.get("title"))
            titles = _texts(gs_conn, detail, "internationalTitle", "title")
            abstracts = _texts(gs_conn, detail, "internationalAbstract", "abstract")
            native = detail.get("nativeName") or detail.get("nativeCoverageName") or name
            layers.append({
                "kind": kind,
                "workspace": ws,
                "datastore": store,
                "layer": name,
                "native_name": native if kind == "vector" else name,
                "title": str(title) if title else None,
                "display_name": str(title) if title else name,
                "titles": titles,
                "abstracts": abstracts,
                "title_langs": lang_coverage(titles, langs2),
                "abstract_langs": lang_coverage(abstracts, langs2),
                "metadata_links": gs_conn.metadata_links(detail),
                "store_type": info.get("type") or "",
                "schema": info.get("schema") or ("public" if is_postgis else None),
                "database": db,
                "is_postgis": is_postgis,
                "same_db": same_db,
                "sql_view": _is_sql_view(detail),
                "enabled": detail.get("enabled", True) not in (False, "false")
                           and (pub or {}).get("enabled", True),
                "advertised": (pub or {}).get("advertised", True),
                "default_style": (pub or {}).get("default_style") if pub else None,
                "styles": (pub or {}).get("styles") or [],
                "services": {},
                "error": error,
                "table_exists": None,
                "pg_comment": None,
                "renamed": False,
                "record": None,
                "issues": [],
                "status": ST_OK,
            })
            progress(30 + 55 * n / max(1, len(jobs)))
        caps_sets = {key: f.result() for key, f in caps_futures.items()}
    finally:
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:   # Python < 3.9
            pool.shutdown(wait=False)

    # services: "public" (anonymous capabilities list it), "private" (only
    # logged in), "" (not offered); a service whose capabilities could not be
    # read is left out.
    services_read = [svc for svc in SERVICES if caps_sets.get((svc, False)) is not None]
    for g in layers:
        full = f"{g['workspace']}:{g['layer']}"
        for svc in services_read:
            if full in (caps_sets.get((svc, True)) or set()):
                g["services"][svc] = "public"
            elif full in caps_sets[(svc, False)]:
                g["services"][svc] = "private"
            else:
                g["services"][svc] = ""

    layers.sort(key=lambda x: (x["workspace"], x["layer"]))
    return workspaces, layers, services_read


def layer_code(g):
    """Table code a GeoServer layer stands for."""
    if g["kind"] == "vector" and g["is_postgis"] and g["same_db"] and not g["sql_view"]:
        return g["native_name"]
    return g["layer"]


# ── GeoNetwork ──────────────────────────────────────────────────────────
def read_geonetwork(gn_conn, namespace, langs3):
    """One dict per metadata record (templates excluded)."""
    out = []
    for src in gn_conn.search_records():
        main = src.get("mainLanguage") or (langs3[0] if langs3 else "")
        rec_langs = mb.record_languages(src)
        t_obj = src.get("resourceTitleObject") or {}
        a_obj = src.get("resourceAbstractObject") or {}
        title_langs = {l: mb.ml_has(t_obj, l, main) for l in langs3}
        abstract_langs = {l: mb.ml_has(a_obj, l, main) for l in langs3}
        out.append({
            "uuid": src.get("uuid") or "",
            "code": mb.record_code(src, namespace),
            "title": t_obj.get("default") or t_obj.get(f"lang{main}") or "",
            "standard": mb.record_standard(src),
            "languages": rec_langs,
            "title_langs": {mb.lang2(l): v for l, v in title_langs.items()},
            "abstract_langs": {mb.lang2(l): v for l, v in abstract_langs.items()},
            "valid": mb.record_valid(src),
            "change_date": str(src.get("changeDate") or "")[:19].replace("T", " "),
            "public": src.get("isPublishedToAll") in (True, "true"),
            "harvested": src.get("isHarvested") in (True, "true"),
            "index_error": src.get("indexingErrorMsg") or "",
            "layer": None,
            "table_exists": None,
            "issues": [],
            "status": ST_OK,
        })
    out.sort(key=lambda r: (r["code"] or "~", r["uuid"]))
    return out


# ── Cross-check ─────────────────────────────────────────────────────────
def _translation_gaps(g):
    """Languages where the GeoServer title or abstract is missing."""
    return sorted({l for l, ok in g["title_langs"].items() if not ok}
                  | {l for l, ok in g["abstract_langs"].items() if not ok},
                  key=list(g["title_langs"]).index)


def cross_check(pg_rows, gs_layers, gn_records):
    """Fill statuses/issues in place and return the chain rows (one per code)."""
    pg_index = {(r["schema"], r["table"]): r for r in pg_rows} if pg_rows is not None else None
    rec_by_code = {}
    if gn_records is not None:
        for rec in gn_records:
            if rec["code"]:
                rec_by_code.setdefault(rec["code"], []).append(rec)
        for code, recs in rec_by_code.items():
            if len(recs) > 1:
                for rec in recs:
                    rec["issues"].append(ST_DUPLICATE)

    def record_for(code):
        if gn_records is None:
            return None
        recs = rec_by_code.get(code) or []
        return recs[0] if recs else False

    def record_issues(rec):
        if rec is None:
            return []
        if rec is False:
            return [ST_NO_MD]
        out = []
        if rec["valid"] == "invalid":
            out.append(ST_INVALID)
        return out

    # GeoServer
    gs_codes = set()
    for g in gs_layers or []:
        code = layer_code(g)
        g["code"] = code
        gs_codes.add(code)
        linked = g["kind"] == "vector" and g["is_postgis"] and g["same_db"] and not g["sql_view"]
        g["renamed"] = g["kind"] == "vector" and g["layer"] != g["native_name"]
        pg = None
        if linked and pg_index is not None:
            pg = pg_index.get((g["schema"], g["native_name"]))
            g["table_exists"] = pg is not None
        if pg is not None:
            g["pg_comment"] = pg["comment"]
            pg["publications"].append({"workspace": g["workspace"], "layer": g["layer"]})
        rec = record_for(code)
        g["record"] = rec
        if rec:
            rec["layer"] = f"{g['workspace']}:{g['layer']}"
            if linked and pg_index is not None:
                rec["table_exists"] = pg is not None
        issues = []
        if not g["enabled"]:
            issues.append(ST_DISABLED)
        if g["table_exists"] is False:
            issues.append(ST_TABLE_DELETED)
        if g["sql_view"]:
            issues.append(ST_SQL_VIEW)
        elif g["kind"] == "vector" and not linked:
            issues.append(ST_EXTERNAL)
        if g["renamed"]:
            issues.append(ST_NAME)
        style = (g.get("default_style") or "").split(":")[-1].lower()
        if g.get("default_style") is not None and (not style or style in GENERIC_STYLES):
            issues.append(ST_GENERIC_STYLE)
        issues += record_issues(rec)
        g["translation_gaps"] = _translation_gaps(g)
        if g["translation_gaps"]:
            issues.append(ST_UNTRANSLATED)
        g["issues"] = issues
        g["status"] = _worst(issues, GS_STATUSES)

    # Postgres
    for r in pg_rows or []:
        pubs = r["publications"]
        r["renamed"] = any(p["layer"] != r["table"] for p in pubs)
        r["record"] = record_for(r["table"])
        issues = []
        if gs_layers is None:
            r["status"] = ST_UNCHECKED
            continue
        if not pubs:
            issues.append(ST_NOT_IN_GS)
        if r["renamed"]:
            issues.append(ST_NAME)
        if pubs:
            issues += [i for i in record_issues(r["record"]) if i == ST_NO_MD]
        r["issues"] = issues
        r["status"] = _worst(issues, PG_STATUSES)

    # GeoNetwork
    pg_codes = {r["table"] for r in pg_rows or []}
    for rec in gn_records or []:
        issues = list(rec["issues"])
        if not rec["code"]:
            issues.append(ST_NO_CODE)
        elif gs_layers is not None and rec["code"] not in gs_codes:
            issues.append(ST_ORPHAN_RECORD)
            if pg_rows is not None:
                rec["table_exists"] = rec["code"] in pg_codes
        if rec["valid"] == "invalid":
            issues.append(ST_INVALID)
        elif not rec["valid"]:
            issues.append(ST_NOT_VALIDATED)
        if not all(rec["title_langs"].values()):
            issues.append(ST_UNTRANSLATED)
        rec["issues"] = issues
        rec["status"] = _worst(issues, GN_STATUSES)

    return build_chain(pg_rows, gs_layers, gn_records, rec_by_code)


def build_chain(pg_rows, gs_layers, gn_records, rec_by_code):
    """One row per table code: PostGIS → GeoServer → GeoNetwork."""
    chain = {}

    def row(code):
        if code not in chain:
            chain[code] = {"code": code, "name": "", "kind": "", "schema": None,
                           "pg": None, "gs": None, "record": None,
                           "issues": [], "status": ST_OK}
        return chain[code]

    for r in pg_rows or []:
        c = row(r["table"])
        c.update(pg=r, schema=r["schema"], kind="vector", name=r["display_name"])
    for g in gs_layers or []:
        c = row(g["code"])
        if c["gs"] is None:
            c["gs"] = g
        c["kind"] = g["kind"]
        if not c["name"] or c["name"] == c["code"]:
            c["name"] = g["display_name"]
    for code, recs in (rec_by_code or {}).items():
        c = row(code)
        c["record"] = recs[0]
        if not c["name"]:
            c["name"] = recs[0]["title"] or code

    for c in chain.values():
        issues = []
        pg, g, rec = c["pg"], c["gs"], c["record"]
        if g is not None:
            issues += [i for i in g["issues"] if i != ST_NO_MD]
        elif pg is not None and gs_layers is not None:
            issues.append(ST_NOT_IN_GS)
        if rec is not None:
            if g is None and gs_layers is not None:
                issues.append(ST_ORPHAN_RECORD)
            if rec["valid"] == "invalid" and ST_INVALID not in issues:
                issues.append(ST_INVALID)
            if not all(rec["title_langs"].values()) and ST_UNTRANSLATED not in issues:
                issues.append(ST_UNTRANSLATED)
        elif gn_records is not None and g is not None:
            issues.append(ST_NO_MD)
        c["issues"] = issues
        c["status"] = _worst(issues, CHAIN_STATUSES)
        if g is not None:
            c["group"] = g["workspace"]
        elif pg is not None:
            c["group"] = f"{pg['schema']}  (not published)"
        else:
            c["group"] = "(records without layer)"
    return sorted(chain.values(), key=lambda c: (c["group"], c["code"]))


# ── Rasters: original repository ↔ PostGIS catalog ↔ GeoServer ──────────
RS_OK = "OK"
RS_NOT_PUBLISHED = "Not published"
RS_MODIFIED = "Original modified"
RS_MISSING_ORIGINAL = "Original missing"
RS_MISSING_GS = "Missing in GeoServer"
RS_NOT_CATALOGUED = "Not catalogued"

RS_STATUSES = [RS_MISSING_GS, RS_MISSING_ORIGINAL, RS_MODIFIED, RS_NOT_CATALOGUED,
               RS_NOT_PUBLISHED, RS_OK]

NOT_PUBLISHED_GROUP = "(not published)"


def _norm_path(p):
    import os
    return os.path.normcase(os.path.normpath(os.path.abspath(str(p)))) if p else None


def scan_repository(repo_dir, canceled=None):
    """{normalized_path: {path, size, mtime}} of every GeoTIFF under repo_dir."""
    import os
    from .raster_tools import RASTER_EXTENSIONS
    out = {}
    if not repo_dir or not os.path.isdir(repo_dir):
        return None
    for root, _dirs, files in os.walk(repo_dir):
        if canceled and canceled():
            raise InventoryCanceled()
        for fn in files:
            if fn.lower().endswith(RASTER_EXTENSIONS) and not fn.startswith("."):
                path = os.path.join(root, fn)
                try:
                    st = os.stat(path)
                except OSError:
                    continue
                out[_norm_path(path)] = {"path": path, "size": st.st_size, "mtime": st.st_mtime}
    return out


def read_geoserver_rasters(gs_conn, canceled=None):
    """{(workspace, coverage): store} of every published coverage."""
    out = {}
    for ws in gs_conn.list_workspaces():
        if canceled and canceled():
            raise InventoryCanceled()
        for store in gs_conn.list_coveragestores(ws):
            for cov in gs_conn.list_coverages(ws, store):
                out[(ws, cov)] = store
    return out


def build_raster_inventory(repo, catalog, gs_covs):
    """
    Merge the three sources. Any of them may be None (not read).
    Returns one row per raster: {workspace, layer, store, title, source,
    in_repo, in_catalog, in_geoserver, modified, version, published, status}.
    """
    from .raster_tools import sanitize_name
    rows = {}

    def row(ws, layer):
        key = (ws, layer)
        if key not in rows:
            rows[key] = {"workspace": ws, "layer": layer, "store": None, "title": None,
                         "source": None, "in_repo": None, "in_catalog": None,
                         "in_geoserver": None, "modified": False, "version": None,
                         "published": None, "user": None, "status": RS_OK}
        return rows[key]

    used_repo = set()
    for c in catalog or []:
        r = row(c["workspace"], c["layer"])
        r.update(store=c["store"], title=c["title"], source=c["source"],
                 version=c["version"], published=c["published"], user=c["user"],
                 in_catalog=True)
        if repo is not None:
            key = _norm_path(c["source"])
            f = repo.get(key) if key else None
            if f is None:
                # the original may live outside the repository folder
                import os
                if c["source"] and os.path.isfile(c["source"]):
                    st = os.stat(c["source"])
                    f = {"path": c["source"], "size": st.st_size, "mtime": st.st_mtime}
            r["in_repo"] = f is not None
            if f is not None:
                used_repo.add(key)
                r["modified"] = bool(
                    (c["source_size"] is not None and f["size"] != c["source_size"])
                    or (c["source_mtime"] is not None and f["mtime"] > c["source_mtime"] + 1))

    if gs_covs is not None:
        for (ws, cov), store in gs_covs.items():
            r = row(ws, cov)
            r["in_geoserver"] = True
            r["store"] = r["store"] or store
            if catalog is not None and not r["in_catalog"]:
                r["in_catalog"] = False
        for r in rows.values():
            if r["in_geoserver"] is None:
                r["in_geoserver"] = False

    # Repository files not linked to any catalogued raster.
    if repo is not None:
        by_stem = {}
        if catalog is None:   # no catalog: link to GeoServer by file name
            for (ws, layer), r in rows.items():
                by_stem.setdefault(layer, r)
        for key, f in repo.items():
            if key in used_repo:
                continue
            stem = sanitize_name(f["path"])
            r = by_stem.get(stem)
            if r is not None and r["source"] is None:
                r["source"], r["in_repo"] = f["path"], True
                continue
            r = row(NOT_PUBLISHED_GROUP, stem + "  ·  " + key[-40:])
            r.update(layer=stem, source=f["path"], in_repo=True,
                     in_catalog=False if catalog is not None else None,
                     in_geoserver=False if gs_covs is not None else None)

    for r in rows.values():
        if r["workspace"] == NOT_PUBLISHED_GROUP:
            r["status"] = RS_NOT_PUBLISHED
        elif r["in_geoserver"] is False:
            r["status"] = RS_MISSING_GS
        elif r["in_repo"] is False:
            r["status"] = RS_MISSING_ORIGINAL
        elif r["modified"]:
            r["status"] = RS_MODIFIED
        elif r["in_catalog"] is False:
            r["status"] = RS_NOT_CATALOGUED
        else:
            r["status"] = RS_OK
    return sorted(rows.values(), key=lambda r: (r["workspace"], r["layer"]))


def build_ide_inventory(pg_conn=None, gs_conn=None, gn_conn=None, langs2=None,
                        namespace="", progress=None, canceled=None, raster_cfg=None):
    progress = progress or (lambda p: None)
    canceled = canceled or (lambda: False)
    langs2 = list(langs2 or ["ca", "es", "en"])
    langs3 = [mb.ISO639_2.get(l, l) for l in langs2]
    errors = []

    pg_rows = None
    if pg_conn is not None:
        try:
            pg_rows = read_postgres(pg_conn)
        except Exception as e:
            errors.append(f"Postgres: {e}")
    progress(5)

    gs_workspaces = gs_layers = None
    services_read = []
    if gs_conn is not None:
        try:
            gs_workspaces, gs_layers, services_read = read_geoserver(
                gs_conn, pg_conn.dbname if pg_conn else None, langs2, progress, canceled)
        except InventoryCanceled:
            raise
        except Exception as e:
            errors.append(f"GeoServer: {e}")
    progress(85)

    gn_records = None
    if gn_conn is not None:
        if canceled():
            raise InventoryCanceled()
        try:
            gn_records = read_geonetwork(gn_conn, namespace, langs3)
        except Exception as e:
            errors.append(f"GeoNetwork: {e}")
    progress(90)

    chain = cross_check(pg_rows, gs_layers, gn_records)

    # Rasters
    rasters = None
    if raster_cfg is not None:
        repo = catalog = gs_covs = None
        try:
            repo = scan_repository(raster_cfg.repo_dir, canceled)
        except InventoryCanceled:
            raise
        except Exception as e:
            errors.append(f"Raster repository: {e}")
        if pg_conn is not None and raster_cfg.catalog_schema:
            try:
                from .raster_catalog import read_current
                catalog = read_current(pg_conn, raster_cfg.catalog_schema)
            except Exception as e:
                errors.append(f"Raster catalog: {e}")
        if gs_layers is not None:
            gs_covs = {(g["workspace"], g["layer"]): g["datastore"]
                       for g in gs_layers if g["kind"] == "raster"}
        if any(x is not None for x in (repo, catalog, gs_covs)):
            rasters = build_raster_inventory(repo, catalog, gs_covs)
        rasters_sources = {"repo": repo is not None, "catalog": catalog is not None,
                           "geoserver": gs_covs is not None}
    else:
        rasters_sources = {"repo": False, "catalog": False, "geoserver": False}
    progress(100)

    return {
        "pg": pg_rows,
        "gs": gs_layers,
        "gn": gn_records,
        "chain": chain,
        "gs_workspaces": gs_workspaces,
        "services": services_read,
        "langs": langs2,
        "rasters": rasters,
        "rasters_sources": rasters_sources,
        "errors": errors,
        "timestamp": datetime.now(),
    }
