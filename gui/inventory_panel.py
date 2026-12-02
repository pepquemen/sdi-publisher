"""
Inventory page — a read-only overview of the whole SDI.

Five views over the same snapshot:

  * Chain        — one row per table code: PostGIS → GeoServer → GeoNetwork,
                   with every problem along the way.
  * Postgres     — spatial tables by schema (named by COMMENT ON TABLE).
  * GeoServer    — published layers by workspace, with title/abstract
                   translations and the metadata record.
  * GeoNetwork   — metadata records: standard, languages, validity and the
                   layer each one describes.
  * Rasters      — original repository ↔ PostGIS catalog ↔ GeoServer.

Every view is defined by a column table, so copying (Ctrl+C / context menu)
and exporting (CSV of the current view, Excel with one sheet per view) work
the same everywhere. Reading runs in a QgsTask.
"""

import csv

from qgis.PyQt.QtCore import Qt, QSize, QUrl, QRect, QPoint, pyqtSignal
from qgis.PyQt.QtGui import QColor, QBrush, QFont, QKeySequence, QDesktopServices
from qgis.PyQt.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QButtonGroup,
    QLineEdit, QComboBox, QTreeWidget, QTreeWidgetItem, QHeaderView, QFrame,
    QMessageBox, QFileDialog, QApplication, QMenu, QAbstractItemView,
    QProgressBar, QSizePolicy, QShortcut, QLayout
)
from qgis.core import QgsApplication, QgsTask

from ..core import ide_inventory as inv
from ..core.language_config import LanguageConfig
from ..core.metadata_profile import MetadataProfile
from ..core.raster_tools import RasterConfig
from .icons import themed_icon
from .styles import BRAND, SUCCESS, WARNING, DANGER

MODE_CHAIN, MODE_PG, MODE_GS, MODE_GN, MODE_RS = "chain", "pg", "gs", "gn", "rs"
MODES = [MODE_CHAIN, MODE_PG, MODE_GS, MODE_GN, MODE_RS]
MODE_LABELS = {MODE_CHAIN: "Chain", MODE_PG: "Postgres", MODE_GS: "GeoServer",
               MODE_GN: "GeoNetwork", MODE_RS: "Rasters"}
MODE_ICONS = {MODE_CHAIN: "nav_inventory.svg", MODE_PG: "nav_upload.svg",
              MODE_GS: "nav_geoserver.svg", MODE_GN: "nav_geonetwork.svg",
              MODE_RS: "nav_raster.svg"}
MODE_TIPS = {MODE_CHAIN: "One row per table code: PostGIS → GeoServer → GeoNetwork",
             MODE_PG: "Spatial tables by schema",
             MODE_GS: "Published layers by workspace",
             MODE_GN: "Metadata records",
             MODE_RS: "Original repository ↔ PostGIS catalog ↔ GeoServer"}

GREY = "#8a8f98"
STATUS_COLORS = {
    inv.ST_OK: SUCCESS,
    inv.ST_TABLE_DELETED: DANGER,
    inv.ST_ORPHAN_RECORD: DANGER,
    inv.ST_NOT_IN_GS: DANGER,
    inv.ST_INVALID: DANGER,
    inv.ST_NAME: WARNING,
    inv.ST_NO_MD: WARNING,
    inv.ST_UNTRANSLATED: WARNING,
    inv.ST_NOT_VALIDATED: WARNING,
    inv.ST_DISABLED: WARNING,
    inv.ST_DUPLICATE: WARNING,
    inv.ST_NO_CODE: WARNING,
    inv.ST_SQL_VIEW: GREY,
    inv.ST_EXTERNAL: GREY,
    inv.ST_UNCHECKED: GREY,
    inv.ST_GENERIC_STYLE: WARNING,
    inv.RS_OK: SUCCESS,
    inv.RS_NOT_PUBLISHED: GREY,
    inv.RS_MODIFIED: WARNING,
    inv.RS_MISSING_ORIGINAL: DANGER,
    inv.RS_MISSING_GS: DANGER,
    inv.RS_NOT_CATALOGUED: WARNING,
}
STATUSES = {MODE_CHAIN: inv.CHAIN_STATUSES, MODE_PG: inv.PG_STATUSES,
            MODE_GS: inv.GS_STATUSES, MODE_GN: inv.GN_STATUSES, MODE_RS: inv.RS_STATUSES}
NOUNS = {MODE_CHAIN: "codes", MODE_PG: "tables", MODE_GS: "layers",
         MODE_GN: "records", MODE_RS: "rasters"}


def _n(count, mode):
    noun = NOUNS[mode]
    return f"{count} {noun[:-1] if count == 1 else noun}"

FILTER_ALL = "All statuses"

_GEOM_BASES = {"POINT": "Point", "LINESTRING": "Line", "POLYGON": "Polygon",
               "GEOMETRY": "Geometry", "GEOMETRYCOLLECTION": "Collection",
               "CURVEPOLYGON": "CurvePolygon", "MULTICURVE": "MultiCurve"}


def _geom_label(geom_type):
    """MULTIPOLYGONZ -> 'MultiPolygon Z' (compact, for the table)."""
    t = str(geom_type or "").strip().upper()
    if not t:
        return ""
    multi = t.startswith("MULTI") and t not in _GEOM_BASES
    base = t[5:] if multi else t
    suffix = ""
    for s in ("ZM", "Z", "M"):
        if base.endswith(s) and base[:-len(s)] in _GEOM_BASES:
            base, suffix = base[:-len(s)], " " + s
            break
    name = _GEOM_BASES.get(base, base.title())
    return ("Multi" if multi else "") + name + suffix


def _tick(value):
    if value is None:
        return "?"
    return "✓" if value else "✗"


def _yn(value):
    """Export value for a tri-state boolean."""
    return "" if value is None else ("yes" if value else "no")


def _langs(cov):
    """{'ca': True, 'es': False} -> 'ca ✗es' (missing ones marked)."""
    if not cov:
        return ""
    return " ".join(l if ok else f"✗{l}" for l, ok in cov.items())


def _rec_state(rec):
    """Record cell for a layer/table: None not checked, False none, dict = record."""
    if rec is None:
        return "?"
    if rec is False:
        return "✗"
    return rec["standard"].replace("ISO 19139 / ", "")


def _rec_valid(rec):
    if not rec:
        return ""
    return {"valid": "✓ valid", "invalid": "✗ invalid"}.get(rec["valid"], "not validated")


def _md_linked(g):
    rec = g.get("record")
    if not rec:
        return None if rec is None else False
    return any(rec["uuid"] in (l or "") for l in g.get("metadata_links") or [])


def _style(g):
    """Default style (+N alternatives) of a GeoServer layer."""
    if not g:
        return ""
    if g.get("default_style") is None:
        return "?"
    text = g["default_style"] or "—"
    if text.startswith(g["workspace"] + ":"):
        text = text[len(g["workspace"]) + 1:]   # same workspace: the group says it
    others = [st for st in g.get("styles") or [] if st != g["default_style"]]
    return text + (f"  +{len(others)}" if others else "")


def _services(g):
    """'WMS WFS · private: WCS' — what each OGC service offers of a layer."""
    if not g:
        return ""
    svc = g.get("services") or {}
    if not svc:
        return "?"
    public = [s for s, v in svc.items() if v == "public"]
    private = [s for s, v in svc.items() if v == "private"]
    parts = []
    if public:
        parts.append(" ".join(public))
    if private:
        parts.append("private: " + " ".join(private))
    return " · ".join(parts) or "—"


def _services_tip(g):
    svc = g.get("services") or {}
    if not svc:
        return "Services: not read"
    label = {"public": "public", "private": "private (login needed)", "": "not offered"}
    return "Services: " + ", ".join(f"{s} {label[v]}" for s, v in svc.items())


def _service_export(g, service):
    if not g:
        return ""
    v = (g.get("services") or {}).get(service)
    return {"public": "public", "private": "private", "": "no", None: ""}[v]


def _gs_source(g):
    if g["kind"] == "raster":
        return f"{g['datastore']} (coverage)"
    if not g["is_postgis"]:
        return f"{g['datastore']} ({g['store_type'] or '?'})"
    if g["sql_view"]:
        return f"SQL view in {g['datastore']}"
    src = f"{g['schema']}.{g['native_name']}"
    if g["database"] and not g["same_db"]:
        src += f"  (db {g['database']})"
    return src


def _chain_pg(c):
    if c["pg"] is not None:
        return "✓"
    if c["kind"] == "raster":
        return "—"
    return "✗" if c["_pg_read"] else "?"


def _chain_gs(c):
    g = c["gs"]
    if g is None:
        return "✗" if c["_gs_read"] else "?"
    return "✓" if g["layer"] == c["code"] else f"≠ {g['layer']}"


# ── Column tables ───────────────────────────────────────────────────────
# (header, width, display(row), export(row) or None = same as display,
#  where: "both" | "view" | "export"). Column 0 stretches.
def _columns(mode, langs):
    if mode == MODE_CHAIN:
        cols = [
            ("Name", 0, lambda c: c["name"], None, "both"),
            ("Code", 120, lambda c: c["code"], None, "both"),
            ("Type", 58, lambda c: c["kind"], None, "both"),
            ("PostGIS", 62, _chain_pg, lambda c: f"{c['pg']['schema']}.{c['pg']['table']}" if c["pg"] else "",
             "both"),
            ("GeoServer", 76, _chain_gs, lambda c: f"{c['gs']['workspace']}:{c['gs']['layer']}" if c["gs"] else "",
             "both"),
            ("GS titles", 102, lambda c: _langs(c["gs"]["title_langs"]) if c["gs"] else "", None, "view"),
            ("GS abstracts", 102, lambda c: _langs(c["gs"]["abstract_langs"]) if c["gs"] else "", None, "view"),
            ("Style", 130, lambda c: _style(c["gs"]), lambda c: (c["gs"] or {}).get("default_style") or "",
             "both"),
            ("Services", 140, lambda c: _services(c["gs"]), None, "view"),
            ("Metadata", 74, lambda c: _rec_state(c["record"] if c["record"] else (False if c["_gn_read"] else None)),
             None, "both"),
            ("MD titles", 102, lambda c: _langs(c["record"]["title_langs"]) if c["record"] else "", None, "view"),
            ("Validity", 76, lambda c: _rec_valid(c["record"]), None, "both"),
            ("Status", 130, lambda c: c["status"], None, "both"),
        ]
        for l in langs:
            cols.append((f"gs_title_{l}", 0, None,
                         lambda c, l=l: _yn(c["gs"]["title_langs"].get(l)) if c["gs"] else "", "export"))
        for l in langs:
            cols.append((f"gs_abstract_{l}", 0, None,
                         lambda c, l=l: _yn(c["gs"]["abstract_langs"].get(l)) if c["gs"] else "", "export"))
        for l in langs:
            cols.append((f"md_title_{l}", 0, None,
                         lambda c, l=l: _yn(c["record"]["title_langs"].get(l)) if c["record"] else "", "export"))
        cols += [
            ("other_styles", 0, None, lambda c: " ".join((c["gs"] or {}).get("styles") or []), "export"),
        ]
        for svc in inv.SERVICES:
            cols.append((svc.lower(), 0, None, lambda c, svc=svc: _service_export(c["gs"], svc), "export"))
        cols += [
            ("md_uuid", 0, None, lambda c: c["record"]["uuid"] if c["record"] else "", "export"),
            ("md_link_in_geoserver", 0, None, lambda c: _yn(_md_linked(c["gs"])) if c["gs"] else "", "export"),
            ("issues", 0, None, lambda c: "; ".join(c["issues"]), "export"),
        ]
        return cols
    if mode == MODE_PG:
        def geom(r):
            g = ", ".join(_geom_label(t) for t in r["geom_types"].split(",") if t.strip())
            return g + (f" · {r['kind']}" if r["kind"] not in ("table", "") else "")
        return [
            ("Name", 0, lambda r: r["display_name"], None, "both"),
            ("Table", 120, lambda r: r["table"], None, "both"),
            ("Schema", 0, None, lambda r: r["schema"], "export"),
            ("Geometry", 120, geom, None, "both"),
            ("SRID", 0, None, lambda r: r["srid"] or "", "export"),
            ("Rows", 60, lambda r: "" if r["approx_rows"] is None else f"{r['approx_rows']:,}".replace(",", "."),
             lambda r: "" if r["approx_rows"] is None else r["approx_rows"], "both"),
            ("GeoServer layer", 140, lambda r: ", ".join(f"{p['workspace']}:{p['layer']}" for p in r["publications"]) or "—",
             lambda r: " ".join(f"{p['workspace']}:{p['layer']}" for p in r["publications"]), "both"),
            ("Metadata", 82, lambda r: _rec_state(r["record"]), None, "both"),
            ("Status", 140, lambda r: r["status"], None, "both"),
            ("Comment", 0, None, lambda r: r["comment"] or "", "export"),
        ]
    if mode == MODE_GS:
        cols = [
            ("Name", 0, lambda g: g["display_name"], None, "both"),
            ("Layer", 125, lambda g: g["layer"], None, "both"),
            ("Workspace", 0, None, lambda g: g["workspace"], "export"),
            ("Type", 0, None, lambda g: g["kind"], "export"),
            ("Source", 145, _gs_source, None, "both"),
            ("Style", 140, _style, lambda g: g.get("default_style") or "", "both"),
            ("other_styles", 0, None, lambda g: " ".join(g.get("styles") or []), "export"),
            ("Services", 150, _services, None, "view"),
            ("Titles", 102, lambda g: _langs(g["title_langs"]), None, "view"),
            ("Abstracts", 102, lambda g: _langs(g["abstract_langs"]), None, "view"),
            ("Metadata", 82, lambda g: _rec_state(g["record"]), None, "both"),
            ("MD link", 62, lambda g: "" if _md_linked(g) is None else _tick(_md_linked(g)),
             lambda g: _yn(_md_linked(g)), "both"),
            ("Status", 140, lambda g: g["status"], None, "both"),
        ]
        for l in langs:
            cols.append((f"title_{l}", 0, None, lambda g, l=l: (g["titles"].get(l) or
                         (g["titles"].get("") if l == langs[0] else "") or ""), "export"))
        for l in langs:
            cols.append((f"abstract_{l}", 0, None, lambda g, l=l: _yn(g["abstract_langs"].get(l)), "export"))
        for svc in inv.SERVICES:
            cols.append((svc.lower(), 0, None, lambda g, svc=svc: _service_export(g, svc), "export"))
        cols.append(("advertised", 0, None, lambda g: _yn(g.get("advertised")), "export"))
        cols.append(("issues", 0, None, lambda g: "; ".join(g["issues"]), "export"))
        return cols
    if mode == MODE_GN:
        cols = [
            ("Title", 0, lambda r: r["title"] or "(no title)", lambda r: r["title"], "both"),
            ("Code", 125, lambda r: r["code"] or "—", lambda r: r["code"], "both"),
            ("Standard", 95, lambda r: r["standard"], None, "both"),
            ("Languages", 80, lambda r: " ".join(inv.mb.lang2(l) for l in r["languages"]), None, "both"),
            ("Titles", 102, lambda r: _langs(r["title_langs"]), None, "view"),
            ("Validity", 85, lambda r: _rec_valid(r), None, "both"),
            ("Layer", 140, lambda r: r["layer"] or "—", lambda r: r["layer"] or "", "both"),
            ("Changed", 115, lambda r: r["change_date"], None, "both"),
            ("Status", 140, lambda r: r["status"], None, "both"),
        ]
        for l in langs:
            cols.append((f"title_{l}", 0, None, lambda r, l=l: _yn(r["title_langs"].get(l)), "export"))
        for l in langs:
            cols.append((f"abstract_{l}", 0, None, lambda r, l=l: _yn(r["abstract_langs"].get(l)), "export"))
        cols += [("uuid", 0, None, lambda r: r["uuid"], "export"),
                 ("public", 0, None, lambda r: _yn(r["public"]), "export"),
                 ("issues", 0, None, lambda r: "; ".join(r["issues"]), "export")]
        return cols
    # rasters
    return [
        ("Name", 0, lambda r: r["title"] or r["layer"], lambda r: r["title"] or "", "both"),
        ("Layer", 130, lambda r: r["layer"], None, "both"),
        ("Workspace", 0, None, lambda r: r["workspace"], "export"),
        ("Original", 70, lambda r: "✎" if r["modified"] else _tick(r["in_repo"]),
         lambda r: r["source"] or "", "both"),
        ("original_modified", 0, None, lambda r: _yn(r["modified"]), "export"),
        ("Catalog", 70, lambda r: _tick(r["in_catalog"]), lambda r: _yn(r["in_catalog"]), "both"),
        ("catalog_version", 0, None, lambda r: r["version"] or "", "export"),
        ("GeoServer", 80, lambda r: _tick(r["in_geoserver"]), lambda r: _yn(r["in_geoserver"]), "both"),
        ("Status", 150, lambda r: r["status"], None, "both"),
    ]


def _view_cols(mode, langs):
    return [c for c in _columns(mode, langs) if c[4] in ("both", "view")]


def _export_cols(mode, langs):
    return [(c[0], c[3] or c[2]) for c in _columns(mode, langs) if c[4] in ("both", "export")]


class _FlowLayout(QLayout):
    """Left-to-right layout that wraps to a new line (for the status chips)."""

    def __init__(self, parent=None, spacing=6):
        super().__init__(parent)
        self._items = []
        self.setSpacing(spacing)
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item):
        self._items.append(item)

    def count(self):
        return len(self._items)

    def itemAt(self, i):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def expandingDirections(self):
        return Qt.Orientations(0)

    def hasHeightForWidth(self):
        return True

    def heightForWidth(self, width):
        return self._do(QRect(0, 0, width, 0), dry=True)

    def setGeometry(self, rect):
        super().setGeometry(rect)
        self._do(rect, dry=False)

    def sizeHint(self):
        return self.minimumSize()

    def minimumSize(self):
        size = QSize()
        for it in self._items:
            size = size.expandedTo(it.minimumSize())
        return size

    def _do(self, rect, dry):
        x, y, line_h = rect.x(), rect.y(), 0
        sp = self.spacing()
        for it in self._items:
            hint = it.sizeHint()
            if x + hint.width() > rect.right() + 1 and line_h > 0:
                x, y, line_h = rect.x(), y + line_h + sp, 0
            if not dry:
                it.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + sp
            line_h = max(line_h, hint.height())
        return y + line_h - rect.y()


class _InventoryTask(QgsTask):
    def __init__(self, pg_conn, gs_conn, gn_conn, langs2, namespace):
        super().__init__("SDI Publisher — reading SDI inventory", QgsTask.CanCancel)
        self.args = (pg_conn, gs_conn, gn_conn, langs2, namespace)
        self.data = None
        self.error = None
        self.on_done = None

    def run(self):
        pg, gs, gn, langs2, ns = self.args
        try:
            self.data = inv.build_ide_inventory(
                pg, gs, gn, langs2, ns,
                progress=self.setProgress, canceled=self.isCanceled,
                raster_cfg=RasterConfig.load(),
            )
            return True
        except inv.InventoryCanceled:
            self.error = "Canceled."
            return False
        except Exception as e:   # never let an exception escape a QgsTask
            self.error = str(e)
            return False

    def finished(self, ok):
        if self.on_done:
            try:
                self.on_done(ok, self.data, self.error)
            except RuntimeError:
                pass   # the dialog was closed while the task was running


class InventoryPanel(QWidget):
    #: (workspace, [layer names]) — "Assign a style…" from the context menu
    assign_styles_requested = pyqtSignal(str, list)

    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.pg_connection = None
        self.gs_connection = None
        self.gn_connection = None

        self._data = None
        self._task = None
        self._stale = False
        self._mode = MODE_CHAIN
        self._collapsed = {m: set() for m in MODES}
        self._widths = {}        # mode -> column widths chosen by the user
        self._fitted = set()     # modes whose name column was auto-fitted

        self._build_header()
        self._build_ui()
        self._update_filter_options()
        self._render()

    # ------------------------------------------------------------- header
    def _build_header(self):
        self._header = QWidget()
        row = QHBoxLayout(self._header)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        lbl = QLabel("Inventory")
        lbl.setProperty("role", "section")
        row.addWidget(lbl)
        self._header_label = QLabel("Not read yet")
        self._header_label.setProperty("role", "subtitle")
        row.addWidget(self._header_label)
        row.addStretch()

    def header_widget(self):
        return self._header

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        title = QLabel("Inventory")
        title.setProperty("role", "title")
        layout.addWidget(title)

        hint = QLabel(
            "PostGIS tables, GeoServer layers and GeoNetwork records lined up by table "
            "code. Select cells and press Ctrl+C to copy them; right-click for more."
        )
        hint.setProperty("role", "subtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        # --- toolbar: view switch + refresh/export ---
        bar = QHBoxLayout()
        bar.setSpacing(0)
        self._mode_group = QButtonGroup(self)
        seg = QFrame()
        seg.setObjectName("segment")
        seg_l = QHBoxLayout(seg)
        seg_l.setContentsMargins(3, 3, 3, 3)
        seg_l.setSpacing(2)
        for mode in MODES:
            btn = QPushButton("  " + MODE_LABELS[mode])
            btn.setCheckable(True)
            btn.setProperty("segment", "true")
            btn.setProperty("mode", mode)
            btn.setIcon(themed_icon(MODE_ICONS[mode]))
            btn.setIconSize(QSize(15, 15))
            btn.setToolTip(MODE_TIPS[mode])
            btn.setChecked(mode == self._mode)
            self._mode_group.addButton(btn)
            seg_l.addWidget(btn)
        bar.addWidget(seg)
        bar.addStretch()

        self.export_btn = QPushButton("Export      ")
        export_menu = QMenu(self.export_btn)
        export_menu.addAction("Excel workbook — all views (.xlsx)…", self._export_xlsx)
        export_menu.addAction("CSV — this view, filtered (.csv)…", self._export_csv)
        self.export_btn.setMenu(export_menu)
        bar.addWidget(self.export_btn)
        bar.addSpacing(6)
        self.refresh_btn = QPushButton("  Refresh")
        self.refresh_btn.setIcon(themed_icon("ic_refresh.svg", QColor("#ffffff")))
        self.refresh_btn.setIconSize(QSize(16, 16))
        self.refresh_btn.setProperty("primary", "true")
        bar.addWidget(self.refresh_btn)
        layout.addLayout(bar)

        # --- summary chips (click = filter) ---
        chips = QWidget()
        sp = QSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        sp.setHeightForWidth(True)
        chips.setSizePolicy(sp)
        self._chips_row = _FlowLayout(chips)
        layout.addWidget(chips)

        # --- card with filters + tree ---
        card = QFrame()
        card.setObjectName("card")
        card.setFrameShape(QFrame.StyledPanel)
        card_layout = QVBoxLayout(card)
        card_layout.setContentsMargins(12, 12, 12, 12)
        card_layout.setSpacing(8)

        filters = QHBoxLayout()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search name, code, table, layer or title…")
        self.search_edit.setClearButtonEnabled(True)
        filters.addWidget(self.search_edit, stretch=1)
        self.status_combo = QComboBox()
        self.status_combo.setMinimumWidth(200)
        filters.addWidget(self.status_combo)
        card_layout.addLayout(filters)

        self.tree = QTreeWidget()
        self.tree.setRootIsDecorated(True)
        self.tree.setUniformRowHeights(True)
        self.tree.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.tree.setSelectionBehavior(QAbstractItemView.SelectItems)
        self.tree.setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.header().setContextMenuPolicy(Qt.CustomContextMenu)
        self.tree.header().customContextMenuRequested.connect(self._header_menu)
        self.tree.header().setSectionsClickable(True)
        self.tree.header().sectionHandleDoubleClicked.connect(lambda c: self._fit_columns([c]))
        self.tree.setTextElideMode(Qt.ElideRight)
        card_layout.addWidget(self.tree, stretch=1)
        QShortcut(QKeySequence.Copy, self.tree, self._copy_selection,
                  context=Qt.WidgetWithChildrenShortcut)

        foot = QHBoxLayout()
        self.footer_label = QLabel("")
        self.footer_label.setProperty("role", "subtitle")
        self.footer_label.setWordWrap(True)
        foot.addWidget(self.footer_label, stretch=1)
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(180)
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        foot.addWidget(self.progress)
        self.cancel_btn = QPushButton("Cancel")
        self.cancel_btn.setProperty("flat", "true")
        self.cancel_btn.setVisible(False)
        foot.addWidget(self.cancel_btn)
        card_layout.addLayout(foot)

        self.error_label = QLabel("")
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {DANGER};")
        self.error_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.error_label.setVisible(False)
        card_layout.addWidget(self.error_label)

        layout.addWidget(card, stretch=1)

        # signals
        self._mode_group.buttonClicked.connect(self._on_mode_clicked)
        self.refresh_btn.clicked.connect(self.refresh)
        self.cancel_btn.clicked.connect(self._cancel)
        self.search_edit.textChanged.connect(lambda _: self._render())
        self.status_combo.currentIndexChanged.connect(lambda _: self._render())
        self.tree.itemExpanded.connect(lambda it: self._remember_group(it, True))
        self.tree.itemCollapsed.connect(lambda it: self._remember_group(it, False))
        self.tree.customContextMenuRequested.connect(self._context_menu)

    # ------------------------------------------------------- connections
    def set_pg_connection(self, conn):
        self.pg_connection = conn
        self._mark_stale()

    def set_gs_connection(self, conn):
        self.gs_connection = conn
        self._mark_stale()

    def set_gn_connection(self, conn):
        self.gn_connection = conn
        self._mark_stale()

    def _mark_stale(self):
        self._stale = self._data is not None
        self._update_header()

    def on_shown(self):
        """Called by the main dialog when the page becomes visible."""
        if self._task is None and (self._data is None or self._stale) and self._has_any_connection():
            self.refresh()

    def _has_any_connection(self):
        return any((self.pg_connection, self.gs_connection, self.gn_connection))

    def _langs(self):
        if self._data and self._data.get("langs"):
            return self._data["langs"]
        return LanguageConfig.load().codes() or ["ca", "es", "en"]

    # ----------------------------------------------------------- reading
    def refresh(self):
        if self._task is not None:
            return
        if not self._has_any_connection():
            QMessageBox.information(
                self, "Inventory",
                "Connect to Postgres, GeoServer and/or GeoNetwork from the "
                "Connection page first."
            )
            return
        langs2 = LanguageConfig.load().codes() or ["ca", "es", "en"]
        task = _InventoryTask(self.pg_connection, self.gs_connection, self.gn_connection,
                              langs2, MetadataProfile.load().namespace)
        task.on_done = self._on_task_done
        task.progressChanged.connect(self._on_progress)
        self._task = task
        self._set_busy(True)
        QgsApplication.taskManager().addTask(task)

    def _cancel(self):
        if self._task is not None:
            self._task.cancel()

    def _on_progress(self, value):
        try:
            self.progress.setValue(int(value))
        except RuntimeError:
            pass

    def _on_task_done(self, ok, data, error):
        self._task = None
        self._set_busy(False)
        if ok and data is not None:
            for c in data.get("chain") or []:
                c["_pg_read"] = data["pg"] is not None
                c["_gs_read"] = data["gs"] is not None
                c["_gn_read"] = data["gn"] is not None
            if self._data is not None:
                self._save_widths()   # keep the user's column widths across refreshes
            self._data = data
            self._stale = False
            errors = data.get("errors") or []
            self.error_label.setText("\n".join(errors))
            self.error_label.setVisible(bool(errors))
            self._update_filter_options()
        elif error and error != "Canceled.":
            self.error_label.setText(f"Could not read the inventory: {error}")
            self.error_label.setVisible(True)
        self._update_header()
        self._render()

    def _set_busy(self, busy):
        self.refresh_btn.setEnabled(not busy)
        self.progress.setVisible(busy)
        self.cancel_btn.setVisible(busy)
        if busy:
            self.progress.setValue(0)
            self.footer_label.setText("Reading Postgres / GeoServer / GeoNetwork…")

    def _update_header(self):
        def state(conn, read):
            if conn is None:
                return "—"
            return "✓" if read else "·"
        if self._data is None:
            text = "Not read yet"
        else:
            d = self._data
            text = (f"Read {d['timestamp']:%d/%m %H:%M}   ·   Postgres {state(self.pg_connection, d['pg'] is not None)}"
                    f"   GeoServer {state(self.gs_connection, d['gs'] is not None)}"
                    f"   GeoNetwork {state(self.gn_connection, d['gn'] is not None)}")
            if self._stale:
                text += "   ·   connections changed, refresh"
        self._header_label.setText(text)

    # ------------------------------------------------------------- modes
    def _on_mode_clicked(self, btn):
        mode = btn.property("mode")
        if mode == self._mode:
            return
        self._save_widths()
        self._mode = mode
        self._update_filter_options()
        self._render()

    def _update_filter_options(self):
        current = self.status_combo.currentText()
        self.status_combo.blockSignals(True)
        self.status_combo.clear()
        self.status_combo.addItem(FILTER_ALL)
        for s in STATUSES[self._mode]:
            self.status_combo.addItem(s)
        idx = self.status_combo.findText(current)
        self.status_combo.setCurrentIndex(max(0, idx))
        self.status_combo.blockSignals(False)
        cols = _view_cols(self._mode, self._langs())
        self.tree.clear()
        self.tree.setColumnCount(len(cols))
        self.tree.setHeaderLabels([c[0] for c in cols])
        header = self.tree.header()
        header.setStretchLastSection(True)
        header.setMinimumSectionSize(40)
        saved = self._widths.get(self._mode)
        for i, col in enumerate(cols):
            header.setSectionResizeMode(i, QHeaderView.Interactive)
            width = saved[i] if saved and i < len(saved) else (col[1] or 210)
            header.resizeSection(i, width)

    # ---------------------------------------------------- column widths
    # Every column can be dragged wider or narrower; double-click a header
    # divider (or right-click the header) to fit the column to its text.
    def _save_widths(self):
        header = self.tree.header()
        if header.count():
            self._widths[self._mode] = [header.sectionSize(i) for i in range(header.count())]

    def _content_width(self, column):
        """Width needed by the widest row text of a column (group rows ignored)."""
        fm = self.tree.fontMetrics()
        width = fm.horizontalAdvance(self.tree.headerItem().text(column)) + 24
        root = self.tree.invisibleRootItem()
        for gi in range(root.childCount()):
            group = root.child(gi)
            for ci in range(group.childCount()):
                text = group.child(ci).text(column)
                if text:
                    width = max(width, fm.horizontalAdvance(text) + 18)
        if column == 0:
            width += self.tree.indentation() + 8
        return width

    def _fit_columns(self, columns=None):
        header = self.tree.header()
        for c in columns if columns is not None else range(header.count()):
            header.resizeSection(c, self._content_width(c))

    def _reset_widths(self):
        self._widths.pop(self._mode, None)
        cols = _view_cols(self._mode, self._langs())
        for i, col in enumerate(cols):
            self.tree.header().resizeSection(i, col[1] or 210)
        self._fitted.discard(self._mode)
        self._render()

    def _header_menu(self, pos):
        header = self.tree.header()
        col = header.logicalIndexAt(pos)
        menu = QMenu(self)
        if col >= 0:
            menu.addAction(f"Fit “{self.tree.headerItem().text(col)}” to its text",
                           lambda: self._fit_columns([col]))
        menu.addAction("Fit all columns to their text", self._fit_columns)
        menu.addAction("Reset column widths", self._reset_widths)
        menu.exec_(header.mapToGlobal(pos))

    # ------------------------------------------------------------ rows
    def _rows(self, mode=None):
        """Rows of a mode (unfiltered), or None if not read."""
        mode = mode or self._mode
        if self._data is None:
            return None
        return {MODE_CHAIN: self._data.get("chain") if (self._data["pg"] is not None or
                                                         self._data["gs"] is not None or
                                                         self._data["gn"] is not None) else None,
                MODE_PG: self._data["pg"], MODE_GS: self._data["gs"],
                MODE_GN: self._data["gn"], MODE_RS: self._data.get("rasters")}[mode]

    def _group_key(self, row):
        if self._mode == MODE_CHAIN:
            return row["group"]
        if self._mode == MODE_PG:
            return row["schema"]
        if self._mode == MODE_GN:
            return row["layer"].split(":")[0] if row["layer"] else "(no layer in GeoServer)"
        return row["workspace"]

    def _haystack(self, row):
        m = self._mode
        if m == MODE_CHAIN:
            hay = [row["code"], row["name"], row["schema"] or ""]
            if row["gs"]:
                hay += [row["gs"]["workspace"], row["gs"]["title"] or "",
                        _style(row["gs"]), _services(row["gs"])] + list(row["gs"].get("styles") or [])
            if row["record"]:
                hay += [row["record"]["title"], row["record"]["uuid"]]
            return hay
        if m == MODE_PG:
            return ([row["table"], row["schema"], row["comment"] or ""]
                    + [f"{p['workspace']}:{p['layer']}" for p in row["publications"]])
        if m == MODE_GS:
            return ([row["layer"], row["workspace"], row["native_name"], row["title"] or "",
                     row["pg_comment"] or "", row["datastore"], _style(row), _services(row)]
                    + list(row["titles"].values()) + list(row.get("styles") or []))
        if m == MODE_GN:
            return [row["title"], row["code"], row["uuid"], row["layer"] or "", row["standard"]]
        return [row["layer"], row["workspace"], row["title"] or "", row["source"] or ""]

    def _matches(self, row):
        wanted = self.status_combo.currentText()
        if wanted and wanted != FILTER_ALL:
            if row["status"] != wanted and wanted not in (row.get("issues") or []):
                return False
        text = self.search_edit.text().strip().lower()
        if not text:
            return True
        return any(text in str(h).lower() for h in self._haystack(row))

    def _visible_rows(self):
        return [r for r in (self._rows() or []) if self._matches(r)]

    # ---------------------------------------------------------- render
    def _render(self):
        self.tree.clear()
        rows = self._rows()
        self._render_chips(rows)

        if rows is None:
            self.footer_label.setText(self._empty_message())
            return

        groups = {}
        if self._mode == MODE_PG:
            for r in rows:
                groups.setdefault(r["schema"], [])
        elif self._mode == MODE_GS:
            for ws in self._data.get("gs_workspaces") or []:
                groups.setdefault(ws, [])
        for r in rows:
            if self._matches(r):
                groups.setdefault(self._group_key(r), []).append(r)

        cols = _view_cols(self._mode, self._langs())
        filtering = bool(self.search_edit.text().strip()) or self.status_combo.currentIndex() > 0
        bold = QFont()
        bold.setBold(True)
        shown = 0
        self.tree.setUpdatesEnabled(False)
        for name in sorted(groups):
            children = groups[name]
            if filtering and not children:
                continue
            mine = [r for r in rows if self._group_key(r) == name]
            label = f"{name}   ·   {_n(len(mine), self._mode)}"
            problems = self._group_problems(mine)
            if problems:
                label += f"   ·   {problems}"
            group = QTreeWidgetItem([label])
            group.setFont(0, bold)
            group.setData(0, Qt.UserRole, ("group", name))
            group.setToolTip(0, label)
            self.tree.addTopLevelItem(group)
            group.setFirstColumnSpanned(True)
            for r in children:
                group.addChild(self._make_item(r, cols))
                shown += 1
            group.setExpanded(filtering or name not in self._collapsed[self._mode])
        self.tree.setUpdatesEnabled(True)
        if shown and self._mode not in self._fitted:
            # first time a view is shown: make the name column as wide as its
            # longest name (within reason); the user can drag it further.
            self._fitted.add(self._mode)
            self.tree.header().resizeSection(0, max(180, min(self._content_width(0), 480)))

        total = len(rows)
        self.footer_label.setText(
            f"{shown} of {_n(total, self._mode)} shown" if filtering else _n(total, self._mode)
        )

    def _group_problems(self, mine):
        counts = {}
        for r in mine:
            if r["status"] not in (inv.ST_OK, inv.RS_OK, inv.RS_NOT_PUBLISHED, inv.ST_UNCHECKED,
                                   inv.ST_EXTERNAL, inv.ST_SQL_VIEW):
                counts[r["status"]] = counts.get(r["status"], 0) + 1
        return " · ".join(f"{n} {s[0].lower() + s[1:]}" for s, n in counts.items())

    def _make_item(self, r, cols):
        values = []
        for c in cols:
            try:
                values.append(str(c[2](r)))
            except Exception:
                values.append("")
        item = QTreeWidgetItem(values)
        item.setData(0, Qt.UserRole, ("row", r))
        tip = "\n".join(self._tooltip(r))
        for i, c in enumerate(cols):
            item.setToolTip(i, tip)
            if c[1] and c[1] <= 85 and c[0] not in ("Type", "Standard", "Languages"):
                item.setTextAlignment(i, Qt.AlignCenter)
            if c[0] == "Rows":
                item.setTextAlignment(i, Qt.AlignRight | Qt.AlignVCenter)
            text = values[i]
            if "✗" in text and c[0] != "Status":
                item.setForeground(i, QBrush(QColor(DANGER if text == "✗" else WARNING)))
        status_col = len(cols) - 1
        item.setText(status_col, f"● {r['status']}")
        item.setForeground(status_col, QBrush(QColor(STATUS_COLORS.get(r["status"], GREY))))
        return item

    def _tooltip(self, r):
        m = self._mode
        tip = []
        if m == MODE_CHAIN:
            tip.append(f"Code {r['code']}")
            if r["pg"]:
                tip.append(f"PostGIS: {r['pg']['schema']}.{r['pg']['table']}")
                if r["pg"]["comment"]:
                    tip.append("   " + r["pg"]["comment"].replace("\n", "\n   "))
            if r["gs"]:
                g = r["gs"]
                tip.append(f"GeoServer: {g['workspace']}:{g['layer']}  ({_gs_source(g)})")
                for l, t in g["titles"].items():
                    tip.append(f"   {l or 'title'}: {t}")
                tip.append(f"   Style: {g.get('default_style') or '?'}"
                           + (f" (also: {', '.join(g['styles'])})" if g.get("styles") else ""))
                tip.append("   " + _services_tip(g))
            if r["record"]:
                rec = r["record"]
                tip.append(f"GeoNetwork: {rec['uuid']} · {rec['standard']} · "
                           f"{_rec_valid(rec)} · changed {rec['change_date']}")
        elif m == MODE_PG:
            tip.append(f"{r['schema']}.{r['table']}  ({r['kind'] or 'table'}, "
                       f"{r['geom_types'] or '?'}, EPSG:{r['srid'] or '?'})")
            tip.append(r["comment"] or "(no COMMENT ON TABLE — showing the table code)")
        elif m == MODE_GS:
            tip.append(f"{r['workspace']}:{r['layer']}  ·  {_gs_source(r)}")
            for l, t in r["titles"].items():
                tip.append(f"{l or 'title'}: {t}")
            tip.append(f"Default style: {r.get('default_style') or '?'}"
                       + (f"  ·  also: {', '.join(r['styles'])}" if r.get("styles") else ""))
            tip.append(_services_tip(r) + ("" if r.get("advertised", True)
                                           else "  ·  not advertised"))
            if r["pg_comment"]:
                tip.append(f"Table comment: {r['pg_comment']}")
            if r["record"]:
                tip.append(f"Record {r['record']['uuid']} ({_rec_valid(r['record'])})")
            if r.get("translation_gaps"):
                tip.append("Missing title/abstract in: " + ", ".join(r["translation_gaps"]))
            if r["error"]:
                tip.append(f"Error: {r['error']}")
        elif m == MODE_GN:
            tip.append(f"{r['uuid']}")
            tip.append(f"{r['standard']} · languages {', '.join(r['languages']) or '?'} · "
                       f"{'public' if r['public'] else 'private'}"
                       + (" · harvested" if r["harvested"] else ""))
            if r["index_error"]:
                tip.append(f"Indexing error: {r['index_error']}")
            if r["status"] == inv.ST_ORPHAN_RECORD:
                tip.append("No GeoServer layer with this code"
                           + (" — the table is gone too." if r["table_exists"] is False else "."))
        else:
            if r["workspace"] != inv.NOT_PUBLISHED_GROUP:
                tip.append(f"{r['workspace']}:{r['layer']}")
            if r["source"]:
                tip.append(f"Original: {r['source']}")
            if r["version"]:
                tip.append(f"Catalog: v{r['version']} · {r['published'] or ''} · {r['user'] or ''}")
        issues = [i for i in (r.get("issues") or []) if i != r["status"]]
        if issues:
            tip.append("Also: " + ", ".join(issues))
        return tip

    def _empty_message(self):
        if self._task is not None:
            return "Reading…"
        if not self._has_any_connection():
            return "Connect on the Connection page, then press Refresh."
        if self._data is None:
            return "Press Refresh to read the inventory."
        if self._mode == MODE_RS:
            cfg = RasterConfig.load()
            return ("No raster source could be read. Set the original repository folder "
                    "and catalog schema on the Rasters page, connect GeoServer/Postgres "
                    "and refresh." if not (cfg.repo_dir or cfg.catalog_schema)
                    else "No rasters found (see any error below).")
        name, conn = {MODE_PG: ("Postgres", self.pg_connection),
                      MODE_GS: ("GeoServer", self.gs_connection),
                      MODE_GN: ("GeoNetwork", self.gn_connection),
                      MODE_CHAIN: ("Nothing", True)}[self._mode]
        if conn is None:
            return f"{name} was not read — connect to {name} and refresh."
        return f"{name} could not be read (see the error below)."

    # ----------------------------------------------------------- chips
    def _render_chips(self, rows):
        while self._chips_row.count():
            item = self._chips_row.takeAt(0)
            w = item.widget()
            if w is not None:
                w.hide()
                w.setParent(None)
                w.deleteLater()
        if not rows:
            return
        self._chips_row.addWidget(self._chip(f"{len(rows)}  total", FILTER_ALL, BRAND))
        for s in STATUSES[self._mode]:
            n = sum(1 for r in rows if r["status"] == s or s in (r.get("issues") or []))
            if n:
                self._chips_row.addWidget(self._chip(f"{n}  {s}", s, STATUS_COLORS.get(s, GREY)))

    def _chip(self, text, filter_value, color):
        btn = QPushButton(text)
        btn.setCursor(Qt.PointingHandCursor)
        btn.setCheckable(True)
        btn.setChecked(self.status_combo.currentText() == filter_value)
        c = QColor(color)
        rgb = f"{c.red()},{c.green()},{c.blue()}"
        btn.setStyleSheet(
            "QPushButton {"
            f" background-color: rgba({rgb},0.12); color: {color};"
            f" border: 1px solid rgba({rgb},0.30);"
            " border-radius: 12px; padding: 3px 11px; font-weight: 600; font-size: 9pt; }"
            f"QPushButton:hover {{ background-color: rgba({rgb},0.22); }}"
            f"QPushButton:checked {{ background-color: {color}; color: white; border-color: {color}; }}"
        )
        btn.clicked.connect(lambda _=False, v=filter_value: self._set_filter(v))
        return btn

    def _set_filter(self, value):
        if self.status_combo.currentText() == value:
            value = FILTER_ALL   # clicking the active chip clears the filter
        idx = self.status_combo.findText(value)
        if idx >= 0:
            self.status_combo.setCurrentIndex(idx)

    # -------------------------------------------------- tree helpers
    def _remember_group(self, item, expanded):
        data = item.data(0, Qt.UserRole)
        if not data or data[0] != "group":
            return
        if self.search_edit.text().strip() or self.status_combo.currentIndex() > 0:
            return   # don't persist the auto-expansion used while filtering
        if expanded:
            self._collapsed[self._mode].discard(data[1])
        else:
            self._collapsed[self._mode].add(data[1])

    # ------------------------------------------------------------- copy
    def _selected_matrix(self):
        """Selected cells as rows of text (tree order), plus their columns."""
        indexes = self.tree.selectionModel().selectedIndexes()
        if not indexes:
            return [], []
        cols = sorted({i.column() for i in indexes})
        by_item = {}
        for idx in indexes:
            item = self.tree.itemFromIndex(idx)
            by_item.setdefault(id(item), (item, {}))[1][idx.column()] = item.text(idx.column())
        order = []
        it = self.tree.invisibleRootItem()
        for gi in range(it.childCount()):
            g = it.child(gi)
            order.append(g)
            order += [g.child(ci) for ci in range(g.childCount())]
        rows = []
        for item in order:
            got = by_item.get(id(item))
            if got:
                cells = got[1]
                if item.childCount() or (item.data(0, Qt.UserRole) or ("",))[0] == "group":
                    rows.append([item.text(0)])
                else:
                    rows.append([cells.get(c, "").lstrip("● ") for c in cols])
        return rows, cols

    def _copy_selection(self, with_header=False):
        rows, cols = self._selected_matrix()
        if not rows:
            return
        lines = []
        if with_header:
            lines.append("\t".join(self.tree.headerItem().text(c) for c in cols))
        lines += ["\t".join(r) for r in rows]
        QApplication.clipboard().setText("\n".join(lines))

    def _copy_rows(self, items, export=False):
        """Whole rows (all view columns, or all export columns) with header."""
        langs = self._langs()
        rows = [it.data(0, Qt.UserRole)[1] for it in items
                if (it.data(0, Qt.UserRole) or ("",))[0] == "row"]
        if not rows:
            return
        if export:
            cols = _export_cols(self._mode, langs)
            lines = ["\t".join(c[0] for c in cols)]
            lines += ["\t".join(str(c[1](r)) for c in cols) for r in rows]
        else:
            cols = _view_cols(self._mode, langs)
            lines = ["\t".join(c[0] for c in cols)]
            lines += ["\t".join(str(c[2](r)) for c in cols) for r in rows]
        QApplication.clipboard().setText("\n".join(lines))

    def _context_menu(self, pos):
        item = self.tree.itemAt(pos)
        menu = QMenu(self)
        if item is not None:
            col = self.tree.columnAt(pos.x())
            text = item.text(col).lstrip("● ")
            data = item.data(0, Qt.UserRole)
            if text:
                short = text if len(text) <= 40 else text[:39] + "…"
                menu.addAction(f"Copy “{short}”", lambda: self._copy(text))
            menu.addAction("Copy selected cells\tCtrl+C", self._copy_selection)
            menu.addAction("Copy selected cells with header",
                           lambda: self._copy_selection(with_header=True))
            selected = self.tree.selectedItems() or [item]
            menu.addAction("Copy selected rows (all columns)",
                           lambda: self._copy_rows(selected, export=True))
            if data and data[0] == "row":
                self._row_actions(menu, data[1])
            targets = self._style_targets(selected)
            if targets:
                ws, names = targets
                menu.addSeparator()
                menu.addAction(f"Assign a style to {len(names)} layer(s) of {ws}…",
                               lambda: self.assign_styles_requested.emit(ws, names))
            menu.addSeparator()
        menu.addAction("Expand all", self.tree.expandAll)
        menu.addAction("Collapse all", self.tree.collapseAll)
        menu.exec_(self.tree.viewport().mapToGlobal(pos))

    def _style_targets(self, items):
        """(workspace, [layers]) of the selected GeoServer layers (first workspace)."""
        if self._mode not in (MODE_CHAIN, MODE_GS):
            return None
        out = {}
        for it in items:
            data = it.data(0, Qt.UserRole)
            if not data or data[0] != "row":
                continue
            g = data[1]["gs"] if self._mode == MODE_CHAIN else data[1]
            if g:
                out.setdefault(g["workspace"], []).append(g["layer"])
        if not out:
            return None
        ws = sorted(out)[0]
        return ws, sorted(set(out[ws]))

    def _row_actions(self, menu, r):
        m = self._mode
        rec = None
        extra = []
        if m == MODE_CHAIN:
            extra.append(("Copy code", r["code"]))
            if r["pg"]:
                extra.append(("Copy schema.table", f"{r['pg']['schema']}.{r['pg']['table']}"))
            if r["gs"]:
                extra.append(("Copy workspace:layer", f"{r['gs']['workspace']}:{r['gs']['layer']}"))
            rec = r["record"]
        elif m == MODE_PG:
            extra.append(("Copy table code", r["table"]))
            extra.append(("Copy schema.table", f"{r['schema']}.{r['table']}"))
            if r["comment"]:
                extra.append(("Copy comment", r["comment"]))
            rec = r["record"] or None
        elif m == MODE_GS:
            extra.append(("Copy workspace:layer", f"{r['workspace']}:{r['layer']}"))
            if r.get("default_style"):
                extra.append(("Copy style name", r["default_style"]))
            if r["is_postgis"] and r["schema"]:
                extra.append(("Copy source schema.table", f"{r['schema']}.{r['native_name']}"))
            rec = r["record"] or None
        elif m == MODE_GN:
            rec = r
            if r["code"]:
                extra.append(("Copy code", r["code"]))
        else:
            if r["workspace"] != inv.NOT_PUBLISHED_GROUP:
                extra.append(("Copy workspace:layer", f"{r['workspace']}:{r['layer']}"))
            if r["source"]:
                extra.append(("Copy original path", r["source"]))
        if rec:
            extra.append(("Copy record UUID", rec["uuid"]))
        if extra:
            menu.addSeparator()
            for label, value in extra:
                menu.addAction(label, lambda v=value: self._copy(v))
        if rec and self.gn_connection is not None:
            url = self.gn_connection.record_page_url(rec["uuid"])
            menu.addAction("Open record in GeoNetwork",
                           lambda: QDesktopServices.openUrl(QUrl(url)))

    @staticmethod
    def _copy(text):
        QApplication.clipboard().setText(str(text))

    # ------------------------------------------------------------ export
    def _export_csv(self):
        rows = self._visible_rows()
        if not rows:
            QMessageBox.information(self, "Export", "Nothing to export — refresh first or relax the filters.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export inventory",
                                              f"inventory_{self._mode}.csv", "CSV (*.csv)")
        if not path:
            return
        cols = _export_cols(self._mode, self._langs())
        try:
            with open(path, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow([c[0] for c in cols])
                for r in rows:
                    w.writerow([c[1](r) for c in cols])
        except OSError as e:
            QMessageBox.critical(self, "Export", f"Could not write the file:\n{e}")
            return
        self.iface.messageBar().pushSuccess("SDI Publisher", f"Inventory exported ({len(rows)} rows).")

    def _export_xlsx(self):
        if self._data is None:
            QMessageBox.information(self, "Export", "Nothing to export — refresh first.")
            return
        path, _ = QFileDialog.getSaveFileName(self, "Export inventory", "inventory.xlsx",
                                              "Excel workbook (*.xlsx)")
        if not path:
            return
        if not path.lower().endswith(".xlsx"):
            path += ".xlsx"
        langs = self._langs()
        sheets = []
        for mode in MODES:
            rows = self._rows(mode)
            if rows:
                cols = _export_cols(mode, langs)
                sheets.append((MODE_LABELS[mode], [c[0] for c in cols],
                               [[c[1](r) for c in cols] for r in rows]))
        if not sheets:
            QMessageBox.information(self, "Export", "Nothing to export.")
            return
        try:
            write_xlsx(path, sheets)
        except Exception as e:
            QMessageBox.critical(self, "Export", f"Could not write the workbook:\n{e}")
            return
        self.iface.messageBar().pushSuccess(
            "SDI Publisher", f"Inventory exported to Excel ({len(sheets)} sheets).")



def write_xlsx(path, sheets):
    """sheets = [(name, header, rows)] → .xlsx through GDAL's XLSX driver."""
    import os
    from osgeo import ogr
    drv = ogr.GetDriverByName("XLSX")
    if drv is None:
        raise RuntimeError("GDAL has no XLSX driver in this QGIS installation.")
    if os.path.exists(path):
        drv.DeleteDataSource(path)
    ds = drv.CreateDataSource(path)
    if ds is None:
        raise RuntimeError("could not create the file (is it open in Excel?)")
    try:
        for name, header, rows in sheets:
            lyr = ds.CreateLayer(name[:31], geom_type=ogr.wkbNone)
            types = []
            for i, h in enumerate(header):
                vals = [r[i] for r in rows if r[i] not in ("", None)]
                is_int = bool(vals) and all(isinstance(v, int) and not isinstance(v, bool)
                                            for v in vals)
                ftype = ogr.OFTInteger64 if is_int else ogr.OFTString
                types.append(ftype)
                lyr.CreateField(ogr.FieldDefn(str(h)[:63], ftype))
            defn = lyr.GetLayerDefn()
            for r in rows:
                f = ogr.Feature(defn)
                for i, v in enumerate(r):
                    if v in ("", None):
                        continue
                    f.SetField(i, int(v) if types[i] == ogr.OFTInteger64 else str(v))
                lyr.CreateFeature(f)
                f = None
    finally:
        ds = None
