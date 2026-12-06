"""log_tab.py — LogTab (pojedyncza karta z plikiem logu)."""

from __future__ import annotations

import atexit
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from .bitset import Bitset

if TYPE_CHECKING:
    from .main_window import LogViewerWindow

from PySide6 import QtCore, QtWidgets
from PySide6.QtCore import QThread, QTimer, Signal
from PySide6.QtGui import QAction, QColor
from PySide6.QtWidgets import (
    QProgressDialog,
    QWidget,
)

from .controllers import (
    BookmarkController,
    EditController,
    FileController,
    FilterController,
    SearchController,
    UIController,
    ViewportController,
)
from .edit_buffer import EditBuffer
from .filter_engine import FilterEngine
from .indexer import LineIndexer
from .ui.ui_log_tab import Ui_LogTab
from .widgets import LogPlainTextEdit, MiniMap, SearchResultsModel
from .workers import (
    ExportWorker,
    FilterWorker,
    IncrementalFilterWorker,
    IncrementalIndexWorker,
    IndexerWorker,
    SaveAsWorker,
    SaveWorker,
)

_running_tasks: set[tuple[QtCore.QThread, QtCore.QObject]] = set()


class LogTab(QWidget):
    """Jedna zakładka = jeden plik. Zawiera całą logikę per-file.

    Komunikuje się z LogViewerWindow przez:
      - self._main (referencja do LogViewerWindow) — config, lang, theme,
        toolbar widgets (search_entry, filter_entry, etc.)
      - signal status_changed(str) — aktualizacja status bara
      - signal title_changed(str) — aktualizacja nazwy zakładki
    """

    status_changed = Signal(str)
    title_changed = Signal(str)
    file_loaded = Signal(bool)  # emitowane po załadowaniu pliku z sukcesem (True) lub błędem (False)

    # UI elements type hints (from compiled UI)
    ui: Ui_LogTab
    text: LogPlainTextEdit
    minimap: MiniMap
    pct_label: QtWidgets.QLabel
    search_results_view: QtWidgets.QListView
    bm_tree: QtWidgets.QTreeWidget
    ed_tree: QtWidgets.QTreeWidget
    btn_del_bookmarks: QtWidgets.QPushButton
    btn_del_edits: QtWidgets.QPushButton
    splitter: QtWidgets.QSplitter
    v_splitter: QtWidgets.QSplitter
    lbl_bookmarks: QtWidgets.QLabel
    lbl_edits: QtWidgets.QLabel
    search_results_label: QtWidgets.QLabel

    @staticmethod
    def register_thread_worker(thread: QtCore.QThread, worker: QtCore.QObject) -> None:
        """Chroni wątek i workera przed Python GC, dopóki nie zakończą pracy."""
        task_ref = (thread, worker)
        _running_tasks.add(task_ref)
        thread.finished.connect(lambda r=task_ref: _running_tasks.discard(r))

    def start_filter_worker_thread(
        self,
        thread: QtCore.QThread,
        worker: FilterWorker,
        on_progress: Callable[..., None],
        on_finished: Callable[..., None],
    ) -> None:
        """Inicjalizuje i uruchamia FilterWorker w podanym QThread ze standardowym cyklem życia."""
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        self.register_thread_worker(thread, worker)
        worker.progress.connect(on_progress, QtCore.Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(on_finished, QtCore.Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(thread.quit, QtCore.Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(worker.deleteLater, QtCore.Qt.ConnectionType.QueuedConnection)
        thread.finished.connect(thread.deleteLater, QtCore.Qt.ConnectionType.QueuedConnection)
        thread.start()

    def __init__(self, main_window: LogViewerWindow, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._main = main_window
        self.file_controller: FileController = FileController(self)
        self.edit_controller: EditController = EditController(self)
        self.search_controller: SearchController = SearchController(self)
        self.filter_controller: FilterController = FilterController(self)
        self.bookmark_controller: BookmarkController = BookmarkController(self)
        self.ui_controller: UIController = UIController(self)
        self.viewport_controller: ViewportController = ViewportController(self)

        # Stan pliku
        self.file_path: str | None = None
        self.indexer: LineIndexer | None = None
        self.filter_engine: FilterEngine | None = None
        self.edit_buffer = EditBuffer()
        self.bookmarks: dict[int, None] = {}

        self.file_mtime_at_open: float = 0.0
        self.file_size_at_open: int = 0
        self.last_file_inode: int = 0
        self.assigned_title: str = ""

        # Cache dla obiektów QColor
        self.theme_colors: dict[str, QColor] = {}

        # Wirtualne okno
        self.window_start: int = 0
        self.window_lines: list[tuple[int, str]] = []
        self.line_map: list[int] | None = []

        # Filtr
        self.filter_active: bool = False
        self.filter_pattern: str = ""
        self.filter_use_regex: bool = False
        self.filter_case_sensitive: bool = False
        self.filter_negate: bool = False
        self.filter_results: Bitset | None = None
        self.filter_hit_text_map: dict[int, str] | None = {}
        self.filter_hit_lines: set[int] | None = set()
        self.filter_all_lines: Bitset | None = None
        # Linie kontekstu (N linii po każdym trafieniu) — zbiór numerów linii pliku.
        self.filter_context_lines: set[int] | None = set()
        # Ile linii kontekstu po każdym trafieniu (0 = wyłączone).
        self.filter_context_after: int = 0
        self.pending_reload_filter: bool = False
        self.needs_follow_refresh: bool = False

        # Wyszukiwanie
        self.search_pattern: str = ""
        self.search_compiled: re.Pattern[str] | None = None
        self._search_case: bool = False
        self._search_negate: bool = False
        self.last_search_regex: bool = False
        self.last_search_case: bool = False
        self.last_search_negate: bool = False
        self.last_search_in_filter: bool = False
        # Wyniki wyszukiwania (panel dolny)
        self.search_results: Bitset = Bitset(0)
        self.search_results_all: Bitset = Bitset(0)
        self.search_result_index: int = -1
        self.search_engine: FilterEngine | None = None
        self.search_thread: QThread | None = None
        self.search_worker: FilterWorker | None = None
        self.search_model: SearchResultsModel | None = None
        self.search_extra_sel: QtWidgets.QTextEdit.ExtraSelection | None = None
        self.search_match_extra_sels: list[QtWidgets.QTextEdit.ExtraSelection] = []

        # Scroll tracking & minimapa
        self.scroll_debounce_timer = QTimer(self)
        self.scroll_debounce_timer.setSingleShot(True)
        self.scroll_debounce_timer.setInterval(80)
        self.scroll_debounce_timer.timeout.connect(self.viewport_controller.update_slider_from_scroll)
        self._is_updating_slider: bool = False
        self.is_loading: bool = False
        self.last_edge_load_time: float = 0.0
        self._minimap_data: list[str] = []
        self.minimap_update_timer = QTimer(self)
        self.minimap_update_timer.setSingleShot(True)
        self.minimap_update_timer.setInterval(500)
        self.minimap_update_timer.timeout.connect(self.ui_controller.update_minimap)
        self.ignore_scroll_events: bool = False

        # Follow mode & reindexing
        self.follow_active: bool = False
        self.last_file_size: int = 0
        self.follow_reindexing: bool = False
        self.follow_reindex_size: int = 0
        self.follow_reindex_inode: int = 0
        self.reindex_saved_line: int = 0
        self.inc_pending_lines: int = 0
        self.inc_filter_dirty_from: int | None = None
        self.inc_new_total_lines: int = 0
        self.inc_mtime_str: str = ""
        self.inc_ctime_str: str = ""
        self.follow_last_mtime_str: str = ""
        self.follow_last_ctime_str: str = ""
        self.follow_idle_polls: int = 0
        self.inc_filter_thread: QThread | None = None
        self.inc_filter_worker: IncrementalFilterWorker | None = None
        self.inc_index_thread: QThread | None = None
        self.inc_index_worker: IncrementalIndexWorker | None = None
        self.inc_index_mtime_str: str = ""
        self.inc_index_ctime_str: str = ""
        self.inc_index_expected_indexer: LineIndexer | None = None
        self.inc_index_is_follow_poll: bool = False

        # QThread workers (per-tab)
        self.indexer_thread: QThread | None = None
        self.indexer_worker: IndexerWorker | None = None
        self.index_progress: QProgressDialog | None = None
        self.filter_thread: QThread | None = None
        self.filter_worker: FilterWorker | None = None
        self.save_thread: QThread | None = None
        self.save_worker: SaveWorker | None = None
        self.save_progress: QProgressDialog | None = None
        self.save_as_thread: QThread | None = None
        self.save_as_worker: SaveAsWorker | None = None
        self.save_as_progress: QProgressDialog | None = None
        self.save_as_path: str | None = None
        self.export_thread: QThread | None = None
        self.export_worker: ExportWorker | None = None
        self.export_progress: QProgressDialog | None = None
        self.export_path: str | None = None

        # Ostatnio wybrany formatter w sesji
        self.last_formatter: str = "JSON"

        # Stan Toolbara
        self.tb_search_text: str = ""
        self.tb_search_regex: bool = False
        self.tb_search_case: bool = False
        self.tb_search_negate: bool = False
        self.tb_search_in_filter: bool = False

        self.tb_filter_text: str = ""
        self.tb_filter_regex: bool = False
        self.tb_filter_case: bool = False
        self.tb_filter_negate: bool = False
        self.tb_filter_context: int = 0

        # Timer do ładowania krawędzi
        self.edge_load_timer = QTimer(self)

        # Build UI
        self.ui = Ui_LogTab()
        self.ui.setupUi(self)
        self.ui_controller.setup_ui_elements()
        self.ui_controller.apply_font_to_text()

        # Timer do sprawdzania krawędzi
        self._edge_timer = QTimer(self)
        self._edge_timer.setInterval(300)
        self._edge_timer.timeout.connect(self.viewport_controller.check_edges)
        self._edge_timer.start()

        # Konfiguracja niestandardowych opcji menu kontekstowego
        self._action_refresh = QAction(self.t("btn_refresh"), self)
        self._action_refresh.setProperty("i18n_key", "btn_refresh")
        self._action_refresh.triggered.connect(self.cmd_refresh)
        self._action_reload = QAction(self.t("btn_reload"), self)
        self._action_reload.setProperty("i18n_key", "btn_reload")
        self._action_reload.triggered.connect(self.cmd_reload)
        self.ui.text.custom_context_actions.extend([self._action_refresh, self._action_reload])

    # ------------------------------------------------------------------ helpers
    def retranslate_ui(self) -> None:
        """Aktualizuje etykiety i teksty akcji po zmianie języka."""
        if hasattr(self, "_action_refresh"):
            self._action_refresh.setText(self.t("btn_refresh"))
        if hasattr(self, "_action_reload"):
            self._action_reload.setText(self.t("btn_reload"))
        self.lbl_bookmarks.setText(self.t("lbl_bookmarks"))
        self.lbl_edits.setText(self.t("lbl_edits"))
        self.bm_tree.setHeaderLabels([self.t("col_line")])
        self.ed_tree.setHeaderLabels([self.t("col_line")])
        self.btn_del_bookmarks.setText(self.t("btn_delete_sel"))
        self.btn_del_edits.setText(self.t("btn_delete_sel"))
        self.search_results_label.setText(self.t("lbl_search_results_empty"))
        self.refresh_status()

    def t(self, key: str) -> str:
        return self._main.t(key)

    def fmt(self, msg_key: str, **kw: Any) -> str:
        return self._main.fmt(msg_key, **kw)

    @property
    def main_window(self) -> LogViewerWindow:
        return self._main

    def set_status(self, msg: str) -> None:
        """Aktualizuje status bar (przez sygnał do LogViewerWindow)."""
        self.status_changed.emit(msg)

    # ----- config accessors (delegowane do LogViewerWindow) -----

    @property
    def encoding(self) -> str:
        return self._main.encoding

    @property
    def window_size_lines(self) -> int:
        return self._main.window_size_lines

    @property
    def max_display_lines(self) -> int:
        return self._main.max_display_lines

    @property
    def max_display_line_length(self) -> int:
        return self._main.max_display_line_length

    @property
    def index_interval_bytes(self) -> int:
        return self._main.index_interval_bytes

    @property
    def font_family(self) -> str | None:
        return self._main.font_family

    @property
    def font_size(self) -> int:
        return self._main.font_size

    @font_size.setter
    def font_size(self, val: int) -> None:
        self._main.font_size = val

    @property
    def theme(self) -> dict[str, str]:
        return self._main.theme

    @property
    def line_count(self) -> int:
        return self.indexer.line_count if self.indexer is not None else 0

    # ------------------------------------------------------------------ UI
    def apply_font_to_text(self) -> None:
        self.ui_controller.apply_font_to_text()

    def apply_theme(self) -> None:
        self.ui_controller.apply_theme()

    # --------------------------------------------------------- file ops ---
    def open_file(self, path: str, title: str | None = None) -> None:
        self.file_controller.open_file(path, title)

    def cancel_indexing(self) -> None:
        self.file_controller.cancel_indexing()

    def close_index_progress(self) -> None:
        self.file_controller.close_index_progress()

    # -------------------------------------------------- virtual window -----
    def load_window(self, at_line: int, force_reload: bool = False) -> None:
        self.viewport_controller.load_window(at_line, force_reload)

    def current_file_line(self) -> int:
        """Zwraca numer linii pliku spod kursora (lub 0)."""
        return self.viewport_controller.current_file_line()

    def update_minimap(self) -> None:
        self.ui_controller.update_minimap()

    def update_minimap_viewport(self) -> None:
        self.ui_controller.update_minimap_viewport()

    def update_position_slider(self) -> None:
        self.viewport_controller.update_position_slider()

    # -------------------------------------------------------------- find ----
    def cmd_find_dialog(self) -> None:
        self.search_controller.cmd_find_dialog()

    def cmd_find_next(self) -> None:
        self.search_controller.cmd_find_next()

    def cmd_find_prev(self) -> None:
        self.search_controller.cmd_find_prev()

    def cmd_clear_search(self) -> None:
        self.search_controller.cmd_clear_search()

    def get_display_text(self, file_line_no: int, widget_line_idx: int) -> str:
        return self.viewport_controller.get_display_text(file_line_no, widget_line_idx)

    def update_current_line_highlight(self) -> None:
        self.viewport_controller.update_current_line_highlight()

    # ------------------------------------------------------------ filter ---
    def cmd_filter_dialog(self) -> None:
        self.filter_controller.cmd_filter_dialog()

    def cmd_apply_filter(self) -> None:
        self.filter_controller.cmd_apply_filter()

    def cmd_clear_filter(self, silent: bool = False) -> None:
        self.filter_controller.cmd_clear_filter(silent)

    # ------------------------------------------------------------- goto ----
    def cmd_goto(self) -> None:
        self.viewport_controller.cmd_goto()

    def cmd_goto_start(self) -> None:
        self.viewport_controller.cmd_goto_start()

    def cmd_reload(self) -> None:
        self.file_controller.cmd_reload()

    def cmd_goto_end(self) -> None:
        self.viewport_controller.cmd_goto_end()

    # ------------------------------------------------------------ edit ----
    def cmd_format_selection(self) -> None:
        self.edit_controller.cmd_format_selection()

    def cmd_edit_line(self) -> None:
        self.edit_controller.cmd_edit_line()

    def cmd_save_edits(self) -> None:
        self.edit_controller.cmd_save_edits()

    def start_reindex(self, saved_line: int) -> None:
        self.file_controller.start_reindex(saved_line)

    def cmd_clear_edits(self) -> None:
        self.edit_controller.cmd_clear_edits()

    def cmd_save_as(self) -> None:
        self.edit_controller.cmd_save_as()

    # ----------------------------------------------------------- export ----
    def cmd_export(self) -> None:
        self.edit_controller.cmd_export()

    # -------------------------------------------------------- bookmarks ----
    def cmd_toggle_bookmark(self) -> None:
        self.bookmark_controller.cmd_toggle_bookmark()

    def refresh_bookmarks_tree(self) -> None:
        self.bookmark_controller.refresh_bookmarks_tree()

    def refresh_edits_tree(self) -> None:
        self.bookmark_controller.refresh_edits_tree()

    def goto_file_line(self, ln: int, is_filtered_index: bool = False) -> None:
        self.viewport_controller.goto_file_line(ln, is_filtered_index)

    def cmd_next_bookmark(self) -> None:
        self.bookmark_controller.cmd_next_bookmark()

    def cmd_prev_bookmark(self) -> None:
        self.bookmark_controller.cmd_prev_bookmark()

    def cmd_clear_bookmarks(self) -> None:
        self.bookmark_controller.cmd_clear_bookmarks()

    # ----------------------------------------------------------- follow ----
    def cancel_follow_if_active(self) -> None:
        self.file_controller.cancel_follow_if_active()

    def cmd_toggle_follow(self) -> None:
        self.file_controller.cmd_toggle_follow()

    def cmd_refresh(self) -> None:
        self.file_controller.cmd_refresh()

    # --------------------------------------------------------- misc ----
    def reload_current_view(self) -> None:
        self.viewport_controller.reload_current_view()

    def set_font_size(self, size: int) -> None:
        self.ui_controller.set_font_size(size)

    def zoom_in(self) -> None:
        self.ui_controller.zoom_in()

    def zoom_out(self) -> None:
        self.ui_controller.zoom_out()

    def zoom_reset(self) -> None:
        self.ui_controller.zoom_reset()

    # --------------------------------------------------------------------------
    # Status bar
    # --------------------------------------------------------------------------
    def refresh_status(self) -> None:
        self.ui_controller.refresh_status()

    def close(self) -> bool:
        """Zamyka indexer, anuluje wątki. Wywoływane przy zamykaniu zakładki."""
        # --- Wyłącz follow mode aby przerwać cykl QTimer.singleShot ---
        self.follow_active = False

        try:
            if getattr(self, "_edge_timer", None) is not None:
                self._edge_timer.stop()
            if getattr(self, "minimap_update_timer", None) is not None:
                self.minimap_update_timer.stop()
            if getattr(self, "scroll_debounce_timer", None) is not None:
                self.scroll_debounce_timer.stop()
            if getattr(self, "edge_load_timer", None) is not None:
                self.edge_load_timer.stop()
        except (RuntimeError, AttributeError):
            pass
        if (
            getattr(self, "filter_engine", None) is not None
            and self.filter_engine is not None
            and self.filter_engine.is_running()
        ):
            self.filter_engine.cancel()
        if (
            getattr(self, "search_engine", None) is not None
            and self.search_engine is not None
            and self.search_engine.is_running()
        ):
            self.search_engine.cancel()
        if getattr(self, "file_controller", None) is not None:
            self.file_controller.stop_background_threads()
        if getattr(self, "indexer", None) is not None and self.indexer is not None:
            try:
                self.indexer.close()
            except OSError:
                pass
            self.indexer = None

        # --- Wyczyść dane filtrowania ---
        self.line_map = None
        self.filter_results = None
        self.filter_all_lines = None
        self.filter_context_lines = None
        self.filter_hit_text_map = None
        self.filter_hit_lines = None
        self.filter_engine = None
        self.search_engine = None

        # --- Wyczyść dane wyszukiwania ---
        self.search_results = Bitset(0)
        self.search_results_all = Bitset(0)
        self.search_extra_sel = None
        self.search_match_extra_sels = []
        if self.search_model is not None:
            self.search_model.clear()
            self.search_model = None
        self.search_worker = None
        self.search_thread = None

        # --- Wyczyść pozostałe duże struktury danych ---
        self.window_lines = []
        self._minimap_data = []
        if hasattr(self, "edit_buffer") and self.edit_buffer is not None:
            self.edit_buffer.clear()
        self.bookmarks = {}
        try:
            self.text.clear()
        except RuntimeError:
            pass
        return bool(super().close())


def _cleanup_running_tasks() -> None:
    for task_ref in list(_running_tasks):
        try:
            thread, worker = task_ref
            if hasattr(worker, "cancel"):
                worker.cancel()
            if thread.isRunning():
                thread.quit()
                thread.wait(2000)
        except (RuntimeError, AttributeError):
            pass


atexit.register(_cleanup_running_tasks)
