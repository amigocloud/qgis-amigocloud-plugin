"""First-run page inside the panel: log in or paste a token, then pick a project."""
from qgis.PyQt.QtCore import Qt, pyqtSignal
from qgis.PyQt.QtGui import QPixmap
from qgis.PyQt.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QListWidget, QListWidgetItem, QScrollArea,
    QStackedWidget, QVBoxLayout, QWidget)

from . import theme
from ._compat import AmigoError, parse_connection
from .widgets import (
    Notice, ThinProgress, button, field, icon_button, label, literal, plain, set_property,
    tint_buttons)

DEFAULT_HOST = "app.amigocloud.com"
ACCESS = {"R": "view only", "C": "view only in QGIS", "E": "can edit", "A": "administrator"}


def recognise(token_text, link_text):
    """What the two boxes contain: (tone, message). No network."""
    if not token_text.strip() and not link_text.strip():
        return "muted", ""
    try:
        found = parse_connection(token_text, link_text)
    except AmigoError as error:
        if not token_text.strip():
            return "muted", "Now paste your token."
        return "danger", error.message
    words = "Token found, %s." % ACCESS[found.token[0]]
    if found.host != DEFAULT_HOST:
        words += " Server %s." % found.host
    if found.project_id:
        return "accent", words + " Project\u00a0%s." % found.project_id
    return "accent", words + " If it is a project token, add the project link too."


class ConnectPage(QScrollArea):
    submitted = pyqtSignal()

    def __init__(self, controller, parent=None):
        super().__init__(parent)
        self.controller = controller
        self.setWidgetResizable(True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setProperty("kind", "plain")
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.steps = QStackedWidget()
        self.steps.setObjectName("surface")
        self.steps.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.steps.addWidget(self._build_form())
        self.steps.addWidget(self._build_picker())
        self.setWidget(self.steps)

    # --- form ---

    def _build_form(self):
        page = QWidget()
        logo = QLabel()
        ratio = self.devicePixelRatioF()
        picture = QPixmap(str(theme.LOGO)).scaled(
            round(44 * ratio), round(44 * ratio), Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation)
        picture.setDevicePixelRatio(ratio)
        logo.setPixmap(picture)

        self.email = field("name@example.com", "Email")
        self.password = Secret("", "password")
        self.link = field("https://app.amigocloud.com/…", "Project link")
        self.secret = Secret("E:…", "token")
        self.token = self.secret.box

        self.state = label(tone="muted", wrap=True)
        self.problem = Notice(closable=False)
        self.connect_button = button("Log in", "primary", on_click=self.submit)
        self.switch = button("", on_click=lambda: self.use_token(not self.with_token))
        self.cancel_button = button("Cancel", on_click=self.controller.cancel_connect)
        self.form_back = button("Back", on_click=lambda: self._on_form_back())
        self.busy = ThinProgress()
        self.busy.show_percent(-1)

        self.server = label(tone="muted", wrap=True)
        self.forgot, self.where = _rich_label(), _rich_label()
        self.login_box = _group(
            (_caption("Email", self.email), self.email, 12,
             _caption("Password", self.password.box), self.password, self.forgot, self.server))
        self.token_box = _group(
            (_caption("Project link", self.link), self.link,
             label("Open the project in your browser and copy the address.",
                   tone="muted", wrap=True), 12,
             _caption("Token", self.token), self.secret, self.where))

        column = QVBoxLayout(page)
        column.setContentsMargins(16, 24, 16, 16)
        column.setSpacing(4)
        column.addWidget(logo)
        column.addSpacing(8)
        column.addWidget(label("Connect to AmigoCloud", bold=True, scale=1.3, wrap=True))
        column.addWidget(label("Check out datasets, edit them here, and check in your changes.",
                               tone="muted", wrap=True))
        column.addSpacing(8)
        column.addWidget(self.problem)
        column.addSpacing(8)
        column.addWidget(self.login_box)
        column.addWidget(self.token_box)
        column.addSpacing(12)
        column.addWidget(self.state)
        column.addSpacing(4)
        row = QHBoxLayout()
        row.setSpacing(8)
        for one in (self.connect_button, self.cancel_button, self.form_back):
            row.addWidget(one)
        row.addStretch(1)
        column.addLayout(row)
        column.addWidget(self.busy)
        column.addSpacing(16)
        column.addWidget(self.switch)
        column.addStretch(1)

        self.boxes = (self.email, self.password.box, self.link, self.token)
        for box in self.boxes:
            box.textEdited.connect(lambda *_: self.problem.hide())
            box.textChanged.connect(self._check)
            box.returnPressed.connect(self.submit)
        self.token.editingFinished.connect(self._check)
        self.use_token(False)
        return page

    def use_token(self, wanted=True):
        """Which of the two ways to connect the form offers."""
        self.with_token = wanted
        self.login_box.setVisible(not wanted)
        self.token_box.setVisible(wanted)
        self.switch.setText("Use email and password" if wanted
                            else "Use a token instead")
        self.problem.hide()
        self._name_button()
        self._check()

    def _name_button(self, connecting=False):
        idle, busy = ("Connect", "Connecting…") if self.with_token else ("Log in", "Logging in…")
        self.connect_button.setText(busy if connecting else idle)

    def _check(self, *_):
        if not self.with_token:
            self.state.hide()
            self.connect_button.setEnabled(
                bool(self.email.text().strip() and self.password.box.text()))
            return
        tone, words = recognise(self.token.text(), self.link.text())
        if tone == "danger" and self.token.hasFocus() and len(self.token.text().strip()) < 40:
            tone, words = "muted", ""  # still typing: not a mistake yet
        self.state.setText(words)
        self.state.setVisible(bool(words))
        set_property(self.state, "tone", tone)
        self.connect_button.setEnabled(tone == "accent")

    def forget_secrets(self):
        """Connected: neither token nor password may stay in the form."""
        self.secret.forget()
        self.password.forget()

    def submit(self):
        if not self.connect_button.isEnabled():
            return
        self.submitted.emit()
        if self.with_token:
            self.controller.connect_to(self.token.text(), self.link.text())
        else:
            self.controller.log_in(self.email.text().strip(), self.password.box.text())

    def prepare(self):
        """Before the form is shown to replace a connection."""
        self.use_token(self.controller.uses_token)
        self.link.setText(self.controller.project_link())
        self.email.setText(self.controller.login_email)

    def focus_first(self):
        """Go to the first box that still needs something."""
        boxes = self.boxes[2:] if self.with_token else self.boxes[:2]
        next((box for box in boxes if not box.text()), boxes[-1]).setFocus()

    def show_form(self, connecting=False, problem="", on_back=None):
        """``on_back`` leaves the form, if there is something to go back to."""
        self._on_form_back = on_back
        self.cancel_button.setVisible(connecting)
        self.form_back.setVisible(on_back is not None and not connecting)
        self.steps.setCurrentIndex(0)
        for box in self.boxes:
            box.setEnabled(not connecting)
        self.switch.setVisible(not connecting)
        host = self.controller.login_host
        self.server.setText("" if host == DEFAULT_HOST else "Server %s." % host)
        self.server.setVisible(host != DEFAULT_HOST)
        self._show_links()
        self.problem.hide()
        self._check()
        self.busy.setVisible(connecting)
        if connecting:
            self.connect_button.setEnabled(False)
            theme.later(self, lambda: self.ensureWidgetVisible(self.cancel_button))
        self._name_button(connecting)
        if problem:
            self.problem.show_message("Could not connect", problem, "danger")

    # --- project picker ---

    def _build_picker(self):
        page = QWidget()
        self.filter = field("Search projects", "Search projects")
        self.filter.textChanged.connect(self._filter_projects)
        self.projects = QListWidget()
        self.projects.setAccessibleName("Projects")
        self.projects.setTextElideMode(Qt.TextElideMode.ElideRight)
        self.projects.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.projects.itemActivated.connect(lambda *_: self.choose())
        self.projects.currentItemChanged.connect(
            lambda item, _: self.choose_button.setEnabled(item is not None))
        self.choose_button = button("Open project", "primary", on_click=self.choose)
        self.back = button("Back", on_click=lambda: self._on_back())
        column = QVBoxLayout(page)
        column.setContentsMargins(16, 20, 16, 16)
        column.setSpacing(8)
        column.addWidget(label("Choose a project", bold=True, scale=1.3))
        column.addWidget(self.filter)
        column.addWidget(self.projects, 1)
        row = QHBoxLayout()
        row.addWidget(self.back)
        row.addStretch(1)
        row.addWidget(self.choose_button)
        column.addLayout(row)
        return page

    def show_projects(self, projects, on_back=None):
        self._on_back = on_back or self.controller.disconnect_account
        self.steps.setCurrentIndex(1)
        self.projects.clear()
        for project in sorted(projects, key=lambda p: plain(_field(p, "name"))):
            item = QListWidgetItem(theme.icon("map"), _field(project, "name"))
            item.setToolTip(literal(_field(project, "name")))
            item.setData(Qt.ItemDataRole.UserRole, _field(project, "id"))
            self.projects.addItem(item)
        self._filter_projects(self.filter.text())

    def _filter_projects(self, text):
        words = plain(text).split()
        first = None
        for i in range(self.projects.count()):
            item = self.projects.item(i)
            item.setHidden(not all(word in plain(item.text()) for word in words))
            if first is None and not item.isHidden():
                first = item
        self.projects.setCurrentItem(first)

    def choose(self):
        item = self.projects.currentItem()
        if item is not None:
            self.controller.select_project(item.data(Qt.ItemDataRole.UserRole))

    def retint(self):
        tint_buttons(self)
        self.problem.retint()
        self._show_links()
        for i in range(self.projects.count()):
            self.projects.item(i).setIcon(theme.icon("map"))

    def _show_links(self):
        colour = theme.colors().accent.name()
        self.where.setText(
            'Create one on your <a href="https://%s/accounts/tokens" style="color:%s">AmigoCloud '
            'tokens page</a>, or ask the project administrator for a project token. QGIS keeps it '
            'encrypted, and may ask you for a master password.' % (DEFAULT_HOST, colour))
        self.forgot.setText(
            'Your password is not saved. QGIS keeps you logged in, encrypted, and may ask you for '
            'a master password. <a href="https://%s/accounts/password/reset" style="color:%s">'
            'Forgot your password?</a>' % (self.controller.login_host, colour))


class Secret(QWidget):
    """A box for something nobody should read over your shoulder, with an eye."""

    def __init__(self, placeholder, name):
        super().__init__()
        self._name = name
        self.box = field(placeholder, name.capitalize())
        self.box.setClearButtonEnabled(False)
        self.box.setEchoMode(QLineEdit.EchoMode.Password)
        self.reveal = icon_button("eye", "Show the " + name, self.toggle)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(4)
        row.addWidget(self.box, 1)
        row.addWidget(self.reveal)

    def toggle(self):
        hidden = self.box.echoMode() == QLineEdit.EchoMode.Password
        self.box.setEchoMode(QLineEdit.EchoMode.Normal if hidden else QLineEdit.EchoMode.Password)
        self.reveal.setToolTip(("Hide the " if hidden else "Show the ") + self._name)
        self.reveal.setAccessibleName(self.reveal.toolTip())

    def forget(self):
        self.box.clear()
        if self.box.echoMode() != QLineEdit.EchoMode.Password:
            self.toggle()


def _caption(text, box):
    result = label(text, bold=True)
    result.setBuddy(box)
    return result


def _rich_label():
    result = QLabel()
    result.setWordWrap(True)
    result.setProperty("tone", "muted")
    result.setOpenExternalLinks(True)
    result.setTextFormat(Qt.TextFormat.RichText)
    result.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
    return result


def _group(parts):
    """Widgets one below the other; a number is extra space."""
    result = QWidget()
    column = QVBoxLayout(result)
    column.setContentsMargins(0, 0, 0, 0)
    column.setSpacing(4)
    for part in parts:
        if isinstance(part, int):
            column.addSpacing(part)
        else:
            column.addWidget(part)
    return result


def _field(project, name):
    return project[name] if isinstance(project, dict) else getattr(project, name)
