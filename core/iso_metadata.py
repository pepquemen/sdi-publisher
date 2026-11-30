"""
ISO 19139 metadata records for INSPIRE (TG 2.0) and NEM.

Three operations, all on plain bytes so they can run in a QgsTask:

  build_record(md)            -> a complete new record
  read_record(xml, langs)     -> the editable fields of an existing record
  patch_record(xml, md, part) -> the existing record with only the fields the
                                 plugin manages replaced ("auto" = extent,
                                 CRS, service links, dates, identifier;
                                 "all" = auto + the form fields). Everything
                                 else in the record — e.g. what someone
                                 edited in GeoNetwork's web editor — is kept.

``md`` is a plain dict:

  uuid, identifier, standard ("inspire"|"nem"), languages (["cat","spa","eng"],
  first = main), title/abstract/lineage/use_limitation ({lang: text}),
  keywords [str], inspire_theme (code or ""), topics [codes],
  temporal (begin, end), resolution {"scale": n} | {"distance": m} | {},
  licence_url, contact {name, email, url, phone},
  auto: bbox (w, e, s, n) WGS84, crs "EPSG:25831", spatial_repr
        "vector"|"grid", online [{url, protocol, name, description}],
        format (name, version), date_publication, date_revision.
"""

import datetime as _dt
import xml.etree.ElementTree as ET

from .metadata_profile import (INSPIRE_THEMES, INSPIRE_THEME_URI,
                               NO_LIMITATIONS_URI, ISO639_1)

NS = {
    "gmd": "http://www.isotc211.org/2005/gmd",
    "gco": "http://www.isotc211.org/2005/gco",
    "gmx": "http://www.isotc211.org/2005/gmx",
    "gml": "http://www.opengis.net/gml/3.2",
    "xlink": "http://www.w3.org/1999/xlink",
    "xsi": "http://www.w3.org/2001/XMLSchema-instance",
    "srv": "http://www.isotc211.org/2005/srv",
}
for _p, _u in NS.items():
    ET.register_namespace(_p, _u)

CL = "http://standards.iso.org/iso/19139/resources/gmxCodelists.xml#"
LANG_CL = "http://www.loc.gov/standards/iso639-2/"
INSPIRE_THESAURUS = "GEMET - INSPIRE themes, version 1.0"
INSPIRE_THESAURUS_URI = "http://www.eionet.europa.eu/gemet/inspire_themes"
REG_1089 = ("Reglamento (UE) nº 1089/2010 de la Comisión de 23 de noviembre de 2010 "
            "por el que se aplica la Directiva 2007/2/CE del Parlamento Europeo y del "
            "Consejo en lo que se refiere a la interoperabilidad de los conjuntos y los "
            "servicios de datos espaciales")
REG_1089_URI = "http://data.europa.eu/eli/reg/2010/1089"

# Child order of the elements the patcher may have to insert (ISO 19139 XSD).
ORDER = {
    "MD_Metadata": ["fileIdentifier", "language", "characterSet", "parentIdentifier",
                    "hierarchyLevel", "hierarchyLevelName", "contact", "dateStamp",
                    "metadataStandardName", "metadataStandardVersion", "dataSetURI",
                    "locale", "spatialRepresentationInfo", "referenceSystemInfo",
                    "metadataExtensionInfo", "identificationInfo", "contentInfo",
                    "distributionInfo", "dataQualityInfo", "portrayalCatalogueInfo",
                    "metadataConstraints", "applicationSchemaInfo", "metadataMaintenance"],
    "MD_DataIdentification": ["citation", "abstract", "purpose", "credit", "status",
                              "pointOfContact", "resourceMaintenance", "graphicOverview",
                              "resourceFormat", "descriptiveKeywords", "resourceSpecificUsage",
                              "resourceConstraints", "aggregationInfo",
                              "spatialRepresentationType", "spatialResolution", "language",
                              "characterSet", "topicCategory", "environmentDescription",
                              "extent", "supplementalInformation"],
    "CI_Citation": ["title", "alternateTitle", "date", "edition", "editionDate", "identifier",
                    "citedResponsibleParty", "presentationForm", "series",
                    "otherCitationDetails", "collectiveTitle", "ISBN", "ISSN"],
    "MD_Distribution": ["distributionFormat", "distributor", "transferOptions"],
    "DQ_DataQuality": ["scope", "report", "lineage"],
}

MANAGED_PROTOCOLS = ("OGC:WMS", "OGC:WFS", "OGC:WCS")


def _q(tag):
    p, local = tag.split(":")
    return f"{{{NS[p]}}}{local}"


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _sub(parent, tag, text=None, attrib=None):
    el = ET.SubElement(parent, _q(tag), {(_q(k) if ":" in k else k): v
                                          for k, v in (attrib or {}).items()})
    if text is not None:
        el.text = str(text)
    return el


def _cs(parent, tag, text):
    el = _sub(parent, tag)
    _sub(el, "gco:CharacterString", text or "")
    return el


def _locale_id(lang3):
    return (ISO639_1.get(lang3) or lang3).upper()


def _ml(parent, tag, values, langs):
    """Multilingual element (main language in CharacterString + PT_FreeText)."""
    main = langs[0]
    values = values or {}
    el = _sub(parent, tag)
    others = [l for l in langs[1:] if values.get(l)]
    if others:
        el.set(_q("xsi:type"), "gmd:PT_FreeText_PropertyType")
    text = values.get(main) or next((v for v in values.values() if v), "")
    _sub(el, "gco:CharacterString", text)
    if others:
        ft = _sub(el, "gmd:PT_FreeText")
        for l in others:
            tg = _sub(ft, "gmd:textGroup")
            _sub(tg, "gmd:LocalisedCharacterString", values[l],
                 {"locale": f"#{_locale_id(l)}"})
    return el


def _code(parent, tag, cl_tag, value, cl=None):
    el = _sub(parent, tag)
    _sub(el, cl_tag, value, {"codeList": cl or (CL + cl_tag.split(":")[1]),
                            "codeListValue": value})
    return el


def _anchor(parent, tag, href, text):
    el = _sub(parent, tag)
    _sub(el, "gmx:Anchor", text, {"xlink:href": href})
    return el


def _date(parent, tag, value, kind):
    d = _sub(parent, tag)
    cd = _sub(d, "gmd:CI_Date")
    dd = _sub(cd, "gmd:date")
    _sub(dd, "gco:Date", value)
    _code(cd, "gmd:dateType", "gmd:CI_DateTypeCode", kind)
    return d


def _text(parent, path):
    """Text under parent at path (Clark notation or 'gmd:a/gco:b' prefixes)."""
    if "{" not in path and ":" in path:
        path = "/".join(_q(p) if ":" in p else p for p in path.split("/"))
    el = parent.find(path)
    return "".join(el.itertext()).strip() if el is not None else ""


def _today():
    return _dt.date.today().isoformat()


def _now():
    return _dt.datetime.now().replace(microsecond=0).isoformat()


# ───────────────────────────── element builders ──────────────────────────
def _contact(parent, tag, contact, role, langs):
    c = _sub(parent, tag)
    rp = _sub(c, "gmd:CI_ResponsibleParty")
    _cs(rp, "gmd:organisationName", contact.get("name"))
    ci = _sub(_sub(rp, "gmd:contactInfo"), "gmd:CI_Contact")
    if contact.get("phone"):
        tel = _sub(_sub(ci, "gmd:phone"), "gmd:CI_Telephone")
        _cs(tel, "gmd:voice", contact["phone"])
    addr = _sub(_sub(ci, "gmd:address"), "gmd:CI_Address")
    _cs(addr, "gmd:electronicMailAddress", contact.get("email"))
    if contact.get("url"):
        olr = _sub(_sub(ci, "gmd:onlineResource"), "gmd:CI_OnlineResource")
        _sub(_sub(olr, "gmd:linkage"), "gmd:URL", contact["url"])
    _code(rp, "gmd:role", "gmd:CI_RoleCode", role)
    return c


def _identifier(parent, identifier):
    el = _sub(parent, "gmd:identifier")
    rs = _sub(el, "gmd:MD_Identifier")
    _cs(rs, "gmd:code", identifier)
    return el


def _ref_system(parent, crs):
    el = _sub(parent, "gmd:referenceSystemInfo")
    rs = _sub(_sub(el, "gmd:MD_ReferenceSystem"), "gmd:referenceSystemIdentifier")
    rsi = _sub(rs, "gmd:RS_Identifier")
    code = str(crs or "")
    epsg = code.split(":")[-1] if code.upper().startswith("EPSG:") else None
    if epsg:
        _anchor(rsi, "gmd:code", f"http://www.opengis.net/def/crs/EPSG/0/{epsg}", code)
    else:
        _cs(rsi, "gmd:code", code)
    return el


def _theme_keywords(parent, theme_code):
    labels = {c: es for c, es, _ca in INSPIRE_THEMES}
    kw = _sub(parent, "gmd:descriptiveKeywords")
    mk = _sub(kw, "gmd:MD_Keywords")
    _anchor(mk, "gmd:keyword", INSPIRE_THEME_URI.format(theme_code), labels.get(theme_code, theme_code))
    _code(mk, "gmd:type", "gmd:MD_KeywordTypeCode", "theme")
    th = _sub(_sub(mk, "gmd:thesaurusName"), "gmd:CI_Citation")
    _anchor(th, "gmd:title", INSPIRE_THESAURUS_URI, INSPIRE_THESAURUS)
    _date(th, "gmd:date", "2008-06-01", "publication")
    return kw


def _free_keywords(parent, keywords):
    kw = _sub(parent, "gmd:descriptiveKeywords")
    mk = _sub(kw, "gmd:MD_Keywords")
    for k in keywords:
        _cs(mk, "gmd:keyword", k)
    return kw


def _constraints(parent, md, langs):
    out = []
    # Access (INSPIRE: limitations on public access)
    rc = _sub(parent, "gmd:resourceConstraints")
    lc = _sub(rc, "gmd:MD_LegalConstraints")
    _code(lc, "gmd:accessConstraints", "gmd:MD_RestrictionCode", "otherRestrictions")
    _anchor(lc, "gmd:otherConstraints", NO_LIMITATIONS_URI,
            "Sin limitaciones al acceso público")
    out.append(rc)
    # Use (conditions applying to access and use / licence)
    rc2 = _sub(parent, "gmd:resourceConstraints")
    lc2 = _sub(rc2, "gmd:MD_LegalConstraints")
    if any((md.get("use_limitation") or {}).values()):
        _ml(lc2, "gmd:useLimitation", md["use_limitation"], langs)
    _code(lc2, "gmd:useConstraints", "gmd:MD_RestrictionCode", "otherRestrictions")
    text = (md.get("use_limitation") or {}).get(langs[0]) or "Condiciones desconocidas"
    if md.get("licence_url"):
        _anchor(lc2, "gmd:otherConstraints", md["licence_url"], text)
    else:
        _ml(lc2, "gmd:otherConstraints", md.get("use_limitation") or {langs[0]: text}, langs)
    out.append(rc2)
    return out


def _resolution(parent, res):
    if not res:
        return None
    el = _sub(parent, "gmd:spatialResolution")
    mr = _sub(el, "gmd:MD_Resolution")
    if res.get("scale"):
        ef = _sub(_sub(mr, "gmd:equivalentScale"), "gmd:MD_RepresentativeFraction")
        _sub(_sub(ef, "gmd:denominator"), "gco:Integer", int(res["scale"]))
    else:
        _sub(_sub(mr, "gmd:distance"), "gco:Distance", res.get("distance"), {"uom": "m"})
    return el


def _extents(parent, auto, temporal):
    out = []
    bbox = auto.get("bbox")
    if bbox:
        ext = _sub(parent, "gmd:extent")
        ex = _sub(ext, "gmd:EX_Extent")
        gb = _sub(_sub(ex, "gmd:geographicElement"), "gmd:EX_GeographicBoundingBox")
        for tag, v in zip(("westBoundLongitude", "eastBoundLongitude",
                           "southBoundLatitude", "northBoundLatitude"), bbox):
            _sub(_sub(gb, f"gmd:{tag}"), "gco:Decimal", f"{float(v):.6f}")
        out.append(ext)
    begin, end = (temporal or ("", ""))[:2]
    if begin or end:
        ext = _sub(parent, "gmd:extent")
        ex = _sub(ext, "gmd:EX_Extent")
        te = _sub(_sub(ex, "gmd:temporalElement"), "gmd:EX_TemporalExtent")
        tp = _sub(_sub(te, "gmd:extent"), "gml:TimePeriod", None, {"gml:id": "tp1"})
        _sub(tp, "gml:beginPosition", begin or "")
        if end:
            _sub(tp, "gml:endPosition", end)
        else:
            _sub(tp, "gml:endPosition", None, {"indeterminatePosition": "now"})
        out.append(ext)
    return out


def _transfer_options(parent, online):
    to = _sub(parent, "gmd:transferOptions")
    dto = _sub(to, "gmd:MD_DigitalTransferOptions")
    for o in online:
        olr = _sub(_sub(dto, "gmd:onLine"), "gmd:CI_OnlineResource")
        _sub(_sub(olr, "gmd:linkage"), "gmd:URL", o["url"])
        _cs(olr, "gmd:protocol", o.get("protocol", ""))
        _cs(olr, "gmd:name", o.get("name", ""))
        if o.get("description"):
            _cs(olr, "gmd:description", o["description"])
    return to


def _conformity_report(parent):
    rep = _sub(parent, "gmd:report")
    dc = _sub(rep, "gmd:DQ_DomainConsistency")
    res = _sub(_sub(dc, "gmd:result"), "gmd:DQ_ConformanceResult")
    spec = _sub(_sub(res, "gmd:specification"), "gmd:CI_Citation")
    _anchor(spec, "gmd:title", REG_1089_URI, REG_1089)
    _date(spec, "gmd:date", "2010-12-08", "publication")
    _cs(res, "gmd:explanation", "Véase la especificación referenciada")
    p = _sub(res, "gmd:pass")
    p.set(_q("gco:nilReason"), "unknown")     # = not evaluated
    return rep


# ───────────────────────────── build ─────────────────────────────────────
def build_record(md):
    langs = md.get("languages") or ["cat"]
    main = langs[0]
    auto = md.get("auto") or {}
    contact = md.get("contact") or {}
    root = ET.Element(_q("gmd:MD_Metadata"))
    _cs(root, "gmd:fileIdentifier", md["uuid"])
    _code(root, "gmd:language", "gmd:LanguageCode", main, LANG_CL)
    _code(root, "gmd:characterSet", "gmd:MD_CharacterSetCode", "utf8")
    _code(root, "gmd:hierarchyLevel", "gmd:MD_ScopeCode", "dataset")
    _contact(root, "gmd:contact", contact, "pointOfContact", langs)
    _sub(_sub(root, "gmd:dateStamp"), "gco:DateTime", _now())
    if md.get("standard") == "nem":
        _cs(root, "gmd:metadataStandardName", "NEM: ISO 19115:2003 + Corrigendum 2006")
        _cs(root, "gmd:metadataStandardVersion", "1.2")
    else:
        _cs(root, "gmd:metadataStandardName", "ISO 19115:2003/19139")
        _cs(root, "gmd:metadataStandardVersion", "1.0")
    for l in langs[1:]:
        loc = _sub(_sub(root, "gmd:locale"), "gmd:PT_Locale", None, {"id": _locale_id(l)})
        _code(loc, "gmd:languageCode", "gmd:LanguageCode", l, LANG_CL)
        _code(loc, "gmd:characterEncoding", "gmd:MD_CharacterSetCode", "utf8")
    if auto.get("crs"):
        _ref_system(root, auto["crs"])

    di = _sub(_sub(root, "gmd:identificationInfo"), "gmd:MD_DataIdentification")
    cit = _sub(_sub(di, "gmd:citation"), "gmd:CI_Citation")
    _ml(cit, "gmd:title", md.get("title"), langs)
    _date(cit, "gmd:date", auto.get("date_publication") or _today(), "publication")
    if auto.get("date_revision"):
        _date(cit, "gmd:date", auto["date_revision"], "revision")
    _identifier(cit, md["identifier"])
    _ml(di, "gmd:abstract", md.get("abstract"), langs)
    _contact(di, "gmd:pointOfContact", contact, "pointOfContact", langs)
    if md.get("inspire_theme"):
        _theme_keywords(di, md["inspire_theme"])
    if md.get("keywords"):
        _free_keywords(di, md["keywords"])
    _constraints(di, md, langs)
    _code(di, "gmd:spatialRepresentationType", "gmd:MD_SpatialRepresentationTypeCode",
          auto.get("spatial_repr") or "vector")
    _resolution(di, md.get("resolution"))
    _code(di, "gmd:language", "gmd:LanguageCode", main, LANG_CL)
    _code(di, "gmd:characterSet", "gmd:MD_CharacterSetCode", "utf8")
    for t in md.get("topics") or []:
        _sub(_sub(di, "gmd:topicCategory"), "gmd:MD_TopicCategoryCode", t)
    _extents(di, auto, md.get("temporal"))

    dist = _sub(_sub(root, "gmd:distributionInfo"), "gmd:MD_Distribution")
    fmt_name, fmt_ver = auto.get("format") or ("GML", "3.2.1")
    f = _sub(_sub(dist, "gmd:distributionFormat"), "gmd:MD_Format")
    _cs(f, "gmd:name", fmt_name)
    _cs(f, "gmd:version", fmt_ver)
    if auto.get("online"):
        _transfer_options(dist, auto["online"])

    dq = _sub(_sub(root, "gmd:dataQualityInfo"), "gmd:DQ_DataQuality")
    scope = _sub(_sub(dq, "gmd:scope"), "gmd:DQ_Scope")
    _code(scope, "gmd:level", "gmd:MD_ScopeCode", "dataset")
    if md.get("standard", "inspire") == "inspire":
        _conformity_report(dq)
    li = _sub(_sub(dq, "gmd:lineage"), "gmd:LI_Lineage")
    _ml(li, "gmd:statement", md.get("lineage"), langs)

    return _serialize(root)


def _serialize(root):
    root.set(_q("xsi:schemaLocation"),
             "http://www.isotc211.org/2005/gmd "
             "http://schemas.opengis.net/csw/2.0.2/profiles/apiso/1.0.0/apiso.xsd")
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


# ───────────────────────────── read ──────────────────────────────────────
def _parse(xml):
    root = ET.fromstring(xml)
    if _local(root.tag) != "MD_Metadata":
        found = root.find(".//" + _q("gmd:MD_Metadata"))
        if found is None:
            raise ValueError("not an ISO 19139 record (no gmd:MD_Metadata)")
        root = found
    return root


def _locales(root):
    """{'#ES': 'spa', ...} from the record's PT_Locale declarations."""
    out = {}
    for loc in root.iter(_q("gmd:PT_Locale")):
        lc = loc.find(_q("gmd:languageCode") + "/" + _q("gmd:LanguageCode"))
        if lc is not None:
            out["#" + (loc.get("id") or "")] = lc.get("codeListValue") or (lc.text or "")
    return out


def _main_language(root):
    lc = root.find(_q("gmd:language") + "/" + _q("gmd:LanguageCode"))
    if lc is not None:
        return lc.get("codeListValue") or (lc.text or "").strip()
    cs = root.find(_q("gmd:language") + "/" + _q("gco:CharacterString"))
    return (cs.text or "").strip() if cs is not None else ""


def _read_ml(el, main, locales):
    if el is None:
        return {}
    out = {}
    cs = el.find(_q("gco:CharacterString"))
    if cs is None:
        cs = el.find(_q("gmx:Anchor"))
    if cs is not None and (cs.text or "").strip():
        out[main] = cs.text.strip()
    for lcs in el.iter(_q("gmd:LocalisedCharacterString")):
        lang = locales.get(lcs.get("locale") or "", "")
        if lang and (lcs.text or "").strip():
            out[lang] = lcs.text.strip()
    return out


def _data_id(root):
    for tag in ("gmd:MD_DataIdentification", "srv:SV_ServiceIdentification"):
        el = root.find(_q("gmd:identificationInfo") + "/" + _q(tag))
        if el is not None:
            return el
    return None


def read_record(xml):
    """Editable fields + a few facts of an existing record."""
    root = _parse(xml)
    main = _main_language(root)
    locales = _locales(root)
    di = _data_id(root)
    out = {"main_language": main, "languages": [main] + [l for l in locales.values() if l != main]}
    fid = root.find(_q("gmd:fileIdentifier") + "/" + _q("gco:CharacterString"))
    out["uuid"] = (fid.text or "").strip() if fid is not None else ""
    std = root.find(_q("gmd:metadataStandardName") + "/" + _q("gco:CharacterString"))
    out["standard_name"] = (std.text or "").strip() if std is not None else ""
    out["standard"] = "nem" if "NEM" in out["standard_name"].upper() else "inspire"
    if di is None:
        return out
    cit = di.find(_q("gmd:citation") + "/" + _q("gmd:CI_Citation"))
    out["title"] = _read_ml(cit.find(_q("gmd:title")) if cit is not None else None, main, locales)
    out["abstract"] = _read_ml(di.find(_q("gmd:abstract")), main, locales)
    ident = None
    if cit is not None:
        for code in cit.iter(_q("gmd:code")):
            ident = "".join(code.itertext()).strip() or ident
            break
    out["identifier"] = ident or ""
    # keywords: INSPIRE theme + free keywords (no thesaurus)
    out["inspire_theme"] = ""
    out["keywords"] = []
    for dk in di.findall(_q("gmd:descriptiveKeywords")):
        mk = dk.find(_q("gmd:MD_Keywords"))
        if mk is None:
            continue
        th = mk.find(_q("gmd:thesaurusName"))
        th_title = "".join(th.itertext()) if th is not None else ""
        for kw in mk.findall(_q("gmd:keyword")):
            anchor = kw.find(_q("gmx:Anchor"))
            text = "".join(kw.itertext()).strip()
            if "INSPIRE themes" in th_title or (anchor is not None and
                                                 "inspire.ec.europa.eu/theme/" in
                                                 (anchor.get(_q("xlink:href")) or "")):
                href = anchor.get(_q("xlink:href")) if anchor is not None else ""
                if href and "/theme/" in href:
                    out["inspire_theme"] = href.rstrip("/").rsplit("/", 1)[-1]
                else:
                    for c, es, ca in INSPIRE_THEMES:
                        if text in (es, ca):
                            out["inspire_theme"] = c
            elif th is None and text:
                out["keywords"].append(text)
    out["topics"] = [(t.text or "").strip() for t in di.iter(_q("gmd:MD_TopicCategoryCode"))]
    # temporal
    begin = end = ""
    for tp in di.iter(_q("gml:TimePeriod")):
        b = tp.find(_q("gml:beginPosition"))
        e = tp.find(_q("gml:endPosition"))
        begin = (b.text or "").strip() if b is not None else ""
        end = (e.text or "").strip() if e is not None else ""
        break
    out["temporal"] = (begin, end)
    # resolution
    out["resolution"] = {}
    den = di.find(".//" + _q("gmd:denominator") + "/" + _q("gco:Integer"))
    dist = di.find(".//" + _q("gmd:distance") + "/" + _q("gco:Distance"))
    if den is not None and (den.text or "").strip():
        out["resolution"] = {"scale": int(float(den.text))}
    elif dist is not None and (dist.text or "").strip():
        out["resolution"] = {"distance": float(dist.text)}
    # use limitation (licence text)
    out["use_limitation"] = {}
    for lc in di.iter(_q("gmd:MD_LegalConstraints")):
        if lc.find(_q("gmd:useConstraints")) is not None:
            oc = lc.find(_q("gmd:otherConstraints"))
            ul = lc.find(_q("gmd:useLimitation"))
            out["use_limitation"] = _read_ml(ul if ul is not None else oc, main, locales)
            a = oc.find(_q("gmx:Anchor")) if oc is not None else None
            out["licence_url"] = a.get(_q("xlink:href")) if a is not None else ""
            break
    lin = root.find(".//" + _q("gmd:LI_Lineage") + "/" + _q("gmd:statement"))
    out["lineage"] = _read_ml(lin, main, locales)
    # facts used to detect stale records (extent / service links)
    out["bbox"] = None
    gb = di.find(".//" + _q("gmd:EX_GeographicBoundingBox"))
    if gb is not None:
        try:
            out["bbox"] = tuple(float(_text(gb, f"gmd:{t}/gco:Decimal")) for t in
                                ("westBoundLongitude", "eastBoundLongitude",
                                 "southBoundLatitude", "northBoundLatitude"))
        except (TypeError, ValueError):
            out["bbox"] = None
    out["online"] = []
    for olr in root.iter(_q("gmd:CI_OnlineResource")):
        url = _text(olr, "gmd:linkage/gmd:URL")
        proto = _text(olr, "gmd:protocol/gco:CharacterString")
        name = _text(olr, "gmd:name/gco:CharacterString")
        if url:
            out["online"].append({"url": url.strip(), "protocol": (proto or "").strip(),
                                  "name": (name or "").strip()})
    rd = None
    for d in di.iter(_q("gmd:CI_Date")):
        kind = d.find(".//" + _q("gmd:CI_DateTypeCode"))
        if kind is not None and kind.get("codeListValue") == "revision":
            rd = _text(d, "gmd:date/gco:Date") or _text(d, "gmd:date/gco:DateTime")
    out["date_revision"] = (rd or "").strip()
    return out


def stale_reasons(fields, auto, tolerance=1e-4):
    """Why a record's automatic fields no longer match GeoServer ([] = up to date)."""
    out = []
    a, b = fields.get("bbox"), auto.get("bbox")
    if b and not a:
        out.append("no extent")
    elif a and b and any(abs(x - y) > tolerance for x, y in zip(a, b)):
        out.append("extent changed")
    have = {(o["protocol"], o["url"].split("?")[0], o.get("name", ""))
            for o in fields.get("online") or []}
    for o in auto.get("online") or []:
        if (o["protocol"], o["url"].split("?")[0], o["name"]) not in have:
            out.append(f"{o['protocol'].split(':')[-1]} link missing")
    return out


# ───────────────────────────── patch ─────────────────────────────────────
def _insert_ordered(parent, new_el):
    order = ORDER.get(_local(parent.tag), [])
    name = _local(new_el.tag)
    try:
        pos = order.index(name)
    except ValueError:
        parent.append(new_el)
        return
    idx = 0
    for i, child in enumerate(list(parent)):
        try:
            if order.index(_local(child.tag)) <= pos:
                idx = i + 1
        except ValueError:
            pass
    parent.insert(idx, new_el)


def _replace_all(parent, tag, new_elements):
    """Remove every `tag` child of parent and insert new_elements in place."""
    olds = parent.findall(_q(tag))
    first_idx = list(parent).index(olds[0]) if olds else None
    for o in olds:
        parent.remove(o)
    if first_idx is None:
        for n in new_elements:
            _insert_ordered(parent, n)
        return
    for offset, n in enumerate(new_elements):
        parent.insert(first_idx + offset, n)


def _ensure(parent, tag, child_tag=None):
    el = parent.find(_q(tag))
    if el is None:
        el = ET.Element(_q(tag))
        _insert_ordered(parent, el)
        if child_tag:
            ET.SubElement(el, _q(child_tag))
    return el


def patch_record(xml, md, part="all"):
    """
    Replace in an existing record only what the plugin manages.
    part="auto": identifier, CRS, extent (bbox), spatial representation,
                 service links, dateStamp and revision date.
    part="all":  auto + title, abstract, lineage, INSPIRE theme, free
                 keywords, topic categories, temporal extent, resolution,
                 constraints (access + use).
    """
    root = _parse(xml)
    old_main = _main_language(root)
    langs = list(md.get("languages") or [old_main or "cat"])
    if old_main and old_main != langs[0]:
        langs = [old_main] + [l for l in langs if l != old_main]
    # Declare any missing locale so PT_FreeText references are valid.
    declared = set(_locales(root).values())
    for l in langs[1:]:
        if l not in declared:
            loc_el = ET.Element(_q("gmd:locale"))
            loc = ET.SubElement(loc_el, _q("gmd:PT_Locale"), {"id": _locale_id(l)})
            _code(loc, "gmd:languageCode", "gmd:LanguageCode", l, LANG_CL)
            _code(loc, "gmd:characterEncoding", "gmd:MD_CharacterSetCode", "utf8")
            _insert_ordered(root, loc_el)

    fresh = _parse(build_record(dict(md, languages=langs)))
    auto = md.get("auto") or {}

    # dateStamp
    ds = root.find(_q("gmd:dateStamp"))
    new_ds = fresh.find(_q("gmd:dateStamp"))
    if ds is not None:
        root.remove(ds)
    _insert_ordered(root, new_ds)
    # CRS
    if auto.get("crs"):
        _replace_all(root, "gmd:referenceSystemInfo", fresh.findall(_q("gmd:referenceSystemInfo")))

    di = _data_id(root)
    fdi = _data_id(fresh)
    if di is None:
        ii = ET.Element(_q("gmd:identificationInfo"))
        ii.append(fdi)
        _insert_ordered(root, ii)
        di = fdi
    cit = _ensure(di, "gmd:citation", "gmd:CI_Citation").find(_q("gmd:CI_Citation"))
    fcit = fdi.find(_q("gmd:citation") + "/" + _q("gmd:CI_Citation"))
    _replace_all(cit, "gmd:identifier", fcit.findall(_q("gmd:identifier")))
    # revision date: replace an existing 'revision' date, keep the others
    if auto.get("date_revision"):
        for d in cit.findall(_q("gmd:date")):
            code = d.find(".//" + _q("gmd:CI_DateTypeCode"))
            if code is not None and code.get("codeListValue") == "revision":
                cit.remove(d)
        rev = ET.Element(_q("gmd:date"))
        cd = ET.SubElement(rev, _q("gmd:CI_Date"))
        ET.SubElement(ET.SubElement(cd, _q("gmd:date")), _q("gco:Date")).text = auto["date_revision"]
        _code(cd, "gmd:dateType", "gmd:CI_DateTypeCode", "revision")
        _insert_ordered(cit, rev)
    _replace_all(di, "gmd:spatialRepresentationType",
                 fdi.findall(_q("gmd:spatialRepresentationType")))

    # extents: bbox always (auto); temporal only with part="all"
    keep_temporal = []
    for ext in di.findall(_q("gmd:extent")):
        if part != "all" and ext.find(".//" + _q("gmd:temporalElement")) is not None:
            keep_temporal.append(ext)
    new_ext = [e for e in fdi.findall(_q("gmd:extent"))
               if part == "all" or e.find(".//" + _q("gmd:geographicElement")) is not None]
    _replace_all(di, "gmd:extent", new_ext + keep_temporal)

    # service links: drop the plugin-managed OGC links, add the fresh ones
    dist = root.find(_q("gmd:distributionInfo") + "/" + _q("gmd:MD_Distribution"))
    fdist = fresh.find(_q("gmd:distributionInfo") + "/" + _q("gmd:MD_Distribution"))
    if dist is None:
        dinfo = ET.Element(_q("gmd:distributionInfo"))
        dinfo.append(fdist)
        _insert_ordered(root, dinfo)
    else:
        managed_urls = {o["url"].split("?")[0] for o in auto.get("online") or []}
        for to in dist.findall(_q("gmd:transferOptions")):
            dto = to.find(_q("gmd:MD_DigitalTransferOptions"))
            if dto is None:
                continue
            for ol in dto.findall(_q("gmd:onLine")):
                proto = _text(ol, ".//" + _q("gmd:protocol"))
                url = _text(ol, ".//" + _q("gmd:URL"))
                if proto.strip() in MANAGED_PROTOCOLS and url.split("?")[0] in managed_urls:
                    dto.remove(ol)
            if not dto.findall(_q("gmd:onLine")) and len(dto) == 0:
                dist.remove(to)
        for to in fdist.findall(_q("gmd:transferOptions")):
            _insert_ordered(dist, to)
        if dist.find(_q("gmd:distributionFormat")) is None:
            for f in fdist.findall(_q("gmd:distributionFormat")):
                _insert_ordered(dist, f)

    if part == "all":
        _replace_all(cit, "gmd:title", fcit.findall(_q("gmd:title")))
        _replace_all(di, "gmd:abstract", fdi.findall(_q("gmd:abstract")))
        # keywords: replace INSPIRE theme block and the free-keyword block only
        kept, removed_any = [], False
        for dk in di.findall(_q("gmd:descriptiveKeywords")):
            th = dk.find(".//" + _q("gmd:thesaurusName"))
            th_title = "".join(th.itertext()) if th is not None else ""
            if th is None or "INSPIRE themes" in th_title:
                removed_any = True
                continue
            kept.append(dk)
        new_kw = fdi.findall(_q("gmd:descriptiveKeywords"))
        _replace_all(di, "gmd:descriptiveKeywords", new_kw + kept)
        _replace_all(di, "gmd:resourceConstraints", fdi.findall(_q("gmd:resourceConstraints")))
        _replace_all(di, "gmd:spatialResolution", fdi.findall(_q("gmd:spatialResolution")))
        _replace_all(di, "gmd:topicCategory", fdi.findall(_q("gmd:topicCategory")))
        # lineage
        dq = root.find(_q("gmd:dataQualityInfo") + "/" + _q("gmd:DQ_DataQuality"))
        fdq = fresh.find(_q("gmd:dataQualityInfo") + "/" + _q("gmd:DQ_DataQuality"))
        if dq is None:
            dqi = ET.Element(_q("gmd:dataQualityInfo"))
            dqi.append(fdq)
            _insert_ordered(root, dqi)
        else:
            _replace_all(dq, "gmd:lineage", fdq.findall(_q("gmd:lineage")))
            if md.get("standard", "inspire") == "inspire":
                has_1089 = any("1089/2010" in "".join(r.itertext())
                               for r in dq.findall(_q("gmd:report")))
                if not has_1089:
                    for r in fdq.findall(_q("gmd:report")):
                        _insert_ordered(dq, r)
    return _serialize(root)


# ───────────────────────────── checks ────────────────────────────────────
def missing_fields(md):
    """Human-readable list of mandatory fields still empty (INSPIRE / NEM)."""
    langs = md.get("languages") or ["cat"]
    main = langs[0]
    out = []
    if not (md.get("title") or {}).get(main):
        out.append("title")
    if not (md.get("abstract") or {}).get(main):
        out.append("abstract")
    if not (md.get("lineage") or {}).get(main):
        out.append("lineage")
    if md.get("standard", "inspire") == "inspire" and not md.get("inspire_theme"):
        out.append("INSPIRE theme")
    if not md.get("topics"):
        out.append("topic category")
    if not (md.get("use_limitation") or {}).get(main):
        out.append("conditions of use / licence")
    if not (md.get("contact") or {}).get("email"):
        out.append("contact e-mail (organisation profile)")
    return out
