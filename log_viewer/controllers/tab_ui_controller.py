from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING

from PySide6 import QtCore, QtGui, QtWidgets
from PySide6.QtCore import QObject, QPoint, Qt
from PySide6.QtGui import QColor, QFont, QFontDatabase, QKeySequence

from log_viewer.bitset import bisect_left_custom
from log_viewer.helpers import THEME_DARK, fmt_size
from log_viewer.widgets import SearchResultsModel, install_shift_wheel_scroll, sync_inactive_palette

if TYPE_CHECKING:
    from log_viewer.log_tab import LogTab


class UIController(QObject):
    def __init__(self, tab: LogTab) -> None:
        super().__init__(tab)
        self.tab: LogTab = tab
        self._return_key_filter: QtCore.QObject | None = None
        self._shift_wheel_filters: list[QtCore.QObject] = []

    @staticmethod
    def _bind_side_tree_actions(
        tree: QtWidgets.QTreeWidget,
        delete_btn: QtWidgets.QPushButton,
        on_goto: Callable[[], None],
        on_delete: Callable[[], None],
    ) -> None:
        tree.itemDoubleClicked.connect(on_goto)
        delete_btn.clicked.connect(on_delete)
        for key in (QKeySequence(QKeySequence.StandardKey.Delete), QKeySequence(Qt.Key.Key_Backspace)):
            shortcut = QtGui.QShortcut(key, tree)
            shortcut.activated.connect(on_delete)

    def setup_ui_elements(self) -> None:
        tab = self.tab
        ui = tab.ui
        (
            tab.splitter,
            tab.v_splitter,
            tab.bm_tree,
            tab.ed_tree,
            tab.btn_del_bookmarks,
            tab.btn_del_edits,
            tab.text,
            tab.search_results_view,
            tab.minimap,
            tab.pct_label,
            tab.lbl_bookmarks,
            tab.lbl_edits,
            tab.search_results_label,
        ) = (
            ui.splitter,
            ui.v_splitter,
            ui.bm_tree,
            ui.ed_tree,
            ui.btn_del_bookmarks,
            ui.btn_del_edits,
            ui.text,
            ui.search_results_view,
            ui.minimap,
            ui.pct_label,
            ui.lbl_bookmarks,
            ui.lbl_edits,
            ui.search_results_label,
        )

        self.tab.splitter.setSizes([200, 900, 48])
        self.tab.v_splitter.setSizes([500, 150])

        # Set up signals
        self._bind_side_tree_actions(
            self.tab.bm_tree,
            self.tab.btn_del_bookmarks,
            self.tab.bookmark_controller.goto_bookmark,
            self.tab.bookmark_controller.delete_selected_bookmarks,
        )
        self._bind_side_tree_actions(
            self.tab.ed_tree,
            self.tab.btn_del_edits,
            self.tab.bookmark_controller.goto_edit,
            self.tab.bookmark_controller.delete_selected_edits,
        )

        self.tab.text.files_dropped.connect(self.tab.main_window.on_files_dropped)
        self.tab.text.verticalScrollBar().valueChanged.connect(self.tab.viewport_controller.on_scroll_changed)
        # Podłączamy detekcję user_scrolled aby wyłączyć follow
        self.tab.text.user_scrolled.connect(self.tab.viewport_controller.on_user_scrolled)
        # Musimy również wyłączyć follow, jeśli użytkownik kliknie bezpośrednio na scrollbar
        self.tab.text.verticalScrollBar().sliderPressed.connect(self.tab.viewport_controller.on_user_scrolled)

        # Debouncing dla ładowania krawędzi (przeciwdziała "zamrażaniu" aplikacji przy intensywnym przewijaniu)
        self.tab.edge_load_timer.setSingleShot(True)
        self.tab.edge_load_timer.setInterval(150)
        self.tab.edge_load_timer.timeout.connect(self.tab.viewport_controller.do_check_edges)
        self.tab.search_extra_sel = None
        self.tab.text.cursorPositionChanged.connect(self.tab.viewport_controller.update_current_line_highlight)

        search_model = SearchResultsModel()
        self.tab.search_model = search_model
        self.tab.search_results_view.setModel(search_model)
        self.tab.search_results_view.setLayoutMode(QtWidgets.QListView.LayoutMode.Batched)
        self.tab.search_results_view.setBatchSize(100)
        mono_font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        mono_font.setPointSize(9)

        self.tab.search_results_view.setFont(mono_font)
        self.tab.search_results_view.activated.connect(self.tab.search_controller.on_search_result_clicked)

        class ReturnKeyFilter(QtCore.QObject):
            def eventFilter(self, obj: QtCore.QObject, event: QtCore.QEvent) -> bool:
                if (
                    event.type() == QtCore.QEvent.Type.KeyPress
                    and isinstance(event, QtGui.QKeyEvent)
                    and event.key()
                    in (
                        Qt.Key.Key_Return,
                        Qt.Key.Key_Enter,
                    )
                ):
                    if isinstance(obj, QtWidgets.QAbstractItemView):
                        index = obj.currentIndex()
                        if index.isValid():
                            obj.activated.emit(index)
                    return True
                return super().eventFilter(obj, event)

        return_key_filter = ReturnKeyFilter(self.tab)
        self._return_key_filter = return_key_filter
        self.tab.search_results_view.installEventFilter(return_key_filter)

        # Poprawka: nawigacja klawiszem enter i double-click
        self.tab.search_results_view.doubleClicked.connect(self.tab.search_controller.on_search_result_clicked)

        self._shift_wheel_filters = [
            install_shift_wheel_scroll(self.tab.search_results_view),
            install_shift_wheel_scroll(self.tab.bm_tree),
            install_shift_wheel_scroll(self.tab.ed_tree),
        ]

        self.tab.minimap.position_clicked.connect(self.tab.viewport_controller.on_minimap_click)
        self.tab.pct_label.setStyleSheet(f"color: {THEME_DARK['fg_dim']}; font-size: 10px; padding: 4px;")
        if hasattr(self.tab.ui, "sep"):
            self.tab.ui.sep.setStyleSheet(f"background-color: {THEME_DARK['border']};")

        # Set up translated labels that UI compiler wouldn't know
        self.tab.lbl_bookmarks.setText(self.tab.t("lbl_bookmarks"))
        self.tab.lbl_edits.setText(self.tab.t("lbl_edits"))
        self.tab.bm_tree.setHeaderLabels([self.tab.t("col_line")])
        self.tab.ed_tree.setHeaderLabels([self.tab.t("col_line")])
        self.tab.btn_del_bookmarks.setText(self.tab.t("btn_delete_sel"))
        self.tab.btn_del_edits.setText(self.tab.t("btn_delete_sel"))
        self.tab.search_results_label.setText(self.tab.t("lbl_search_results_empty"))

    def apply_font_to_text(self) -> None:
        family = self.tab.font_family
        if family:
            font = QFont(family, self.tab.font_size)
        else:
            font = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
            font.setPointSize(self.tab.font_size)

        self.tab.text.setFont(font)
        if hasattr(self.tab.text, "line_number_area"):
            self.tab.text.line_number_area.update_width()
            self.tab.text.line_number_area.update()

    def set_font_size(self, size: int) -> None:
        """Ustawia rozmiar czcionki widoku tekstu i aktualizuje margines numerów linii."""
        self.tab.font_size = size
        f = self.tab.text.font()
        f.setPointSize(size)
        self.tab.text.setFont(f)
        self.tab.text.update_line_number_area_width(self.tab.line_count)

    def zoom_in(self) -> None:
        """Powiększa czcionkę w widoku tekstu."""
        self.set_font_size(min(32, self.tab.font_size + 1))

    def zoom_out(self) -> None:
        """Pomniejsza czcionkę w widoku tekstu."""
        self.set_font_size(max(6, self.tab.font_size - 1))

    def zoom_reset(self) -> None:
        """Przywraca domyślny rozmiar czcionki widoku tekstu."""
        self.set_font_size(10)

    def refresh_status(self) -> None:
        """Odświeża komunikat paska stanu dla bieżącej karty."""
        if not self.tab.indexer:
            self.tab.set_status(self.tab.t("st_ready"))
            return
        follow_mtime = getattr(self.tab, "follow_last_mtime_str", "")
        follow_ctime = getattr(self.tab, "follow_last_ctime_str", "")
        has_follow_status = bool(self.tab.follow_active and (follow_mtime or follow_ctime))
        if self.tab.filter_active:
            hits = len(self.tab.filter_results) if self.tab.filter_results is not None else 0
            left = self.tab.fmt("st_filtered", hits=hits, total=self.tab.indexer.line_count)
            if has_follow_status:
                status_follow = self.tab.t("st_following").format(mtime=follow_mtime, ctime=follow_ctime)
                left = f"{left} | {status_follow}"
        elif has_follow_status:
            left = self.tab.t("st_following").format(mtime=follow_mtime, ctime=follow_ctime)
        else:
            left = self.tab.fmt("st_done", total=self.tab.indexer.line_count, size=fmt_size(self.tab.indexer.size))
        if self.tab.edit_buffer is not None and len(self.tab.edit_buffer) > 0:
            left += "   |   " + self.tab.t("st_edits").format(n=len(self.tab.edit_buffer))
        self.tab.set_status(left)

    def apply_theme(self) -> None:
        """Odświeża cache QColor i aktualizuje kolory per-tab po zmianie motywu."""
        t = self.tab.theme
        self.tab.theme_colors = {
            "truncated": QColor(t.get("truncated", "#6a6a6a")),
            "error": QColor(t.get("error", "#f44747")),
            "warn": QColor(t.get("warn", "#cca700")),
            "info": QColor(t.get("info", "#569cd6")),
            "debug": QColor(t.get("debug", "#c586c0")),
            "highlight": QColor(t.get("highlight", "#fff176")),
            "context": QColor(t.get("context", "#3a3d3a")),
            "bookmark": QColor(t.get("bookmark", "#6a9955")),
            "edited": QColor(t.get("edited", "#ce9178")),
            "current_line": QColor(t.get("current_line", "#2a2d2e")),
            "search_active": QColor(t.get("search_active", "#ff8c00")),
            "search_match_active": QColor(t.get("search_match_active", "#fff176")),
            "black": QColor("#000000"),
        }
        if hasattr(self.tab.text, "line_number_area"):
            self.tab.text.line_number_area.setStyleSheet(f"background-color: {t['bg_main']};")
        if hasattr(self.tab, "minimap"):
            self.tab.minimap.apply_theme(t)
        sync_inactive_palette(self.tab.text)

        self.update_text_colors()

    def update_text_colors(self) -> None:
        """Aktualizuje kolory tagów w Text widget po zmianie motywu."""
        self.tab.text.setExtraSelections([])
        self.tab.search_extra_sel = None
        if self.tab.indexer and self.tab.line_map:
            self.tab.reload_current_view()
        # Po reload przebuduj podświetlenie bieżącej linii nowym kolorem.
        self.tab.update_current_line_highlight()

    def update_minimap(self) -> None:
        """Aktualizuje dane minimapy oraz jej wskaźnik pozycji viewportu."""
        if not self.tab.indexer or self.tab.indexer.line_count == 0:
            return

        filter_lines = self.tab.filter_all_lines
        if self.tab.filter_active and filter_lines is not None:
            total = len(filter_lines)
        else:
            total = self.tab.indexer.line_count

        # Aby zapobiec zawieszaniu UI przy ładowaniu bardzo dużych plików (np. 25 GB)
        # rezygnujemy z pełnego skanowania pliku w poszukiwaniu tagów logów dla
        # kolorowania minimapy. Minimapa posłuży tylko jako żółty wskaźnik pozycji.
        if self.tab.minimap.total_lines != total:
            self.tab.minimap.set_line_data([], total)

        self.update_minimap_viewport()

    def update_minimap_viewport(self) -> None:
        """Aktualizuje wskaźnik pozycji viewportu na minimapie."""
        if not self.tab.indexer or self.tab.indexer.line_count == 0 or not self.tab.line_map:
            return
        try:
            cursor = self.tab.text.cursorForPosition(QPoint(0, 5))
            first_line = self.tab.line_map[cursor.blockNumber()] if cursor.blockNumber() < len(self.tab.line_map) else 0

            # Jeśli jesteśmy w trybie follow i pasek jest na dole, zakładamy dolną krawędź jako 1.0 (100%)
            total = self.tab.indexer.line_count

            scrollbar = self.tab.text.verticalScrollBar()
            is_at_bottom = scrollbar.value() >= scrollbar.maximum() - 5

            if self.tab.follow_active and is_at_bottom:
                last_line = total - 1
            else:
                cursor_bottom = self.tab.text.cursorForPosition(QPoint(0, self.tab.text.height() - 5))
                last_line = (
                    self.tab.line_map[cursor_bottom.blockNumber()]
                    if cursor_bottom.blockNumber() < len(self.tab.line_map)
                    else total - 1
                )

            filter_lines = self.tab.filter_all_lines
            if self.tab.filter_active and filter_lines is not None:
                flen = len(filter_lines)
                start_idx = bisect_left_custom(filter_lines, first_line)
                end_idx = bisect_left_custom(filter_lines, last_line)
                new_start = start_idx / flen
                new_end = end_idx / flen
            else:
                new_start = first_line / total
                new_end = last_line / total

            # W trybie follow aktualizujemy viewport płynniej
            self.tab.minimap.set_viewport(new_start, new_end)
        except (AttributeError, IndexError, ValueError, ZeroDivisionError):
            pass
