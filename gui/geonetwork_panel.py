"""
GeoNetwork page — metadata records for the layers published in GeoServer.

Left:  the published GeoServer layers (vector + raster), checkable, each with
       its record status in GeoNetwork.
Right: the record of the selected layer as an editable form. Fields that can
       be read from GeoServer (titles, abstracts, keywords, extent, CRS,
       service links…) are filled automatically; the rest (lineage, INSPIRE
       theme, topic category, temporal extent…) are left to complete, and the
       missing mandatory ones are listed.
Bottom: bulk actions on the checked layers — create the missing records and
       refresh the automatic fields of existing ones.

The plugin keeps no copy of the records: it always reads the current XML
from GeoNetwork, checks changeDate before writing, and only replaces the
fields it manages, so edits made in GeoNetwork's web editor are kept.
"""

from html import escape as _esc

from qgis.PyQt.QtCore import Qt, QSize, QUrl
from qgis.PyQt.QtGui import QColor, QDesktopServices
from qgis.PyQt.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton, QComboBox,
    QListWidget, QListWidgetItem, QLineEdit, QPlainTextEdit, QFrame,
    QMessageBox, QScrollArea, QGroupBox, QGridLayout, QCheckBox, QTextEdit,
    QApplication, QProgressBar, QButtonGroup, QStackedWidget
)

from ..core import iso_metadata as iso
from ..core import metadata_builder as mb
from ..core.language_config import LanguageConfig
from ..core.metadata_profile import (MetadataProfile, TEMPLATES, INSPIRE_THEMES,
                                     TOPIC_CATEGORIES)
from .check_helpers import make_select_all_button
from .icons import themed_icon
from .metadata_profile_dialog import MetadataProfileDialog
from .styles import SUCCESS, WARNING, DANGER
from .task_helpers import run_task
from .xml_import_view import XmlImportView

ALL_WS = "All workspaces"
LANG_LABELS = {"cat": "Català", "spa": "Castellano", "eng": "English",
               "fre": "Français", "ger": "Deutsch", "ita": "Italiano"}


class GeoNetworkPanel(QWidget):
    def __init__(self, iface, parent=None):
        super().__init__(parent)
        self.iface = iface
        self.gs = None
        self.gn = None
        self.profile = MetadataProfile.load()
        self.langs = mb.plugin_languages(LanguageConfig.load())

        self._layers = []        # [(ws, layer)]
        self._records = {}       # code -> index _source
        self._code_of = {}       # (ws, layer) -> table code, when it differs
        self._dupes = set()
        self._current = None     # dict of the layer shown in the form
        self._busy = False

        self._build_header()
        self._build_ui()

    # ------------------------------------------------------------ header
    def _section(self, text):
        lbl = QLabel(text)
        lbl.setProperty("role", "section")
        return lbl

    def _build_header(self):
        self._header = QWidget()
        row = QHBoxLayout(self._header)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        row.addWidget(self._section("GeoNetwork"))
        self._conn_label = QLabel("not connected")
        self._conn_label.setProperty("role", "subtitle")
        row.addWidget(self._conn_label)
        row.addStretch()
        row.addWidget(self._section("New records"))
        self.template_combo = QComboBox()
        for key, label in TEMPLATES.items():
            self.template_combo.addItem(label, key)
        self.template_combo.setCurrentIndex(
            max(0, self.template_combo.findData(self.profile.default_template)))
        row.addWidget(self.template_combo)
        self.profile_btn = QPushButton("  Organisation profile…")
        self.profile_btn.setIcon(themed_icon("ic_settings.svg"))
        self.profile_btn.setIconSize(QSize(16, 16))
        row.addWidget(self.profile_btn)

    def header_widget(self):
        return self._header

    # ---------------------------------------------------------------- UI
    def _card(self):
        c = QFrame()
        c.setObjectName("card")
        c.setFrameShape(QFrame.StyledPanel)
        return c

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)

        title = QLabel("Metadata")
        title.setProperty("role", "title")
        outer.addWidget(title)

        # view switch: Records (form + bulk) | Import XML
        bar = QHBoxLayout()
        seg = QFrame()
        seg.setObjectName("segment")
        seg_l = QHBoxLayout(seg)
        seg_l.setContentsMargins(3, 3, 3, 3)
        seg_l.setSpacing(2)
        self._views = QButtonGroup(self)
        for i, (label, icon, tip) in enumerate([
                ("Records", "nav_geonetwork.svg", "Create and edit records from GeoServer"),
                ("Import XML", "ic_upload.svg", "Upload ISO 19139 / ISO 19115-3 files")]):
            b = QPushButton("  " + label)
            b.setCheckable(True)
            b.setChecked(i == 0)
            b.setProperty("segment", "true")
            b.setIcon(themed_icon(icon))
            b.setIconSize(QSize(15, 15))
            b.setToolTip(tip)
            self._views.addButton(b, i)
            seg_l.addWidget(b)
        bar.addWidget(seg)
        bar.addStretch()
        outer.addLayout(bar)
        self.view_stack = QStackedWidget()
        outer.addWidget(self.view_stack, stretch=1)
        records = QWidget()
        layout = QVBoxLayout(records)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.view_stack.addWidget(records)
        self.import_view = XmlImportView(self)
        self.view_stack.addWidget(self.import_view)
        self._views.buttonClicked.connect(
            lambda b: self.view_stack.setCurrentIndex(self._views.id(b)))
        hint = QLabel(
            "ISO 19139 records (INSPIRE or NEM) for the layers published in GeoServer. "
            "Automatic fields are read from GeoServer; complete the rest and save. "
            "Records are always read from GeoNetwork, so web edits are kept.")
        hint.setProperty("role", "subtitle")
        hint.setWordWrap(True)
        layout.addWidget(hint)

        body = QHBoxLayout()
        body.setSpacing(10)

        # Left: layers
        left = self._card()
        ll = QVBoxLayout(left)
        ll.setContentsMargins(12, 12, 12, 12)
        ll.setSpacing(6)
        ll.addWidget(self._section("Published layers"))
        frow = QHBoxLayout()
        self.ws_combo = QComboBox()
        self.ws_combo.addItem(ALL_WS)
        frow.addWidget(self.ws_combo, stretch=1)
        ll.addLayout(frow)
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("Search code…")
        self.search_edit.setClearButtonEnabled(True)
        ll.addWidget(self.search_edit)
        self.layers_list = QListWidget()
        self.layers_list.setMinimumWidth(230)
        ll.addWidget(self.layers_list, stretch=1)
        lrow = QHBoxLayout()
        lrow.addWidget(make_select_all_button(self.layers_list, parent=self))
        lrow.addStretch()
        self.count_label = QLabel("")
        self.count_label.setProperty("role", "subtitle")
        lrow.addWidget(self.count_label)
        self.refresh_btn = QPushButton()
        self.refresh_btn.setIcon(themed_icon("ic_refresh.svg"))
        self.refresh_btn.setIconSize(QSize(16, 16))
        self.refresh_btn.setToolTip("Reload layers and records")
        lrow.addWidget(self.refresh_btn)
        ll.addLayout(lrow)
        body.addWidget(left, stretch=2)

        # Right: form
        right = self._card()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(12, 12, 12, 12)
        rl.setSpacing(6)
        top = QHBoxLayout()
        self.record_title = QLabel("Select a layer")
        self.record_title.setProperty("role", "heading")
        self.record_title.setTextInteractionFlags(Qt.TextSelectableByMouse)
        top.addWidget(self.record_title, stretch=1)
        self.open_btn = QPushButton("Open in GeoNetwork")
        self.open_btn.setProperty("flat", "true")
        top.addWidget(self.open_btn)
        rl.addLayout(top)
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        rl.addWidget(self.status_label)
        self.pending_label = QLabel("")
        self.pending_label.setWordWrap(True)
        rl.addWidget(self.pending_label)

        self.form = QWidget()
        fl = QVBoxLayout(self.form)
        fl.setContentsMargins(0, 0, 0, 0)
        fl.setSpacing(8)
        self._lang_widgets = {}
        self._lang_box = QVBoxLayout()
        fl.addLayout(self._lang_box)

        grid = QGridLayout()
        grid.setHorizontalSpacing(8)
        grid.setVerticalSpacing(6)
        grid.addWidget(QLabel("INSPIRE theme"), 0, 0)
        self.theme_combo = QComboBox()
        self.theme_combo.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.theme_combo.setMinimumContentsLength(16)
        self.theme_combo.addItem("—", "")
        for code, _es, ca in INSPIRE_THEMES:
            self.theme_combo.addItem(f"{ca} ({code})", code)
        grid.addWidget(self.theme_combo, 0, 1, 1, 3)
        grid.addWidget(QLabel("Topic categories"), 1, 0, Qt.AlignTop)
        self.topic_list = QListWidget()
        self.topic_list.setFixedHeight(96)
        for code, label in TOPIC_CATEGORIES:
            it = QListWidgetItem(label)
            it.setData(Qt.UserRole, code)
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Unchecked)
            self.topic_list.addItem(it)
        grid.addWidget(self.topic_list, 1, 1, 1, 3)
        grid.addWidget(QLabel("Keywords"), 2, 0)
        self.keywords_edit = QLineEdit()
        self.keywords_edit.setPlaceholderText("comma separated")
        grid.addWidget(self.keywords_edit, 2, 1, 1, 3)
        grid.addWidget(QLabel("Temporal extent"), 3, 0)
        self.begin_edit = QLineEdit()
        self.begin_edit.setPlaceholderText("from YYYY-MM-DD")
        self.end_edit = QLineEdit()
        self.end_edit.setPlaceholderText("to (empty = now)")
        grid.addWidget(self.begin_edit, 3, 1)
        grid.addWidget(self.end_edit, 3, 2, 1, 2)
        grid.addWidget(QLabel("Spatial resolution"), 4, 0)
        self.res_kind = QComboBox()
        self.res_kind.addItem("—", "")
        self.res_kind.addItem("Scale 1:", "scale")
        self.res_kind.addItem("Distance (m)", "distance")
        self.res_value = QLineEdit()
        grid.addWidget(self.res_kind, 4, 1)
        grid.addWidget(self.res_value, 4, 2, 1, 2)
        grid.addWidget(QLabel("Licence URL"), 5, 0)
        self.licence_url_edit = QLineEdit()
        grid.addWidget(self.licence_url_edit, 5, 1, 1, 3)
        grid.setColumnStretch(2, 1)
        fl.addLayout(grid)
        fl.addStretch()

        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidget(self.form)
        rl.addWidget(scroll, stretch=1)

        brow = QHBoxLayout()
        self.link_chk = QCheckBox("Link the GeoServer layer to the record")
        self.link_chk.setChecked(True)
        self.link_chk.setToolTip("Adds the record URL as the layer's metadata link "
                                 "(shown in the WMS/WFS capabilities — INSPIRE).")
        brow.addWidget(self.link_chk)
        brow.addStretch()
        self.validate_btn = QPushButton("Validate")
        brow.addWidget(self.validate_btn)
        self.save_btn = QPushButton("  Save to GeoNetwork")
        self.save_btn.setIcon(themed_icon("ic_upload.svg", QColor("#ffffff")))
        self.save_btn.setIconSize(QSize(16, 16))
        self.save_btn.setProperty("primary", "true")
        brow.addWidget(self.save_btn)
        rl.addLayout(brow)
        body.addWidget(right, stretch=5)
        layout.addLayout(body, stretch=1)

        # Bottom: bulk actions + log
        bulk = self._card()
        bl = QVBoxLayout(bulk)
        bl.setContentsMargins(12, 10, 12, 10)
        bl.setSpacing(6)
        brow2 = QHBoxLayout()
        brow2.addWidget(self._section("Checked layers"))
        self.create_btn = QPushButton("Create missing records")
        self.create_btn.setToolTip("Creates a record (automatic fields only) for every "
                                   "checked layer that has none yet.")
        self.update_btn = QPushButton("Update automatic fields")
        self.update_btn.setToolTip("Extent, CRS, service links, identifier and revision "
                                   "date of the existing records. Texts are not touched.")
        self.bulk_validate_btn = QPushButton("Validate")
        brow2.addStretch()
        brow2.addWidget(self.create_btn)
        brow2.addWidget(self.update_btn)
        brow2.addWidget(self.bulk_validate_btn)
        self.progress = QProgressBar()
        self.progress.setMaximumWidth(140)
        self.progress.setVisible(False)
        brow2.addWidget(self.progress)
        bl.addLayout(brow2)
        self.log = QTextEdit()
        self.log.setReadOnly(True)
        self.log.setMaximumHeight(90)
        bl.addWidget(self.log)
        layout.addWidget(bulk)

        # signals
        self.profile_btn.clicked.connect(self._edit_profile)
        self.refresh_btn.clicked.connect(self.refresh)
        self.ws_combo.currentTextChanged.connect(lambda _: self._render_list())
        self.search_edit.textChanged.connect(lambda _: self._render_list())
        self.layers_list.currentItemChanged.connect(self._on_layer_selected)
        self.save_btn.clicked.connect(self._save)
        self.validate_btn.clicked.connect(self._validate_current)
        self.open_btn.clicked.connect(self._open_record)
        self.create_btn.clicked.connect(lambda: self._bulk("create"))
        self.update_btn.clicked.connect(lambda: self._bulk("update"))
        self.bulk_validate_btn.clicked.connect(lambda: self._bulk("validate"))

        self.theme_combo.currentIndexChanged.connect(self._update_pending)
        self.topic_list.itemChanged.connect(self._update_pending)

        self._rebuild_lang_fields(self.langs)
        self._set_form_enabled(False)

    def _rebuild_lang_fields(self, langs):
        while self._lang_box.count():
            w = self._lang_box.takeAt(0).widget()
            if w is not None:
                w.setParent(None)
        self._lang_widgets = {}
        for i, l in enumerate(langs):
            box = QGroupBox(LANG_LABELS.get(l, l) + ("  (main)" if i == 0 else ""))
            box.setObjectName("langBox")
            g = QGridLayout(box)
            g.setContentsMargins(10, 8, 10, 8)
            t = QLineEdit()
            t.setPlaceholderText("Title")
            a = QPlainTextEdit()
            a.setPlaceholderText("Abstract")
            a.setFixedHeight(56)
            li = QPlainTextEdit()
            li.setPlaceholderText("Lineage (origin and processing of the data)")
            li.setFixedHeight(44)
            u = QPlainTextEdit()
            u.setPlaceholderText("Conditions of use / licence")
            u.setFixedHeight(34)
            g.addWidget(t, 0, 0)
            g.addWidget(a, 1, 0)
            g.addWidget(li, 2, 0)
            g.addWidget(u, 3, 0)
            for w in (t, a, li, u):
                w.textChanged.connect(self._update_pending)
            self._lang_widgets[l] = {"title": t, "abstract": a, "lineage": li, "use": u}
            self._lang_box.addWidget(box)

    def _set_form_enabled(self, on):
        self.form.setEnabled(on)
        self.save_btn.setEnabled(on and not self._busy)
        self.validate_btn.setEnabled(on and bool(self._current and self._current.get("uuid_existing")))
        self.open_btn.setEnabled(bool(self._current and self._current.get("uuid_existing")))

    # ------------------------------------------------------- connections
    def set_gs_connection(self, conn):
        self.gs = conn
        self._schedule_refresh()

    def set_gn_connection(self, conn):
        self.gn = conn
        self._conn_label.setText(conn.summary() if conn else "not connected")
        self.import_view.group_combo.clear()      # reloaded for this catalogue
        if self.import_view.isVisible():
            self.import_view.load_groups()
        self._schedule_refresh()

    def _group(self):
        """Owner group for new records: the profile's, else the one chosen on Import XML."""
        from qgis.PyQt.QtCore import QSettings
        return (str(self.profile.group or "")
                or QSettings().value("SDIPublisher/xml_import/group", "") or None)

    def on_shown(self):
        if not self._layers and self.gs is not None:
            self.refresh()

    def _schedule_refresh(self):
        if self.isVisible():
            self.refresh()

    # ----------------------------------------------------------- loading
    def refresh(self):
        if self._busy:
            return
        if self.gs is None:
            self.log_msg("Connect to GeoServer on the Connection page.", "warn")
            return
        gs, gn, ns = self.gs, self.gn, self.profile.namespace

        def work(task):
            layers = []
            for ws in sorted(gs.list_workspaces()):
                for name in gs.list_layers(ws):
                    layers.append((ws, name.split(":", 1)[-1]))
            records, dupes, code_of = {}, set(), {}
            if gn is not None:
                for src in gn.search_records():
                    code = mb.record_code(src, ns)
                    if not code:
                        continue
                    if code in records:
                        dupes.add(code)
                    records[code] = src
                    for alt in mb.record_layer_names(src):
                        ws, _, name = alt.partition(":")
                        if name != code:
                            code_of[(ws, name)] = code
            return layers, records, dupes, code_of

        self._set_busy(True, "Reading GeoServer layers and GeoNetwork records…")
        run_task("SDI Publisher — reading metadata", work, self._on_refreshed)

    def _on_refreshed(self, ok, result, error):
        self._set_busy(False)
        if not ok:
            self.log_msg(f"Could not read layers/records: {error}", "error")
            return
        self._layers, self._records, self._dupes, code_of = result
        self._code_of.update(code_of)
        current_ws = self.ws_combo.currentText()
        self.ws_combo.blockSignals(True)
        self.ws_combo.clear()
        self.ws_combo.addItem(ALL_WS)
        self.ws_combo.addItems(sorted({ws for ws, _ in self._layers}))
        self.ws_combo.setCurrentIndex(max(0, self.ws_combo.findText(current_ws)))
        self.ws_combo.blockSignals(False)
        self._render_list()
        if self.gn is None:
            self.log_msg("Not connected to GeoNetwork: record status unknown.", "warn")
        if self._dupes:
            self.log_msg("Codes with more than one record: " + ", ".join(sorted(self._dupes)), "warn")

    def _rec(self, ws, layer):
        """The record of a layer (keyed by table code), or None."""
        return self._records.get(self._code_of.get((ws, layer), layer))

    def _render_list(self):
        ws_f = self.ws_combo.currentText()
        text = self.search_edit.text().strip().lower()
        checked = {self.layers_list.item(i).data(Qt.UserRole)
                   for i in range(self.layers_list.count())
                   if self.layers_list.item(i).checkState() == Qt.Checked}
        cur = self.layers_list.currentItem()
        cur_key = cur.data(Qt.UserRole) if cur else None
        self.layers_list.blockSignals(True)
        self.layers_list.clear()
        with_rec = 0
        for ws, layer in self._layers:
            if ws_f != ALL_WS and ws != ws_f:
                continue
            if text and text not in layer.lower():
                continue
            rec = self._rec(ws, layer)
            mark = "●" if rec else "○"
            it = QListWidgetItem(f"{mark}  {layer}")
            it.setData(Qt.UserRole, (ws, layer))
            it.setFlags(it.flags() | Qt.ItemIsUserCheckable)
            it.setCheckState(Qt.Checked if (ws, layer) in checked else Qt.Unchecked)
            if rec:
                with_rec += 1
                valid = mb.record_valid(rec)
                it.setForeground(QColor(DANGER if valid == "invalid" else SUCCESS))
                title = (rec.get("resourceTitleObject") or {}).get("default", "")
                it.setToolTip(f"{ws}:{layer}\n{title}\n{mb.record_standard(rec)}"
                              + (f" · {valid}" if valid else ""))
            else:
                it.setToolTip(f"{ws}:{layer}\nNo record in GeoNetwork")
            self.layers_list.addItem(it)
            if (ws, layer) == cur_key:
                self.layers_list.setCurrentItem(it)
        self.layers_list.blockSignals(False)
        self.count_label.setText(f"{with_rec}/{self.layers_list.count()} with record")

    # ------------------------------------------------------- form fill
    def _on_layer_selected(self, item, _prev):
        if item is None or self._busy:
            return
        ws, layer = item.data(Qt.UserRole)
        self._load_layer(ws, layer)

    def _load_layer(self, ws, layer):
        gs, gn = self.gs, self.gn
        records = dict(self._records)

        def work(task):
            info = mb.collect_auto(gs, ws, layer)
            rec = records.get(info["code"])
            fields, xml, change = None, None, None
            if rec is not None and not mb.is_iso19139(rec):
                return info, rec, "foreign", rec.get("changeDate")
            if rec is not None and gn is not None:
                xml = gn.get_record_xml(rec["uuid"])
                fields = iso.read_record(xml)
                fresh = gn.find_by_uuid(rec["uuid"]) or rec
                change = fresh.get("changeDate")
            return info, rec, fields, change

        self._set_busy(True, f"Loading {ws}:{layer}…")
        run_task("SDI Publisher — loading record",
                 work, lambda ok, r, e: self._on_layer_loaded(ok, r, e, ws, layer))

    def _on_layer_loaded(self, ok, result, error, ws, layer):
        self._set_busy(False)
        if not ok:
            self.log_msg(f"{ws}:{layer}: {error}", "error")
            return
        info, rec, fields, change = result
        code = info["code"]
        if code != layer:
            self._code_of[(ws, layer)] = code
            self.log_msg(f"{ws}:{layer} is published under a name other than its table "
                         f"code; the record is keyed by the table code {code}.", "warn")
        if fields == "foreign":
            # an ISO 19115-3 record (e.g. imported from XML): the form only
            # writes ISO 19139, so it is shown read-only.
            self._current = {"ws": ws, "layer": layer, "code": code, "info": info,
                             "md": mb.new_record_md(code, info, self.profile, self.langs),
                             "uuid_existing": rec.get("uuid"), "change": change,
                             "record": rec}
            self._show_status()
            self.pending_label.setText(
                f'<span style="color:{WARNING}">This record is '
                f'{_esc(mb.record_standard(rec))}: edit it in GeoNetwork, or replace it from '
                "a file on Import XML. The form and the automatic updates only handle "
                "ISO 19139.</span>")
            self._set_form_enabled(False)
            self.open_btn.setEnabled(True)
            self.validate_btn.setEnabled(True)
            return
        langs = list(self.langs)
        if fields:
            for l in fields.get("languages") or []:
                if l and l not in langs:
                    langs.append(l)
            main = fields.get("main_language")
            if main in langs:
                langs = [main] + [l for l in langs if l != main]
            md = mb.md_from_record(fields, code, info, self.profile, langs)
        else:
            md = mb.new_record_md(code, info, self.profile, langs,
                                  self.template_combo.currentData())
        self._current = {"ws": ws, "layer": layer, "code": code, "info": info, "md": md,
                         "uuid_existing": rec.get("uuid") if rec else None,
                         "change": change, "record": rec}
        self._rebuild_lang_fields(langs)
        self._fill_form(md)
        self._show_status()
        self._set_form_enabled(True)

    def _fill_form(self, md):
        for l, w in self._lang_widgets.items():
            w["title"].setText((md.get("title") or {}).get(l, ""))
            w["abstract"].setPlainText((md.get("abstract") or {}).get(l, ""))
            w["lineage"].setPlainText((md.get("lineage") or {}).get(l, ""))
            w["use"].setPlainText((md.get("use_limitation") or {}).get(l, ""))
        self.theme_combo.setCurrentIndex(max(0, self.theme_combo.findData(md.get("inspire_theme") or "")))
        topics = set(md.get("topics") or [])
        self.topic_list.blockSignals(True)
        for i in range(self.topic_list.count()):
            it = self.topic_list.item(i)
            it.setCheckState(Qt.Checked if it.data(Qt.UserRole) in topics else Qt.Unchecked)
        self.topic_list.blockSignals(False)
        self.keywords_edit.setText(", ".join(md.get("keywords") or []))
        b, e = (md.get("temporal") or ("", ""))[:2]
        self.begin_edit.setText(b or "")
        self.end_edit.setText(e or "")
        res = md.get("resolution") or {}
        if res.get("scale"):
            self.res_kind.setCurrentIndex(self.res_kind.findData("scale"))
            self.res_value.setText(str(res["scale"]))
        elif res.get("distance"):
            self.res_kind.setCurrentIndex(self.res_kind.findData("distance"))
            self.res_value.setText(str(res["distance"]))
        else:
            self.res_kind.setCurrentIndex(0)
            self.res_value.clear()
        self.licence_url_edit.setText(md.get("licence_url") or "")
        self._update_pending()

    def _form_to_md(self):
        md = dict(self._current["md"])
        for key, wkey in (("title", "title"), ("abstract", "abstract"),
                          ("lineage", "lineage"), ("use_limitation", "use")):
            vals = {}
            for l, w in self._lang_widgets.items():
                widget = w[wkey]
                text = widget.text() if isinstance(widget, QLineEdit) else widget.toPlainText()
                if text.strip():
                    vals[l] = text.strip()
            md[key] = vals
        md["languages"] = list(self._lang_widgets.keys())
        md["inspire_theme"] = self.theme_combo.currentData() or ""
        md["topics"] = [self.topic_list.item(i).data(Qt.UserRole)
                        for i in range(self.topic_list.count())
                        if self.topic_list.item(i).checkState() == Qt.Checked]
        md["keywords"] = [k.strip() for k in self.keywords_edit.text().split(",") if k.strip()]
        md["temporal"] = (self.begin_edit.text().strip(), self.end_edit.text().strip())
        kind, val = self.res_kind.currentData(), self.res_value.text().strip().replace(",", ".")
        md["resolution"] = {}
        try:
            if kind == "scale" and val:
                md["resolution"] = {"scale": int(float(val))}
            elif kind == "distance" and val:
                md["resolution"] = {"distance": float(val)}
        except ValueError:
            pass
        md["licence_url"] = self.licence_url_edit.text().strip()
        return md

    def _update_pending(self, *_):
        if not self._current:
            self.pending_label.clear()
            return
        missing = iso.missing_fields(self._form_to_md())
        langs = list(self._lang_widgets.keys())
        untranslated = [l for l in langs[1:]
                        if not self._lang_widgets[l]["title"].text().strip()]
        parts = []
        if missing:
            parts.append(f'<span style="color:{DANGER}">To complete: {_esc(", ".join(missing))}</span>')
        if untranslated:
            parts.append(f'<span style="color:{WARNING}">Title not translated: '
                         f'{_esc(", ".join(untranslated))}</span>')
        if not parts:
            parts.append(f'<span style="color:{SUCCESS}">All mandatory fields filled</span>')
        self.pending_label.setText(" · ".join(parts))

    def _show_status(self):
        c = self._current
        md = c["md"]
        auto = md["auto"]
        self.record_title.setText(f"{c['ws']}:{c['layer']}")
        if c["uuid_existing"]:
            rec = c["record"] or {}
            valid = mb.record_valid(rec)
            state = (f"Record <b>{_esc(c['uuid_existing'])}</b> · {_esc(mb.record_standard(rec))}"
                     f" · changed {_esc(str(c.get('change') or '?')[:16].replace('T', ' '))}"
                     + (f" · <b>{valid}</b>" if valid else " · not validated"))
        else:
            tpl = TEMPLATES.get(md.get("standard"), md.get("standard"))
            state = f"<b>New record</b> ({_esc(tpl)}) — not in GeoNetwork yet"
        bbox = auto.get("bbox")
        bbox_t = ", ".join(f"{v:.4f}" for v in bbox) if bbox else "—"
        linked = any(c["uuid_existing"] and c["uuid_existing"] in (l or "")
                     for l in c["info"].get("metadata_links") or [])
        self.status_label.setText(
            f"{state}<br>"
            f'<span style="color:palette(mid)">Identifier: {_esc(md["identifier"])} · '
            f'CRS: {_esc(str(auto.get("crs") or "—"))} · Extent: {bbox_t} · '
            f'{len(auto.get("online") or [])} service links · '
            f'GeoServer link to record: {"yes" if linked else "no"}</span>')

    # ------------------------------------------------------------ save
    def _save(self):
        if not self._current or self.gn is None:
            if self.gn is None:
                QMessageBox.warning(self, "GeoNetwork", "Connect to GeoNetwork first.")
            return
        rec = self._current.get("record")
        if rec and not mb.is_iso19139(rec):
            QMessageBox.information(self, "GeoNetwork",
                                    f"This record is {mb.record_standard(rec)}; the form only "
                                    "writes ISO 19139. Edit it in GeoNetwork or replace it "
                                    "from a file on Import XML.")
            return
        md = self._form_to_md()
        missing = iso.missing_fields(md)
        if missing:
            r = QMessageBox.question(
                self, "Incomplete record",
                "These mandatory fields are still empty:\n\n  · " + "\n  · ".join(missing)
                + "\n\nSave anyway? (The record will not validate until they are filled.)")
            if r != QMessageBox.Yes:
                return
        c = dict(self._current)
        gn, gs, profile = self.gn, self.gs, self.profile
        group_id = self._group()
        link = self.link_chk.isChecked()

        def work(task):
            if c["uuid_existing"]:
                latest = gn.find_by_uuid(c["uuid_existing"]) or {}
                if c.get("change") and latest.get("changeDate") and latest["changeDate"] != c["change"]:
                    return {"conflict": latest.get("changeDate")}
                xml = iso.patch_record(gn.get_record_xml(c["uuid_existing"]), md, part="all")
            else:
                xml = iso.build_record(md)
            ok, msg, uuid = gn.put_record_xml(xml, group=group_id,
                                              publish=profile.publish_to_all)
            uuid = uuid or md["uuid"]
            res = {"ok": ok, "msg": msg, "uuid": uuid}
            if ok and link and c["info"].get("href"):
                lok, lmsg = gs.set_metadata_link(c["info"]["href"], c["info"]["kind"],
                                                 gn.record_xml_url(uuid))
                res["link"] = (lok, lmsg)
            if ok:
                res["src"] = gn.find_by_uuid(uuid)
            return res

        self._set_busy(True, "Saving to GeoNetwork…")
        run_task("SDI Publisher — saving record", work, self._on_saved)

    def _on_saved(self, ok, res, error):
        self._set_busy(False)
        if not ok:
            self.log_msg(f"Save failed: {error}", "error")
            return
        if res.get("conflict"):
            r = QMessageBox.question(
                self, "Record changed in GeoNetwork",
                f"Someone changed this record in GeoNetwork ({res['conflict']}) after you "
                "opened it.\n\nReload it now? Your unsaved edits in the form will be "
                "replaced by the current version.")
            if r == QMessageBox.Yes:
                self._reload_current()
            return
        c = self._current
        if not res["ok"]:
            self.log_msg(f"{c['layer']}: GeoNetwork refused the record — {res['msg']}", "error")
            return
        self.log_msg(f"{c['layer']}: record saved ({res['uuid']})"
                     + (f" — {res['msg']}" if res.get("msg") else ""), "ok")
        if "link" in res:
            lok, lmsg = res["link"]
            self.log_msg(f"{c['layer']}: GeoServer metadata link "
                         + ("set" if lok else f"not set — {lmsg}"), "ok" if lok else "warn")
        if res.get("src"):
            self._records[c["code"]] = res["src"]
        self._render_list()
        self._reload_current()

    def _reload_current(self):
        if self._current:
            self._load_layer(self._current["ws"], self._current["layer"])

    # -------------------------------------------------------- validate
    def _validate_current(self):
        c = self._current
        if not c or not c.get("uuid_existing") or self.gn is None:
            return
        gn = self.gn
        uuid = c["uuid_existing"]

        def work(task):
            ok, summary = gn.validate(uuid)
            return ok, summary, gn.find_by_uuid(uuid)

        self._set_busy(True, "Validating…")
        run_task("SDI Publisher — validating", work, self._on_validated)

    def _on_validated(self, ok, res, error):
        self._set_busy(False)
        if not ok:
            self.log_msg(f"Validation failed to run: {error}", "error")
            return
        valid, summary, src = res
        c = self._current
        self.log_msg(f"{c['layer']}: {summary}", "ok" if valid else "warn")
        if src:
            self._records[c["code"]] = src
            c["record"] = src
        self._render_list()
        self._show_status()

    def _open_record(self):
        if self._current and self._current.get("uuid_existing") and self.gn:
            QDesktopServices.openUrl(QUrl(self.gn.record_page_url(self._current["uuid_existing"])))

    # ------------------------------------------------------------ bulk
    def _checked(self):
        return [self.layers_list.item(i).data(Qt.UserRole)
                for i in range(self.layers_list.count())
                if self.layers_list.item(i).checkState() == Qt.Checked]

    def _bulk(self, action):
        if self.gn is None or self.gs is None:
            QMessageBox.warning(self, "GeoNetwork", "Connect to GeoServer and GeoNetwork first.")
            return
        checked = self._checked()
        if action == "create":
            todo = [(ws, l, None) for ws, l in checked if not self._rec(ws, l)]
            what = "create a record for"
        else:
            todo = [(ws, l, self._rec(ws, l)) for ws, l in checked if self._rec(ws, l)]
            what = "update the automatic fields of" if action == "update" else "validate"
        if not todo:
            self.log_msg("Nothing to do for the checked layers.", "warn")
            return
        if action != "validate":
            missing_profile = self.profile.missing()
            extra = ("\n\nThe organisation profile is missing: " + ", ".join(missing_profile)
                     if missing_profile and action == "create" else "")
            r = QMessageBox.question(self, "GeoNetwork",
                                     f"{what.capitalize()} {len(todo)} layer(s)?{extra}")
            if r != QMessageBox.Yes:
                return
        gs, gn, profile = self.gs, self.gn, self.profile
        group_id = self._group()
        records = dict(self._records)
        langs = list(self.langs)
        template = self.template_combo.currentData()
        link = self.link_chk.isChecked()

        def work(task):
            out = []
            for i, (ws, layer, rec) in enumerate(todo):
                if task.isCanceled():
                    break
                task.setProgress(100.0 * i / len(todo))
                code = layer
                try:
                    if action == "validate":
                        uuid = rec["uuid"]
                        vok, summary = gn.validate(uuid)
                        out.append((ws, layer, code, vok, summary, gn.find_by_uuid(uuid)))
                        continue
                    info = mb.collect_auto(gs, ws, layer)
                    code = info["code"]
                    if action == "create":
                        if records.get(code):
                            out.append((ws, layer, code, False,
                                        f"table code {code} already has a record", records[code]))
                            continue
                        md = mb.new_record_md(code, info, profile, langs, template)
                        xml = iso.build_record(md)
                        uuid0 = md["uuid"]
                    else:
                        if not mb.is_iso19139(rec):
                            out.append((ws, layer, code, False,
                                        f"skipped — {mb.record_standard(rec)} record (only "
                                        "ISO 19139 records are updated automatically)", None))
                            continue
                        uuid0 = rec["uuid"]
                        raw = gn.get_record_xml(uuid0)
                        fields = iso.read_record(raw)
                        md = mb.md_from_record(fields, code, info, profile, langs)
                        xml = iso.patch_record(raw, md, part="auto")
                    ok, msg, uuid = gn.put_record_xml(xml, group=group_id,
                                                      publish=profile.publish_to_all)
                    uuid = uuid or uuid0
                    if ok and link and info.get("href"):
                        lok, lmsg = gs.set_metadata_link(info["href"], info["kind"],
                                                         gn.record_xml_url(uuid))
                        if not lok:
                            msg = (msg + "; " if msg else "") + f"metadata link not set: {lmsg}"
                    out.append((ws, layer, code, ok, msg or uuid,
                                gn.find_by_uuid(uuid) if ok else None))
                except Exception as e:
                    out.append((ws, layer, code, False, str(e), None))
            return out

        self._set_busy(True, f"Working on {len(todo)} layer(s)…")
        run_task("SDI Publisher — metadata", work, self._on_bulk_done,
                 on_progress=lambda v: self.progress.setValue(int(v)))

    def _on_bulk_done(self, ok, out, error):
        self._set_busy(False)
        if not ok:
            self.log_msg(f"Stopped: {error}", "error")
            return
        n_ok = 0
        for ws, layer, code, good, msg, src in out:
            self.log_msg(f"{layer}: {msg}", "ok" if good else "error")
            n_ok += bool(good)
            if code != layer:
                self._code_of[(ws, layer)] = code
            if src:
                self._records[code] = src
        self.log_msg(f"─── {n_ok} ok, {len(out) - n_ok} errors ───", "info")
        self._render_list()

    # ------------------------------------------------------------ misc
    def _edit_profile(self):
        groups = []
        if self.gn is not None:
            QApplication.setOverrideCursor(Qt.WaitCursor)
            try:
                groups = self.gn.get_groups()
            except Exception:
                groups = []
            finally:
                QApplication.restoreOverrideCursor()
        dlg = MetadataProfileDialog(self.profile, groups, self)
        if dlg.exec_():
            self.profile = dlg.result_profile()
            self.profile.save()
            self.template_combo.setCurrentIndex(
                max(0, self.template_combo.findData(self.profile.default_template)))
            self.log_msg("Organisation profile saved.", "ok")

    def _set_busy(self, busy, message=None):
        self._busy = busy
        self.progress.setVisible(busy)
        self.progress.setValue(0)
        for b in (self.refresh_btn, self.create_btn, self.update_btn,
                  self.bulk_validate_btn):
            b.setEnabled(not busy)
        self.save_btn.setEnabled(not busy and self._current is not None)
        if message:
            self.log_msg(message, "info")

    def log_msg(self, text, level="info"):
        color = {"ok": SUCCESS, "warn": WARNING, "error": DANGER}.get(level, "#64748b")
        mark = {"ok": "✓ ", "warn": "⚠ ", "error": "✗ "}.get(level, "")
        self.log.append(f'<span style="color:{color}">{mark}{_esc(str(text))}</span>')
