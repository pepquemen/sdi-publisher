"""Organisation profile dialog: defaults shared by every generated record."""

from qgis.PyQt.QtWidgets import (
    QDialog, QVBoxLayout, QFormLayout, QLineEdit, QPlainTextEdit, QComboBox,
    QCheckBox, QDialogButtonBox, QLabel
)

from ..core.metadata_profile import MetadataProfile, TEMPLATES


class MetadataProfileDialog(QDialog):
    def __init__(self, profile, groups=None, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Organisation profile")
        self.setMinimumWidth(520)
        self.profile = profile
        lay = QVBoxLayout(self)
        hint = QLabel("These values are used for every new record. Records already in "
                      "GeoNetwork keep their own contact and licence.")
        hint.setProperty("role", "subtitle")
        hint.setWordWrap(True)
        lay.addWidget(hint)

        form = QFormLayout()
        self.org_name = QLineEdit(profile.org_name)
        self.org_email = QLineEdit(profile.org_email)
        self.org_url = QLineEdit(profile.org_url)
        self.org_phone = QLineEdit(profile.org_phone)
        self.namespace = QLineEdit(profile.namespace)
        self.namespace.setToolTip("Resource identifiers are <namespace><table code>")
        self.licence_text = QPlainTextEdit(profile.licence_text)
        self.licence_text.setFixedHeight(60)
        self.licence_text.setPlaceholderText("e.g. Creative Commons Reconeixement 4.0 (CC BY 4.0)")
        self.licence_url = QLineEdit(profile.licence_url)
        self.licence_url.setPlaceholderText("https://creativecommons.org/licenses/by/4.0/")
        self.lineage = QPlainTextEdit(profile.lineage_default)
        self.lineage.setFixedHeight(50)
        self.template = QComboBox()
        for key, label in TEMPLATES.items():
            self.template.addItem(label, key)
        self.template.setCurrentIndex(max(0, self.template.findData(profile.default_template)))
        self.group = QComboBox()
        self.group.addItem("(catalogue default)", "")
        for gid, name in groups or []:
            self.group.addItem(name, str(gid))
        idx = self.group.findData(str(profile.group))
        if idx < 0 and profile.group:
            self.group.addItem(f"group {profile.group}", str(profile.group))
            idx = self.group.count() - 1
        self.group.setCurrentIndex(max(0, idx))
        self.publish = QCheckBox("Publish new records to everyone (public)")
        self.publish.setChecked(bool(profile.publish_to_all))

        form.addRow("Organisation", self.org_name)
        form.addRow("E-mail", self.org_email)
        form.addRow("Web", self.org_url)
        form.addRow("Phone", self.org_phone)
        form.addRow("Identifier namespace", self.namespace)
        form.addRow("Licence / conditions", self.licence_text)
        form.addRow("Licence URL", self.licence_url)
        form.addRow("Default lineage", self.lineage)
        form.addRow("Default template", self.template)
        form.addRow("GeoNetwork group", self.group)
        form.addRow("", self.publish)
        lay.addLayout(form)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        lay.addWidget(buttons)

    def result_profile(self):
        return MetadataProfile(
            org_name=self.org_name.text().strip(),
            org_email=self.org_email.text().strip(),
            org_url=self.org_url.text().strip(),
            org_phone=self.org_phone.text().strip(),
            namespace=self.namespace.text().strip(),
            licence_text=self.licence_text.toPlainText().strip(),
            licence_url=self.licence_url.text().strip(),
            lineage_default=self.lineage.toPlainText().strip(),
            default_template=self.template.currentData(),
            group=self.group.currentData() or "",
            publish_to_all=self.publish.isChecked(),
        )
