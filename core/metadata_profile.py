"""
Organisation profile + code lists for metadata generation.

The profile holds the values that are the same for every record of the
organisation (contact, licence, identifier namespace, GeoNetwork group…).
It is saved once in QSettings and used as default for every new record.
"""

import json

from qgis.PyQt.QtCore import QSettings

_SETTINGS = "SDIPublisher/metadata_profile"

# Plugin language codes (ISO 639-1, as in GeoServer's internationalTitle)
# -> ISO 639-2/B (as used in ISO 19139 and in GeoNetwork's index: langcat…)
ISO639_2 = {
    "ca": "cat", "es": "spa", "en": "eng", "fr": "fre", "de": "ger",
    "it": "ita", "pt": "por", "gl": "glg", "eu": "baq", "oc": "oci",
}
ISO639_1 = {v: k for k, v in ISO639_2.items()}

TEMPLATES = {
    "inspire": "INSPIRE (ISO 19139, TG 2.0)",
    "nem": "NEM (Núcleo Español de Metadatos)",
}

# INSPIRE themes (GEMET - INSPIRE themes, version 1.0). Labels in Spanish
# (an official EU language of the GEMET thesaurus) and Catalan for the UI.
INSPIRE_THEMES = [
    ("ad", "Direcciones", "Adreces"),
    ("au", "Unidades administrativas", "Unitats administratives"),
    ("cp", "Parcelas catastrales", "Parcel·les cadastrals"),
    ("gn", "Nombres geográficos", "Noms geogràfics"),
    ("hy", "Hidrografía", "Hidrografia"),
    ("ps", "Lugares protegidos", "Llocs protegits"),
    ("tn", "Redes de transporte", "Xarxes de transport"),
    ("rs", "Sistemas de coordenadas de referencia", "Sistemes de coordenades de referència"),
    ("gg", "Sistema de cuadrículas geográficas", "Sistemes de quadrícules geogràfiques"),
    ("el", "Elevaciones", "Elevacions"),
    ("ge", "Geología", "Geologia"),
    ("lc", "Cubierta terrestre", "Coberta terrestre"),
    ("oi", "Ortoimágenes", "Ortoimatges"),
    ("am", "Zonas sujetas a ordenación, a restricciones o reglamentaciones y unidades de notificación",
     "Zones subjectes a ordenació, restriccions o reglamentacions i unitats de notificació"),
    ("ac", "Condiciones atmosféricas", "Condicions atmosfèriques"),
    ("br", "Regiones biogeográficas", "Regions biogeogràfiques"),
    ("bu", "Edificios", "Edificis"),
    ("er", "Recursos energéticos", "Recursos energètics"),
    ("ef", "Instalaciones de observación del medio ambiente", "Instal·lacions d'observació del medi ambient"),
    ("hb", "Hábitats y biotopos", "Hàbitats i biòtops"),
    ("hh", "Salud y seguridad humanas", "Salut i seguretat humanes"),
    ("lu", "Uso del suelo", "Ús del sòl"),
    ("mr", "Recursos minerales", "Recursos minerals"),
    ("nz", "Zonas de riesgos naturales", "Zones de riscos naturals"),
    ("of", "Rasgos geográficos oceanográficos", "Elements geogràfics oceanogràfics"),
    ("pf", "Instalaciones de producción e industriales", "Instal·lacions de producció i industrials"),
    ("sr", "Regiones marinas", "Regions marines"),
    ("so", "Suelo", "Sòl"),
    ("sd", "Distribución de las especies", "Distribució de les espècies"),
    ("su", "Unidades estadísticas", "Unitats estadístiques"),
    ("us", "Servicios de utilidad pública y estatales", "Serveis d'utilitat pública i estatals"),
    ("mf", "Aspectos geográficos de carácter meteorológico", "Aspectes geogràfics de caràcter meteorològic"),
    ("pd", "Distribución de la población — demografía", "Distribució de la població — demografia"),
    ("af", "Instalaciones agrícolas y de acuicultura", "Instal·lacions agrícoles i d'aqüicultura"),
]
INSPIRE_THEME_URI = "http://inspire.ec.europa.eu/theme/{}"

TOPIC_CATEGORIES = [
    ("farming", "Agricultura"), ("biota", "Biota"), ("boundaries", "Límits"),
    ("climatologyMeteorologyAtmosphere", "Climatologia, meteorologia, atmosfera"),
    ("economy", "Economia"), ("elevation", "Elevació"), ("environment", "Medi ambient"),
    ("geoscientificInformation", "Informació geocientífica"), ("health", "Salut"),
    ("imageryBaseMapsEarthCover", "Imatges, mapes base, coberta terrestre"),
    ("intelligenceMilitary", "Defensa"), ("inlandWaters", "Aigües continentals"),
    ("location", "Localització"), ("oceans", "Oceans"),
    ("planningCadastre", "Planificació, cadastre"), ("society", "Societat"),
    ("structure", "Estructures"), ("transportation", "Transport"),
    ("utilitiesCommunication", "Serveis, comunicacions"),
]

NO_LIMITATIONS_URI = ("http://inspire.ec.europa.eu/metadata-codelist/"
                      "LimitationsOnPublicAccess/noLimitations")


class MetadataProfile:
    """Organisation-wide defaults for every generated record."""

    FIELDS = {
        "org_name": "", "org_email": "", "org_url": "", "org_phone": "",
        "namespace": "https://ide.riscbal.uib.cat/id/",
        "licence_text": "", "licence_url": "",
        "default_template": "inspire",
        "group": "", "publish_to_all": False,
        "lineage_default": "",
    }

    def __init__(self, **kwargs):
        for k, v in self.FIELDS.items():
            setattr(self, k, kwargs.get(k, v))

    def identifier_for(self, code):
        ns = (self.namespace or "").strip()
        if ns and not ns.endswith(("/", "#", ":")):
            ns += "/"
        return f"{ns}{code}"

    def save(self):
        QSettings().setValue(f"{_SETTINGS}/json", json.dumps(
            {k: getattr(self, k) for k in self.FIELDS}))

    @classmethod
    def load(cls):
        raw = QSettings().value(f"{_SETTINGS}/json", "")
        try:
            data = json.loads(raw) if raw else {}
        except (TypeError, ValueError):
            data = {}
        return cls(**{k: data.get(k, v) for k, v in cls.FIELDS.items()})

    def missing(self):
        """Profile fields a valid INSPIRE record needs and that are empty."""
        out = []
        if not self.org_name:
            out.append("organisation name")
        if not self.org_email:
            out.append("organisation e-mail")
        if not self.licence_text:
            out.append("licence / conditions of use")
        return out
