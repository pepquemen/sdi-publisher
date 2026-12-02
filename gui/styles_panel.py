"""
Styles page — everything about GeoServer styles, in three views:

  * Publish    — styles of the QGIS project's layers and/or .sld files go to
                 a GeoServer workspace (or global styles) under the name you
                 give them, and can be set on the matching layers.
  * To QGIS    — a GeoServer style is loaded into layers of the QGIS project
                 (the current QGIS style is kept in the layer's style manager).
  * Assign     — styles of one workspace are set on published layers of the
                 same or another workspace, one style to many or by name.

All network work runs in QgsTasks. Every result is written to the log at the
bottom (and to View → Panels → Log Messages → "SDI Publisher") with
GeoServer's or QGIS's own explanation when something fails.
"""

from concurrent.futures import ThreadPoolExecutor
from html import escape as _esc
import os

from qgis.PyQt.QtCore import Qt, QSize, QSettings, QByteArray
from qgis.PyQt.QtGui import QColor, QBrush, QPixmap
from qgis.PyQt.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QGridLayout, QLabel, QPushButton,
    QComboBox, QListWidget, QListWidgetItem, QLineEdit, QFrame, QCheckBox,
    QRadioButton, QButtonGroup, QStackedWidget, QTableWidget, QTableWidgetItem,
    QHeaderView, QAbstractItemView, QFileDialog, QTextEdit, QApplication,
    QProgressBar, QMessageBox
)

from ..core import style_tools as st
from .check_helpers import make_select_all_button
from .icons import themed_icon
from .styles import SUCCESS, WARNING, DANGER
from .task_helpers import run_task

GLOBAL = "(global styles)"
NO_LAYER = "— don't assign —"
_SETTINGS = "SDIPublisher/styles"
GREY = "#8a8f98"


def project_layers():
    """Vector and raster layers of the current QGIS project."""
    try:
        from qgis.core import QgsProject, QgsMapLayer
    except ImportError:
        return []
    layers = QgsProject.instance().mapLayers().values()
    return sorted((l for l in layers
                   if l.type() in (QgsMapLayer.VectorLayer, QgsMapLayer.RasterLayer)),
                  key=lambda l: l.name().lower())


def _ws_value(text):
    """Combo text -> workspace (None = global styles)."""
    return None if text in ("", GLOBAL) else text


def _card(title=None):
    card = QFrame()
    card.setObjectName("card")
    card.setFrameShape(QFrame.StyledPanel)
    lay = QVBoxLayout(card)
    lay.setContentsMargins(12, 12, 12, 12)
    lay.setSpacing(8)
    if title:
        lbl = QLabel(title)
        lbl.setProperty("role", "section")
        lay.addWidget(lbl)
    return card, lay


def _search(placeholder):
    e = QLineEdit()
    e.setPlaceholderText(placeholder)
    e.setClearButtonEnabled(True)
    return e


def _filter_list(widget, text):
    text = text.strip().lower()
    for i in range(widget.count()):
        it = widget.item(i)
        hay = (it.text() + " " + str(it.data(Qt.UserRole + 1) or "")).lower()
        it.setHidden(bool(text) and text not in hay)


class _Legend(QFrame):
    """Legend preview of the selected style (+ what it draws)."""

    def __init__(self):
        super().__init__()
        lay = QHBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 0)
        lay.setSpacing(10)
        self.image = QLabel()
        self.image.setFixedSize(150, 96)
        self.image.setAlignment(Qt.AlignLeft | Qt.AlignTop)
        self.image.setStyleSheet("background: palette(base); border: 1px solid "
                                 "rgba(128,128,128,0.25); border-radius: 6px; padding: 4px;")
        self.info = QLabel("Select a style to preview it.")
        self.info.setProperty("role", "subtitle")
        self.info.setWordWrap(True)
        self.info.setAlignment(Qt.AlignTop)
        lay.addWidget(self.image)
        lay.addWidget(self.info, stretch=1)

    def clear(self, text="Select a style to preview it."):
        self.image.clear()
        self.info.setText(text)

    def show_result(self, name, kinds, png, error=None):
        if png:
            pm = QPixmap()
            pm.loadFromData(QByteArray(png))
            if pm.width() > 142 or pm.height() > 88:
                pm = pm.scaled(142, 88, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            self.image.setPixmap(pm)
        else:
            self.image.clear()
            self.image.setText("no legend")
        if error:
            self.info.setText(f'<b>{_esc(name)}</b><br><span style="color:{DANGER}">'
                              f'{_esc(error)}</span>')
            return
        draws = ", ".join(sorted(kinds)) or "nothing GeoServer can draw"
        self.info.setText(f"<b>{_esc(name)}</b><br>Draws: {_esc(draws)}")


# ════════════════════════════════════════════════════════════════════════
class StylesPanel(QWidget):
    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.gs = None
        self.workspaces = []
        self._styles_cache = {}    # ws or None -> [names]
        self._layers_cache = {}    # ws -> [(layer, default style)]
        self._busy = False
        self._build_header()
        self._build_ui()
        try:
            from qgis.core import QgsProject
            QgsProject.instance().layersAdded.connect(lambda *_: self.publish.reload_layers())
            QgsProject.instance().layersRemoved.connect(lambda *_: self.publish.reload_layers())
            QgsProject.instance().layersAdded.connect(lambda *_: self.to_qgis.reload_layers())
            QgsProject.instance().layersRemoved.connect(lambda *_: self.to_qgis.reload_layers())
        except Exception:
            pass

    # ------------------------------------------------------------ header
    def _build_header(self):
        self._header = QWidget()
        row = QHBoxLayout(self._header)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        lbl = QLabel("Styles")
        lbl.setProperty("role", "section")
        row.addWidget(lbl)
        self._conn_label = QLabel("not connected")
        self._conn_label.setProperty("role", "subtitle")
        row.addWidget(self._conn_label)
        row.addStretch()

    def header_widget(self):
        return self._header

    # ---------------------------------------------------------------- UI
    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        title = QLabel("Styles")
        title.setProperty("role", "title")
        layout.addWidget(title)

        bar = QHBoxLayout()
        seg = QFrame()
        seg.setObjectName("segment")
        seg_l = QHBoxLayout(seg)
        seg_l.setContentsMargins(3, 3, 3, 3)
        seg_l.setSpacing(2)
        self._seg = QButtonGroup(self)
        views = [("Publish", "ic_upload.svg", "QGIS layers and .sld files → GeoServer"),
                 ("To QGIS", "ic_download.svg", "GeoServer style → layers of the QGIS project"),
                 ("Assign", "ic_apply.svg", "GeoServer style → GeoServer layers")]
        for i, (label, icon, tip) in enumerate(views):
            b = QPushButton("  " + label)
            b.setCheckable(True)
            b.setChecked(i == 0)
            b.setProperty("segment", "true")
            b.setIcon(themed_icon(icon))
            b.setIconSize(QSize(15, 15))
            b.setToolTip(tip)
            self._seg.addButton(b, i)
            seg_l.addWidget(b)
        bar.addWidget(seg)
        bar.addStretch()
        self.refresh_btn = QPushButton()
        self.refresh_btn.setIcon(themed_icon("ic_refresh.svg"))
        self.refresh_btn.setIconSize(QSize(16, 16))
        self.refresh_btn.setToolTip("Reload workspaces, styles and layers from GeoServer")
        bar.addWidget(self.refresh_btn)
        layout.addLayout(bar)

        self.stack = QStackedWidget()
        self.publish = PublishView(self)
        self.to_qgis = ToQgisView(self)
        self.assign = AssignView(self)
        for v in (self.publish, self.to_qgis, self.assign):
            self.stack.addWidget(v)
        layout.addWidget(self.stack, stretch=1)

        # shared log
        log_card, ll = _card()
        top = QHBoxLayout()
        lbl = QLabel("Log")
        lbl.setProperty("role", "section")
        top.addWidget(lbl)
        top.addStretch()
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(160)
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        top.addWidget(self.progress)
        copy_btn = QPushButton("Copy")
        copy_btn.setProperty("flat", "true")
        copy_btn.setToolTip("Copy the whole log (with every error message)")
        clear_btn = QPushButton("Clear")
        clear_btn.setProperty("flat", "true")
        top.addWidget(copy_btn)
        top.addWidget(clear_btn)
        ll.addLayout(top)
        self.log_view = QTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumHeight(110)
        ll.addWidget(self.log_view)
        layout.addWidget(log_card)

        self._seg.buttonClicked.connect(lambda b: self._show_view(self._seg.id(b)))
        self.refresh_btn.clicked.connect(self.refresh)
        copy_btn.clicked.connect(lambda: QApplication.clipboard().setText(self.log_view.toPlainText()))
        clear_btn.clicked.connect(self.log_view.clear)

    def _show_view(self, index):
        self.stack.setCurrentIndex(index)
        self._seg.button(index).setChecked(True)
        view = self.stack.currentWidget()
        if hasattr(view, "on_shown"):
            view.on_shown()

    # ------------------------------------------------------ connection
    def set_connection(self, conn):
        self.gs = conn
        self._conn_label.setText(conn.summary() if conn else "not connected")
        self._styles_cache, self._layers_cache = {}, {}
        self.refresh()

    def on_shown(self):
        self.publish.reload_layers()
        self.to_qgis.reload_layers()

    def refresh(self):
        if self.gs is None:
            return
        self._styles_cache, self._layers_cache = {}, {}
        gs = self.gs

        def done(ok, result, error):
            if not ok:
                self.log(f"Could not list GeoServer workspaces: {error}", "error")
                return
            self.workspaces = result
            for v in (self.publish, self.to_qgis, self.assign):
                v.set_workspaces(result)

        run_task("SDI Publisher — workspaces", lambda t: sorted(gs.list_workspaces()), done)

    # ---------------------------------------------------------- caches
    def styles_of(self, ws, callback):
        """callback(ws, names) with the styles of ws (None = global)."""
        if ws in self._styles_cache:
            callback(ws, self._styles_cache[ws])
            return
        gs = self.gs
        if gs is None:
            callback(ws, [])
            return

        def done(ok, result, error):
            if not ok:
                self.log(f"Could not list the styles of {ws or 'global styles'}: {error}", "error")
                result = []
            else:
                self._styles_cache[ws] = result
            callback(ws, result)

        run_task("SDI Publisher — styles", lambda t: gs.list_styles(ws), done)

    def layers_of(self, ws, callback):
        """callback(ws, [(layer, default style)]) for the layers of ws."""
        if not ws or self.gs is None:
            callback(ws, [])
            return
        if ws in self._layers_cache:
            callback(ws, self._layers_cache[ws])
            return
        gs = self.gs

        def work(task):
            names = gs.list_layers(ws)

            def default(name):
                try:
                    return gs.get_layer_publishing(ws, name).get("default_style") or ""
                except Exception:
                    return "?"
            with ThreadPoolExecutor(max_workers=6) as pool:
                defaults = list(pool.map(default, names))
            return sorted(zip(names, defaults))

        def done(ok, result, error):
            if not ok:
                self.log(f"Could not list the layers of {ws}: {error}", "error")
                result = []
            else:
                self._layers_cache[ws] = result
            callback(ws, result)

        run_task("SDI Publisher — layers", work, done)

    def invalidate(self, styles_ws=False, layers_ws=None):
        if styles_ws is not False:
            self._styles_cache.pop(styles_ws, None)
        if layers_ws:
            self._layers_cache.pop(layers_ws, None)

    def sample_layer(self, ws):
        """Any 'ws:layer' to give GetLegendGraphic a rendering context."""
        for w in ([ws] if ws else []) + list(self._layers_cache):
            for name, _ in self._layers_cache.get(w) or []:
                return f"{w}:{name}"
        return None

    def preview(self, legend, ws, name, req_holder):
        """Fill a _Legend with the style's legend + symbolizer kinds."""
        if not name or self.gs is None:
            legend.clear()
            return
        gs = self.gs
        req_holder[0] += 1
        req = req_holder[0]
        sample = self.sample_layer(ws)
        legend.clear("Loading preview…")

        def work(task):
            sld = gs.get_style_sld(ws, name)
            layer = sample
            if layer is None:
                for w in gs.list_workspaces():
                    names = gs.list_layers(w)
                    if names:
                        layer = f"{w}:{names[0]}"
                        break
            png = gs.legend_png(sld, layer) if layer else None
            return sld, png

        def done(ok, result, error):
            if req != req_holder[0]:
                return   # another style was selected meanwhile
            if not ok:
                legend.show_result(name, set(), None, error)
                return
            sld, png = result
            legend.show_result(name, st.sld_kinds(sld), png)

        run_task("SDI Publisher — style preview", work, done)

    # ------------------------------------------------------------- log
    def log(self, text, level="info"):
        color = {"ok": SUCCESS, "warn": WARNING, "error": DANGER}.get(level, "#64748b")
        mark = {"ok": "✓ ", "warn": "⚠ ", "error": "✗ "}.get(level, "")
        self.log_view.append(f'<span style="color:{color}">{mark}{_esc(str(text))}</span>')
        if level in ("warn", "error"):
            st.log(text, "critical" if level == "error" else "warning")

    def set_busy(self, busy):
        self._busy = busy
        self.progress.setVisible(busy)
        self.progress.setValue(0)
        for v in (self.publish, self.to_qgis, self.assign):
            v.set_busy(busy)

    def progress_cb(self, value):
        try:
            self.progress.setValue(int(value))
        except RuntimeError:
            pass

    def need_gs(self):
        if self.gs is None:
            QMessageBox.warning(self, "Styles", "Connect to GeoServer on the Connection page first.")
            return False
        return True

    # ---------------------------------------------------- from Inventory
    def open_assign(self, ws, layers):
        """Show the Assign view with these layers of ws checked."""
        self._show_view(2)
        self.assign.preselect(ws, layers)


# ════════════════════════════════════════════════════════════════════════
COL_SRC, COL_FROM, COL_STYLE, COL_LAYER, COL_RESULT = range(5)


class PublishView(QWidget):
    """QGIS layers and .sld files → styles in a GeoServer workspace."""

    def __init__(self, panel):
        super().__init__()
        self.p = panel
        self._layers_ws_follow = True
        self._layer_names = []
        self._build()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        hint = QLabel("Styles of the project's layers and .sld files go to a GeoServer "
                      "workspace under the name you give them (double-click to rename). "
                      "They can be set on the published layer of the same name.")
        hint.setProperty("role", "subtitle")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        card, cl = _card("Styles to publish")
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["Source", "From", "Style name", "Set on layer", "Result"])
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed
                                   | QAbstractItemView.SelectedClicked)
        h = self.table.horizontalHeader()
        h.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        h.setSectionResizeMode(COL_SRC, QHeaderView.Stretch)
        for c, w in ((COL_FROM, 105), (COL_STYLE, 170), (COL_LAYER, 170), (COL_RESULT, 190)):
            h.setSectionResizeMode(c, QHeaderView.Interactive)
            h.resizeSection(c, w)
        cl.addWidget(self.table, stretch=1)
        row = QHBoxLayout()
        row.addWidget(make_select_all_button(self.table, parent=self))
        row.addStretch()
        self.add_files_btn = QPushButton("  Add SLD files…")
        self.add_files_btn.setIcon(themed_icon("ic_add.svg"))
        self.add_files_btn.setIconSize(QSize(16, 16))
        self.add_folder_btn = QPushButton("Add folder…")
        self.remove_btn = QPushButton("Remove files")
        self.remove_btn.setToolTip("Remove the selected .sld rows from the list")
        self.reload_btn = QPushButton()
        self.reload_btn.setIcon(themed_icon("ic_refresh.svg"))
        self.reload_btn.setIconSize(QSize(16, 16))
        self.reload_btn.setToolTip("Reload the project's layers")
        for b in (self.add_files_btn, self.add_folder_btn, self.remove_btn, self.reload_btn):
            row.addWidget(b)
        cl.addLayout(row)
        lay.addWidget(card, stretch=1)

        opt, ol = _card()
        g = QGridLayout()
        g.setHorizontalSpacing(10)
        g.setVerticalSpacing(8)
        g.addWidget(QLabel("Publish to"), 0, 0)
        self.style_ws = QComboBox()
        self.style_ws.setMinimumWidth(180)
        self.style_ws.setToolTip("Workspace that will own the styles. Global styles can be "
                                 "used by layers of every workspace.")
        g.addWidget(self.style_ws, 0, 1)
        self.overwrite = QCheckBox("Overwrite styles that already exist")
        self.overwrite.setChecked(True)
        g.addWidget(self.overwrite, 0, 2)
        self.assign_chk = QCheckBox("Set on layers of")
        self.assign_chk.setChecked(True)
        g.addWidget(self.assign_chk, 1, 0)
        self.layer_ws = QComboBox()
        g.addWidget(self.layer_ws, 1, 1)
        rb = QHBoxLayout()
        self.as_default = QRadioButton("as default style")
        self.as_alt = QRadioButton("as alternative style")
        self.as_default.setChecked(True)
        grp = QButtonGroup(self)
        grp.addButton(self.as_default)
        grp.addButton(self.as_alt)
        rb.addWidget(self.as_default)
        rb.addWidget(self.as_alt)
        rb.addStretch()
        g.addLayout(rb, 1, 2)
        g.setColumnStretch(2, 1)
        ol.addLayout(g)
        brow = QHBoxLayout()
        self.summary = QLabel("")
        self.summary.setProperty("role", "subtitle")
        brow.addWidget(self.summary, stretch=1)
        self.publish_btn = QPushButton("  Publish styles")
        self.publish_btn.setIcon(themed_icon("ic_upload.svg", QColor("#ffffff")))
        self.publish_btn.setIconSize(QSize(16, 16))
        self.publish_btn.setProperty("primary", "true")
        brow.addWidget(self.publish_btn)
        ol.addLayout(brow)
        lay.addWidget(opt)

        self.add_files_btn.clicked.connect(self._add_files)
        self.add_folder_btn.clicked.connect(self._add_folder)
        self.remove_btn.clicked.connect(self._remove_files)
        self.reload_btn.clicked.connect(self.reload_layers)
        self.publish_btn.clicked.connect(self._publish)
        self.style_ws.currentTextChanged.connect(self._on_style_ws)
        self.layer_ws.currentTextChanged.connect(self._on_layer_ws)
        self.layer_ws.activated.connect(lambda _: setattr(self, "_layers_ws_follow", False))
        self.assign_chk.toggled.connect(self._update_assign)
        self.table.itemChanged.connect(self._on_item_changed)
        self._update_assign()

    # ----------------------------------------------------------- rows
    def _rows(self):
        for r in range(self.table.rowCount()):
            yield r, self.table.item(r, COL_SRC).data(Qt.UserRole)

    def reload_layers(self):
        """Project layers (kept checked/renamed rows survive a reload)."""
        keep = {}
        for r, src in self._rows():
            if src and src[0] == "layer":
                keep[src[1]] = (self.table.item(r, COL_SRC).checkState(),
                                self.table.item(r, COL_STYLE).text())
        files = [src[1] for _, src in self._rows() if src and src[0] == "file"]
        file_state = {}
        for r, src in self._rows():
            if src and src[0] == "file":
                file_state[src[1]] = (self.table.item(r, COL_SRC).checkState(),
                                      self.table.item(r, COL_STYLE).text())
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for layer in project_layers():
            lid = layer.id()
            state, name = keep.get(lid, (Qt.Unchecked, st.layer_code(layer)))
            kind = st.layer_kind(layer)
            self._add_row(("layer", lid), layer.name(), f"QGIS · {kind}" if kind else "QGIS",
                          name, state, tip=f"{layer.name()}\n{layer.source()[:200]}")
        for path in files:
            state, name = file_state[path]
            self._add_row(("file", path), os.path.basename(path), "SLD file", name, state, tip=path)
        self.table.blockSignals(False)
        self._fill_layer_combos()
        self._update_summary()

    def _add_row(self, src, label, origin, style, state, tip=""):
        r = self.table.rowCount()
        self.table.insertRow(r)
        it = QTableWidgetItem(label)
        it.setData(Qt.UserRole, src)
        it.setToolTip(tip)
        it.setFlags((it.flags() | Qt.ItemIsUserCheckable) & ~Qt.ItemIsEditable)
        it.setCheckState(state)
        self.table.setItem(r, COL_SRC, it)
        f = QTableWidgetItem(origin)
        f.setFlags(f.flags() & ~Qt.ItemIsEditable)
        f.setForeground(QBrush(QColor(GREY)))
        self.table.setItem(r, COL_FROM, f)
        s = QTableWidgetItem(style)
        s.setToolTip("Double-click to rename the style")
        self.table.setItem(r, COL_STYLE, s)
        res = QTableWidgetItem("")
        res.setFlags(res.flags() & ~Qt.ItemIsEditable)
        self.table.setItem(r, COL_RESULT, res)
        self.table.setCellWidget(r, COL_LAYER, QComboBox())

    def _add_paths(self, paths):
        have = {src[1] for _, src in self._rows() if src and src[0] == "file"}
        self.table.blockSignals(True)
        for p in paths:
            if p not in have:
                self._add_row(("file", p), os.path.basename(p), "SLD file",
                              st.style_name_from_file(p), Qt.Checked, tip=p)
        self.table.blockSignals(False)
        self._fill_layer_combos()
        self._update_summary()

    def _last_dir(self):
        return QSettings().value(f"{_SETTINGS}/last_dir", "") or ""

    def _add_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, "Add SLD files", self._last_dir(),
                                                "SLD styles (*.sld);;All files (*)")
        if files:
            QSettings().setValue(f"{_SETTINGS}/last_dir", os.path.dirname(files[0]))
            self._add_paths(files)

    def _add_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "Add every .sld in a folder", self._last_dir())
        if not folder:
            return
        QSettings().setValue(f"{_SETTINGS}/last_dir", folder)
        paths = [os.path.join(folder, f) for f in sorted(os.listdir(folder))
                 if f.lower().endswith(".sld")]
        if not paths:
            self.p.log(f"No .sld files in {folder}", "warn")
        self._add_paths(paths)

    def _remove_files(self):
        rows = sorted({i.row() for i in self.table.selectedIndexes()}, reverse=True)
        for r in rows:
            src = self.table.item(r, COL_SRC).data(Qt.UserRole)
            if src and src[0] == "file":
                self.table.removeRow(r)
        self._update_summary()

    def _on_item_changed(self, item):
        if item.column() == COL_STYLE:
            clean = st.clean_style_name(item.text())
            if clean != item.text():
                self.table.blockSignals(True)
                item.setText(clean)
                self.table.blockSignals(False)
            self._match_row(item.row(), only_if_unset=True)
        if item.column() == COL_SRC:
            self._update_summary()

    def _update_summary(self):
        n = sum(1 for r, _ in self._rows()
                if self.table.item(r, COL_SRC).checkState() == Qt.Checked)
        self.summary.setText(f"{n} style(s) checked")

    # ----------------------------------------------------- workspaces
    def set_workspaces(self, wss):
        for combo, with_global in ((self.style_ws, True), (self.layer_ws, False)):
            cur = combo.currentText()
            combo.blockSignals(True)
            combo.clear()
            if with_global:
                combo.addItem(GLOBAL)
            combo.addItems(wss)
            last = QSettings().value(f"{_SETTINGS}/publish_ws", "") if with_global else ""
            idx = combo.findText(cur) if cur else combo.findText(last)
            if idx < 0 and with_global and wss:
                idx = 1
            combo.setCurrentIndex(max(0, idx))
            combo.blockSignals(False)
        self._on_style_ws(self.style_ws.currentText())

    def _on_style_ws(self, text):
        QSettings().setValue(f"{_SETTINGS}/publish_ws", text)
        if self._layers_ws_follow and text != GLOBAL and self.layer_ws.findText(text) >= 0:
            self.layer_ws.setCurrentIndex(self.layer_ws.findText(text))
        else:
            self._on_layer_ws(self.layer_ws.currentText())

    def _on_layer_ws(self, ws):
        if not self.assign_chk.isChecked():
            return
        self.p.layers_of(ws, self._on_layers)

    def _on_layers(self, ws, layers):
        if ws != self.layer_ws.currentText():
            return
        self._layer_names = [n for n, _ in layers]
        self._fill_layer_combos(reset=True)

    def _update_assign(self, *_):
        on = self.assign_chk.isChecked()
        for w in (self.layer_ws, self.as_default, self.as_alt):
            w.setEnabled(on)
        self.table.setColumnHidden(COL_LAYER, not on)
        if on:
            self._on_layer_ws(self.layer_ws.currentText())

    def _fill_layer_combos(self, reset=False):
        for r in range(self.table.rowCount()):
            combo = self.table.cellWidget(r, COL_LAYER)
            if combo is None:
                continue
            keep = None if reset else combo.currentText()
            combo.blockSignals(True)
            combo.clear()
            combo.addItem(NO_LAYER)
            combo.addItems(self._layer_names)
            combo.blockSignals(False)
            if keep and keep != NO_LAYER and combo.findText(keep) >= 0:
                combo.setCurrentIndex(combo.findText(keep))
            else:
                self._match_row(r)

    def _match_row(self, r, only_if_unset=False):
        combo = self.table.cellWidget(r, COL_LAYER)
        if combo is None:
            return
        if only_if_unset and combo.currentText() != NO_LAYER:
            return
        idx = combo.findText(self.table.item(r, COL_STYLE).text())
        combo.setCurrentIndex(max(0, idx))

    def on_shown(self):
        if self.table.rowCount() == 0:
            self.reload_layers()

    def set_busy(self, busy):
        for w in (self.publish_btn, self.add_files_btn, self.add_folder_btn, self.reload_btn):
            w.setEnabled(not busy)

    def _set_result(self, r, ok, text, detail=""):
        it = self.table.item(r, COL_RESULT)
        it.setText(("✓ " if ok else "✗ ") + text)
        it.setForeground(QBrush(QColor(SUCCESS if ok is True else
                                       WARNING if ok == "warn" else DANGER)))
        it.setToolTip(detail or text)

    # -------------------------------------------------------- publish
    def _publish(self):
        if not self.p.need_gs():
            return
        style_ws = _ws_value(self.style_ws.currentText())
        layer_ws = self.layer_ws.currentText() if self.assign_chk.isChecked() else None
        as_default = self.as_default.isChecked()
        overwrite = self.overwrite.isChecked()
        layers = {l.id(): l for l in project_layers()}

        jobs = []
        names_seen = {}
        for r, src in self._rows():
            if self.table.item(r, COL_SRC).checkState() != Qt.Checked:
                continue
            name = self.table.item(r, COL_STYLE).text().strip()
            label = self.table.item(r, COL_SRC).text()
            self.table.item(r, COL_RESULT).setText("")
            if name in names_seen:
                self._set_result(r, False, "duplicate style name",
                                 f"'{name}' is also the name of row {names_seen[name] + 1}")
                self.p.log(f"{label}: style name '{name}' used twice — rename one of them", "error")
                continue
            names_seen[name] = r
            combo = self.table.cellWidget(r, COL_LAYER)
            target = combo.currentText() if (combo and layer_ws) else NO_LAYER
            job = {"row": r, "label": label, "style": name,
                   "layer": None if target == NO_LAYER else target}
            if src[0] == "layer":
                layer = layers.get(src[1])
                if layer is None:
                    self._set_result(r, False, "layer no longer in the project")
                    continue
                sld, err = st.export_layer_sld(layer)   # GUI thread
                if sld is None:
                    self._set_result(r, False, "SLD export failed", err)
                    self.p.log(f"{label}: QGIS could not export the style to SLD — {err}", "error")
                    continue
                job["sld"] = sld
            else:
                job["path"] = src[1]
            jobs.append(job)
        if not jobs:
            if not names_seen:
                self.p.log("Check at least one layer or .sld file.", "warn")
            return

        gs = self.p.gs
        target = f"{style_ws}:" if style_ws else "global:"

        def work(task):
            out = []
            for i, job in enumerate(jobs):
                if task.isCanceled():
                    break
                task.setProgress(100.0 * i / len(jobs))
                res = dict(job)
                try:
                    try:
                        sld = job.get("sld") or st.read_sld(job["path"])
                    except ValueError as e:
                        res.update(upload_ok=False, action="", error=str(e), read_error=True)
                        out.append(res)
                        continue
                    ok, action, err = gs.upload_style(style_ws, job["style"], sld,
                                                      st.content_type(sld), overwrite)
                    res.update(upload_ok=ok, action=action, error=err)
                    if ok and job["layer"]:
                        a_ok, a_msg = gs.assign_style(layer_ws, job["layer"], style_ws,
                                                      job["style"], as_default)
                        res.update(assign_ok=a_ok, assign_msg=a_msg)
                except Exception as e:
                    res.update(upload_ok=False, action="", error=str(e))
                out.append(res)
            return out

        def done(ok, out, error):
            self.p.set_busy(False)
            if not ok:
                self.p.log(f"Publishing stopped: {error}", "error")
                return
            n_ok = n_err = 0
            for res in out:
                r, label, name = res["row"], res["label"], res["style"]
                if not res["upload_ok"]:
                    n_err += 1
                    if res.get("read_error"):
                        self._set_result(r, False, "can't read the file", res["error"])
                        self.p.log(f"{label}: {res['error']}", "error")
                    else:
                        self._set_result(r, False, "upload failed", res["error"])
                        self.p.log(f"{label} → {target}{name}: GeoServer refused the style — "
                                   f"{res['error']}", "error")
                    continue
                text = res["action"]
                if res.get("layer"):
                    if res.get("assign_ok"):
                        text += f" · set on {res['layer']}"
                    else:
                        n_err += 1
                        self._set_result(r, "warn", f"{res['action']}, not set on layer",
                                         res.get("assign_msg", ""))
                        self.p.log(f"{label} → {target}{name}: {res['action']}, but could not be "
                                   f"set on {layer_ws}:{res['layer']} — {res.get('assign_msg')}",
                                   "error")
                        continue
                n_ok += 1
                self._set_result(r, True, text)
                self.p.log(f"{label} → {target}{name}: {text}", "ok")
            self.p.log(f"─── {n_ok} ok, {n_err} with errors ───", "info")
            self.p.invalidate(styles_ws=style_ws, layers_ws=layer_ws)

        self.p.set_busy(True)
        self.p.log(f"Publishing {len(jobs)} style(s) to {target.rstrip(':')}…")
        run_task("SDI Publisher — publishing styles", work, done, on_progress=self.p.progress_cb)


# ════════════════════════════════════════════════════════════════════════
class _StyleList(QWidget):
    """Workspace combo + search + style list + legend preview (shared)."""

    def __init__(self, panel, title, with_global=True):
        super().__init__()
        self.p = panel
        self._with_global = with_global
        self._req = [0]
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(6)
        lbl = QLabel(title)
        lbl.setProperty("role", "section")
        lay.addWidget(lbl)
        self.ws = QComboBox()
        lay.addWidget(self.ws)
        self.search = _search("Search style…")
        lay.addWidget(self.search)
        self.list = QListWidget()
        lay.addWidget(self.list, stretch=1)
        self.legend = _Legend()
        lay.addWidget(self.legend)
        self.ws.currentTextChanged.connect(self._load)
        self.search.textChanged.connect(lambda t: _filter_list(self.list, t))
        self.list.currentItemChanged.connect(self._on_current)

    def set_workspaces(self, wss, preferred=None):
        cur = self.ws.currentText() or preferred
        self.ws.blockSignals(True)
        self.ws.clear()
        if self._with_global:
            self.ws.addItem(GLOBAL)
        self.ws.addItems(wss)
        idx = self.ws.findText(cur) if cur else -1
        self.ws.setCurrentIndex(idx if idx >= 0 else (1 if self._with_global and wss else 0))
        self.ws.blockSignals(False)
        self._load(self.ws.currentText())

    def workspace(self):
        return _ws_value(self.ws.currentText())

    def _load(self, text):
        self.list.clear()
        self.legend.clear()
        if text:
            self.p.styles_of(_ws_value(text), self._fill)

    def reload(self):
        self.p.invalidate(styles_ws=self.workspace())
        self._load(self.ws.currentText())

    def _fill(self, ws, names):
        if ws != self.workspace():
            return
        self.list.clear()
        for n in names:
            self.list.addItem(QListWidgetItem(n))
        _filter_list(self.list, self.search.text())

    def _on_current(self, item, _prev):
        self.p.preview(self.legend, self.workspace(), item.text() if item else None, self._req)

    def current(self):
        it = self.list.currentItem()
        return it.text() if it else None

    def names(self):
        return {self.list.item(i).text() for i in range(self.list.count())}


class ToQgisView(QWidget):
    """A GeoServer style → layers of the QGIS project."""

    def __init__(self, panel):
        super().__init__()
        self.p = panel
        self._build()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        hint = QLabel("Load a GeoServer style into layers of your QGIS project, so you work "
                      "with the same symbology that is published. The current QGIS style is "
                      "kept in the layer's style manager.")
        hint.setProperty("role", "subtitle")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        body = QHBoxLayout()
        body.setSpacing(10)
        left, ll = _card()
        self.styles = _StyleList(self.p, "GeoServer styles")
        ll.addWidget(self.styles)
        body.addWidget(left, stretch=1)
        right, rl = _card("Project layers")
        self.search = _search("Search layer…")
        rl.addWidget(self.search)
        self.layers = QListWidget()
        rl.addWidget(self.layers, stretch=1)
        row = QHBoxLayout()
        row.addWidget(make_select_all_button(self.layers, parent=self))
        row.addStretch()
        rb = QPushButton()
        rb.setIcon(themed_icon("ic_refresh.svg"))
        rb.setIconSize(QSize(16, 16))
        rb.setToolTip("Reload the project's layers")
        rb.clicked.connect(self.reload_layers)
        row.addWidget(rb)
        rl.addLayout(row)
        body.addWidget(right, stretch=1)
        lay.addLayout(body, stretch=1)

        opt, ol = _card()
        orow = QHBoxLayout()
        self.keep = QCheckBox("Keep the current QGIS style (add the GeoServer one as a new "
                              "style in the layer's style manager)")
        self.keep.setChecked(True)
        orow.addWidget(self.keep, stretch=1)
        self.match_btn = QPushButton("Match by name")
        self.match_btn.setToolTip("Each checked layer gets the style named like its table "
                                  "code (or layer name) in the selected workspace.")
        self.apply_btn = QPushButton("  Apply to checked layers")
        self.apply_btn.setIcon(themed_icon("ic_download.svg", QColor("#ffffff")))
        self.apply_btn.setIconSize(QSize(16, 16))
        self.apply_btn.setProperty("primary", "true")
        orow.addWidget(self.match_btn)
        orow.addWidget(self.apply_btn)
        ol.addLayout(orow)
        lay.addWidget(opt)

        self.search.textChanged.connect(lambda t: _filter_list(self.layers, t))
        self.apply_btn.clicked.connect(lambda: self._apply(by_name=False))
        self.match_btn.clicked.connect(lambda: self._apply(by_name=True))

    def set_workspaces(self, wss):
        self.styles.set_workspaces(wss)

    def on_shown(self):
        self.reload_layers()

    def set_busy(self, busy):
        self.apply_btn.setEnabled(not busy)
        self.match_btn.setEnabled(not busy)

    def reload_layers(self):
        checked = {self.layers.item(i).data(Qt.UserRole) for i in range(self.layers.count())
                   if self.layers.item(i).checkState() == Qt.Checked}
        self.layers.clear()
        for layer in project_layers():
            kind = st.layer_kind(layer)
            code = st.layer_code(layer)
            it = QListWidgetItem(f"{layer.name()}" + (f"   ·  {kind}" if kind else ""))
            it.setData(Qt.UserRole, layer.id())
            it.setData(Qt.UserRole + 1, code)
            it.setToolTip(f"{layer.name()}\nName in GeoServer: {code}\n"
                          f"Current style: {layer.styleManager().currentStyle()}")
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if layer.id() in checked else Qt.Unchecked)
            self.layers.addItem(it)
        _filter_list(self.layers, self.search.text())

    def _apply(self, by_name):
        if not self.p.need_gs():
            return
        project = {l.id(): l for l in project_layers()}
        targets = [project[self.layers.item(i).data(Qt.UserRole)]
                   for i in range(self.layers.count())
                   if self.layers.item(i).checkState() == Qt.Checked
                   and self.layers.item(i).data(Qt.UserRole) in project]
        if not targets:
            self.p.log("Check at least one project layer.", "warn")
            return
        ws = self.styles.workspace()
        available = self.styles.names()
        pairs = []
        if by_name:
            for l in targets:
                code = st.layer_code(l)
                if code in available:
                    pairs.append((l, code))
                else:
                    self.p.log(f"{l.name()}: no style named '{code}' in "
                               f"{ws or 'global styles'}", "warn")
        else:
            style = self.styles.current()
            if not style:
                self.p.log("Select a GeoServer style on the left.", "warn")
                return
            pairs = [(l, style) for l in targets]
        if not pairs:
            return
        gs = self.p.gs
        needed = sorted({s for _, s in pairs})

        def work(task):
            out = {}
            for i, name in enumerate(needed):
                task.setProgress(100.0 * i / len(needed))
                try:
                    out[name] = (gs.get_style_sld(ws, name), None)
                except Exception as e:
                    out[name] = (None, str(e))
            return out

        keep = self.keep.isChecked()

        def done(ok, slds, error):
            self.p.set_busy(False)
            if not ok:
                self.p.log(f"Could not download the styles: {error}", "error")
                return
            n_ok = n_err = 0
            for layer, name in pairs:
                sld, err = slds.get(name, (None, "not downloaded"))
                label = f"{layer.name()} ← {ws or 'global'}:{name}"
                if sld is None:
                    n_err += 1
                    self.p.log(f"{label}: could not download the style — {err}", "error")
                    continue
                compat = st.compatibility(sld, st.layer_kind(layer))
                if compat and compat[0] == "error":
                    n_err += 1
                    self.p.log(f"{label}: not applied — {compat[1]}", "error")
                    continue
                ok2, msg = st.apply_sld_to_layer(layer, sld, keep_current=keep,
                                                 style_label=f"GeoServer: {name}")
                if not ok2:
                    n_err += 1
                    self.p.log(f"{label}: QGIS could not read the SLD — {msg or 'no details'}",
                               "error")
                    continue
                n_ok += 1
                if compat:
                    self.p.log(f"{label}: applied, but {compat[1]}", "warn")
                else:
                    self.p.log(f"{label}: applied" + (f" ({msg})" if msg else ""), "ok")
            self.p.log(f"─── {n_ok} applied, {n_err} errors ───", "info")
            self.reload_layers()
            try:
                for layer, _ in pairs:
                    self.p.iface.layerTreeView().refreshLayerSymbology(layer.id())
            except Exception:
                pass

        self.p.set_busy(True)
        run_task("SDI Publisher — downloading styles", work, done, on_progress=self.p.progress_cb)


# ════════════════════════════════════════════════════════════════════════
class AssignView(QWidget):
    """Styles of one workspace → published layers of the same or another."""

    def __init__(self, panel):
        super().__init__()
        self.p = panel
        self._preselect = None
        self._build()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 0, 0, 0)
        lay.setSpacing(10)
        hint = QLabel("Pick a style on the left and check the layers on the right, or let "
                      "each checked layer take the style with its own name.")
        hint.setProperty("role", "subtitle")
        hint.setWordWrap(True)
        lay.addWidget(hint)
        body = QHBoxLayout()
        body.setSpacing(10)
        left, ll = _card()
        self.styles = _StyleList(self.p, "Styles")
        ll.addWidget(self.styles)
        body.addWidget(left, stretch=1)
        right, rl = _card("Published layers")
        self.layer_ws = QComboBox()
        rl.addWidget(self.layer_ws)
        self.search = _search("Search layer or current style…")
        rl.addWidget(self.search)
        self.layers = QListWidget()
        rl.addWidget(self.layers, stretch=1)
        row = QHBoxLayout()
        row.addWidget(make_select_all_button(self.layers, parent=self))
        self.generic_btn = QPushButton("Check generic styles")
        self.generic_btn.setProperty("flat", "true")
        self.generic_btn.setToolTip("Check the layers still on a built-in GeoServer style "
                                    "(polygon, line, point, raster, generic)")
        row.addWidget(self.generic_btn)
        row.addStretch()
        rl.addLayout(row)
        body.addWidget(right, stretch=1)
        lay.addLayout(body, stretch=1)

        opt, ol = _card()
        g = QHBoxLayout()
        self.as_default = QRadioButton("as default style")
        self.as_alt = QRadioButton("as alternative style")
        self.as_default.setChecked(True)
        grp = QButtonGroup(self)
        grp.addButton(self.as_default)
        grp.addButton(self.as_alt)
        g.addWidget(self.as_default)
        g.addWidget(self.as_alt)
        g.addSpacing(16)
        self.copy_chk = QCheckBox("Copy the style into the layer's workspace when they differ")
        self.copy_chk.setChecked(True)
        self.copy_chk.setToolTip(
            "A layer should use styles of its own workspace or global styles. With this "
            "option a style from another workspace is first copied (same name) into the "
            "layer's workspace. An existing different style with that name is never "
            "overwritten.")
        g.addWidget(self.copy_chk)
        g.addStretch()
        ol.addLayout(g)
        self.note = QLabel("")
        self.note.setWordWrap(True)
        ol.addWidget(self.note)
        b = QHBoxLayout()
        b.addStretch()
        self.match_btn = QPushButton("Match by name")
        self.match_btn.setToolTip("Each checked layer gets the style with its own name from "
                                  "the selected style workspace.")
        self.apply_btn = QPushButton("  Apply selected style")
        self.apply_btn.setIcon(themed_icon("ic_apply.svg", QColor("#ffffff")))
        self.apply_btn.setIconSize(QSize(16, 16))
        self.apply_btn.setProperty("primary", "true")
        b.addWidget(self.match_btn)
        b.addWidget(self.apply_btn)
        ol.addLayout(b)
        lay.addWidget(opt)

        self.layer_ws.currentTextChanged.connect(self._load_layers)
        self.search.textChanged.connect(lambda t: _filter_list(self.layers, t))
        self.styles.ws.currentTextChanged.connect(self._update_note)
        self.styles.list.currentItemChanged.connect(self._update_note)
        self.layers.itemChanged.connect(self._update_note)
        self.generic_btn.clicked.connect(self._check_generic)
        self.copy_chk.toggled.connect(self._update_note)
        self.apply_btn.clicked.connect(lambda: self._apply(by_name=False))
        self.match_btn.clicked.connect(lambda: self._apply(by_name=True))

    def set_workspaces(self, wss):
        self.styles.set_workspaces(wss)
        cur = self.layer_ws.currentText()
        self.layer_ws.blockSignals(True)
        self.layer_ws.clear()
        self.layer_ws.addItems(wss)
        self.layer_ws.setCurrentIndex(max(0, self.layer_ws.findText(cur)))
        self.layer_ws.blockSignals(False)
        self._load_layers(self.layer_ws.currentText())

    def set_busy(self, busy):
        self.apply_btn.setEnabled(not busy)
        self.match_btn.setEnabled(not busy)

    def preselect(self, ws, layers):
        self._preselect = (ws, set(layers))
        if self.layer_ws.currentText() == ws:
            self._load_layers(ws)
        else:
            idx = self.layer_ws.findText(ws)
            if idx >= 0:
                self.layer_ws.setCurrentIndex(idx)

    def _load_layers(self, ws):
        self.layers.clear()
        if ws:
            self.p.layers_of(ws, self._fill_layers)

    def _fill_layers(self, ws, layers):
        if ws != self.layer_ws.currentText():
            return
        pre = self._preselect[1] if self._preselect and self._preselect[0] == ws else set()
        self._preselect = None
        self.layers.blockSignals(True)
        self.layers.clear()
        for name, default in layers:
            it = QListWidgetItem(f"{name}    ·  {default}" if default else name)
            it.setData(Qt.UserRole, name)
            it.setData(Qt.UserRole + 1, default)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if name in pre else Qt.Unchecked)
            short = (default or "").split(":")[-1].lower()
            if short in {"generic", "point", "line", "polygon", "raster"}:
                it.setForeground(QBrush(QColor(WARNING)))
                it.setToolTip(f"{ws}:{name}\nDefault style: {default} (built-in GeoServer style)")
            else:
                it.setToolTip(f"{ws}:{name}\nDefault style: {default or '?'}")
            self.layers.addItem(it)
        self.layers.blockSignals(False)
        _filter_list(self.layers, self.search.text())
        self._update_note()
        if pre:
            self.p.log(f"{len(pre)} layer(s) of {ws} checked from the Inventory — pick a "
                       "style and apply it.", "info")

    def _check_generic(self):
        for i in range(self.layers.count()):
            it = self.layers.item(i)
            short = (it.data(Qt.UserRole + 1) or "").split(":")[-1].lower()
            if short in {"generic", "point", "line", "polygon", "raster"} and not it.isHidden():
                it.setCheckState(Qt.Checked)

    def _checked(self):
        return [self.layers.item(i).data(Qt.UserRole) for i in range(self.layers.count())
                if self.layers.item(i).checkState() == Qt.Checked]

    def _update_note(self, *_):
        sws = self.styles.workspace()
        lws = self.layer_ws.currentText()
        n = len(self._checked())
        parts = [f"{n} layer(s) checked"]
        if sws and lws and sws != lws:
            if self.copy_chk.isChecked():
                parts.append(f"styles of {sws} will be copied into {lws} first")
            else:
                parts.append(f'<span style="color:{WARNING}">styles of {_esc(sws)} on layers '
                             f'of {_esc(lws)}: GeoServer may refuse it or the style may '
                             "break if that workspace changes</span>")
        self.note.setText(" · ".join(parts))

    def _apply(self, by_name):
        if not self.p.need_gs():
            return
        layers = self._checked()
        if not layers:
            self.p.log("Check at least one layer on the right.", "warn")
            return
        sws, lws = self.styles.workspace(), self.layer_ws.currentText()
        available = self.styles.names()
        if by_name:
            pairs = [(l, l) for l in layers if l in available]
            for l in layers:
                if l not in available:
                    self.p.log(f"{lws}:{l}: no style named '{l}' in {sws or 'global styles'}",
                               "warn")
        else:
            style = self.styles.current()
            if not style:
                self.p.log("Select a style on the left.", "warn")
                return
            pairs = [(l, style) for l in layers]
        if not pairs:
            return
        gs = self.p.gs
        as_default = self.as_default.isChecked()
        copy = self.copy_chk.isChecked() and sws is not None and sws != lws

        def work(task):
            out, copied = [], {}
            for i, (layer, style) in enumerate(pairs):
                if task.isCanceled():
                    break
                task.setProgress(100.0 * i / len(pairs))
                use_ws, note = sws, ""
                try:
                    if copy:
                        if style not in copied:
                            copied[style] = _copy_style(gs, sws, lws, style)
                        c_ok, c_msg = copied[style]
                        if not c_ok:
                            out.append((layer, style, False, c_msg))
                            continue
                        use_ws, note = lws, c_msg
                    ok, msg = gs.assign_style(lws, layer, use_ws, style, as_default)
                    out.append((layer, style, ok, (note + "; " if note and ok else "") + msg))
                except Exception as e:
                    out.append((layer, style, False, str(e)))
            return out

        def done(ok, out, error):
            self.p.set_busy(False)
            if not ok:
                self.p.log(f"Stopped: {error}", "error")
                return
            n_ok = 0
            for layer, style, good, msg in out:
                self.p.log(f"{lws}:{layer} ← {sws or 'global'}:{style}: {msg}",
                           "ok" if good else "error")
                n_ok += bool(good)
            self.p.log(f"─── {n_ok} ok, {len(out) - n_ok} errors ───", "info")
            self.p.invalidate(styles_ws=lws if copy else False, layers_ws=lws)
            self._load_layers(lws)

        self.p.set_busy(True)
        run_task("SDI Publisher — assigning styles", work, done, on_progress=self.p.progress_cb)


def _copy_style(gs, from_ws, to_ws, name):
    """Copy a style to another workspace (same name). Returns (ok, message)."""
    sld = gs.get_style_sld(from_ws, name)
    if gs.style_exists(to_ws, name):
        try:
            current = gs.get_style_sld(to_ws, name)
        except Exception:
            current = None
        if current is not None and current.strip() == sld.strip():
            return True, f"same style already in {to_ws}"
        return False, (f"{to_ws} already has a different style named '{name}' — rename one "
                       "of them, or untick the copy option")
    ok, _action, err = gs.upload_style(to_ws, name, sld, st.content_type(sld), overwrite=False)
    if not ok:
        return False, f"could not copy the style into {to_ws} — {err}"
    return True, f"copied into {to_ws}"
