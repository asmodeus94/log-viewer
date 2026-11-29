from __future__ import annotations

import re
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

from PySide6 import QtWidgets
from PySide6.QtCore import QModelIndex, QObject, QThread, QTimer, Slot
from PySide6.QtWidgets import QMessageBox

from log_viewer.bitset import Bitset
from log_viewer.filter_engine import FilterEngine
from log_viewer.workers import FilterWorker

if TYPE_CHECKING:
    from log_viewer.log_tab import LogTab


class SearchController(QObject):
    def __init__(self, tab: LogTab) -> None:
        super().__init__(tab)
        self.tab: LogTab = tab
        self._search_start_from_end = False
        self._last_search_model_update: float = 0.0
        self._search_hits_count: int = 0

    def cmd_find_dialog(self) -> None:
        self.tab.main_window.search_entry.setFocus()
        self.tab.main_window.search_entry.selectAll()

    def _get_search_options(self) -> tuple[str, bool, bool, bool, bool]:
        """Zwraca bieżące parametry wyszukiwania z kontrolek UI: (pattern, use_regex, case, negate, search_in_filter)."""
        pattern: str = self.tab.main_window.search_entry.text().strip()
        use_regex: bool = self.tab.main_window.search_regex_cb.isChecked()
        case: bool = self.tab.main_window.search_case_cb.isChecked()
        negate: bool = self.tab.main_window.search_negate_cb.isChecked()
        search_in_filter: bool = (
            getattr(self.tab.main_window, "search_in_filter_cb", None) is not None
            and self.tab.main_window.search_in_filter_cb.isChecked()
        )
        return pattern, use_regex, case, negate, search_in_filter

    def compile_search(self) -> str | None:
        pattern, use_regex, case, negate, search_in_filter = self._get_search_options()
        if not pattern:
            return None

        if use_regex:
            try:
                flags = re.MULTILINE if case else (re.IGNORECASE | re.MULTILINE)
                self.tab.search_compiled = re.compile(pattern, flags)
            except re.error as e:
                QMessageBox.critical(
                    self.tab.main_window, self.tab.t("app_title"), self.tab.t("msg_filter_error").format(e=e)
                )
                return None
        else:
            self.tab.search_compiled = None
        self.tab.search_pattern = pattern
        self.tab.last_search_regex = use_regex
        self.tab.last_search_case = case
        self.tab.last_search_negate = negate
        self.tab.last_search_in_filter = search_in_filter
        return pattern

    def search_pattern_changed(self) -> bool:
        pattern, use_regex, case, negate, search_in_filter = self._get_search_options()
        return (
            pattern != self.tab.search_pattern
            or use_regex != self.tab.last_search_regex
            or case != self.tab.last_search_case
            or negate != self.tab.last_search_negate
            or search_in_filter != getattr(self.tab, "last_search_in_filter", False)
        )

    def cancel_active_search(self) -> None:
        """Anuluje działający silnik wyszukiwania oraz czyści i zamyka wątek w tle."""
        if self.tab.search_engine and self.tab.search_engine.is_running():
            self.tab.search_engine.cancel()
        if self.tab.search_thread is not None:
            try:
                if self.tab.search_thread.isRunning():
                    self.tab.search_thread.quit()
                    self.tab.search_thread.wait(2000)
            except RuntimeError:
                pass
        self.tab.search_thread = None
        self.tab.search_worker = None

    def start_background_search(self, start_from_end: bool = False) -> None:
        self._search_start_from_end = start_from_end
        file_path = self.tab.file_path
        indexer = self.tab.indexer
        if not indexer or not file_path:
            return
        pattern = self.compile_search()
        if pattern is None:
            return

        # Anuluj poprzednie wyszukiwanie
        self.cancel_active_search()

        engine = FilterEngine(file_path, indexer)
        self.tab.search_engine = engine

        self._search_hits_count = 0
        self._last_search_model_update = 0.0
        total = indexer.line_count
        self.tab.search_results_all = Bitset(total)
        self.tab.search_results = self.tab.search_results_all
        self.tab.search_result_index = -1
        if self.tab.search_model:
            self.tab.search_model.set_results(self.tab.search_results_all, indexer=self.tab.indexer)
        self.tab.search_results_label.setText(self.tab.t("lbl_search_results_searching"))
        self.tab.set_status(self.tab.fmt("st_searching_progress", pct=0.0, hits=0))

        thread = QThread()
        worker = FilterWorker(
            engine,
            pattern,
            self.tab.last_search_regex,
            self.tab.last_search_case,
            self.tab.last_search_negate,
            context_after=0,
            search_in_filter=self.tab.last_search_in_filter and self.tab.filter_active,
            filtered_lines=self.tab.filter_all_lines if self.tab.filter_active else None,
        )
        self.tab.search_thread = thread
        self.tab.search_worker = worker
        self.tab.start_filter_worker_thread(
            thread,
            worker,
            self.on_search_progress,
            self.on_search_finished,
        )

    @Slot(float, int, str, object)
    def on_search_progress(
        self,
        pct: float,
        hits: int,
        state: str,
        partial_results: tuple[int, Sequence[int]] | list[int] | Bitset | None = None,
    ) -> None:
        if state == "context":
            self.tab.set_status(self.tab.t("st_context_building"))
            return

        has_results = (
            partial_results is not None and isinstance(partial_results, (Sequence, Bitset)) and len(partial_results) > 0
        )
        if has_results and self.tab.search_model and not self.tab.last_search_negate:
            if self.tab.indexer is not None and self.tab.indexer.line_count > self.tab.search_results_all.size:
                self.tab.search_results_all.expand_size(self.tab.indexer.line_count)

            # Wyniki cząstkowe są już zamaskowane przez FilterWorker w tle (Optymalizacja 3.1)
            if isinstance(partial_results, tuple) and len(partial_results) == 2:
                base_word, words = partial_results
                self.tab.search_results_all.merge_chunk_words(base_word, words)
                self._search_hits_count += sum(map(int.bit_count, words))
            elif isinstance(partial_results, Bitset):
                self.tab.search_results_all.or_words(partial_results.words)
                self._search_hits_count += len(partial_results)
            elif isinstance(partial_results, list):
                self.tab.search_results_all.update_indices(partial_results)
                self._search_hits_count += len(partial_results)

            self.tab.search_results_all.set_cached_total_count(self._search_hits_count)
            self.tab.search_results = self.tab.search_results_all

            now = time.time()
            # Throttle model updates to max 2 times per second to prevent GUI freeze on huge results
            if now - self._last_search_model_update > 0.5:
                self.tab.search_model.sync_results(emit_data_changed=True)
                self._last_search_model_update = now

        current_hits = hits
        self.tab.set_status(self.tab.fmt("st_searching_progress", pct=f"{pct:.1f}", hits=current_hits))
        self.tab.search_results_label.setText(f"{self.tab.t('lbl_search_results_searching')} ({current_hits:,})")

    @Slot(object, object, object, object, object, object)
    def on_search_finished(
        self,
        _results_data: Any,
        _context_lines: Any,
        filter_all_data: Any,
        _hit_text_map: Any,
        _hit_lines_set: Any,
        error: str | None,
    ) -> None:
        if error:
            if error != "cancelled":
                try:
                    self.tab.search_results_label.setText(self.tab.t("lbl_search_results_empty"))
                except RuntimeError:
                    pass
            return

        scrollbar = self.tab.search_results_view.verticalScrollBar()
        scroll_val = scrollbar.value() if scrollbar is not None else 0
        user_scrolled_or_selected = self.tab.search_result_index >= 0 or scroll_val > 0
        selected_line_no: int | None = None
        if self.tab.search_result_index >= 0 and self.tab.search_model is not None:
            selected_line_no = self.tab.search_model.get_line_no(self.tab.search_result_index)

        if filter_all_data:
            filter_all_lines = Bitset.from_raw(filter_all_data[0], filter_all_data[1], filter_all_data[2])
        else:
            filter_all_lines = Bitset(0)

        self.tab.search_results_all = filter_all_lines
        if self.tab.indexer is not None:
            self.tab.last_file_size = self.tab.indexer.size

        total_hits = len(self.tab.search_results_all)

        self.tab.search_results = self.tab.search_results_all

        if self.tab.search_model:
            # Synchronizacja przyrostowa bez resetowania pozycji przewijania w QListView
            self.tab.search_model.sync_results(
                self.tab.search_results, indexer=self.tab.indexer, emit_data_changed=True
            )

        self.tab.set_status(self.tab.t("st_search_done").format(n=total_hits))

        if total_hits == 0:
            self.tab.search_result_index = -1
            self.tab.search_results_label.setText(self.tab.t("lbl_search_results_empty"))
            return

        if user_scrolled_or_selected:
            if selected_line_no is not None and self.tab.search_model is not None:
                self.tab.search_result_index = self.tab.search_model.find_row_by_line_no(selected_line_no)
            if scrollbar is not None and scroll_val > 0:
                scrollbar.setValue(min(scroll_val, scrollbar.maximum()))
            self.update_search_results_label()
            return

        # Skocz do odpowiedniego wyniku — odroczone przez QTimer.singleShot
        if getattr(self, "_search_start_from_end", False):
            self.tab.search_result_index = total_hits - 1
            QTimer.singleShot(0, lambda: self.navigate_to_search_result(total_hits - 1))
        else:
            self.tab.search_result_index = 0
            QTimer.singleShot(0, lambda: self.navigate_to_search_result(0))

        self.update_search_results_label()

    def navigate_to_search_result(self, index: int) -> None:
        """Przechodzi do wyniku wyszukiwania o podanym indeksie i podświetla go w widoku."""
        if not self.tab.search_results_all or index < 0 or index >= len(self.tab.search_results_all):
            return
        self.tab.cancel_follow_if_active()
        self.tab.search_result_index = index
        line_no: int = self.tab.search_results_all[index]

        # Używamy ujednoliconego goto, co od razu poprawia błędy nawigacji
        self.tab.goto_file_line(line_no)

        if self.tab.line_map is not None:
            for i, fl in enumerate(self.tab.line_map):
                if fl == line_no:
                    self.tab.viewport_controller.highlight_and_scroll(i)
                    break
        if self.tab.search_model is not None and index < len(self.tab.search_results):
            if hasattr(self.tab.search_model, "ensure_visible"):
                self.tab.search_model.ensure_visible(index)
            model_index = self.tab.search_model.index(index, 0)
            self.tab.search_results_view.setCurrentIndex(model_index)
            self.tab.search_results_view.scrollTo(model_index, QtWidgets.QAbstractItemView.ScrollHint.PositionAtCenter)
        self.update_search_results_label()

    @Slot(QModelIndex)
    def on_search_result_clicked(self, index: QModelIndex) -> None:
        """Obsługuje kliknięcie lub zatwierdzenie elementu na liście wyników wyszukiwania."""
        if not index.isValid():
            return
        row = index.row()
        if 0 <= row < len(self.tab.search_results_all):
            self.navigate_to_search_result(row)

    def update_search_results_label(self) -> None:
        total = len(self.tab.search_results_all)
        if total == 0:
            self.tab.search_results_label.setText(self.tab.t("lbl_search_results_empty"))
        else:
            current = self.tab.search_result_index + 1
            self.tab.search_results_label.setText(
                self.tab.t("lbl_search_results_count").format(n=total, current=current, total=total)
            )

    def cmd_find_next(self) -> None:
        if not self.tab.indexer:
            return
        if self.search_pattern_changed() or not self.tab.search_results_all:
            self.start_background_search(start_from_end=False)
            return
        if self.tab.search_result_index < len(self.tab.search_results_all) - 1:
            self.navigate_to_search_result(self.tab.search_result_index + 1)
        else:
            self.navigate_to_search_result(0)

    def cmd_find_prev(self) -> None:
        if not self.tab.indexer:
            return
        if self.search_pattern_changed() or not self.tab.search_results_all:
            self.start_background_search(start_from_end=True)
            return
        if self.tab.search_result_index > 0:
            self.navigate_to_search_result(self.tab.search_result_index - 1)
        else:
            self.navigate_to_search_result(len(self.tab.search_results_all) - 1)

    def reset_search_results(self, clear_pattern: bool = False) -> None:
        """Czyści bieżące wyniki wyszukiwania i model wyników; opcjonalnie także wzorzec."""
        self.cancel_active_search()
        self.tab.search_engine = None
        if clear_pattern:
            self.tab.search_pattern = ""
            self.tab.search_compiled = None
        total = self.tab.indexer.line_count if self.tab.indexer else 0
        self.tab.search_results_all = Bitset(total)
        self.tab.search_results = self.tab.search_results_all
        self.tab.search_result_index = -1
        self.tab.search_extra_sel = None
        self.tab.search_match_extra_sels = []

        if self.tab.search_model is not None:
            self.tab.search_model.clear()

        try:
            self.tab.search_results_label.setText(self.tab.t("lbl_search_results_empty"))
        except (RuntimeError, AttributeError):
            pass

        if clear_pattern:
            self.tab.main_window.search_entry.clear()

    def cmd_clear_search(self) -> None:
        self.reset_search_results(clear_pattern=True)
        self.tab.update_current_line_highlight()
        self.tab.refresh_status()
