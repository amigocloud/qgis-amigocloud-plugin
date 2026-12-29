"""Which AmigoCloud project the user is connected to.

Host, project id and the email of a login are ordinary QGIS settings. The token,
or the two tokens of a login, go into the QGIS authentication store, which is encrypted with the user's master password; the
settings only keep the id of that entry. Main thread only: QGIS may ask the
user for the master password.
"""
from qgis.core import QgsApplication, QgsAuthMethodConfig, QgsSettings
from qgis.PyQt.QtCore import QSettings

from ._compat import errors, links, login

_PREFIX = "amigocloud/"
_KEYS = ("host", "project_id", "project_name", "authcfg", "email")
_OLD_KEYS = ("tokenValue", "urlValue", "projectIdValue", "datasetIdValue", "nameValue")


class ConnectionSettings:
    # The token of version 0.x is still in its settings file, as plain text.
    unprotected = False

    def saved(self):
        """(host, project_id) of the last connection, without touching the token."""
        host = self._get("host")
        project = self._get("project_id")
        return host, (int(project) if project.isdigit() else None)

    def load(self):
        """The saved Connection, or None. Raises AuthError if QGIS won't open the token."""
        authcfg = self._get("authcfg")
        if not authcfg:
            return self._migrate()
        manager = QgsApplication.authManager()
        if authcfg not in manager.configIds():
            return None
        ok, config = _result(manager.loadAuthenticationConfig(
            authcfg, QgsAuthMethodConfig(), True))
        token = config.config("token") if ok and config else ""
        if not token:
            what, instead = (("login", "log in again") if self.email()
                             else ("token", "paste the token again"))
            raise errors.AuthError(
                "QGIS keeps your AmigoCloud %s behind your master password. "
                "Enter the master password to connect, or %s." % (what, instead),
                code="password")
        host, project = self.saved()
        refresh = config.config("refresh")
        if refresh:
            return links.Connection(host, project_id=project, login=login.Login(
                self.email(), token, refresh, config.config("renew_at") or 0))
        return links.Connection(host, token, project)

    def save(self, connection, project_name=""):
        """Remember the connection. False: it is only kept for this session."""
        self._set("host", connection.host)
        self._set("email", connection.login.email if connection.login else "")
        self.save_project(connection.project_id, project_name)
        return self._store(connection)

    def save_renewed(self, connection):
        """Store the new tokens of a login, if it is stored at all."""
        if self._get("authcfg"):
            self._store(connection)

    def email(self):
        """Of the login that is saved; "" for a token."""
        return self._get("email")

    def save_project(self, project_id, project_name):
        self._set("project_id", "" if project_id is None else str(project_id))
        self._set("project_name", project_name)

    def project_name(self):
        return self._get("project_name")

    def clear(self):
        authcfg = self._get("authcfg")
        manager = QgsApplication.authManager()
        if authcfg and authcfg in manager.configIds():
            manager.removeAuthenticationConfig(authcfg)
        for key in _KEYS:
            QgsSettings().remove(_PREFIX + key)
        self.forget_old()

    # Columns the user chose to keep only in the local copy.

    def kept_columns(self, path):
        return list(QgsSettings().value(_PREFIX + "keep_local/" + _slug(path), []) or [])

    def keep_column(self, path, name):
        names = sorted(set(self.kept_columns(path)) | {name})
        QgsSettings().setValue(_PREFIX + "keep_local/" + _slug(path), names)

    def forget_columns(self, path):
        QgsSettings().remove(_PREFIX + "keep_local/" + _slug(path))

    # ---

    @staticmethod
    def _get(key):
        return str(QgsSettings().value(_PREFIX + key, "") or "")

    @staticmethod
    def _set(key, value):
        QgsSettings().setValue(_PREFIX + key, value)

    def _store(self, connection):
        secrets = {"token": connection.token}
        if connection.login:
            secrets = {"token": connection.login.access, "refresh": connection.login.refresh,
                       "renew_at": "%d" % connection.login.renew_at}
        manager = QgsApplication.authManager()
        if manager.isDisabled():
            return False
        old = self._get("authcfg")
        config = QgsAuthMethodConfig("EsriToken")
        config.setName("AmigoCloud")
        for name, value in secrets.items():
            config.setConfig(name, value)
        if old and old in manager.configIds():
            config.setId(old)
            ok = _result(manager.updateAuthenticationConfig(config))[0]
        else:
            ok, stored = _result(manager.storeAuthenticationConfig(config))
            if ok:
                self._set("authcfg", (stored or config).id())
        if ok:
            self.forget_old()
        elif old:       # never pair the token of another connection with this one
            manager.removeAuthenticationConfig(old)
            self._set("authcfg", "")
        return bool(ok)

    # Version 0.x kept the token as plain text in its own settings file.

    def _migrate(self):
        old = QSettings("AmigoCloud", "QGIS.Plugin")
        token = str(old.value("tokenValue", "") or "").strip()
        if not token:
            return None
        project = str(old.value("projectIdValue", "") or "").strip()
        url = str(old.value("urlValue", "") or "").strip()
        link = url.split("/api/")[0].rstrip("/") if url else ""
        if project.isdigit():
            link = "%s/projects/%s" % (link, project) if link else project
        try:
            connection = links.parse_connection(token, link)
        except errors.AmigoError:
            return None     # not usable; the user will be asked to connect
        # The old copy is removed by _store, once the new one is safe.
        self.unprotected = not self.save(connection)
        return connection

    def forget_old(self):
        self.unprotected = False
        old = QSettings("AmigoCloud", "QGIS.Plugin")
        for key in _OLD_KEYS:
            old.remove(key)


def _result(answer):
    """PyQt returns (ok, config) for C++ methods with an output argument."""
    return answer if isinstance(answer, tuple) else (answer, None)


def _slug(path):
    return str(path).replace("\\", "/").strip("/").replace("/", "|")
