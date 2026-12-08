"""
Glue between GeoServer, the organisation profile and the ISO records.

* collect_auto(gs, ws, layer)  -> facts read from GeoServer (the plugin's own
                                  "harvester"): titles/abstracts per language,
                                  keywords, extent, CRS, service links, kind.
* new_record_md(...)           -> the md dict for a brand new record, with the
                                  automatic fields filled and the manual ones
                                  left empty (to be completed in the form).
* record_code(src, namespace)  -> the table code a GeoNetwork record belongs
                                  to (resourceIdentifier, else WMS link name).
"""

import datetime as _dt
import uuid as _uuid

from .metadata_profile import ISO639_2, ISO639_1

DEFAULT_LANGS = ["cat", "spa", "eng"]


def plugin_languages(language_config=None):
    """ISO 639-2 codes of the configured metadata languages (first = main)."""
    codes = []
    if language_config is not None:
        codes = [ISO639_2.get(c, c) for c in language_config.codes()]
    return codes or list(DEFAULT_LANGS)


def _by_lang3(texts2, langs3):
    """{'ca': x} (GeoServer, 639-1) -> {'cat': x}; '' (untranslated) -> main."""
    out = {}
    for k, v in (texts2 or {}).items():
        if not v:
            continue
        if k == "":
            out.setdefault(langs3[0], v)
        else:
            out[ISO639_2.get(k, k)] = v
    return out


def collect_auto(gs, workspace, layer):
    """Read everything the record can take automatically from GeoServer."""
    kind, detail, href = gs.get_layer_resource(workspace, layer)
    if detail is None:
        raise RuntimeError(f"{workspace}:{layer} not found in GeoServer")
    ll = detail.get("latLonBoundingBox") or {}
    bbox = None
    if ll:
        try:
            bbox = (float(ll["minx"]), float(ll["maxx"]), float(ll["miny"]), float(ll["maxy"]))
        except (KeyError, TypeError, ValueError):
            bbox = None
    crs = detail.get("srs") or ""
    if isinstance(crs, dict):
        crs = crs.get("$", "")
    kws = gs._keyword_list(detail)
    kws = [k.split("\\@", 1)[0] for k in kws
           if k.split("\\@", 1)[0].lower() not in ("features", "wcs", "geotiff", layer.lower())]
    base = gs.url
    online = [{"url": f"{base}/wms", "protocol": "OGC:WMS", "name": f"{workspace}:{layer}",
               "description": "WMS"}]
    if kind == "raster":
        online.append({"url": f"{base}/wcs", "protocol": "OGC:WCS",
                       "name": f"{workspace}:{layer}", "description": "WCS"})
        fmt = ("GeoTIFF", "1.0")
        repr_ = "grid"
    else:
        online.append({"url": f"{base}/wfs", "protocol": "OGC:WFS",
                       "name": f"{workspace}:{layer}", "description": "WFS"})
        fmt = ("GML", "3.2.1")
        repr_ = "vector"
    native = detail.get("nativeName") if kind == "vector" else None
    return {
        "kind": kind, "href": href, "detail": detail,
        # the table code: the record is keyed by it even if the layer was
        # published under another name (flagged "Name ≠ code" in Inventory)
        "code": native or layer,
        "titles2": gs.intl_texts(detail, "internationalTitle", "title"),
        "abstracts2": gs.intl_texts(detail, "internationalAbstract", "abstract"),
        "keywords": kws,
        "auto": {"bbox": bbox, "crs": crs, "spatial_repr": repr_, "online": online,
                 "format": fmt},
        "metadata_links": gs.metadata_links(detail),
    }


def new_record_md(code, info, profile, langs, standard=None):
    today = _dt.date.today().isoformat()
    main = langs[0]
    identifier = profile.identifier_for(code)
    md = {
        # deterministic: the same code always gets the same UUID, here and in
        # any other tool that follows the rule (see core/xml_import.py)
        "uuid": str(_uuid.uuid5(_uuid.NAMESPACE_URL, identifier)),
        "code": code,
        "identifier": profile.identifier_for(code),
        "standard": standard or profile.default_template or "inspire",
        "languages": list(langs),
        "title": _by_lang3(info["titles2"], langs),
        "abstract": _by_lang3(info["abstracts2"], langs),
        "lineage": {main: profile.lineage_default} if profile.lineage_default else {},
        "keywords": list(info.get("keywords") or []),
        "inspire_theme": "",
        "topics": [],
        "temporal": ("", ""),
        "resolution": {},
        "use_limitation": {main: profile.licence_text} if profile.licence_text else {},
        "licence_url": profile.licence_url,
        "contact": {"name": profile.org_name, "email": profile.org_email,
                    "url": profile.org_url, "phone": profile.org_phone},
        "auto": dict(info["auto"], date_publication=today),
    }
    return md


def md_from_record(fields, code, info, profile, langs):
    """md for an existing record: its own editable fields + fresh automatic ones."""
    md = new_record_md(code, info, profile, fields.get("languages") or langs)
    for k in ("uuid", "title", "abstract", "lineage", "keywords", "inspire_theme",
              "topics", "temporal", "resolution", "use_limitation", "licence_url",
              "standard"):
        if fields.get(k) not in (None, "", {}, []):
            md[k] = fields[k]
    md["identifier"] = profile.identifier_for(code)
    md["auto"] = dict(info["auto"], date_revision=_dt.date.today().isoformat())
    return md


def record_code(src, namespace=""):
    """Table code of a GeoNetwork index record, or ''."""
    for rid in src.get("resourceIdentifier") or []:
        code = (rid.get("code") or "").strip() if isinstance(rid, dict) else str(rid)
        if not code:
            continue
        if namespace and code.startswith(namespace):
            return code[len(namespace):].strip("/")
        return code.rstrip("/").rsplit("/", 1)[-1].split(":")[-1]
    for link in src.get("link") or []:
        if not isinstance(link, dict):
            continue
        if str(link.get("protocol", "")).upper().startswith("OGC:WMS"):
            name = (link.get("nameObject") or {}).get("default") or ""
            if name:
                return name.split(":")[-1]
    return ""


def record_layer_names(src):
    """'workspace:layer' names of the record's WMS links."""
    out = []
    for link in src.get("link") or []:
        if isinstance(link, dict) and str(link.get("protocol", "")).upper().startswith("OGC:WMS"):
            name = (link.get("nameObject") or {}).get("default") or ""
            if ":" in name:
                out.append(name)
    return out


def record_languages(src):
    main = src.get("mainLanguage") or ""
    others = src.get("otherLanguage") or []
    if isinstance(others, str):
        others = [others]
    return [main] + [l for l in others if l and l != main] if main else list(others)


def ml_has(obj, lang3, main):
    """Is there text for lang3 in an index *Object ({default, langxxx})?"""
    if not isinstance(obj, dict):
        return False
    if obj.get(f"lang{lang3}"):
        return True
    return lang3 == main and bool(obj.get("default"))


def record_standard(src):
    std = ((src.get("standardNameObject") or {}).get("default") or "")
    doc = src.get("documentStandard") or ""
    if "NEM" in std.upper():
        return "NEM"
    if doc == "iso19139":
        return "ISO 19139" + (" / INSPIRE" if "19115:2003/19139" in std or not std else f" ({std})")
    if doc.startswith("iso19115-3"):
        return "ISO 19115-3"
    return doc or std or "?"


def is_iso19139(src):
    """Can the plugin's form / automatic updates handle this record?"""
    doc = (src or {}).get("documentStandard") or "iso19139"
    return doc == "iso19139"


def record_valid(src):
    """'valid' / 'invalid' / '' (not validated) from the index fields."""
    v = src.get("valid")
    if isinstance(v, list):
        v = v[0] if v else None
    if v in ("1", 1):
        return "valid"
    if v in ("0", 0):
        return "invalid"
    return ""


def lang2(lang3):
    return ISO639_1.get(lang3, lang3)
