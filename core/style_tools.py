"""
Style helpers shared by the Styles page: SLD export from QGIS layers, SLD
files, loading an SLD into a QGIS layer, and the checks that turn QGIS's and
GeoServer's terse failures into readable explanations.

Functions that touch a QGIS layer must run on the GUI thread.
"""

import os
import re
import tempfile

try:
    from qgis.core import QgsMessageLog, Qgis, QgsMapLayer, QgsWkbTypes, QgsDataSourceUri
except ImportError:  # pragma: no cover - outside QGIS
    QgsMessageLog = Qgis = QgsMapLayer = QgsWkbTypes = QgsDataSourceUri = None

LOG_TAG = "SDI Publisher"


def log(text, level="warning"):
    """Also write to View → Panels → Log Messages → 'SDI Publisher'."""
    if QgsMessageLog is None:
        print(f"[{LOG_TAG}] {text}")
        return
    lvl = {"info": Qgis.Info, "warning": Qgis.Warning,
           "critical": Qgis.Critical}.get(level, Qgis.Warning)
    QgsMessageLog.logMessage(str(text), LOG_TAG, lvl)


def clean_style_name(text):
    """Any text -> a valid GeoServer style name (letters, digits, _ - .)."""
    import unicodedata
    text = unicodedata.normalize("NFKD", str(text or "")).encode("ascii", "ignore").decode()
    base = re.sub(r"\s+", "_", text.strip())
    base = re.sub(r"[^A-Za-z0-9_.\-]", "", base)
    return base or "style"


def style_name_from_file(path):
    return clean_style_name(os.path.splitext(os.path.basename(path))[0])


def layer_code(layer):
    """
    The name a QGIS layer should have in GeoServer: the table name for a
    PostGIS layer, the type name for a WMS/WFS layer, else the layer name.
    """
    try:
        provider = layer.providerType()
        if provider == "postgres" and QgsDataSourceUri is not None:
            table = QgsDataSourceUri(layer.source()).table()
            if table:
                return table
        if provider in ("WFS", "wms", "arcgisfeatureserver"):
            m = re.search(r"(?:typename|layers)='?([^'&\s]+)", layer.source(), re.IGNORECASE)
            if m:
                return m.group(1).split(":")[-1].split(",")[0]
    except Exception:
        pass
    return clean_style_name(layer.name())


def content_type(sld):
    """SLD 1.1 (SE) or 1.0 content type for the GeoServer REST API."""
    m = re.search(r'StyledLayerDescriptor[^>]*version\s*=\s*["\']([\d.]+)["\']', sld)
    version = m.group(1) if m else ("1.1.0" if "opengis.net/se" in sld else "1.0.0")
    return "application/vnd.ogc.se+xml" if version.startswith("1.1") else "application/vnd.ogc.sld+xml"


def read_sld(path):
    """Text of an SLD file, or ValueError with a readable reason."""
    try:
        raw = open(path, "rb").read()
    except OSError as e:
        raise ValueError(f"can't read the file: {e}")
    text = None
    for enc in ("utf-8-sig", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    if not text or "StyledLayerDescriptor" not in text:
        raise ValueError("not an SLD file (no <StyledLayerDescriptor>)")
    return text


def export_layer_sld(layer):
    """
    SLD of a QGIS layer's current style. Returns (sld, None) or
    (None, reason) with QGIS's own explanation when the export fails.
    """
    tmp = tempfile.NamedTemporaryFile(suffix=".sld", delete=False)
    tmp.close()
    try:
        try:
            result = layer.saveSldStyle(tmp.name)
        except Exception as e:
            return None, f"{type(e).__name__}: {e}"
        ok, msg = True, ""
        if isinstance(result, tuple) and len(result) == 2:
            a, b = result
            ok, msg = (a, str(b or "")) if isinstance(a, bool) else (bool(b), str(a or ""))
        if not ok:
            return None, msg or "QGIS reported a failure without details"
        if not os.path.exists(tmp.name) or os.path.getsize(tmp.name) == 0:
            return None, ((msg + " — ") if msg else "") + (
                "QGIS wrote an empty SLD. Some symbology or label settings can't be "
                "expressed in SLD; Layer Properties → Style → Save Style → SLD shows which.")
        with open(tmp.name, "r", encoding="utf-8") as f:
            sld = f.read()
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
    if is_raster(layer) and "RasterSymbolizer" not in sld:
        return None, ("this raster renderer can't be exported to SLD — use singleband "
                      "pseudocolor, singleband gray or paletted/unique values")
    return sld, None


def is_raster(layer):
    return QgsMapLayer is not None and layer.type() == QgsMapLayer.RasterLayer


def layer_kind(layer):
    """'point' / 'line' / 'polygon' / 'raster' / 'table' / '' for a QGIS layer."""
    if QgsMapLayer is None:
        return ""
    if layer.type() == QgsMapLayer.RasterLayer:
        return "raster"
    if layer.type() != QgsMapLayer.VectorLayer:
        return ""
    try:
        gt = layer.geometryType()
        return {QgsWkbTypes.PointGeometry: "point", QgsWkbTypes.LineGeometry: "line",
                QgsWkbTypes.PolygonGeometry: "polygon"}.get(gt, "table")
    except Exception:
        return ""


def sld_kinds(sld):
    """Which symbolizers an SLD uses: subset of {point, line, polygon, raster, text}."""
    out = set()
    for tag, kind in (("PointSymbolizer", "point"), ("LineSymbolizer", "line"),
                      ("PolygonSymbolizer", "polygon"), ("RasterSymbolizer", "raster"),
                      ("TextSymbolizer", "text")):
        if re.search(r"<(?:\w+:)?" + tag + r"\b", sld):
            out.add(kind)
    return out


def compatibility(sld, kind):
    """
    None if the SLD suits a layer of this kind, else a warning or error:
    ('error', text) when it can't work, ('warning', text) when it probably
    won't look right.
    """
    kinds = sld_kinds(sld) - {"text"}
    if not kind or not kinds:
        return None
    if kind == "raster" and "raster" not in kinds:
        return "error", "the style has no RasterSymbolizer (it is for vector layers)"
    if kind != "raster" and kinds == {"raster"}:
        return "error", "it is a raster style (RasterSymbolizer only)"
    suits = {"point": {"point"}, "line": {"line"}, "polygon": {"polygon", "line"}}.get(kind)
    if suits and not (kinds & suits):
        return "warning", (f"the style draws {', '.join(sorted(kinds))} symbols; "
                           f"this layer has {kind} geometries")
    return None


def apply_sld_to_layer(layer, sld, keep_current=True, style_label=None):
    """
    Load an SLD into a QGIS layer. With keep_current, the layer's current
    style is kept in its style manager and the SLD goes into a new named
    style (Layer Properties → Style → Style manager), so nothing is lost.
    Returns (ok, message).
    """
    sm = layer.styleManager() if keep_current else None
    previous = None
    if sm is not None and style_label:
        previous = sm.currentStyle()
        if style_label in sm.styles():
            sm.setCurrentStyle(style_label)
        else:
            sm.addStyleFromLayer(style_label)
            sm.setCurrentStyle(style_label)
    tmp = tempfile.NamedTemporaryFile(suffix=".sld", delete=False, mode="w", encoding="utf-8")
    tmp.write(sld)
    tmp.close()
    try:
        ok, msg = layer.loadSldStyle(tmp.name)
    except Exception as e:
        ok, msg = False, f"{type(e).__name__}: {e}"
    finally:
        try:
            os.unlink(tmp.name)
        except OSError:
            pass
    if not ok and sm is not None and previous is not None and style_label:
        sm.setCurrentStyle(previous)
        try:
            sm.removeStyle(style_label)
        except Exception:
            pass
    if ok:
        layer.triggerRepaint()
        try:
            layer.emitStyleChanged()
        except Exception:
            pass
    return bool(ok), str(msg or "")
