"""
Connection to a GeoNetwork 4.x catalogue over its REST API (/srv/api).

Authentication: HTTP Basic Auth on every request. GeoNetwork 4 also
requires a CSRF token for every request that changes something (POST, PUT,
DELETE): the server hands it out in the ``XSRF-TOKEN`` cookie, and it has to
be sent back in the ``X-XSRF-TOKEN`` header. The session fetches the cookie
on first use (GET /srv/api/me) and refreshes it once if a write is refused.

The plugin never keeps its own copy of a record: it always reads the
current XML from GeoNetwork before editing it, and checks ``changeDate``
before writing, so edits made in the GeoNetwork web UI are never silently
overwritten.

Persistence (encrypted password, several named connections) is handled by
core.connection_store.ConnectionStore.
"""

import threading
from urllib.parse import quote

import requests
from requests.auth import HTTPBasicAuth

SETTINGS_GROUP = "SDIPublisher/connections/geonetwork"
AUTH_PREFIX = "SDIPublisher/geonetwork"

# Fields read from the search index for the inventory / panels.
SEARCH_FIELDS = [
    "uuid", "resourceTitleObject", "resourceAbstractObject", "documentStandard",
    "standardNameObject", "mainLanguage", "otherLanguage", "resourceIdentifier",
    "link", "changeDate", "dateStamp", "valid*", "isPublishedToAll",
    "isHarvested", "resourceType", "lineageObject", "indexingErrorMsg",
]


def _seg(value):
    return quote(str(value), safe="")


class GeoNetworkConnection:
    DEFAULT_TIMEOUT = 20

    def __init__(self, name="", url="", user="", password="", authcfg=None,
                 verify_tls=True):
        self.name = name
        # e.g. https://ide.riscbal.uib.cat/geonetwork (no /srv, no trailing /)
        self.url = (url or "").rstrip("/")
        for suffix in ("/srv/api", "/srv"):
            if self.url.endswith(suffix):
                self.url = self.url[: -len(suffix)]
        self.user = user
        self.password = password
        self.authcfg = authcfg
        self.verify_tls = verify_tls
        self.auth = HTTPBasicAuth(user, password) if user else None
        self._local = threading.local()

    # --------------------------------------------------- store hooks
    def params(self):
        return {"url": self.url}

    @classmethod
    def from_params(cls, name, params, user, password, authcfg):
        return cls(name=name, url=params.get("url", ""), user=user,
                   password=password, authcfg=authcfg)

    def summary(self):
        return f"{self.user}@{self.url}"

    @property
    def api(self):
        return f"{self.url}/srv/api"

    # --------------------------------------------------- http helpers
    def _session(self):
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            session.headers["Accept"] = "application/json"
            self._local.session = session
            self._local.xsrf = None
        return session

    def _fetch_xsrf(self):
        s = self._session()
        try:
            s.get(f"{self.api}/me", auth=self.auth, verify=self.verify_tls,
                  timeout=self.DEFAULT_TIMEOUT)
        except requests.exceptions.RequestException:
            pass
        self._local.xsrf = s.cookies.get("XSRF-TOKEN")
        return self._local.xsrf

    def _request(self, method, path, **kwargs):
        kwargs.setdefault("timeout", self.DEFAULT_TIMEOUT)
        s = self._session()
        url = path if path.startswith("http") else f"{self.api}{path}"
        headers = dict(kwargs.pop("headers", {}) or {})
        writes = method.upper() in ("POST", "PUT", "DELETE", "PATCH")
        if writes:
            token = getattr(self._local, "xsrf", None) or self._fetch_xsrf()
            if token:
                headers["X-XSRF-TOKEN"] = token
        r = s.request(method, url, auth=self.auth, verify=self.verify_tls,
                      headers=headers, **kwargs)
        if writes and r.status_code == 403:
            # Expired/missing CSRF token: refresh once and retry.
            token = self._fetch_xsrf()
            if token:
                headers["X-XSRF-TOKEN"] = token
                r = s.request(method, url, auth=self.auth, verify=self.verify_tls,
                              headers=headers, **kwargs)
        return r

    @staticmethod
    def _http_error(r):
        """
        GeoNetwork's reason for a failed call. Its API answers errors as
        {code, message, description}; every part is kept, and an internal
        error without a message is named as such (the stack trace is only in
        the server log).
        """
        raw = (r.text or "").strip()
        try:
            data = r.json()
        except ValueError:
            data = None
        if not isinstance(data, dict):
            return f"HTTP {r.status_code}: {raw[:400] or '(empty answer)'}"
        code = str(data.get("code") or "")
        parts = [str(data.get(k)) for k in ("message", "description")
                 if data.get(k) not in (None, "", "null")]
        text = " — ".join(dict.fromkeys(parts))
        if not text:
            text = ("GeoNetwork failed internally without saying why (an exception with no "
                    "message; the cause is in the GeoNetwork server log)"
                    if code in ("", "runtime_exception") else raw[:300])
        return f"HTTP {r.status_code} {code}: {text[:400]}".replace(" :", ":")

    # ------------------------------------------------------------- test
    def test(self):
        """(True, "") when the catalogue answers and the login is accepted."""
        try:
            r = self._request("GET", "/site", timeout=10)
        except requests.exceptions.RequestException as e:
            return False, str(e)
        if r.status_code != 200:
            return False, ("Not a GeoNetwork 4 API at this URL — use the "
                           "catalogue root, e.g. https://host/geonetwork. "
                           + self._http_error(r))
        try:
            me = self._request("GET", "/me", timeout=10)
        except requests.exceptions.RequestException as e:
            return False, str(e)
        if me.status_code == 204 or me.status_code == 401:
            return False, "Authentication failed (check user/password)."
        if me.status_code != 200:
            return False, self._http_error(me)
        return True, ""

    def version(self):
        try:
            r = self._request("GET", "/site", timeout=10)
            data = r.json() or {}
            return (data.get("system/platform/version")
                    or data.get("platform", {}).get("version"))
        except Exception:
            return None

    def get_groups(self, editor_only=False):
        """
        [(id, name)] of the catalogue groups a record can belong to. With
        editor_only, only those where this user may create records (falls
        back to every group if the catalogue doesn't filter).
        """
        rows = None
        if editor_only:
            r = self._request("GET", "/groups",
                              params={"profile": "Editor", "withReservedGroup": "false"})
            if r.status_code == 200:
                rows = r.json() or []
        if not rows:
            r = self._request("GET", "/groups")
            if r.status_code != 200:
                return []
            rows = r.json() or []
        out = []
        for g in rows:
            if g.get("name") not in ("all", "intranet", "guest") and g.get("id") is not None:
                label = g.get("label") or {}
                name = g.get("name")
                if isinstance(label, dict):
                    name = label.get("cat") or label.get("eng") or name
                out.append((g.get("id"), name))
        return sorted(out, key=lambda x: str(x[1]).lower())

    # ----------------------------------------------------------- search
    def search_records(self, page_size=500, max_records=10000):
        """
        All metadata records (no templates, no sub-templates), as the raw
        ``_source`` dicts of the search index.
        """
        out, start = [], 0
        while start < max_records:
            body = {
                "query": {"bool": {"must": [{"term": {"isTemplate": "n"}}]}},
                "_source": {"includes": SEARCH_FIELDS},
                "from": start, "size": page_size,
                "sort": [{"uuid": "asc"}],
            }
            r = self._request("POST", "/search/records/_search", json=body,
                              headers={"Content-Type": "application/json"})
            if r.status_code != 200:
                raise RuntimeError(self._http_error(r))
            hits = (r.json() or {}).get("hits", {}).get("hits", [])
            out.extend(h.get("_source", {}) for h in hits)
            if len(hits) < page_size:
                break
            start += page_size
        return out

    def find_by_uuid(self, uuid):
        body = {"query": {"term": {"uuid": uuid}},
                "_source": {"includes": SEARCH_FIELDS}, "size": 1}
        r = self._request("POST", "/search/records/_search", json=body,
                          headers={"Content-Type": "application/json"})
        if r.status_code != 200:
            return None
        hits = (r.json() or {}).get("hits", {}).get("hits", [])
        return hits[0].get("_source") if hits else None

    # ---------------------------------------------------------- records
    def get_record_xml(self, uuid):
        r = self._request("GET", f"/records/{_seg(uuid)}/formatters/xml",
                          headers={"Accept": "application/xml"})
        if r.status_code != 200:
            raise RuntimeError(self._http_error(r))
        return r.content   # bytes, keeps the XML declaration's encoding

    def put_record_xml(self, xml_bytes, group=None, publish=False):
        """
        Insert a record, or replace the one with the same fileIdentifier
        (uuidProcessing=OVERWRITE). Returns (ok, message, uuid).
        """
        params = {"metadataType": "METADATA", "uuidProcessing": "OVERWRITE",
                  "publishToAll": "true" if publish else "false",
                  "rejectIfInvalid": "false"}
        if group not in (None, ""):
            params["group"] = str(group)
        r = self._request("PUT", "/records", params=params, data=xml_bytes,
                          headers={"Content-Type": "application/xml"})
        if r.status_code not in (200, 201):
            return False, self._http_error(r), None
        try:
            data = r.json() or {}
        except ValueError:
            return True, "", None
        errors = data.get("errors") or []
        infos = data.get("metadataInfos") or {}
        uuid = None
        for _id, lst in infos.items():
            for info in lst or []:
                uuid = info.get("uuid") or uuid
        if errors:
            msg = "; ".join(str(e.get("message", e)) for e in errors)[:400]
            return (uuid is not None), msg, uuid
        return True, "", uuid

    def validate(self, uuid):
        """
        Run GeoNetwork's validation (XSD + required schematrons) on the stored
        record; GeoNetwork saves the result as the record's validation status.
        Returns (ok, summary).
        """
        # Not /records/{uuid}/validate/internal: that one validates the copy open
        # in a web-editor session and answers 404 resource_not_found otherwise.
        r = self._request("PUT", "/records/validate", params={"uuids": uuid})
        if r.status_code not in (200, 201):
            return False, self._http_error(r)
        try:
            report = r.json() or {}
        except ValueError:
            return True, ""
        if not report.get("numberOfRecordsProcessed"):
            return False, "not validated: record not found or not editable by this user"
        if not report.get("numberOfInvalidRecords"):
            return True, "valid"
        details = _validation_messages(report)
        return False, f"{len(details)} error(s)" + (": " + " | ".join(details[:6]) if details else "")

    def record_page_url(self, uuid):
        return f"{self.url}/srv/eng/catalog.search#/metadata/{uuid}"

    def record_xml_url(self, uuid):
        return f"{self.api}/records/{uuid}/formatters/xml"


def _validation_messages(report):
    """
    Failed rules of a PUT /records/validate report, as "schematron: message".
    Shape: {"validationErrors": {id: [{"schematron", "messages": {pattern: [msg]}}]}}
    """
    out = []
    for reports in (report.get("validationErrors") or {}).values():
        for rep in reports or []:
            for msgs in (rep.get("messages") or {}).values():
                for msg in msgs or []:
                    out.append(f"{rep.get('schematron')}: {' '.join(str(msg).split())[:200]}")
    return out
