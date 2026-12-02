"""
Connection to a GeoServer instance over the REST API.

HTTP Basic Auth on every request, following the same requests /
HTTPBasicAuth / per-thread-session pattern as the sibling plugin's
GeoServerAPI, so the QGIS UI thread can never hang on an unresponsive
server.

Persistence (encrypting the password via QgsAuthManager, saving several
named connections) is handled by core.connection_store.ConnectionStore.
"""

import os
import threading
from urllib.parse import quote
from xml.sax.saxutils import escape

import requests
from requests.auth import HTTPBasicAuth

SETTINGS_GROUP = "SDIPublisher/connections/geoserver"
AUTH_PREFIX = "SDIPublisher/geoserver"


def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _caps_names(content, parent_tag, name_tag):
    """Names of the <parent><name> children of a capabilities document."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(content)
    except ET.ParseError:
        return None
    if _local(root.tag) in ("ServiceExceptionReport", "ExceptionReport"):
        return None
    names = set()
    for el in root.iter():
        if _local(el.tag) != parent_tag:
            continue
        for child in el:
            if _local(child.tag) == name_tag and child.text and child.text.strip():
                names.add(child.text.strip().replace("__", ":", 1)
                          if ":" not in child.text else child.text.strip())
                break
    return names


def _seg(value):
    """URL-encode a single path segment (no slashes allowed through)."""
    return quote(str(value), safe="")


class GeoServerConnection:
    DEFAULT_TIMEOUT = 15

    def __init__(self, name="", url="", user="", password="", authcfg=None,
                 verify_tls=True):
        self.name = name
        self.url = (url or "").rstrip("/")   # e.g. https://geoserver.host/geoserver
        self.user = user
        self.password = password
        self.authcfg = authcfg
        self.verify_tls = verify_tls
        self.auth = HTTPBasicAuth(user, password)
        # requests.Session isn't thread-safe to share; keep one per thread.
        self._local = threading.local()

    # --------------------------------------------------- store hooks
    def params(self):
        return {"url": self.url}

    @classmethod
    def from_params(cls, name, params, user, password, authcfg):
        return cls(
            name=name,
            url=params.get("url", ""),
            user=user,
            password=password,
            authcfg=authcfg,
        )

    def summary(self):
        return f"{self.user}@{self.url}"

    # --------------------------------------------------- http helpers
    def _session(self):
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            self._local.session = session
        return session

    def _request(self, method, path, **kwargs):
        kwargs.setdefault("timeout", self.DEFAULT_TIMEOUT)
        url = f"{self.url}{path}"
        return self._session().request(
            method, url, auth=self.auth, verify=self.verify_tls, **kwargs
        )

    # --------------------------------------------------------------- test
    def test(self):
        """Return (True, "") on success, or (False, error_message)."""
        try:
            r = self._request("GET", "/rest/about/version.json", timeout=8)
        except requests.exceptions.RequestException as e:
            return False, str(e)

        if r.status_code != 200:
            return False, self._auth_error(r)

        try:
            data = r.json()
        except ValueError:
            return False, (
                "Got an HTTP 200 response, but it wasn't the expected JSON. "
                "Check the Base URL — it should be the GeoServer root (e.g. "
                "http://host/geoserver), not the /web admin console URL and "
                "without a query string."
            )
        if not isinstance(data, dict) or "about" not in data:
            return False, (
                "Unexpected response — check the Base URL (it should be the "
                "GeoServer root, e.g. http://host/geoserver)."
            )
        return True, ""

    @staticmethod
    def _auth_error(response):
        """A clear, distinct message for 401 vs 403 vs other statuses."""
        if response.status_code == 401:
            return "Authentication failed (check user/password)."
        if response.status_code == 403:
            return (
                "Login succeeded, but this account isn't allowed to use the "
                "GeoServer REST API — /rest/** endpoints require an "
                "administrator role by default (a plain login or "
                "workspace-only account isn't enough, even if it can use the "
                "web admin console). Ask your GeoServer admin to grant this "
                "user the administrator role, or full REST access to the "
                "workspace(s) you need."
            )
        return f"HTTP {response.status_code}"

    def _get_json(self, path, **kwargs):
        """GET path and return parsed JSON, raising a clear error on failure."""
        r = self._request("GET", path, **kwargs)
        if r.status_code != 200:
            raise RuntimeError(self._auth_error(r))
        try:
            return r.json() or {}
        except ValueError:
            raise RuntimeError(
                "Got an HTTP 200 response that wasn't valid JSON — check the "
                "Base URL (it should be the GeoServer root, e.g. "
                "http://host/geoserver, without /web or a query string)."
            )

    # ------------------------------------------------------ enumeration
    def list_workspaces(self):
        data = self._get_json("/rest/workspaces.json")
        workspaces = (data.get("workspaces") or {}).get("workspace") or []
        return [w["name"] for w in workspaces]

    def list_datastores(self, workspace):
        data = self._get_json(f"/rest/workspaces/{_seg(workspace)}/datastores.json")
        stores = (data.get("dataStores") or {}).get("dataStore") or []
        return [d["name"] for d in stores]

    def list_layers(self, workspace):
        """Return the published layer names in a workspace (for WMS identifiers)."""
        data = self._get_json(f"/rest/workspaces/{_seg(workspace)}/layers.json")
        layers = (data.get("layers") or {}).get("layer") or []
        return [l["name"] for l in layers]

    def wms_layer_names(self, anonymous=False):
        """
        Return the set of layer <Name>s advertised by the GeoServer WMS
        GetCapabilities, or None if the document couldn't be fetched.

        With anonymous=True the request is made WITHOUT credentials — this
        mirrors what an anonymous client (or a catalogue harvester) sees. A
        layer that appears when authenticated but not anonymously is not
        public.
        """
        url = f"{self.url}/wms"
        params = {"service": "WMS", "version": "1.3.0", "request": "GetCapabilities"}
        try:
            if anonymous:
                # plain requests.get: no session cookies, so truly anonymous
                r = requests.get(url, params=params, verify=self.verify_tls, timeout=20)
            else:
                r = self._request("GET", "/wms", params=params, timeout=20)
        except requests.exceptions.RequestException:
            return None
        if r.status_code != 200:
            return None
        import re
        return set(re.findall(r"<Name>\s*([^<]+?)\s*</Name>", r.text))

    def list_featuretypes(self, workspace, datastore):
        data = self._get_json(
            f"/rest/workspaces/{_seg(workspace)}/datastores/"
            f"{_seg(datastore)}/featuretypes.json"
        )
        fts = (data.get("featureTypes") or {}).get("featureType") or []
        return [f["name"] for f in fts]

    def get_datastore_schema(self, workspace, datastore):
        """Return the Postgres schema a (PostGIS) datastore is bound to, or None."""
        data = self._get_json(
            f"/rest/workspaces/{_seg(workspace)}/datastores/{_seg(datastore)}.json"
        )
        ds = data.get("dataStore") or {}
        entries = (ds.get("connectionParameters") or {}).get("entry") or []
        for entry in entries:
            if isinstance(entry, dict) and entry.get("@key") == "schema":
                return entry.get("$")
        return None

    def get_datastore_info(self, workspace, datastore):
        """
        Return {type, schema, database, host} for a datastore (values may be
        None). Used by the Inventory page to map featuretypes to Postgres
        tables and to tell PostGIS stores apart from other sources.
        """
        data = self._get_json(
            f"/rest/workspaces/{_seg(workspace)}/datastores/{_seg(datastore)}.json"
        )
        ds = data.get("dataStore") or {}
        entries = (ds.get("connectionParameters") or {}).get("entry") or []
        if isinstance(entries, dict):
            entries = [entries]
        params = {e.get("@key"): e.get("$") for e in entries if isinstance(e, dict)}
        return {
            "type": ds.get("type") or params.get("dbtype"),
            "schema": params.get("schema"),
            "database": params.get("database"),
            "host": params.get("host"),
        }

    def get_featuretype_detail(self, workspace, datastore, name):
        """Return the raw featureType dict, or None if not found."""
        r = self._request(
            "GET",
            f"/rest/workspaces/{_seg(workspace)}/datastores/"
            f"{_seg(datastore)}/featuretypes/{_seg(name)}.json",
        )
        if r.status_code != 200:
            return None
        data = r.json() or {}
        return data.get("featureType")

    def get_published_native_names(self, workspace, datastore):
        """
        Return {nativeName: published_name} for everything published from
        this datastore. The published name and the underlying Postgres
        table (nativeName) can differ, so this is the correct basis for
        deciding whether a table is already published.

        This performs N+1 REST calls; callers should run it in a
        background thread.
        """
        result = {}
        for name in self.list_featuretypes(workspace, datastore):
            detail = self.get_featuretype_detail(workspace, datastore, name)
            if not detail:
                continue
            native = detail.get("nativeName", name)
            result[native] = name
        return result

    # ----------------------------------------------------- publishing
    @staticmethod
    def _featuretype_xml(name, native_name, titles=None, abstracts=None, keywords=None):
        """
        Build the featureType XML body. Titles/abstracts are dicts keyed by
        language code (e.g. {"ca": ..., "es": ..., "en": ...}); empty values
        are dropped. XML maps cleanly to GeoServer's internationalTitle /
        internationalAbstract (GrowableInternationalString), unlike JSON.
        The SRS is left for GeoServer to detect from the table's
        geometry_columns entry.
        """
        titles = {k: v for k, v in (titles or {}).items() if v}
        abstracts = {k: v for k, v in (abstracts or {}).items() if v}

        parts = ["<featureType>"]
        parts.append(f"<name>{escape(name)}</name>")
        parts.append(f"<nativeName>{escape(native_name)}</nativeName>")
        parts.append("<enabled>true</enabled>")

        if titles:
            # Plain <title> (what most clients read) = the FIRST
            # language configured by the user; dicts keep the config order.
            default = next(iter(titles.values()))
            parts.append(f"<title>{escape(default)}</title>")
            parts.append("<internationalTitle>")
            for code, value in titles.items():
                parts.append(f"<{code}>{escape(value)}</{code}>")
            parts.append("</internationalTitle>")

        if abstracts:
            default = next(iter(abstracts.values()))
            parts.append(f"<abstract>{escape(default)}</abstract>")
            parts.append("<internationalAbstract>")
            for code, value in abstracts.items():
                parts.append(f"<{code}>{escape(value)}</{code}>")
            parts.append("</internationalAbstract>")

        if keywords:
            parts.append("<keywords>")
            for kw in keywords:
                parts.append(f"<string>{escape(str(kw))}</string>")
            parts.append("</keywords>")

        parts.append("</featureType>")
        return "".join(parts)

    def _send_featuretype(self, method, path, xml):
        return self._request(
            method, path,
            data=xml.encode("utf-8"),
            headers={"Content-Type": "application/xml"},
        )

    def _publish_or_update(self, method, path, name, native_name, titles, abstracts,
                           keywords=None):
        """
        Send the featuretype. If it fails and metadata was included, retry
        once WITHOUT the title/abstract fields — this isolates whether the
        i18n metadata is what GeoServer rejects, and gets the layer published
        even when it is.
        """
        r = self._send_featuretype(
            method, path,
            self._featuretype_xml(name, native_name, titles, abstracts, keywords)
        )
        if r.status_code in (200, 201):
            return True, ""

        if titles or abstracts:
            r2 = self._send_featuretype(
                method, path,
                self._featuretype_xml(name, native_name, None, None, keywords)
            )
            if r2.status_code in (200, 201):
                return True, ("published, but GeoServer rejected the "
                              "title/abstract metadata")
        return False, self._http_error(r)

    def publish_table(self, workspace, datastore, table_name,
                      published_name=None, titles=None, abstracts=None,
                      keywords=None):
        """Create a new featuretype from an existing PostGIS table."""
        path = (f"/rest/workspaces/{_seg(workspace)}/datastores/"
                f"{_seg(datastore)}/featuretypes")
        return self._publish_or_update(
            "POST", path, published_name or table_name, table_name, titles, abstracts,
            keywords,
        )

    @staticmethod
    def _keyword_list(detail):
        """Keywords of a featureType detail dict, as a list of strings."""
        kws = ((detail or {}).get("keywords") or {}).get("string") or []
        if isinstance(kws, str):
            kws = [kws]
        return [str(k) for k in kws if k]

    def merged_keywords(self, workspace, datastore, published_name, extra):
        """
        Existing keywords of a published layer plus ``extra`` (deduplicated,
        case-insensitive, ignoring GeoServer's '\\@language=..' suffix). A PUT
        with <keywords> replaces the whole list, so we merge first.
        """
        existing = []
        try:
            existing = self._keyword_list(
                self.get_featuretype_detail(workspace, datastore, published_name))
        except Exception:
            pass
        out, seen = [], set()
        for kw in list(existing) + list(extra or []):
            key = str(kw).split("\\@", 1)[0].strip().lower()
            if key and key not in seen:
                seen.add(key)
                out.append(kw)
        return out

    def update_published(self, workspace, datastore, published_name,
                         table_name, titles=None, abstracts=None, keywords=None):
        """Update an existing featuretype's metadata and recalculate bboxes."""
        path = (f"/rest/workspaces/{_seg(workspace)}/datastores/"
                f"{_seg(datastore)}/featuretypes/{_seg(published_name)}"
                "?recalculate=nativebbox,latlonbbox")
        return self._publish_or_update(
            "PUT", path, published_name, table_name, titles, abstracts, keywords
        )

    # ------------------------------------------------------- rasters
    def list_coveragestores(self, workspace):
        data = self._get_json(f"/rest/workspaces/{_seg(workspace)}/coveragestores.json")
        stores = (data.get("coverageStores") or {}).get("coverageStore") or []
        return [s["name"] for s in stores]

    def list_coverages(self, workspace, store):
        data = self._get_json(
            f"/rest/workspaces/{_seg(workspace)}/coveragestores/{_seg(store)}/coverages.json")
        covs = (data.get("coverages") or {}).get("coverage") or []
        return [c["name"] for c in covs]

    def get_coverage_detail(self, workspace, store, name):
        r = self._request(
            "GET",
            f"/rest/workspaces/{_seg(workspace)}/coveragestores/{_seg(store)}"
            f"/coverages/{_seg(name)}.json",
        )
        if r.status_code != 200:
            return None
        return (r.json() or {}).get("coverage")

    def upload_geotiff(self, workspace, store, path, coverage_name, progress=None):
        """
        Upload a (COG) GeoTIFF: GeoServer stores the file in its data
        directory and creates/updates the coverage store + layer in one call.
        An existing store with the same name is overwritten.
        """
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            body = _ProgressFile(f, size, progress)
            r = self._request(
                "PUT",
                f"/rest/workspaces/{_seg(workspace)}/coveragestores/{_seg(store)}/file.geotiff",
                params={"coverageName": coverage_name, "configure": "first",
                        "update": "overwrite"},
                data=body,
                headers={"Content-Type": "image/tiff"},
                timeout=(15, 3600),
            )
        if r.status_code in (200, 201):
            return True, ""
        if r.status_code == 413:
            return False, (
                "the server rejected the file because it is too large (HTTP 413). "
                "Raise client_max_body_size in the server's nginx, or copy big "
                "rasters to the server with rsync.")
        return False, self._http_error(r)

    def update_coverage_metadata(self, workspace, store, name, titles=None,
                                 abstracts=None, keywords=None):
        """Titles/abstracts per language + keywords, recalculating bboxes."""
        existing = self._keyword_list(self.get_coverage_detail(workspace, store, name))
        merged, seen = [], set()
        for kw in existing + list(keywords or []):
            key = str(kw).split("\\@", 1)[0].strip().lower()
            if key and key not in seen:
                seen.add(key)
                merged.append(kw)
        xml = (self._featuretype_xml(name, name, titles, abstracts, merged)
               .replace("<featureType>", "<coverage>")
               .replace("</featureType>", "</coverage>"))
        r = self._request(
            "PUT",
            f"/rest/workspaces/{_seg(workspace)}/coveragestores/{_seg(store)}"
            f"/coverages/{_seg(name)}",
            params={"calculate": "nativebbox,latlonbbox"},
            data=xml.encode("utf-8"),
            headers={"Content-Type": "application/xml"},
        )
        if r.status_code in (200, 201):
            return True, ""
        return False, self._http_error(r)

    # ---------------------------------------------- layer resources
    def get_layer_resource(self, workspace, layer_name):
        """
        Return (kind, detail, href) of a published layer: kind is
        "vector" or "raster", detail the featureType/coverage dict and href
        its REST URL (without .json). (None, None, None) if not found.
        """
        r = self._request("GET", f"/rest/layers/{_seg(workspace)}:{_seg(layer_name)}.json")
        if r.status_code != 200:
            return None, None, None
        res = ((r.json() or {}).get("layer") or {}).get("resource") or {}
        href = res.get("href") or ""
        kind = "raster" if res.get("@class") == "coverage" else "vector"
        if not href:
            return kind, None, None
        r2 = self._session().get(href, auth=self.auth, verify=self.verify_tls,
                                 timeout=self.DEFAULT_TIMEOUT)
        if r2.status_code != 200:
            return kind, None, None
        data = r2.json() or {}
        detail = data.get("featureType") or data.get("coverage")
        return kind, detail, href[:-5] if href.endswith(".json") else href

    def get_layer_publishing(self, workspace, layer_name):
        """
        Styles and flags of a published layer, from /rest/layers:
        {default_style, styles: [alternative names], enabled, advertised}.
        """
        data = self._get_json(f"/rest/layers/{_seg(workspace)}:{_seg(layer_name)}.json")
        lyr = data.get("layer") or {}
        default = (lyr.get("defaultStyle") or {}).get("name") or ""
        styles = (lyr.get("styles") or {}).get("style") or []
        if isinstance(styles, dict):
            styles = [styles]
        return {
            "default_style": default,
            "styles": [st.get("name") for st in styles
                       if isinstance(st, dict) and st.get("name")],
            "enabled": lyr.get("enabled", True) not in (False, "false"),
            "advertised": lyr.get("advertised", True) not in (False, "false"),
        }

    # ------------------------------------------------------------ styles
    # workspace=None means GLOBAL styles (/rest/styles).
    def _styles_base(self, workspace):
        if workspace:
            return f"/rest/workspaces/{_seg(workspace)}/styles"
        return "/rest/styles"

    def list_styles(self, workspace=None):
        data = self._get_json(f"{self._styles_base(workspace)}.json")
        styles = data.get("styles") or {}
        if not isinstance(styles, dict):
            return []
        items = styles.get("style") or []
        if isinstance(items, dict):
            items = [items]
        return sorted(st["name"] for st in items if isinstance(st, dict) and st.get("name"))

    def style_exists(self, workspace, name):
        r = self._request("GET", f"{self._styles_base(workspace)}/{_seg(name)}.json")
        return r.status_code == 200

    def upload_style(self, workspace, name, sld, content_type, overwrite=True):
        """
        Create (POST) or replace (PUT) a style from SLD text.
        Returns (ok, action, error): action is "created", "updated" or
        "skipped (exists)"; error is GeoServer's explanation when ok is False.
        """
        body = sld.encode("utf-8")
        headers = {"Content-Type": content_type}
        base = self._styles_base(workspace)
        if self.style_exists(workspace, name):
            if not overwrite:
                return True, "skipped (exists)", ""
            r = self._request("PUT", f"{base}/{_seg(name)}", headers=headers,
                              params={"raw": "true"}, data=body, timeout=60)
            action = "updated"
        else:
            r = self._request("POST", base, headers=headers,
                              params={"name": name, "raw": "true"}, data=body, timeout=60)
            action = "created"
        if r.status_code in (200, 201):
            return True, action, ""
        return False, action, self._http_error(r)

    def get_style_sld(self, workspace, name):
        """The style's SLD text (raises with GeoServer's reason on failure)."""
        r = self._request("GET", f"{self._styles_base(workspace)}/{_seg(name)}.sld",
                          timeout=30)
        if r.status_code != 200:
            raise RuntimeError(self._http_error(r))
        r.encoding = r.encoding or "utf-8"
        return r.text

    def assign_style(self, layer_ws, layer, style_ws, style, as_default=True):
        """
        Give layer_ws:layer the style (style_ws=None for a global style), as
        default or added to its alternative styles. Returns (ok, message).
        """
        url = f"/rest/layers/{_seg(layer_ws)}:{_seg(layer)}"
        name = escape(style)
        sws = escape(style_ws) if style_ws else None
        qualified = f"{sws}:{name}" if sws else name

        def style_xml(tag):
            ws_xml = f"<workspace>{sws}</workspace>" if sws else ""
            return f"<{tag}><name>{qualified}</name>{ws_xml}</{tag}>"

        if as_default:
            xml = f"<layer>{style_xml('defaultStyle')}</layer>"
        else:
            r = self._request("GET", url + ".json")
            if r.status_code != 200:
                return False, self._http_error(r)
            info = (r.json() or {}).get("layer") or {}
            current = (info.get("styles") or {}).get("style") or []
            if isinstance(current, dict):
                current = [current]
            if any(c.get("name") in (qualified, style) for c in current):
                return True, "already an alternative style"
            parts = []
            for c in current:
                w = c.get("workspace")
                w_xml = f"<workspace>{escape(w)}</workspace>" if w else ""
                parts.append(f"<style><name>{escape(c.get('name', ''))}</name>{w_xml}</style>")
            parts.append(style_xml("style"))
            xml = f"<layer><styles>{''.join(parts)}</styles></layer>"
        r = self._request("PUT", url, headers={"Content-Type": "application/xml"},
                          data=xml.encode("utf-8"))
        if r.status_code in (200, 201):
            return True, "set as default style" if as_default else "added as alternative style"
        return False, self._http_error(r)

    def legend_png(self, sld, layer_qualified):
        """
        Legend image (PNG bytes) of an SLD, drawn by GeoServer's
        GetLegendGraphic with SLD_BODY. layer_qualified ('ws:layer') only gives
        the rendering context. None if GeoServer can't draw it.
        """
        r = self._request("POST", "/wms", timeout=20, data={
            "SERVICE": "WMS", "VERSION": "1.1.1", "REQUEST": "GetLegendGraphic",
            "FORMAT": "image/png", "LAYER": layer_qualified, "SLD_BODY": sld,
            "LEGEND_OPTIONS": "fontAntiAliasing:true;dpi:96;forceLabels:on",
        })
        if r.status_code == 200 and "image" in r.headers.get("Content-Type", ""):
            return r.content
        return None

    # OGC services: path, GetCapabilities params, (parent element, name element)
    OGC_SERVICES = {
        "WMS": ("/wms", {"service": "WMS", "version": "1.3.0"}, ("Layer", "Name")),
        "WFS": ("/wfs", {"service": "WFS", "version": "2.0.0"}, ("FeatureType", "Name")),
        "WCS": ("/wcs", {"service": "WCS", "version": "1.0.0"},
                ("CoverageOfferingBrief", "name")),
        "WMTS": ("/gwc/service/wmts", {"service": "WMTS", "version": "1.0.0"},
                 ("Layer", "Identifier")),
    }

    def service_layer_names(self, service, anonymous=False):
        """
        'workspace:layer' names a service advertises in its GetCapabilities,
        or None if the document couldn't be read.

        anonymous=True asks without credentials and without the session's
        cookies — exactly what a public client sees. A service closed to
        anonymous users (401/403) advertises nothing: an empty set.
        """
        path, params, (parent_tag, name_tag) = self.OGC_SERVICES[service]
        params = dict(params, request="GetCapabilities")
        try:
            if anonymous:
                r = requests.get(f"{self.url}{path}", params=params,
                                 verify=self.verify_tls, timeout=60)
            else:
                r = self._request("GET", path, params=params, timeout=60)
        except requests.exceptions.RequestException:
            return None
        if anonymous and r.status_code in (401, 403):
            return set()
        if r.status_code != 200 or b"<" not in r.content[:200]:
            return None
        return _caps_names(r.content, parent_tag, name_tag)

    @staticmethod
    def intl_texts(detail, intl_key, plain_key):
        """{lang2: text} from internationalTitle/Abstract (or the plain value under '')."""
        detail = detail or {}
        out = {}
        intl = detail.get(intl_key)
        if isinstance(intl, dict):
            for k, v in intl.items():
                if v and not str(k).startswith("@"):
                    out[str(k)] = str(v)
        if not out and detail.get(plain_key):
            out[""] = str(detail.get(plain_key))
        return out

    def set_metadata_link(self, href, kind, url, link_type="ISO19115:2003"):
        """
        Point the layer's metadata link to the GeoNetwork record (shown in the
        WMS/WFS capabilities — an INSPIRE view service requirement). Replaces
        the layer's existing metadata links.
        """
        root = "coverage" if kind == "raster" else "featureType"
        xml = (f"<{root}><metadataLinks><metadataLink><type>text/xml</type>"
               f"<metadataType>{escape(link_type)}</metadataType>"
               f"<content>{escape(url)}</content></metadataLink></metadataLinks></{root}>")
        r = self._session().put(href, data=xml.encode("utf-8"), auth=self.auth,
                                verify=self.verify_tls, timeout=self.DEFAULT_TIMEOUT,
                                headers={"Content-Type": "application/xml"})
        if r.status_code in (200, 201):
            return True, ""
        return False, self._http_error(r)

    @staticmethod
    def metadata_links(detail):
        links = ((detail or {}).get("metadataLinks") or {}).get("metadataLink") or []
        if isinstance(links, dict):
            links = [links]
        return [l.get("content") for l in links if isinstance(l, dict) and l.get("content")]

    # ------------------------------------------------ synchronization
    def recalculate_bbox(self, workspace, datastore, layer_name):
        """Recompute native + lat/lon bounding boxes of a published layer."""
        body = f"<featureType><name>{escape(layer_name)}</name></featureType>"
        r = self._request(
            "PUT",
            f"/rest/workspaces/{_seg(workspace)}/datastores/"
            f"{_seg(datastore)}/featuretypes/{_seg(layer_name)}",
            params={"recalculate": "nativebbox,latlonbbox"},
            data=body.encode("utf-8"),
            headers={"Content-Type": "application/xml"},
        )
        if r.status_code in (200, 201):
            return True, ""
        return False, self._http_error(r)

    def reset_featuretype_cache(self, workspace, datastore, layer_name):
        """
        Refresh a layer's cached attribute list (e.g. after adding/removing a
        column in the underlying Postgres table) without losing manual config.
        Requires GeoServer >= 2.21.2.
        """
        r = self._request(
            "POST",
            f"/rest/workspaces/{_seg(workspace)}/datastores/"
            f"{_seg(datastore)}/featuretypes/{_seg(layer_name)}/reset",
        )
        if r.status_code in (200, 201):
            return True, ""
        if r.status_code == 404:
            return False, ("reset endpoint not found (GeoServer < 2.21.2?) or "
                           "layer does not exist")
        return False, self._http_error(r)

    def sync_layer(self, workspace, datastore, layer_name, bbox=True, attributes=True):
        """Reset attributes and/or recalculate bbox. Returns (ok, message)."""
        if attributes:
            ok, msg = self.reset_featuretype_cache(workspace, datastore, layer_name)
            if not ok:
                return False, f"attributes: {msg}"
        if bbox:
            ok, msg = self.recalculate_bbox(workspace, datastore, layer_name)
            if not ok:
                return False, f"bbox: {msg}"
        return True, ""

    def get_version(self):
        """Return the GeoServer version string, or None."""
        try:
            r = self._request("GET", "/rest/about/version.json", timeout=8)
        except requests.exceptions.RequestException:
            return None
        if r.status_code != 200:
            return None
        data = r.json() or {}
        for res in (data.get("about") or {}).get("resource", []):
            if str(res.get("@name", "")).lower().startswith("geoserver"):
                return res.get("Version")
        return None

    @staticmethod
    def _http_error(response):
        """Extract the most informative error text from a GeoServer response."""
        text = (response.text or "").strip()
        low = text.lower()
        if low.startswith("<!doctype") or low.startswith("<html"):
            import re
            # Tomcat error pages carry the real reason in the Message field.
            m = re.search(r"<b>\s*Message\s*</b>\s*(.*?)</p>", text, re.IGNORECASE | re.DOTALL)
            if m:
                inner = re.sub(r"<[^>]+>", "", m.group(1)).strip()
                if inner:
                    return f"HTTP {response.status_code}: {inner[:400]}"
            t = re.search(r"<title>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
            if t:
                text = t.group(1).strip()
        return f"HTTP {response.status_code}: {text[:400]}"


class _ProgressFile:
    """File wrapper that reports upload progress (0-100) while requests reads it."""

    def __init__(self, f, size, progress=None):
        self._f, self._size, self._progress, self._read = f, size, progress, 0

    def __len__(self):
        return self._size

    def read(self, n=-1):
        chunk = self._f.read(n if n and n > 0 else 1024 * 1024)
        self._read += len(chunk)
        if self._progress and self._size:
            self._progress(min(100.0, 100.0 * self._read / self._size))
        return chunk
