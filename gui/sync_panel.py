"""
Sync page.

Keeps the derived information of already-published layers in step after the
data changes in Postgres (or a raster is replaced):

  - GeoServer (REST): recalculate the bbox and/or reset the cached attribute
    list of vector layers.
  - GeoNetwork: detect records whose automatic fields no longer match
    GeoServer (extent, service links) and update them — extent, CRS, links,
    identifier and revision date only; texts edited in GeoNetwork are kept.
"""

from html import escape as _esc

from qgis.PyQt.QtCore import Qt, QSize
from qgis.PyQt.QtGui import QColor, QBrush
from qgis.PyQt.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QTableWidget, QTableWidgetItem,
    QPushButton, QLabel, QCheckBox, QTextEdit, QFrame, QMessageBox,
    QHeaderView, QProgressBar, QLineEdit
)

from ..core import iso_metadata as iso
from ..core import metadata_builder as mb
from ..core.language_config import LanguageConfig
from ..core.metadata_profile import MetadataProfile
from .check_helpers import make_select_all_button
from .icons import themed_icon
from .styles import SUCCESS, WARNING, DANGER
from .task_helpers import run_task

COL_LAYER, COL_TYPE, COL_RECORD, COL_STATE = range(4)


class SyncPanel(QWidget):
    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.gs_connection = None
        self.gn_connection = None
        self._items = []        # [{workspace, store, layer, kind, record}]
        self._busy = False

        self._build_header()
        self._build_ui()

    # ------------------------------------------------------------- header
    def _build_header(self):
        self._header = QWidget()
        row = QHBoxLayout(self._header)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        lbl = QLabel("Synchronization")
        lbl.setProperty("role", "section")
        row.addWidget(lbl)
        sub = QLabel("GeoServer bbox / attributes · GeoNetwork extent / links")
        sub.setProperty("role", "subtitle")
        row.addWidget(sub)
        row.addStretch()

    def header_widget(self):
        return self._header

    def _section(self, text):
        lbl = QLabel(text)
        lbl.setProperty("role", "section")
        return lbl

    def _card(self):
        c = QFrame()
        c.setObjectName("card")
        c.setFrameShape(QFrame.StyledPanel)
        return c

    # ------------------------------------------------------------------ UI
    def _build_ui(self):
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)

        title = QLabel("Synchronization")
        title.setProperty("role", "title")
        layout.addWidget(title)
        hint = QLabel(
            "After changing data in Postgres or replacing a raster, refresh what "
            "GeoServer and GeoNetwork derived from it. Check the records first to "
            "see which ones are out of date.")
        hint.setProperty("role", "subtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        # --- Layer table ---
        table_card = self._card()
        tl = QVBoxLayout(table_card)
        tl.setContentsMargins(12, 12, 12, 12)
        tl.setSpacing(8)
        top = QHBoxLayout()
        top.addWidget(self._section("Published layers"))
        top.addStretch()
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Filter…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMaximumWidth(220)
        top.addWidget(self.search_edit)
        tl.addLayout(top)

        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["Layer", "Type", "Record", "GeoNetwork record"])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.setShowGrid(False)
        header = self.table.horizontalHeader()
        header.setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
        header.setSectionResizeMode(COL_LAYER, QHeaderView.Stretch)
        header.setSectionResizeMode(COL_TYPE, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(COL_RECORD, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(COL_STATE, QHeaderView.Interactive)
        header.resizeSection(COL_STATE, 220)
        tl.addWidget(self.table)

        row = QHBoxLayout()
        row.addWidget(make_select_all_button(self.table, parent=self))
        row.addStretch()
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(160)
        self.progress.setTextVisible(False)
        self.progress.setVisible(False)
        row.addWidget(self.progress)
        self.refresh_btn = QPushButton("  Refresh list")
        self.refresh_btn.setIcon(themed_icon("ic_refresh.svg"))
        self.refresh_btn.setIconSize(QSize(16, 16))
        row.addWidget(self.refresh_btn)
        tl.addLayout(row)
        layout.addWidget(table_card, stretch=1)

        # --- GeoServer + GeoNetwork blocks side by side ---
        blocks = QHBoxLayout()
        blocks.setSpacing(10)

        gs_card = self._card()
        gl = QVBoxLayout(gs_card)
        gl.setContentsMargins(12, 10, 12, 10)
        gl.setSpacing(6)
        gl.addWidget(self._section("GeoServer"))
        gs_row = QHBoxLayout()
        self.gs_bbox_chk = QCheckBox("Recalculate bbox")
        self.gs_bbox_chk.setChecked(True)
        self.gs_attrs_chk = QCheckBox("Reset attributes")
        self.gs_attrs_chk.setChecked(True)
        gs_row.addWidget(self.gs_bbox_chk)
        gs_row.addWidget(self.gs_attrs_chk)
        gs_row.addStretch()
        gl.addLayout(gs_row)
        self.gs_then_gn_chk = QCheckBox("Then update their GeoNetwork records")
        self.gs_then_gn_chk.setChecked(True)
        gl.addWidget(self.gs_then_gn_chk)
        self.gs_sync_btn = QPushButton("Sync GeoServer")
        self.gs_sync_btn.setProperty("primary", "true")
        gl.addWidget(self.gs_sync_btn, alignment=Qt.AlignRight)
        blocks.addWidget(gs_card, stretch=1)

        gn_card = self._card()
        nl = QVBoxLayout(gn_card)
        nl.setContentsMargins(12, 10, 12, 10)
        nl.setSpacing(6)
        nl.addWidget(self._section("GeoNetwork"))
        gn_hint = QLabel("Extent, CRS, service links, identifier and revision date. "
                         "Titles and other texts are not touched.")
        gn_hint.setProperty("role", "subtitle")
        gn_hint.setWordWrap(True)
        nl.addWidget(gn_hint)
        gn_row = QHBoxLayout()
        gn_row.addStretch()
        self.gn_check_btn = QPushButton("Check records")
        self.gn_check_btn.setToolTip("Compare each record with GeoServer (checked layers, "
                                     "or all when none is checked).")
        gn_row.addWidget(self.gn_check_btn)
        self.gn_update_btn = QPushButton("Update records")
        self.gn_update_btn.setProperty("primary", "true")
        gn_row.addWidget(self.gn_update_btn)
        nl.addLayout(gn_row)
        blocks.addWidget(gn_card, stretch=1)
        layout.addLayout(blocks)

        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(90)
        layout.addWidget(self.log)

        self.refresh_btn.clicked.connect(self._refresh_list)
        self.search_edit.textChanged.connect(self._apply_filter)
        self.gs_sync_btn.clicked.connect(self._sync_geoserver)
        self.gn_check_btn.clicked.connect(self._check_records)
        self.gn_update_btn.clicked.connect(lambda: self._update_records(self._checked()))

    # ------------------------------------------------------- connections
    def set_gs_connection(self, conn):
        self.gs_connection = conn

    def set_gn_connection(self, conn):
        self.gn_connection = conn

    def on_shown(self):
        if not self._items and self.gs_connection is not None and not self._busy:
            self._refresh_list()

    # ----------------------------------------------------------- list
    def _refresh_list(self):
        if not self.gs_connection:
            QMessageBox.warning(self, "Synchronization",
                                "Connect to GeoServer from the Connection page first.")
            return
        gs, gn = self.gs_connection, self.gn_connection
        ns = MetadataProfile.load().namespace

        def work(task):
            items = []
            for ws in sorted(gs.list_workspaces()):
                for ds in gs.list_datastores(ws):
                    for name in gs.list_featuretypes(ws, ds):
                        items.append({"workspace": ws, "store": ds, "layer": name,
                                      "kind": "vector"})
                try:
                    for cs in gs.list_coveragestores(ws):
                        for name in gs.list_coverages(ws, cs):
                            items.append({"workspace": ws, "store": cs, "layer": name,
                                          "kind": "raster"})
                except Exception:
                    pass
            records = by_layer = None
            if gn is not None:
                records, by_layer = {}, {}
                for src in gn.search_records():
                    code = mb.record_code(src, ns)
                    if code:
                        records.setdefault(code, src)
                    for alt in mb.record_layer_names(src):
                        by_layer.setdefault(alt, src)
            for it in items:
                it["record"] = None if records is None else (
                    records.get(it["layer"]) or by_layer.get(f"{it['workspace']}:{it['layer']}")
                    or False)
                it["state"] = None
            return sorted(items, key=lambda x: (x["workspace"], x["layer"]))

        self._set_busy(True)
        run_task("SDI Publisher — listing layers", work, self._on_listed)

    def _on_listed(self, ok, items, error):
        self._set_busy(False)
        if not ok:
            self.log_msg(f"Could not read layers: {error}", "error")
            return
        self._items = items
        self._render()

    def _render(self):
        checked = {(it["workspace"], it["layer"]) for it in self._checked()}
        self.table.setRowCount(0)
        for it in self._items:
            row = self.table.rowCount()
            self.table.insertRow(row)
            item = QTableWidgetItem(f"{it['workspace']}:{it['layer']}")
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if (it["workspace"], it["layer"]) in checked
                               else Qt.Unchecked)
            item.setData(Qt.UserRole, it)
            self.table.setItem(row, COL_LAYER, item)
            t = QTableWidgetItem(it["kind"])
            self.table.setItem(row, COL_TYPE, t)
            rec = it["record"]
            r = QTableWidgetItem("?" if rec is None else ("✓" if rec else "✗"))
            r.setTextAlignment(Qt.AlignCenter)
            if rec is False:
                r.setForeground(QBrush(QColor(WARNING)))
            self.table.setItem(row, COL_RECORD, r)
            self.table.setItem(row, COL_STATE, self._state_item(it))
        self._apply_filter()

    @staticmethod
    def _state_item(it):
        state = it.get("state")
        if state is None:
            text, color = ("" if it["record"] else "—"), None
        elif state == []:
            text, color = "✓ up to date", SUCCESS
        elif isinstance(state, str):
            text, color = state, DANGER
        else:
            text, color = "● " + ", ".join(state), WARNING
        item = QTableWidgetItem(text)
        item.setToolTip(text)
        if color:
            item.setForeground(QBrush(QColor(color)))
        return item

    def _apply_filter(self, *_):
        text = self.search_edit.text().strip().lower()
        for row in range(self.table.rowCount()):
            self.table.setRowHidden(row, bool(text) and text not in self.table.item(row, 0).text().lower())

    def _checked(self):
        out = []
        for row in range(self.table.rowCount()):
            item = self.table.item(row, COL_LAYER)
            if item.checkState() == Qt.Checked:
                out.append(item.data(Qt.UserRole))
        return out

    def _set_state(self, it, state):
        key = (it["workspace"], it["layer"])
        for own in self._items:
            if (own["workspace"], own["layer"]) == key:
                own["state"] = state
                it = own
        for row in range(self.table.rowCount()):
            d = self.table.item(row, COL_LAYER).data(Qt.UserRole)
            if (d["workspace"], d["layer"]) == key:
                self.table.setItem(row, COL_STATE, self._state_item(it))
                break

    # ------------------------------------------------------- GeoServer
    def _sync_geoserver(self):
        if not self.gs_connection:
            QMessageBox.warning(self, "Synchronization", "Connect to GeoServer first.")
            return
        layers = self._checked()
        if not layers:
            QMessageBox.warning(self, "Synchronization", "Check at least one layer.")
            return
        gs = self.gs_connection
        bbox, attrs = self.gs_bbox_chk.isChecked(), self.gs_attrs_chk.isChecked()

        def work(task):
            out = []
            for i, it in enumerate(layers):
                task.setProgress(100.0 * i / len(layers))
                name = f"{it['workspace']}:{it['layer']}"
                if it["kind"] != "vector":
                    out.append((name, None, "raster — nothing to recalculate in GeoServer"))
                    continue
                try:
                    ok, msg = gs.sync_layer(it["workspace"], it["store"], it["layer"],
                                            bbox=bbox, attributes=attrs)
                except Exception as e:
                    ok, msg = False, str(e)
                out.append((name, ok, msg))
            return out

        then_gn = self.gs_then_gn_chk.isChecked() and self.gn_connection is not None

        def done(ok, out, error):
            self._set_busy(False)
            if not ok:
                self.log_msg(f"GeoServer sync stopped: {error}", "error")
                return
            for name, good, msg in out:
                if good is None:
                    self.log_msg(f"{name}: {msg}", "info")
                else:
                    self.log_msg(f"{name}: " + ("synced" if good else msg), "ok" if good else "error")
            if then_gn:
                self._update_records([it for it in layers if it["record"]], confirm=False)

        self._set_busy(True)
        run_task("SDI Publisher — GeoServer sync", work, done,
                 on_progress=lambda v: self.progress.setValue(int(v)))

    # ------------------------------------------------------ GeoNetwork
    def _need_gn(self):
        if self.gn_connection is None or self.gs_connection is None:
            QMessageBox.warning(self, "Synchronization",
                                "Connect to GeoServer and GeoNetwork first.")
            return False
        return True

    def _check_records(self):
        if not self._need_gn():
            return
        layers = [it for it in (self._checked() or self._items) if it["record"]]
        if not layers:
            self.log_msg("None of these layers has a GeoNetwork record.", "warn")
            return
        gs, gn = self.gs_connection, self.gn_connection

        def work(task):
            out = []
            for i, it in enumerate(layers):
                if task.isCanceled():
                    break
                task.setProgress(100.0 * i / len(layers))
                if not mb.is_iso19139(it["record"]):
                    out.append((it, f"{mb.record_standard(it['record'])} — not checked"))
                    continue
                try:
                    info = mb.collect_auto(gs, it["workspace"], it["layer"])
                    fields = iso.read_record(gn.get_record_xml(it["record"]["uuid"]))
                    out.append((it, iso.stale_reasons(fields, info["auto"])))
                except Exception as e:
                    out.append((it, f"✗ {e}"))
            return out

        def done(ok, out, error):
            self._set_busy(False)
            if not ok:
                self.log_msg(f"Check stopped: {error}", "error")
                return
            stale = 0
            for it, state in out:
                self._set_state(it, state)
                stale += bool(state)
            self.log_msg(f"Checked {len(out)} record(s): {stale} out of date.",
                         "warn" if stale else "ok")

        self._set_busy(True)
        run_task("SDI Publisher — checking records", work, done,
                 on_progress=lambda v: self.progress.setValue(int(v)))

    def _update_records(self, layers, confirm=True):
        if not self._need_gn():
            return
        layers = [it for it in layers if it["record"]]
        if not layers:
            self.log_msg("Check layers that have a GeoNetwork record.", "warn")
            return
        if confirm and QMessageBox.question(
                self, "Synchronization",
                f"Update the automatic fields of {len(layers)} GeoNetwork record(s)?"
        ) != QMessageBox.Yes:
            return
        gs, gn = self.gs_connection, self.gn_connection
        profile = MetadataProfile.load()
        langs = mb.plugin_languages(LanguageConfig.load())

        def work(task):
            out = []
            for i, it in enumerate(layers):
                if task.isCanceled():
                    break
                task.setProgress(100.0 * i / len(layers))
                if not mb.is_iso19139(it["record"]):
                    out.append((it, False, f"skipped — {mb.record_standard(it['record'])} record "
                                           "(only ISO 19139 records are updated automatically)"))
                    continue
                try:
                    info = mb.collect_auto(gs, it["workspace"], it["layer"])
                    raw = gn.get_record_xml(it["record"]["uuid"])
                    fields = iso.read_record(raw)
                    md = mb.md_from_record(fields, info["code"], info, profile, langs)
                    ok, msg, _uuid = gn.put_record_xml(iso.patch_record(raw, md, part="auto"))
                    out.append((it, ok, msg))
                except Exception as e:
                    out.append((it, False, str(e)))
            return out

        def done(ok, out, error):
            self._set_busy(False)
            if not ok:
                self.log_msg(f"Update stopped: {error}", "error")
                return
            for it, good, msg in out:
                name = f"{it['workspace']}:{it['layer']}"
                self.log_msg(f"{name}: " + ("record updated" if good else msg),
                             "ok" if good else "error")
                if good:
                    self._set_state(it, [])
            n = sum(1 for _, g, _ in out if g)
            self.log_msg(f"─── {n} updated, {len(out) - n} errors ───", "info")

        self._set_busy(True)
        run_task("SDI Publisher — updating records", work, done,
                 on_progress=lambda v: self.progress.setValue(int(v)))

    # ------------------------------------------------------------ misc
    def _set_busy(self, busy):
        self._busy = busy
        self.progress.setVisible(busy)
        self.progress.setValue(0)
        for b in (self.refresh_btn, self.gs_sync_btn, self.gn_check_btn, self.gn_update_btn):
            b.setEnabled(not busy)

    def log_msg(self, text, level="info"):
        color = {"ok": SUCCESS, "warn": WARNING, "error": DANGER}.get(level, "#64748b")
        mark = {"ok": "✓ ", "warn": "⚠ ", "error": "✗ "}.get(level, "")
        self.log.append(f'<span style="color:{color}">{mark}{_esc(str(text))}</span>')
