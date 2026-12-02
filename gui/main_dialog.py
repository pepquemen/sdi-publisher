"""
Main window of the SDI Publisher plugin.

Same visual language as the sibling plugin, style-reloader-qgis: a blue
icon sidebar on the left, a header that changes with the active page, and
a QStackedWidget with the page content on the right.

The header is itself a small QStackedWidget kept in sync with the content
stack, so each page shows its own context in the header (service status
summary, schema selector, workspace/datastore selectors, ...).

  +-----------+--------------------------------------------+
  | Connection|  [ header for the active page ]            |
  | Postgres  +--------------------------------------------+
  | GeoServer |                                            |
  | Styles    |            (active page content)           |
  | Rasters   |                                            |
  | GeoNetwork|                                            |
  | Sync      |                                            |
  | Inventory |                                            |
  +-----------+--------------------------------------------+
"""

import os

from qgis.PyQt.QtCore import Qt, QSize
from qgis.PyQt.QtGui import QColor, QIcon, QPixmap
from qgis.PyQt.QtWidgets import (
    QDialog, QWidget, QHBoxLayout, QVBoxLayout, QListWidget,
    QListWidgetItem, QStackedWidget, QLabel, QFrame
)

from .connection_panel import (
    ConnectionPanel, POSTGRES, GEOSERVER, GEONETWORK
)
from .postgres_panel import PostgresPanel
from .geoserver_panel import GeoServerPanel
from .geonetwork_panel import GeoNetworkPanel
from .styles_panel import StylesPanel
from .sync_panel import SyncPanel
from .inventory_panel import InventoryPanel
from .raster_panel import RasterPanel
from .about_panel import AboutPanel
from .icons import themed_icon
from .styles import STYLESHEET, SIDEBAR_STYLESHEET


class MainDialog(QDialog):
    def __init__(self, iface, parent=None):
        super().__init__(
            parent,
            Qt.Window | Qt.WindowCloseButtonHint
            | Qt.WindowMinimizeButtonHint | Qt.WindowMaximizeButtonHint
        )
        self.iface = iface
        self.plugin_dir = os.path.dirname(os.path.dirname(__file__))
        self.icons_dir = os.path.join(self.plugin_dir, "assets", "icons")

        self.setWindowTitle("SDI Publisher")
        icon_path = os.path.join(self.icons_dir, "icon.png")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        self.setMinimumSize(920, 620)

        self.setStyleSheet(STYLESHEET)

        self._build_ui()
        self._wire_signals()

    # ------------------------------------------------------------------ UI
    def _version(self):
        try:
            path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "metadata.txt")
            with open(path, encoding="utf-8") as f:
                for line in f:
                    if line.startswith("version="):
                        return line.split("=", 1)[1].strip()
        except OSError:
            pass
        return ""

    def _brand_block(self):
        """Logo + name at the top of the sidebar (click: About page)."""
        brand = QFrame()
        brand.setObjectName("sidebarBrand")
        brand.setCursor(Qt.PointingHandCursor)
        brand.setToolTip("About SDI Publisher")
        lay = QVBoxLayout(brand)
        lay.setContentsMargins(18, 20, 12, 14)
        lay.setSpacing(0)
        logo = QLabel()
        logo.setObjectName("sidebarLogo")
        size = 38
        pm = QPixmap(os.path.join(self.icons_dir, "icon.png"))
        if not pm.isNull():
            ratio = self.devicePixelRatioF()
            pm = pm.scaled(int(size * ratio), int(size * ratio),
                           Qt.KeepAspectRatio, Qt.SmoothTransformation)
            pm.setDevicePixelRatio(ratio)
            logo.setPixmap(pm)
        logo.setFixedSize(size, size)
        lay.addWidget(logo)
        lay.addSpacing(10)
        name = QLabel("SDI Publisher")
        name.setObjectName("sidebarName")
        lay.addWidget(name)
        lay.addSpacing(3)
        tagline = QLabel("SPATIAL DATA\nINFRASTRUCTURE")
        tagline.setObjectName("sidebarTagline")
        lay.addWidget(tagline)
        brand.mousePressEvent = lambda _e: self._show(self.about_panel)
        return brand

    def _build_ui(self):
        main_widget = QWidget()
        main_layout = QHBoxLayout(main_widget)
        main_layout.setContentsMargins(0, 0, 0, 0)
        main_layout.setSpacing(0)

        # ── Sidebar: brand block, navigation, version ────
        side = QFrame()
        side.setObjectName("sidebarFrame")
        side.setFixedWidth(176)
        side.setStyleSheet(SIDEBAR_STYLESHEET)
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(0)
        side_layout.addWidget(self._brand_block())
        rule = QFrame()
        rule.setObjectName("sidebarRule")
        rule.setFixedHeight(1)
        rule_box = QHBoxLayout()
        rule_box.setContentsMargins(18, 0, 18, 8)
        rule_box.addWidget(rule)
        side_layout.addLayout(rule_box)

        self.sidebar = QListWidget()
        self.sidebar.setObjectName("sidebar")
        self.sidebar.setIconSize(QSize(18, 18))
        self.sidebar.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.sidebar.setVerticalScrollBarPolicy(Qt.ScrollBarAsNeeded)
        side_layout.addWidget(self.sidebar, stretch=1)

        version = QLabel(f"v{self._version()}")
        version.setObjectName("sidebarVersion")
        version.setContentsMargins(18, 4, 18, 12)
        side_layout.addWidget(version)

        main_layout.addWidget(side)

        # ── Content area ─────────────────────────────────
        content_widget = QWidget()
        content_widget.setObjectName("content")
        content_layout = QVBoxLayout(content_widget)
        content_layout.setContentsMargins(16, 12, 16, 14)
        content_layout.setSpacing(10)

        # Pages
        self.connection_panel = ConnectionPanel(self.iface, self)
        self.postgres_panel = PostgresPanel(self.iface, self)
        self.geoserver_panel = GeoServerPanel(self.iface, self)
        self.styles_panel = StylesPanel(self.iface, self)
        self.raster_panel = RasterPanel(self.iface, self)
        self.geonetwork_panel = GeoNetworkPanel(self.iface, self)
        self.sync_panel = SyncPanel(self.iface, self)
        self.inventory_panel = InventoryPanel(self.iface, self)
        self.about_panel = AboutPanel(self.iface, self)

        pages = [
            ("Connection", "nav_connection.svg", self.connection_panel),
            ("Postgres", "nav_upload.svg", self.postgres_panel),
            ("GeoServer", "nav_geoserver.svg", self.geoserver_panel),
            ("Styles", "nav_styles.svg", self.styles_panel),
            ("Rasters", "nav_raster.svg", self.raster_panel),
            ("GeoNetwork", "nav_geonetwork.svg", self.geonetwork_panel),
            ("Sync", "nav_sync.svg", self.sync_panel),
            ("Inventory", "nav_inventory.svg", self.inventory_panel),
            ("About", "nav_about.svg", self.about_panel),
        ]
        self._pages = [p for _, _, p in pages]

        nav_white = QColor("#ffffff")
        for label, icon_file, _page in pages:
            self.sidebar.addItem(QListWidgetItem(themed_icon(icon_file, nav_white), f"  {label}"))

        # Header — a stack kept in sync with the content stack.
        self.header_stack = QStackedWidget()
        self.header_stack.setFixedHeight(52)
        self.stack = QStackedWidget()
        for _label, _icon, page in pages:
            header = page.header_widget() if hasattr(page, "header_widget") else QWidget()
            self.header_stack.addWidget(header)
            self.stack.addWidget(page)
        content_layout.addWidget(self.header_stack)

        self.header_sep = QFrame()
        self.header_sep.setProperty("role", "separator")
        self.header_sep.setFrameShape(QFrame.HLine)
        self.header_sep.setFrameShadow(QFrame.Plain)
        content_layout.addWidget(self.header_sep)
        self.inventory_panel.assign_styles_requested.connect(self._assign_from_inventory)
        content_layout.addWidget(self.stack, stretch=1)

        main_layout.addWidget(content_widget)

        dlg_layout = QHBoxLayout(self)
        dlg_layout.setContentsMargins(0, 0, 0, 0)
        dlg_layout.addWidget(main_widget)

        self.sidebar.setCurrentRow(0)

    # -------------------------------------------------------------- signals
    def _wire_signals(self):
        self.sidebar.currentRowChanged.connect(self._on_page_changed)
        self.connection_panel.service_connected.connect(self._on_service_connected)

    def _on_page_changed(self, index):
        self.stack.setCurrentIndex(index)
        self.header_stack.setCurrentIndex(index)
        page = self._pages[index]
        # The About page has no header context; hide the header + separator.
        show_header = page is not self.about_panel
        self.header_stack.setVisible(show_header)
        self.header_sep.setVisible(show_header)
        if page is self.raster_panel:
            self.raster_panel.reload_sources()
        elif hasattr(page, "on_shown"):
            page.on_shown()

    def _assign_from_inventory(self, ws, layers):
        self._show(self.styles_panel)
        self.styles_panel.open_assign(ws, layers)

    def _show(self, page):
        self.sidebar.setCurrentRow(self._pages.index(page))

    def _on_service_connected(self, service, label, connection):
        """Dispatch a successful connection to the pages that need it."""
        if service == POSTGRES:
            self.postgres_panel.set_connection(connection)
            self.geoserver_panel.set_pg_connection(connection)
            self.inventory_panel.set_pg_connection(connection)
            self.raster_panel.set_pg_connection(connection)
            self._show(self.postgres_panel)
        elif service == GEOSERVER:
            self.geoserver_panel.set_connection(connection)
            self.geonetwork_panel.set_gs_connection(connection)
            self.styles_panel.set_connection(connection)
            self.sync_panel.set_gs_connection(connection)
            self.inventory_panel.set_gs_connection(connection)
            self.raster_panel.set_gs_connection(connection)
            self._show(self.geoserver_panel)
        elif service == GEONETWORK:
            self.geonetwork_panel.set_gn_connection(connection)
            self.sync_panel.set_gn_connection(connection)
            self.inventory_panel.set_gn_connection(connection)
            self._show(self.geonetwork_panel)
