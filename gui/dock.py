"""The AmigoCloud panel."""
from qgis.PyQt.QtCore import Qt, QTimer
from qgis.PyQt.QtGui import QPixmap
from qgis.PyQt.QtWidgets import (
    QDockWidget, QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu, QStackedWidget, QVBoxLayout,
    QWidget)

from . import theme, widgets
from ._compat import AmigoError
from .card import AREA_TIP, CHECK_OUT_TIP, DatasetCard, can_be_picked, linked_words
from .checkin_dialog import CheckinDialog, headline
from .conflict_dialog import ConflictDialog
from .connect_page import ConnectPage
from .widgets import (
    OWN_COLUMNS_LOST, ElidedLabel, IconLabel, Notice, ThinProgress, ago, button, change_words,
    field, has_own_columns, icon_button, label, literal, names_words, plain, plain_scroll_area,
    plural, save_first, set_property, size, split_button, tick_box, tint_buttons)

PERMISSIONS = {"READ": "can view", "COLLECT": "view only in QGIS", "EDIT": "can edit",
               "ADMIN": "administrator"}


class Section(QWidget):
    """A heading with a count, and the cards below it."""

    def __init__(self, title, action=None):
        super().__init__()
        self.heading = QFrame()
        self.heading.setObjectName("section")
        self.heading.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.title = label(title, bold=True)
        self.count = label(tone="muted")
        row = QHBoxLayout(self.heading)
        row.setContentsMargins(12, 6, 12, 6)
        row.addWidget(self.title)
        row.addStretch(1)
        if action is not None:
            row.addWidget(action)
            row.addSpacing(6)
        row.addWidget(self.count)
        self.hint = label(tone="muted", scale=0.92, wrap=True)
        self.hint.setContentsMargins(12, 10, 12, 12)
        self.hint.hide()
        self.cards = QVBoxLayout()
        self.cards.setSpacing(0)
        column = QVBoxLayout(self)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        column.addWidget(self.heading)
        column.addWidget(self.hint)
        column.addLayout(self.cards)


class MessagePage(QWidget):
    """The empty, loading and no-match states."""

    def __init__(self):
        super().__init__()
        self.setObjectName("surface")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self._icon = "cloud"
        self.icon = IconLabel(size=32)
        self.title = label(bold=True, scale=1.1, wrap=True)
        self.text = label(tone="muted", wrap=True)
        self.bar = ThinProgress()
        self.bar.show_percent(-1)
        self.bar.setFixedWidth(120)
        self.action = button("", on_click=lambda: self._on_action())
        column = QVBoxLayout(self)
        column.setContentsMargins(24, 24, 24, 24)
        column.setSpacing(8)
        column.addStretch(2)
        for widget in (self.icon, self.title, self.text, self.bar, self.action):
            if widget in (self.title, self.text):
                widget.setAlignment(Qt.AlignmentFlag.AlignHCenter)
                column.addWidget(widget)
            else:
                column.addWidget(widget, 0, Qt.AlignmentFlag.AlignHCenter)
        column.addStretch(3)

    def show_message(self, icon, title, text="", action="", on_action=None, loading=False):
        self._icon, self._on_action = icon, on_action
        self.retint()
        self.title.setText(title)
        self.text.setText(text)
        self.text.setVisible(bool(text))
        self.bar.setVisible(loading)
        self.action.setText(action)
        self.action.setVisible(bool(action))

    def retint(self):
        self.icon.show_icon(self._icon)


class PickBar(QFrame):
    """Below the list while several datasets are being chosen."""

    def __init__(self, on_all, on_start, on_cancel):
        super().__init__()
        self._on_start = on_start
        self.setObjectName("footer")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        self.all = tick_box("Select all", lambda: on_all(self.all.isChecked()))
        self.count = label(tone="muted")
        self.start = button("Check out", "primary", CHECK_OUT_TIP, lambda: on_start(False))
        set_property(self.start, "joined", "true")
        self.split = split_button("Other ways to check out", lambda: self.menu().popup(
            self.split.mapToGlobal(self.split.rect().topLeft())))
        self.cancel = button("Cancel", on_click=on_cancel)
        top = QHBoxLayout()
        top.addWidget(self.all)
        top.addStretch(1)
        top.addWidget(self.count)
        buttons = QHBoxLayout()
        buttons.setSpacing(0)
        buttons.addWidget(self.start)
        buttons.addWidget(self.split)
        buttons.addSpacing(8)
        buttons.addWidget(self.cancel)
        buttons.addStretch(1)
        column = QVBoxLayout(self)
        column.setContentsMargins(12, 8, 12, 10)
        column.setSpacing(8)
        column.addLayout(top)
        column.addLayout(buttons)
        self.areas = False
        self.hide()

    def show_picked(self, picked, seen, seen_picked, areas):
        """``seen``: how many datasets the search leaves in the list. ``areas``: some of
        the chosen ones are on the map."""
        self.areas = areas
        self.all.setText("Select all")
        self.all.setTristate(0 < seen_picked < seen)
        self.all.setCheckState(
            Qt.CheckState.Checked if seen and seen_picked == seen else
            Qt.CheckState.PartiallyChecked if seen_picked else Qt.CheckState.Unchecked)
        self.all.setEnabled(bool(seen))
        self.count.setText("%s selected" % format(picked, ","))
        self.start.setText("Check out %s" % format(picked, ",") if picked else "Check out")
        self.start.setAccessibleName("Check out %s" % plural(picked, "dataset"))
        self.start.setEnabled(bool(picked))
        self.split.setEnabled(bool(picked))

    def menu(self):
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        for icon, text, tip, area in (
                ("download", "Everything", CHECK_OUT_TIP, False),
                ("area", "Only the area in the map", AREA_TIP, True)):
            item = menu.addAction(theme.icon(icon), text)
            item.setToolTip(literal(tip))
            item.setEnabled(self.areas or not area)
            item.triggered.connect(lambda *_, area=area: self._on_start(area))
        return menu


class ListPage(QWidget):
    """Header, messages, search, the dataset list and the footer."""

    def __init__(self, controller, on_menu):
        super().__init__()
        self.controller = controller
        self.cards = {}
        self.picked = None      # ids, while several datasets are being chosen

        logo = QLabel()
        picture = QPixmap(str(theme.LOGO))
        ratio = self.devicePixelRatioF()
        picture = picture.scaled(round(32 * ratio), round(32 * ratio),
                                 Qt.AspectRatioMode.KeepAspectRatio,
                                 Qt.TransformationMode.SmoothTransformation)
        picture.setDevicePixelRatio(ratio)
        logo.setPixmap(picture)
        self.project = ElidedLabel(bold=True)
        self.account = ElidedLabel(tone="muted", scale=0.92)
        self.refresh = icon_button("refresh", "Check for updates now", controller.refresh)
        self.menu_button = icon_button("more", "Project and account", on_menu)
        names = QVBoxLayout()
        names.setSpacing(0)
        names.addWidget(self.project)
        names.addWidget(self.account)
        header = QHBoxLayout()
        header.setSpacing(4)
        header.addWidget(logo)
        header.addSpacing(6)
        header.addLayout(names, 1)
        header.addWidget(self.refresh)
        header.addWidget(self.menu_button)

        self.search = field("Search datasets", "Search datasets")
        self.search_icon = self.search.addAction(
            theme.icon("search"), QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(self.apply_filter)
        self.search.returnPressed.connect(self.focus_first)

        bar = QFrame()
        bar.setObjectName("bar")
        bar.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        column = QVBoxLayout(bar)
        column.setContentsMargins(12, 10, 8, 10)
        column.setSpacing(10)
        column.addLayout(header)
        search_row = QHBoxLayout()
        search_row.setContentsMargins(0, 0, 4, 0)
        search_row.addWidget(self.search)
        column.addLayout(search_row)

        self.offline = Notice(closable=False)
        self.offline.ICONS = dict(Notice.ICONS, warning="offline")
        self.notice = Notice()

        self.mine = Section("Checked out")
        self.mine.hint.setText(
            "Nothing here yet. Check out a dataset to edit it like any other layer. Other people "
            "can keep editing it on AmigoCloud, and you can get their changes at any time.")
        self.pick_button = button("Select several", on_click=self.start_picking,
                                  tooltip="Choose datasets to check out together")
        self.others = Section("Available", self.pick_button)
        self.pick_bar = PickBar(self.pick_all, self.check_out_picked, self.stop_picking)
        self.list = QFrame()
        self.list.setObjectName("surface")
        self.list.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        content = QVBoxLayout(self.list)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(0)
        content.addWidget(self.mine)
        content.addWidget(self.others)
        content.addStretch(1)
        self.scroll = plain_scroll_area()
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.scroll.setWidget(self.list)

        self.message = MessagePage()
        self.body = QStackedWidget()
        self.body.addWidget(self.scroll)
        self.body.addWidget(self.message)

        self.footer = ElidedLabel(tone="muted", scale=0.92)
        foot = QFrame()
        foot.setObjectName("footer")
        foot.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
        foot_row = QHBoxLayout(foot)
        foot_row.setContentsMargins(12, 5, 12, 5)
        foot_row.addWidget(self.footer)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(bar)
        layout.addWidget(self.offline)
        layout.addWidget(self.notice)
        layout.addWidget(self.body, 1)
        layout.addWidget(self.pick_bar)
        layout.addWidget(foot)

    # --- content ---

    def show_connection(self, problem, on_change):
        controller = self.controller
        loading = controller.connection_state == "connecting"
        self.project.setText(controller.project_name or "AmigoCloud")
        access = PERMISSIONS.get(controller.permission, "")
        self.account.setText(", ".join(x for x in (controller.identity_label, access) if x))
        self.refresh.setEnabled(not loading)
        if controller.connection_state == "error":
            title, *actions = {
                "token": ("Your token was not accepted", "Enter a new token", on_change),
                "login": ("You are not logged in", "Log in", on_change),
                "password": ("Not connected", "Enter master password", controller.refresh,
                             "Paste the token again" if controller.uses_token
                             else "Log in again", on_change),
            }.get(controller.problem, ("Can't reach AmigoCloud", "Try again", controller.refresh))
            self.offline.show_message(
                title, (problem + "\n" if problem else "")
                + "You can keep editing what you have checked out.", "warning", *actions)
        else:
            self.offline.hide()
        self.show_footer()

    def show_rows(self, on_request, on_move):
        controller = self.controller
        rows = {row.id: row for row in controller.datasets()}
        for ds in [ds for ds in self.cards if ds not in rows]:
            card = self.cards.pop(ds)
            card.setParent(None)
            card.deleteLater()
        ordered = sorted(rows.values(), key=lambda row: (plain(row.name), row.id))
        for section, wanted in ((self.mine, True), (self.others, False)):
            position = 0
            for row in ordered:
                if bool(row.checked_out) != wanted:
                    continue
                card = self.cards.get(row.id)
                if card is None:
                    card = self.cards[row.id] = DatasetCard(row.id)
                    card.requested.connect(on_request)
                    card.moved.connect(on_move)
                    card.picked.connect(self._on_picked)
                card.show_row(row)
                if section.cards.indexOf(card) != position:
                    section.cards.insertWidget(position, card)
                position += 1
        self.apply_filter()

    def show_row(self, ds):
        """Refresh one card. False when it has to move to another section."""
        card = self.cards.get(ds)
        row = next((r for r in self.controller.datasets() if r.id == ds), None)
        if card is None or row is None or bool(row.checked_out) != bool(card.row.checked_out):
            return False
        card.show_row(row)
        if self.picked is not None and not can_be_picked(row):
            self.picked.discard(ds)
        self._show_picked()
        return True

    # --- choosing several ---

    def _can_pick(self):
        return [card for card in self.cards.values() if can_be_picked(card.row)]

    def start_picking(self):
        self.picked = set()
        self.apply_filter()
        self.focus_first()

    def stop_picking(self):
        self.picked = None
        self.apply_filter()

    def pick_all(self, on):
        """Tick or untick what the search leaves in the list; the rest stays as it is."""
        seen = {card.ds for card in self._can_pick() if not card.isHidden()}
        self.picked = self.picked | seen if on else self.picked - seen
        self._show_picked()

    def _on_picked(self, ds, on):
        if self.picked is not None:
            (self.picked.add if on else self.picked.discard)(ds)
            self._show_picked()

    def check_out_picked(self, area_only):
        order = sorted(self.picked, key=lambda ds: (plain(self.cards[ds].row.name), ds))
        self.stop_picking()
        self.notice.hide()
        self.controller.check_out_several(order, area_only)

    def _show_picked(self):
        picking, able = self.picked is not None, self._can_pick()
        for card in self.cards.values():
            card.pick(picking, picking and card.ds in self.picked)
        self.pick_button.setVisible(not picking and len(able) > 1)
        self.pick_bar.setVisible(picking)
        if picking:
            seen = {card.ds for card in able if not card.isHidden()}
            self.pick_bar.show_picked(
                len(self.picked), len(seen), len(seen & self.picked),
                any(self.cards[ds].row.geo != "table" for ds in self.picked))

    def apply_filter(self, *_):
        words = plain(self.search.text()).split()
        shown = {self.mine: 0, self.others: 0}
        picking = self.picked is not None
        if picking:
            self.picked &= {card.ds for card in self._can_pick()}
            if not self._can_pick():
                self.picked, picking = None, False      # nothing left to choose from
        for card in self.cards.values():
            name = plain(card.row.name)
            match = all(word in name for word in words) and not (
                picking and card.row.checked_out)
            card.setVisible(match)
            shown[self.mine if card.row.checked_out else self.others] += match
        for section, count in shown.items():
            section.count.setText(format(count, ","))
            section.setVisible(count > 0)
        self._show_picked()
        if not words and self.cards and not shown[self.mine] and not picking:
            self.mine.setVisible(True)
            self.mine.count.setText("")
        self.mine.hint.setVisible(not words and not shown[self.mine])
        self._show_body(words, sum(shown.values()))

    def _show_body(self, words, matches):
        if matches:
            self.body.setCurrentWidget(self.scroll)
            return
        if self.cards and words:
            self.message.show_message(
                "search", "No dataset matches “%s”" % self.search.text().strip(),
                "", "Clear search", self.search.clear)
        elif self.controller.connection_state == "connecting":
            self.message.show_message("cloud", "Loading datasets…", loading=True)
        elif self.controller.connection_state == "error":
            self.message.show_message("offline", "No datasets to show",
                                      "The list appears here once you are connected.")
        else:
            self.message.show_message(
                "cloud", "No datasets yet",
                "Add one to the project on AmigoCloud, then check again.",
                "Check again", self.controller.refresh)
        self.body.setCurrentWidget(self.message)

    def show_footer(self):
        state, checked_at = self.controller.connection_state, self.controller.checked_at
        off = "Offline" if self.controller.problem == "offline" else "Not connected"
        if state == "connecting":
            self.footer.setText("Checking AmigoCloud…")
        elif checked_at:
            self.footer.setText((off + ". Last checked %s" if state == "error"
                                 else "Checked for updates %s") % ago(checked_at))
        else:
            self.footer.setText(off if state == "error" else "Not checked yet")

    def show_time(self):
        """The minute passed: 'checked 2 min ago' is now 3."""
        self.show_footer()
        for card in self.cards.values():
            if card.status.kind == "current":
                card.show_row(card.row)

    # --- keyboard and menu ---

    def visible_cards(self):
        result = []
        for section in (self.mine, self.others):
            for i in range(section.cards.count()):
                card = section.cards.itemAt(i).widget()
                if not card.isHidden():
                    result.append(card)
        return result

    def focus_card(self, card):
        card.setFocus(Qt.FocusReason.TabFocusReason)
        self.scroll.ensureWidgetVisible(card, 0, 8)

    def focus_first(self):
        cards = self.visible_cards()
        if cards:
            self.focus_card(cards[0])

    def move_focus(self, card, step):
        cards = self.visible_cards()
        index = cards.index(card) + step
        if index < 0:
            self.search.setFocus(Qt.FocusReason.BacktabFocusReason)
        elif index < len(cards):
            self.focus_card(cards[index])

    def retint(self):
        tint_buttons(self)
        self.search_icon.setIcon(theme.icon("search"))
        self.message.retint()
        self.notice.retint()
        self.offline.retint()
        for card in self.cards.values():
            card.show_row(card.row, redraw=True)


class AmigoDock(theme.Themed, QDockWidget):
    """The panel. Everything it knows comes from the controller."""

    def __init__(self, controller, parent=None):
        super().__init__("AmigoCloud", parent)
        self.setObjectName("AmigoCloudDock")
        self.setAllowedAreas(Qt.DockWidgetArea.LeftDockWidgetArea
                             | Qt.DockWidgetArea.RightDockWidgetArea)
        self.controller = controller
        self.dialogs = {}
        self._problem = ""
        self._submitted = False
        self._changing = False      # the form was opened to replace the connection
        self._warned = self._shown = False

        self.list_page = ListPage(controller, self._open_menu)
        self.connect_page = ConnectPage(controller)
        self.connect_page.submitted.connect(self._on_submitted)
        self.waiting = MessagePage()
        self.waiting.show_message("cloud", "Connecting to AmigoCloud…", loading=True)
        self.pages = QStackedWidget()
        for page in (self.list_page, self.connect_page, self.waiting):
            self.pages.addWidget(page)
        self.pages.setMinimumWidth(260)
        self.setWidget(self.pages)

        controller.connectionChanged.connect(self._on_connection)
        controller.datasetsChanged.connect(self._on_datasets)
        controller.datasetChanged.connect(self._on_dataset)
        controller.progress.connect(self._on_progress)
        controller.operationFinished.connect(self._on_finished)
        controller.failed.connect(self._on_failed)
        controller.severalFinished.connect(self._on_several)
        self.clock = QTimer(self)
        self.clock.setInterval(30000)
        self.clock.timeout.connect(self._on_clock)
        self.clock.start()
        self.apply_theme()
        self._on_connection()

    def showEvent(self, event):
        super().showEvent(event)
        if not self._shown:
            # In QGIS (3.40, Qt 5) the widgets made before the panel was added to the
            # main window show without our style until it is set again. Tests with a
            # plain window do not show this: check it in QGIS itself.
            self._shown = True
            self.setStyleSheet(self.styleSheet())

    # --- what the controller says ---

    def _on_connection(self):
        controller = self.controller
        state = controller.connection_state
        if state in ("ready", "none"):
            self._problem = ""
        typing = self._changing and not self._submitted
        if state == "ready" and not typing:
            self._submitted = self._changing = False
            self.connect_page.forget_secrets()
        if state in ("none", "connecting"):
            for dialog in list(self.dialogs.values()):
                dialog.close()      # nobody will tell it how its work ended
        if controller.project_name and typing:
            self.list_page.show_connection(self._problem, self.change_connection)
            self._show_rows()
        elif controller.project_name:
            if self.connect_page.isAncestorOf(self.focusWidget() or self):
                self.list_page.search.setFocus()
            self.pages.setCurrentWidget(self.list_page)
            self.list_page.show_connection(self._problem, self.change_connection)
            self._show_rows()
            if state == "ready" and controller.token_unprotected and not self._warned:
                self._warned = True
                self.list_page.notice.show_message(
                    "Your token is not protected",
                    "An old version of this plugin saved it as plain text on this computer. To "
                    "protect it, enter your QGIS master password the next time QGIS starts. Or "
                    "remove that copy now, and paste the token again next time.", "warning",
                    "Remove the copy", controller.forget_old_token)
        elif controller.projects():
            self.connect_page.show_projects(controller.projects())
            self.pages.setCurrentWidget(self.connect_page)
        elif state == "connecting" and not self._submitted:
            self.pages.setCurrentWidget(self.waiting)
        else:
            self.connect_page.show_form(connecting=state == "connecting",
                                        problem=self._problem if state == "error" else "",
                                        on_back=self._leave_form if self._changing else None)
            self.pages.setCurrentWidget(self.connect_page)

    def _on_submitted(self):
        self._submitted = True
        self._problem = ""

    def change_connection(self):
        """The connect form, to log in again or replace the token."""
        self._changing, self._submitted = True, False
        self.connect_page.prepare()
        self.connect_page.show_form(on_back=self._leave_form)
        self.pages.setCurrentWidget(self.connect_page)
        self.connect_page.focus_first()

    def _leave_form(self):
        self._changing = self._submitted = False
        self.connect_page.forget_secrets()
        if self.controller.project_name:
            self._on_connection()
        else:       # another token was tried: go back to the saved connection
            self.controller.cancel_connect()

    def _on_datasets(self):
        if self.controller.connection_state == "ready":
            here = {row.id for row in self.controller.datasets()}
            for dialog in [d for ds, d in self.dialogs.items() if ds not in here]:
                dialog.close()  # it belongs to the project that was open before
        self.list_page.show_footer()
        self._show_rows()

    def _show_rows(self):
        self.list_page.show_rows(self.run, self.list_page.move_focus)

    def _on_dataset(self, ds):
        if not self.list_page.show_row(ds):
            self._show_rows()

    def _on_progress(self, ds, percent, text):
        card = self.list_page.cards.get(ds)
        if card and card.status.kind == "busy":
            card.show_progress(percent, text)

    def _on_clock(self):
        if self.isVisible():
            self.list_page.show_time()

    def _on_failed(self, ds, title, message):
        if ds == 0:
            self._problem = message or title
            if self.controller.project_name:
                if self.controller.connection_state == "error":
                    self.list_page.show_connection(self._problem, self.change_connection)
                else:
                    self.list_page.notice.show_message(title, message, "warning")
            elif self.controller.connection_state != "ready":
                self._submitted = False
                self.connect_page.show_form(
                    problem=self._problem, on_back=self._leave_form if self._changing else None)
                self.pages.setCurrentWidget(self.connect_page)
        elif not self._dialog_open(ds):
            # The card may be about to show the same problem: say it only once.
            theme.later(self, lambda: self._show_failure(ds, title, message))

    def _show_failure(self, ds, title, message):
        row = self._row(ds)
        if row is None or not row.error:
            self.list_page.notice.show_message(title, message, "danger")

    def _on_finished(self, ds, kind, result):
        row = self._row(ds)
        if row is None or self._dialog_open(ds):
            return
        notice = self.list_page.notice
        if kind == "check_out" and row.checked_out:
            if row.area_only and result == 0:
                notice.show_message(
                    "There is nothing in this area of the map",
                    "Your copy of %s is empty. Remove it, then check out everything or another "
                    "area." % row.name, "warning", "Remove the empty copy",
                    lambda: self.run(ds, "remove"))
                return
            text = ("Edit it like any other layer. When you are done, check in your changes from "
                    "here." if row.can_edit else
                    "You can view it in the map. Your access does not include editing it here.")
            if row.area_only:
                text = "%s in this area of the map. %s" % (plural(size(result), "row"), text)
            if row.linked:
                notice.show_message(
                    "%s is checked out" % row.name, "%s Its rows are linked with %s." % (
                        text, names_words(row.linked)),
                    "accent", linked_words(row), lambda: self.run(ds, "check_out_linked"))
                return
            notice.show_message("%s is checked out" % row.name, text)
        elif kind == "get_updates" and result is not None:
            title, text, tone = updates_message(row.name, result)
            if size(result.conflicts):
                notice.show_message(title, text, tone, "Resolve",
                                    lambda: self.run(ds, "resolve"))
            else:
                notice.show_message(title, text, tone)
        elif kind == "check_in" and result is not None:
            # The review window was closed while the changes were being sent.
            title = "%s: %s" % (row.name, headline(result))
            left = sum(map(size, (result.rejected, result.unknown, result.not_sent)))
            if size(result.conflicts):
                notice.show_message(title, "%s to resolve." % plural(
                    size(result.conflicts), "conflict"), "warning", "Resolve",
                    lambda: self.run(ds, "resolve"))
            elif left:
                notice.show_message(title, "%s not sent, not accepted or not confirmed. Nothing "
                                    "is lost." % plural(left, "change"), "warning", "Review",
                                    lambda: self.run(ds, "check_in"))
            elif result.set_aside:
                notice.show_message(title, "%s in columns that AmigoCloud sets itself could not "
                                    "be saved." % plural(len(result.set_aside), "edit"), "warning")
            else:
                notice.show_message(title)

    def _on_several(self, result):
        """Several datasets were checked out in one go."""
        names = {row.id: row.name for row in self.controller.datasets()}

        def words(ids):
            return names_words(sorted((names[ds] for ds in ids if ds in names), key=plain))
        done, lines = size(result.done), []
        if done:
            lines.append("Edit them like any other layer. When you are done, check in your "
                         "changes from here.")
        if result.empty:
            lines.append("Nothing in this area of the map: %s." % words(result.empty))
        if result.failed:
            lines.append("Not checked out: %s. The reason is shown on %s." % (
                words(result.failed), "each one" if len(result.failed) > 1 else "it"))
        if result.problem and result.stopped:
            lines.append("Not started: %s." % words(result.stopped))
        if not done and not lines:
            return      # the user stopped all of them
        self.list_page.notice.show_message(
            "%s checked out" % (plural(done, "dataset") if done else "No dataset was"),
            " ".join(lines), "warning" if result.failed or result.empty else "accent")

    # --- what the user asks for ---

    def run(self, ds, action):
        """Card buttons and menus end up here."""
        controller, row = self.controller, self._row(ds)
        self.list_page.notice.hide()
        if row is None:
            return  # the project was changed while the message was on screen
        if action == "check_out":
            controller.check_out(ds)
        elif action == "check_out_area":
            controller.check_out(ds, extent_only=True)
        elif action == "check_out_linked":
            controller.check_out_linked(ds)
        elif action == "cancel":
            controller.cancel(ds)
        elif action == "open":
            controller.open_layer(ds)
        elif action == "get_updates":
            if save_first(controller, ds, row.name, self):
                controller.get_updates(ds)
        elif action == "check_in":
            if save_first(controller, ds, row.name, self):
                self._show_dialog(ds, CheckinDialog)
        elif action == "resolve":
            if save_first(controller, ds, row.name, self):
                self._show_dialog(ds, ConflictDialog)
        elif action == "discard":
            self._discard(row)
        elif action == "remove":
            self._remove(row)

    def _unsent(self, ds):
        """(number, words) for everything that is only on this computer, read right now.
        Raises AmigoError if it cannot be read."""
        conflicts = {item.amigo_id for item in self.controller.conflicts(ds)}
        ops = [c.op for c in self.controller.pending(ds) if c.amigo_id not in conflicts]
        words = [change_words(ops.count("I"), ops.count("U"), ops.count("D"))] if ops else []
        if conflicts:
            words.append(plural(len(conflicts), "conflict"))
        return len(ops) + len(conflicts), " and ".join(words)

    def _discard(self, row):
        # Count after saving: edits saved just now would be discarded too.
        if not save_first(self.controller, row.id, row.name, self):
            return
        try:
            count, words = self._unsent(row.id)
        except AmigoError as error:
            self.list_page.notice.show_message(
                "Could not discard the changes", "Your copy of %s could not be read. %s"
                % (row.name, error.message), "danger")
            return
        text = "%s. Your copy goes back to what AmigoCloud has. This can't be undone." % words
        if ("deleted" in words or "conflict" in words) and has_own_columns(row):
            text += " " + OWN_COLUMNS_LOST
        if count and widgets.ask(
                self, "Discard %s to %s?" % (plural(count, "change"), row.name), text,
                "Discard changes", "Keep my changes", danger=True):
            self.controller.discard(row.id, None)

    def _remove(self, row):
        text = "The dataset stays on AmigoCloud and you can check it out again."
        try:
            count, words = self._unsent(row.id)
        except AmigoError:
            count, pending = 0, row.pending
            words = " and ".join(filter(None, (
                change_words(pending.added, pending.edited, pending.deleted),
                pending.conflicts and plural(pending.conflicts, "conflict"))))
            text = "Your copy could not be read just now. %s %s" % (
                "Changes that are not checked in will be lost: %s, when it was last read."
                % words if words else "If it has changes, they will be lost.", text)
        if count:
            text = "%s not checked in will be lost: %s. %s" % (
                plural(count, "change"), words, text)
        if self.controller.needs_save(row.id):
            text = "The layer has edits that are not saved, and they will be lost. " + text
        if widgets.ask(self, "Remove %s from this computer?" % row.name, text,
                       "Remove", danger=True):
            self.controller.remove_checkout(row.id)

    def _show_dialog(self, ds, kind):
        """One window per dataset; it does not block the map."""
        old = self.dialogs.get(ds)
        if old is not None:
            if isinstance(old, kind):
                old.raise_()
                old.activateWindow()
                return
            old.close()
        dialog = kind(self.controller, ds, self)
        dialog.switch.connect(lambda action: self.run(ds, action))
        dialog.finished.connect(lambda *_: self._dialog_closed(ds, dialog))
        self.dialogs[ds] = dialog
        dialog.show()

    def _dialog_open(self, ds):
        return ds in self.dialogs

    def _dialog_closed(self, ds, dialog):
        if self.dialogs.get(ds) is dialog:
            del self.dialogs[ds]
        dialog.deleteLater()

    def _row(self, ds):
        return next((row for row in self.controller.datasets() if row.id == ds), None)

    def account_menu(self):
        menu = QMenu(self)
        if self.controller.projects():
            item = menu.addAction(theme.icon("cloud"), "Switch project…")
            item.triggered.connect(lambda *_: self._switch_project())
        token = self.controller.uses_token
        item = menu.addAction(theme.icon("edited"), "Change token…" if token
                              else "Log in as someone else…")
        item.triggered.connect(lambda *_: self.change_connection())
        item = menu.addAction(theme.icon("close"), "Disconnect…" if token else "Log out…")
        item.triggered.connect(lambda *_: self._disconnect())
        return menu

    def _open_menu(self):
        menu = self.account_menu()
        menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        anchor = self.list_page.menu_button
        menu.popup(anchor.mapToGlobal(anchor.rect().bottomLeft()))

    def _switch_project(self):
        self.connect_page.show_projects(self.controller.projects(), on_back=self._on_connection)
        self.pages.setCurrentWidget(self.connect_page)

    def _disconnect(self):
        token = self.controller.uses_token
        text = ("The datasets you checked out stay on this computer. %s again to check in "
                "your changes." % ("Connect" if token else "Log in"))
        busy = [row.name for row in self.controller.datasets() if row.busy]
        if busy:
            text = ("Still working on %s. This will be stopped, but what was already sent stays "
                    "on AmigoCloud. %s" % (", ".join(sorted(busy)), text))
        if widgets.ask(self, "Disconnect from AmigoCloud?" if token else "Log out of AmigoCloud?",
                       text, "Disconnect" if token else "Log out"):
            self.controller.disconnect_account()

    def theme_changed(self):
        self.list_page.retint()
        self.connect_page.retint()
        self.waiting.retint()


def updates_message(name, result):
    """(title, text, tone) for a finished "Get updates"."""
    count = size(result.added) + size(result.changed) + size(result.removed)
    conflicts = plural(size(result.conflicts), "conflict") + " to resolve"
    title = "%s: %s" % (name, plural(count, "update") + " received" if count
                        else conflicts if size(result.conflicts) else "up to date")
    lines, tone = [], "accent"
    columns = result.schema
    if columns:
        for word, items in (("added", columns.added), ("removed", columns.removed),
                            ("changed", columns.retyped)):
            if items:
                lines.append("Columns %s: %s." % (word, ", ".join(map(column_name, items))))
    if size(result.merged):
        lines.append("%s with your own edits kept." % plural(size(result.merged), "row"))
    if size(result.orphans):
        tone = "warning"
        lines.append("%s set aside in your copy, because the columns changed."
                     % (plural(size(result.orphans), "edit")
                        + (" was" if size(result.orphans) == 1 else " were")))
    if size(result.conflicts):
        tone = "warning"
        if count:
            lines.append(conflicts + ".")
    return title, " ".join(lines), tone


def column_name(item):
    """SchemaDiff lists hold columns, (old, new) pairs or plain names."""
    if isinstance(item, (tuple, list)):
        item = item[-1]
    return getattr(item, "label", None) or getattr(item, "name", None) or str(item)
