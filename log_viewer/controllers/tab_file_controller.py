"""tab_file_controller.py — Kontroler operacji plikowych, indeksowania i trybu follow dla LogTab."""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Slot
from PySide6.QtWidgets import QMessageBox, QProgressDialog

from log_viewer.bitset import Bitset
from log_viewer.helpers import ASYNC_UPDATE_THRESHOLD_BYTES, FOLLOW_POLL_MS, SINGLE_BYTE_LF_ENCODINGS, fmt_size
from log_viewer.indexer import LineIndexer
from log_viewer.workers import IncrementalIndexWorker, IndexerWorker

if TYPE_CHECKING:
    from log_viewer.log_tab import LogTab


class FileController(QObject):
    """Kontroler odpowiedzialny za operacje wejścia/wyjścia na plikach (otwieranie,
    reindeksowanie, przeładowywanie, śledzenie dopisywania zmian — Follow mode)
    oraz powiązane wątki tła w pojedynczej karcie LogTab.
    """

    def __init__(self, tab: LogTab) -> None:
        super().__init__(tab)
        self.tab: LogTab = tab

    @staticmethod
    def _stop_workers_and_threads(workers: Sequence[object], threads: Sequence[QThread | None]) -> None:
        """Anuluje przekazane workery i bezpiecznie zatrzymuje ich wątki."""
        for worker in workers:
            if worker is not None:
                try:
                    cancel_fn = getattr(worker, "cancel", None)
                    if callable(cancel_fn):
                        cancel_fn()
                except (AttributeError, RuntimeError):
                    pass

        for thread in threads:
            if thread is not None:
                try:
                    if thread.isRunning():
                        thread.quit()
                        thread.wait(1500)
                except (RuntimeError, AttributeError):
                    pass

    def stop_encoding_dependent_threads(self) -> None:
        """Zatrzymuje wątki filtrowania i wyszukiwania przy zachowaniu otwartego LineIndexer."""
        if (
            getattr(self.tab, "filter_engine", None) is not None
            and self.tab.filter_engine is not None
            and self.tab.filter_engine.is_running()
        ):
            self.tab.filter_engine.cancel()
        if (
            getattr(self.tab, "search_engine", None) is not None
            and self.tab.search_engine is not None
            and self.tab.search_engine.is_running()
        ):
            self.tab.search_engine.cancel()

        self._stop_workers_and_threads(
            (self.tab.filter_worker, self.tab.search_worker, self.tab.inc_filter_worker),
            (self.tab.filter_thread, self.tab.search_thread, self.tab.inc_filter_thread),
        )
        self.tab.filter_worker = None
        self.tab.search_worker = None
        self.tab.inc_filter_worker = None
        self.tab.filter_thread = None
        self.tab.search_thread = None
        self.tab.inc_filter_thread = None

    def stop_background_threads(self) -> None:
        """Bezpiecznie zatrzymuje aktywne workery i wątki pracujące w tle dla karty."""
        workers = (
            self.tab.indexer_worker,
            self.tab.filter_worker,
            self.tab.search_worker,
            self.tab.save_worker,
            self.tab.save_as_worker,
            self.tab.export_worker,
            self.tab.inc_filter_worker,
            self.tab.inc_index_worker,
        )
        threads = (
            self.tab.indexer_thread,
            self.tab.filter_thread,
            self.tab.save_thread,
            self.tab.save_as_thread,
            self.tab.export_thread,
            self.tab.search_thread,
            self.tab.inc_filter_thread,
            self.tab.inc_index_thread,
        )
        self._stop_workers_and_threads(workers, threads)

        self.tab.indexer_worker = self.tab.filter_worker = self.tab.search_worker = None
        self.tab.save_worker = self.tab.save_as_worker = self.tab.export_worker = None
        self.tab.inc_filter_worker = self.tab.inc_index_worker = None
        self.tab.inc_index_expected_indexer = None
        self.tab.inc_index_is_follow_poll = False
        self.tab.inc_filter_dirty_from = None

        self.tab.indexer_thread = self.tab.filter_thread = self.tab.search_thread = None
        self.tab.save_thread = self.tab.save_as_thread = self.tab.export_thread = None
        self.tab.inc_filter_thread = self.tab.inc_index_thread = None

        indexer = self.tab.indexer
        if indexer is not None:
            try:
                indexer.close()
            except (OSError, RuntimeError):
                pass
            self.tab.indexer = None

    def open_file(self, path: str, title: str | None = None, preserve_state: bool = False) -> None:
        """Rozpoczyna asynchroniczne otwarcie i indeksowanie pliku."""
        if not Path(path).is_file():
            QMessageBox.critical(self.tab.main_window, self.tab.t("app_title"), self.tab.t("msg_no_file"))
            return

        # Bezpieczeństwo wątkowe: zatrzymaj poprzednie instancje
        self.stop_background_threads()

        if not preserve_state:
            self.tab.cmd_clear_filter(silent=True)
        if self.tab.follow_active:
            self.tab.cmd_toggle_follow()
        self.tab.file_path = path
        assigned_title = title or Path(path).name
        self.tab.assigned_title = assigned_title
        self.tab.set_status(self.tab.t("st_opening"))
        self.tab.title_changed.emit(assigned_title)
        self.tab.window_start = 0
        self.tab.window_lines = []
        self.tab.line_map = []
        if not preserve_state:
            self.tab.edit_buffer.clear()
            self.tab.bookmarks.clear()
            self.tab.refresh_bookmarks_tree()
            self.tab.refresh_edits_tree()
            self.tab.pct_label.setText("0%")
            self.tab.text.setPlainText("")
        self.tab.text.set_line_map([])

        # QProgressDialog — pokazuje postęp indeksowania z przyciskiem Anuluj dla plików > 50 MB
        try:
            file_size = Path(path).stat().st_size
        except OSError:
            file_size = 0

        index_progress: QProgressDialog | None = None
        if file_size > 50 * 1024 * 1024:
            dlg = QProgressDialog(
                self.tab.fmt("st_indexing", pct="0.0"),
                self.tab.t("btn_cancel"),
                0,
                100,
                self.tab.main_window,
            )
            dlg.setWindowTitle(self.tab.t("dlg_index_title"))
            dlg.setMinimumDuration(500)  # pokaż po 500ms
            dlg.setAutoClose(True)
            dlg.setAutoReset(True)
            dlg.canceled.connect(self.cancel_indexing)
            index_progress = dlg

        self.tab.index_progress = index_progress

        self._launch_indexer_worker(
            path,
            on_finished=self.on_index_done,
            on_error=self.on_index_error,
            on_progress=self.on_index_progress,
            on_cleanup=self.close_index_progress,
        )

    def _launch_indexer_worker(
        self,
        path: str,
        on_finished: Callable[..., None],
        on_error: Callable[..., None],
        on_progress: Callable[[float], None] | None = None,
        on_cleanup: Callable[[], None] | None = None,
    ) -> None:
        indexer_thread = QThread()
        indexer_worker = IndexerWorker(path, self.tab.encoding, self.tab.index_interval_bytes)
        self.tab.indexer_thread = indexer_thread
        self.tab.indexer_worker = indexer_worker

        indexer_worker.moveToThread(indexer_thread)
        indexer_thread.started.connect(indexer_worker.run)
        self.tab.register_thread_worker(indexer_thread, indexer_worker)

        if on_progress is not None:
            indexer_worker.progress.connect(on_progress, Qt.ConnectionType.QueuedConnection)
        indexer_worker.finished.connect(on_finished, Qt.ConnectionType.QueuedConnection)
        indexer_worker.error.connect(on_error, Qt.ConnectionType.QueuedConnection)
        indexer_worker.finished.connect(indexer_thread.quit, Qt.ConnectionType.QueuedConnection)
        indexer_worker.error.connect(indexer_thread.quit, Qt.ConnectionType.QueuedConnection)
        if on_cleanup is not None:
            indexer_worker.finished.connect(on_cleanup, Qt.ConnectionType.QueuedConnection)
            indexer_worker.error.connect(on_cleanup, Qt.ConnectionType.QueuedConnection)
        indexer_worker.finished.connect(indexer_worker.deleteLater, Qt.ConnectionType.QueuedConnection)
        indexer_worker.error.connect(indexer_worker.deleteLater, Qt.ConnectionType.QueuedConnection)
        indexer_thread.finished.connect(indexer_thread.deleteLater, Qt.ConnectionType.QueuedConnection)
        indexer_thread.start()

    @Slot(float)
    def on_index_progress(self, p: float) -> None:
        """Slot dla sygnału progress z IndexerWorker. Aktualizuje status bar
        i dialog postępu. MUSI być metodą (nie closure) żeby Qt QueuedConnection
        działał poprawnie — closure nie jest picklowalne cross-thread."""
        self.tab.set_status(self.tab.fmt("st_indexing", pct=f"{p:.1f}"))
        dialog = self.tab.index_progress
        if dialog is not None:
            dialog.setValue(int(p))
            dialog.setLabelText(self.tab.fmt("st_indexing", pct=f"{p:.1f}"))

    def cancel_indexing(self) -> None:
        """Anuluje indeksowanie — ustawia flagę w workerze."""
        worker = self.tab.indexer_worker
        if worker is not None:
            worker.cancel()
        self.tab.set_status(self.tab.t("st_cancelling"))

    def close_index_progress(self) -> None:
        """Zamyka dialog postępu indeksowania (sukces, błąd, anulowanie)."""
        dialog = self.tab.index_progress
        if dialog is not None:
            dialog.blockSignals(True)
            dialog.close()
            dialog.deleteLater()
            self.tab.index_progress = None

    @Slot(object)
    def on_index_error(self, err: str) -> None:
        self.tab.file_loaded.emit(False)
        if err == "cancelled":
            # Anulowane przez użytkownika — nie pokazuj jako błąd, tylko status.
            self.tab.set_status(self.tab.t("st_cancelled"))
            if self.tab.indexer is None:
                idx = self.tab.main_window.tabs.indexOf(self.tab)
                if idx >= 0:
                    self.tab.main_window.close_tab(idx)
            return
        QMessageBox.critical(self.tab.main_window, self.tab.t("app_title"), self.tab.t("msg_index_error").format(e=err))
        self.tab.set_status(self.tab.t("st_ready"))

    def _apply_new_indexer(self, idx: LineIndexer) -> str | None:
        self.tab.indexer = idx
        self.tab.last_file_size = idx.size
        file_path = self.tab.file_path
        if file_path:
            try:
                st = Path(file_path).stat()
                self.tab.file_mtime_at_open = st.st_mtime_ns
                self.tab.file_size_at_open = st.st_size
                self.tab.last_file_inode = st.st_ino
            except OSError:
                pass
        self.tab.set_status(self.tab.fmt("st_done", total=idx.line_count, size=fmt_size(idx.size)))
        return file_path

    def _reset_search_state(self) -> None:
        """Czyści nieaktualne wyniki i stan wyszukiwania po zmianie indeksu."""
        if getattr(self.tab, "search_controller", None) is not None:
            self.tab.search_controller.reset_search_results(clear_pattern=False)
        else:
            self.tab.search_engine = None
            self.tab.search_results = Bitset(0)
            self.tab.search_results_all = Bitset(0)
            self.tab.search_result_index = -1

    def _reset_search_and_filter_after_reindex(self, saved_line: int = 0) -> bool:
        """Czyści stan wyszukiwania oraz stare Bitsety filtra po podmianie indeksu.

        Zwraca True, jeśli aktywny filtr został ponownie uruchomiony w tle.
        """
        self._reset_search_state()
        self.tab.filter_context_lines = set()
        self.tab.filter_hit_text_map = {}
        self.tab.filter_hit_lines = set()
        if self.tab.filter_active and self.tab.filter_pattern:
            self.tab.filter_results = Bitset(0)
            self.tab.filter_all_lines = Bitset(0)
            if getattr(self.tab, "filter_controller", None) is not None:
                return self.tab.filter_controller.reapply_filter(saved_line=saved_line)
            return False
        self.tab.filter_results = None
        self.tab.filter_all_lines = None
        return False

    @Slot(object)
    def on_index_done(self, idx: LineIndexer) -> None:
        if getattr(self.tab, "edit_buffer", None) is None:
            return
        if self.tab.indexer is not None:
            try:
                self.tab.indexer.close()
            except (OSError, RuntimeError):
                pass
            self.tab.indexer = None

        self.tab.line_map = None
        self.tab.filter_results = None
        self.tab.filter_all_lines = None
        self.tab.filter_context_lines = None
        self.tab.filter_hit_text_map = {}
        self.tab.filter_hit_lines = set()
        self.tab.filter_engine = None
        try:
            self.tab.text.clear()
        except RuntimeError:
            pass
        if idx.encoding != self.tab.encoding:
            if idx.encoding in SINGLE_BYTE_LF_ENCODINGS and self.tab.encoding in SINGLE_BYTE_LF_ENCODINGS:
                idx.set_encoding(self.tab.encoding)
            else:
                self._apply_new_indexer(idx)
                self.start_reindex(0)
                return

        file_path = self._apply_new_indexer(idx)
        self._reset_search_state()
        try:
            self.tab.load_window(at_line=0)
        except OSError:
            pass
        self.tab.refresh_bookmarks_tree()
        self.tab.refresh_edits_tree()
        # Zaktualizuj tytuł zakładki — przywróć właściwy tytuł
        if file_path:
            self.tab.title_changed.emit(self.tab.assigned_title or Path(file_path).name)
        # Zaktualizuj mini-mapę — natychmiast (dla małych plików) + debounced (dla dużych)
        self.tab.update_minimap()
        self.tab.minimap_update_timer.start()

        if self.tab.pending_reload_filter:
            self.tab.pending_reload_filter = False
            self.tab.cmd_apply_filter()

        self.tab.file_loaded.emit(True)

    def start_reindex(self, saved_line: int) -> None:
        """Rozpoczyna ponowne indeksowanie pliku i po zakończeniu ustawia widok na saved_line."""
        file_path = self.tab.file_path
        if not file_path:
            return

        self.tab.set_status(self.tab.t("st_opening"))
        self.tab.reindex_saved_line = saved_line

        thread = self.tab.indexer_thread
        if thread is not None:
            try:
                if thread.isRunning():
                    worker = self.tab.indexer_worker
                    if worker is not None and hasattr(worker, "cancel"):
                        worker.cancel()
                    thread.quit()
                    thread.wait(1000)
            except (RuntimeError, AttributeError):
                pass
        self.tab.indexer_thread = None

        self._launch_indexer_worker(
            file_path,
            on_finished=self.on_reindex_finished,
            on_error=self.on_index_error,
            on_progress=self.on_index_progress,
        )

    @Slot(object)
    def on_reindex_finished(self, idx: LineIndexer) -> None:
        """Slot dla sygnału finished z reindex workera — przekazuje do
        on_reindex_after_save z zapamiętanym saved_line."""
        saved_line = self.tab.reindex_saved_line
        self.on_reindex_after_save(idx, saved_line)

    @Slot(object, int)
    def on_reindex_after_save(self, idx: LineIndexer, saved_line: int) -> None:
        if self.tab.indexer is not None:
            try:
                self.tab.indexer.close()
            except (OSError, RuntimeError):
                pass
        self._apply_new_indexer(idx)
        reapplied = self._reset_search_and_filter_after_reindex(saved_line=saved_line)
        if not reapplied:
            try:
                self.tab.load_window(at_line=saved_line, force_reload=True)
            except OSError:
                # Ignorujemy potencjalne usunięcie pliku z dysku pod maską w trakcie lub tuż po reindeksie.
                pass

    def cancel_follow_if_active(self) -> None:
        """Wyłącza tryb śledzenia (follow) przy ręcznych przesunięciach użytkownika."""
        if self.tab.follow_active:
            self.cmd_toggle_follow()

    def cmd_refresh(self) -> None:
        """Sprawdza plik pod kątem aktualizacji jednorazowo."""
        if not self.tab.file_path:
            return
        self.tab.set_status(self.tab.t("st_refreshing"))
        self._check_for_updates_once()

    def cmd_reload(self) -> None:
        """Przeładowuje bieżący plik od nowa zachowując stan zakładek i filtrów."""
        file_path = self.tab.file_path
        if not file_path:
            return
        is_current = self.tab.main_window.tabs.currentWidget() == self.tab
        entry_text = self.tab.main_window.filter_entry.text().strip() if is_current else ""
        has_filter = (
            self.tab.filter_active
            or bool(getattr(self.tab, "filter_pattern", ""))
            or bool(getattr(self.tab, "tb_filter_text", ""))
            or bool(entry_text)
        )
        self.tab.pending_reload_filter = has_filter
        self.open_file(file_path, self.tab.assigned_title, preserve_state=True)

    def _set_follow_status(self, mtime_str: str, ctime_str: str) -> None:
        """Aktualizuje zapamiętane znaczniki czasu Follow i wyświetla spójny komunikat w pasku stanu."""
        if mtime_str:
            self.tab.follow_last_mtime_str = mtime_str
        if ctime_str:
            self.tab.follow_last_ctime_str = ctime_str
        eff_mtime = mtime_str or self.tab.follow_last_mtime_str or "?"
        eff_ctime = ctime_str or self.tab.follow_last_ctime_str or time.strftime("%H:%M:%S")
        status_follow = self.tab.t("st_following").format(mtime=eff_mtime, ctime=eff_ctime)
        if self.tab.filter_active and self.tab.filter_results is not None:
            indexer = self.tab.indexer
            total_lines = indexer.line_count if indexer else 0
            status_filter = self.tab.fmt("st_filtered", hits=len(self.tab.filter_results), total=total_lines)
            self.tab.set_status(f"{status_filter} | {status_follow}")
        else:
            self.tab.set_status(status_follow)

    def _is_inc_index_running(self) -> bool:
        """Bezpiecznie sprawdza, czy wątek przyrostowego indeksowania aktualnie pracuje."""
        thread = self.tab.inc_index_thread
        if thread is None:
            return False
        try:
            return thread.isRunning()
        except (RuntimeError, AttributeError):
            return False

    def _launch_inc_index_worker(
        self,
        indexer: LineIndexer,
        inc_worker: IncrementalIndexWorker,
        *,
        mtime_str: str,
        ctime_str: str,
        is_follow_poll: bool,
    ) -> None:
        """Uruchamia przekazany IncrementalIndexWorker w osobnym wątku roboczym ze ścisłą blokadą single-flight."""
        if self._is_inc_index_running():
            return

        self.tab.inc_index_mtime_str = mtime_str
        self.tab.inc_index_ctime_str = ctime_str
        self.tab.inc_index_expected_indexer = indexer
        self.tab.inc_index_is_follow_poll = is_follow_poll

        inc_thread = QThread()
        self.tab.inc_index_thread = inc_thread
        self.tab.inc_index_worker = inc_worker

        inc_worker.moveToThread(inc_thread)
        inc_thread.started.connect(inc_worker.run)
        self.tab.register_thread_worker(inc_thread, inc_worker)

        inc_worker.poll_finished.connect(self.on_inc_poll_finished, Qt.ConnectionType.QueuedConnection)
        inc_worker.error.connect(self.on_inc_index_error, Qt.ConnectionType.QueuedConnection)
        inc_worker.finished.connect(inc_thread.quit, Qt.ConnectionType.QueuedConnection)
        inc_worker.error.connect(inc_thread.quit, Qt.ConnectionType.QueuedConnection)
        inc_worker.finished.connect(inc_worker.deleteLater, Qt.ConnectionType.QueuedConnection)
        inc_worker.error.connect(inc_worker.deleteLater, Qt.ConnectionType.QueuedConnection)
        inc_thread.finished.connect(inc_thread.deleteLater, Qt.ConnectionType.QueuedConnection)
        inc_thread.start()

    def _start_incremental_index(self, indexer: LineIndexer, target_size: int, mtime_str: str, ctime_str: str) -> None:
        """Uruchamia przyrostowe indeksowanie dużego przyrostu w osobnym wątku roboczym."""
        inc_worker = IncrementalIndexWorker(indexer, target_size)
        self._launch_inc_index_worker(
            indexer,
            inc_worker,
            mtime_str=mtime_str,
            ctime_str=ctime_str,
            is_follow_poll=False,
        )

    @Slot(object)
    def on_inc_poll_finished(self, payload: object) -> None:
        """Slot kończący asynchroniczne sondowanie (Follow) lub skanowanie dużego przyrostu pliku."""
        expected = self.tab.inc_index_expected_indexer
        is_follow_poll = self.tab.inc_index_is_follow_poll
        self.tab.inc_index_thread = None
        self.tab.inc_index_worker = None
        self.tab.inc_index_expected_indexer = None
        self.tab.inc_index_is_follow_poll = False

        indexer = self.tab.indexer
        if indexer is None or expected is None or indexer is not expected:
            return
        if not isinstance(payload, tuple) or len(payload) != 8:
            return

        new_lines, bytes_read, tail_modified, indexed_size, observed_size, current_inode, mtime_sec, needs_reindex = (
            int(payload[0]),
            int(payload[1]),
            bool(payload[2]),
            int(payload[3]),
            int(payload[4]),
            int(payload[5]),
            float(payload[6]),
            bool(payload[7]),
        )

        if is_follow_poll and not self.tab.follow_active:
            if not indexer.is_compressed:
                self.tab.last_file_size = indexer.size
            self.tab.refresh_status()
            return

        if needs_reindex:
            self.tab.follow_idle_polls = 0
            if self.tab.follow_active:
                self.tab.follow_reindexing = True
                self.start_follow_reindex(observed_size, current_inode)
                QTimer.singleShot(200, self.follow_poll)
            return

        if is_follow_poll:
            mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime_sec)) if mtime_sec > 0 else "?"
            ctime_str = time.strftime("%H:%M:%S")
        else:
            mtime_str = self.tab.inc_index_mtime_str
            ctime_str = self.tab.inc_index_ctime_str

        if indexer.is_compressed:
            self.tab.last_file_size = observed_size if is_follow_poll else indexed_size
        else:
            # Zawsze opieraj last_file_size wyłącznie na faktycznie zindeksowanym rozmiarze (nigdy na observed_size z stat)
            self.tab.last_file_size = indexer.size

        if current_inode != 0 and self.tab.last_file_inode == 0:
            self.tab.last_file_inode = current_inode

        if bytes_read > 0 or new_lines > 0:
            self.tab.follow_idle_polls = 0
            self.on_follow_new_lines(new_lines, mtime_str, ctime_str, tail_modified=tail_modified)
            next_poll = 200
        elif not indexer.is_compressed and observed_size > indexer.size:
            # Metadane systemu sieciowego (NFS/SMB) wyprzedziły spłynięcie stron danych — ponów szybko
            self.tab.follow_idle_polls = 0
            if self.tab.follow_active:
                self._set_follow_status(mtime_str, ctime_str)
            next_poll = 200
        else:
            self.tab.follow_idle_polls += 1
            if self.tab.follow_active:
                self._set_follow_status(mtime_str, ctime_str)
            else:
                self.tab.refresh_status()
            next_poll = FOLLOW_POLL_MS

        if is_follow_poll and self.tab.follow_active:
            QTimer.singleShot(next_poll, self.follow_poll)

    @Slot(int, int)
    def on_inc_index_finished(self, new_lines: int, new_size: int) -> None:
        """Slot kompatybilności wstecznej — deleguje do on_inc_poll_finished."""
        indexer = self.tab.indexer
        bytes_read = indexer.last_update_bytes_read if indexer is not None else 0
        tail_modified = indexer.last_update_tail_modified if indexer is not None else False
        self.on_inc_poll_finished((new_lines, bytes_read, tail_modified, new_size, new_size, 0, 0.0, False))

    @Slot(str)
    def on_inc_index_error(self, err: str) -> None:
        """Slot błędu/anulowania asynchronicznego sondowania lub skanowania przyrostu pliku."""
        is_follow_poll = self.tab.inc_index_is_follow_poll
        self.tab.inc_index_thread = None
        self.tab.inc_index_worker = None
        self.tab.inc_index_expected_indexer = None
        self.tab.inc_index_is_follow_poll = False
        if is_follow_poll and self.tab.follow_active and err != "cancelled":
            self.tab.follow_idle_polls += 1
            QTimer.singleShot(FOLLOW_POLL_MS, self.follow_poll)

    def _handle_file_growth(self, indexer: LineIndexer, current_size: int, mtime_str: str, ctime_str: str) -> None:
        """Obsługuje przyrost pliku synchronicznie (fast-path) lub asynchronicznie powyżej progu."""
        if self._is_inc_index_running():
            return

        delta = current_size - self.tab.last_file_size
        if delta > ASYNC_UPDATE_THRESHOLD_BYTES and not indexer.is_compressed:
            self._start_incremental_index(indexer, current_size, mtime_str, ctime_str)
            return

        try:
            new_lines, bytes_read, tail_modified = indexer.update_from_detailed(current_size)
            if bytes_read > 0 and not indexer.is_compressed:
                indexer.invalidate_file_cache()
            self.tab.last_file_size = indexer.size
            if bytes_read > 0 or new_lines > 0:
                self.on_follow_new_lines(new_lines, mtime_str, ctime_str, tail_modified=tail_modified)
            elif self.tab.follow_active:
                self._set_follow_status(mtime_str, ctime_str)
            else:
                self.tab.refresh_status()
        except (OSError, RuntimeError, ValueError):
            pass

    def _check_for_updates_once(self) -> None:
        file_path = self.tab.file_path
        indexer = self.tab.indexer
        if not file_path or not indexer:
            return
        try:
            current_stat = indexer.probe_stat(refresh_dir=True)
        except OSError:
            return
        current_size = current_stat.st_size
        current_inode = current_stat.st_ino
        mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(current_stat.st_mtime))
        ctime_str = time.strftime("%H:%M:%S")

        if current_inode != self.tab.last_file_inode and self.tab.last_file_inode != 0:
            self.start_follow_reindex(current_size, current_inode)
            return

        baseline_size = self.tab.last_file_size if indexer.is_compressed else min(self.tab.last_file_size, indexer.size)
        if not indexer.is_compressed and current_size > indexer.size:
            self._handle_file_growth(indexer, current_size, mtime_str, ctime_str)
        elif current_size < baseline_size:
            self.start_follow_reindex(current_size, current_inode)
        elif self.tab.follow_active:
            self._set_follow_status(mtime_str, ctime_str)
        else:
            self.tab.set_status(self.tab.t("st_following").format(mtime=mtime_str, ctime=ctime_str))

    def cmd_toggle_follow(self) -> None:
        """Przełącza tryb ciągłego śledzenia dopisywania nowych linii do pliku (Tail/Follow)."""
        indexer = self.tab.indexer
        file_path = self.tab.file_path
        if not indexer or not file_path:
            return
        self.tab.follow_active = not self.tab.follow_active
        follow_action = self.tab.main_window.follow_action
        if follow_action is not None:
            follow_action.setChecked(self.tab.follow_active)
        if self.tab.follow_active:
            self.tab.follow_idle_polls = 0
            try:
                st = Path(file_path).stat()
                self.tab.last_file_inode = st.st_ino
                self.tab.last_file_size = st.st_size if indexer.is_compressed else indexer.size
                mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))
            except OSError:
                self.tab.last_file_inode = 0
                self.tab.last_file_size = indexer.size
                mtime_str = "?"

            if self.tab.filter_active and self.tab.filter_all_lines is not None:
                total_visible = len(self.tab.filter_all_lines)
            else:
                total_visible = indexer.line_count

            if total_visible > 0:
                last_start = max(0, total_visible - self.tab.window_size_lines)
                self.tab.load_window(at_line=last_start)
                self.tab.text.verticalScrollBar().setValue(self.tab.text.verticalScrollBar().maximum())

            self._set_follow_status(mtime_str, time.strftime("%H:%M:%S"))
            QTimer.singleShot(0, self.follow_poll)
        else:
            if self.tab.inc_index_is_follow_poll and self.tab.inc_index_worker is not None:
                self.tab.inc_index_worker.cancel()
            self.tab.refresh_status()

    def follow_poll(self) -> None:
        file_path = self.tab.file_path
        indexer = self.tab.indexer
        if not self.tab.follow_active or not file_path or not indexer:
            return
        if self.tab.follow_reindexing or self._is_inc_index_running():
            QTimer.singleShot(200, self.follow_poll)
            return

        refresh_dir = self.tab.follow_idle_polls > 0 and (self.tab.follow_idle_polls % 3 == 0)
        poll_worker = IncrementalIndexWorker(
            indexer,
            probe_mode=True,
            last_inode=self.tab.last_file_inode,
            last_observed_size=self.tab.last_file_size,
            refresh_dir=refresh_dir,
        )
        self._launch_inc_index_worker(
            indexer,
            poll_worker,
            mtime_str="",
            ctime_str="",
            is_follow_poll=True,
        )

    def start_follow_reindex(self, current_size: int, current_inode: int) -> None:
        file_path = self.tab.file_path
        if not file_path:
            return

        self.stop_background_threads()
        self.tab.follow_reindex_size = current_size
        self.tab.follow_reindex_inode = current_inode

        self._launch_indexer_worker(
            file_path,
            on_finished=self.on_follow_reindex_slot,
            on_error=self.on_follow_reindex_failed,
            on_cleanup=self.on_follow_reindex_clear_flag,
        )

    @Slot(object)
    def on_follow_reindex_slot(self, idx: LineIndexer) -> None:
        """Slot pośredniczący — odbiera idx z workera i woła on_follow_reindex
        z zapamiętanymi parametrami."""
        size = self.tab.follow_reindex_size
        inode = self.tab.follow_reindex_inode
        self.on_follow_reindex(idx, size, inode)

    @Slot()
    def on_follow_reindex_clear_flag(self) -> None:
        """Czyści flagę follow_reindexing po zakończeniu reindex."""
        self.tab.follow_reindexing = False

    def on_follow_new_lines(
        self,
        new_line_count: int = 0,
        mtime_str: str = "",
        ctime_str: str = "",
        *,
        tail_modified: bool = False,
    ) -> None:
        indexer = self.tab.indexer
        if not indexer or indexer.line_count == 0:
            return

        dirty_span = new_line_count + (1 if tail_modified else 0)
        pending = self.tab.inc_pending_lines + new_line_count
        self.tab.inc_pending_lines = pending

        if dirty_span > 0:
            dirty_start = max(0, indexer.line_count - dirty_span)
            existing_dirty = self.tab.inc_filter_dirty_from
            self.tab.inc_filter_dirty_from = dirty_start if existing_dirty is None else min(existing_dirty, dirty_start)

        has_changes = (
            dirty_span > 0 or pending > 0 or self.tab.inc_filter_dirty_from is not None or not self.tab.line_map
        )
        if has_changes:
            if self.tab.filter_active and self.tab.filter_results is not None:
                is_running = False
                thread = self.tab.inc_filter_thread
                if thread is not None:
                    try:
                        is_running = thread.isRunning()
                    except (RuntimeError, AttributeError):
                        is_running = False

                if is_running:
                    return
                start_line = (
                    self.tab.inc_filter_dirty_from
                    if self.tab.inc_filter_dirty_from is not None
                    else max(0, indexer.line_count - pending)
                )
                effective_count = max(1, indexer.line_count - start_line)
                self.tab.inc_pending_lines = 0
                self.tab.inc_filter_dirty_from = None
                self._start_incremental_filter(effective_count, mtime_str, ctime_str, start_line=start_line)
                return

            self.tab.inc_pending_lines = 0
            self.tab.inc_filter_dirty_from = None
            self.apply_follow_new_lines(mtime_str, ctime_str, force_reload=True)
        else:
            self._set_follow_status(mtime_str, ctime_str)

    def _start_incremental_filter(
        self,
        new_line_count: int,
        mtime_str: str,
        ctime_str: str,
        *,
        start_line: int | None = None,
    ) -> None:
        from log_viewer.workers import IncrementalFilterWorker

        indexer = self.tab.indexer
        if not indexer:
            return
        new_total_lines = indexer.line_count
        resolved_start = max(0, new_total_lines - new_line_count) if start_line is None else max(0, start_line)

        self.tab.inc_new_total_lines = new_total_lines
        self.tab.inc_mtime_str = mtime_str
        self.tab.inc_ctime_str = ctime_str

        # Pobieraj stan filtra przypisany wyłącznie do tej zakładki
        pattern = getattr(self.tab, "filter_pattern", "")
        use_regex = getattr(self.tab, "filter_use_regex", False)
        case_sens = getattr(self.tab, "filter_case_sensitive", False)
        negate = getattr(self.tab, "filter_negate", False)

        inc_filter_thread = QThread()
        inc_filter_worker = IncrementalFilterWorker(
            indexer,
            resolved_start,
            new_total_lines,
            pattern,
            use_regex,
            case_sens,
            negate,
            self.tab.encoding,
        )
        self.tab.inc_filter_thread = inc_filter_thread
        self.tab.inc_filter_worker = inc_filter_worker

        inc_filter_worker.moveToThread(inc_filter_thread)
        inc_filter_thread.started.connect(inc_filter_worker.run)

        inc_filter_worker.finished.connect(self.on_inc_finished_slot, Qt.ConnectionType.QueuedConnection)
        inc_filter_worker.finished.connect(inc_filter_thread.quit, Qt.ConnectionType.QueuedConnection)
        inc_filter_worker.finished.connect(inc_filter_worker.deleteLater, Qt.ConnectionType.QueuedConnection)
        inc_filter_thread.finished.connect(inc_filter_thread.deleteLater, Qt.ConnectionType.QueuedConnection)

        self.tab.register_thread_worker(inc_filter_thread, inc_filter_worker)
        inc_filter_thread.start()

    @Slot(object)
    def on_inc_finished_slot(self, results_data: object) -> None:
        new_total_lines = self.tab.inc_new_total_lines
        mtime_str = self.tab.inc_mtime_str
        ctime_str = self.tab.inc_ctime_str
        if new_total_lines <= 0:
            return

        filter_results = self.tab.filter_results
        filter_all_lines = self.tab.filter_all_lines
        old_total = filter_results.size if isinstance(filter_results, Bitset) else 0

        if not isinstance(filter_results, Bitset):
            filter_results = Bitset(new_total_lines)
            self.tab.filter_results = filter_results
        if not isinstance(filter_all_lines, Bitset):
            filter_all_lines = Bitset(new_total_lines)
            self.tab.filter_all_lines = filter_all_lines

        filter_results.resize(new_total_lines)

        has_new_hits = False
        has_tail_payload = False
        base_word = 0
        dirty_start_line = old_total
        inc_res_words: Sequence[int] = ()

        if isinstance(results_data, (tuple, list)) and len(results_data) > 1:
            candidate_words = results_data[1]
            if isinstance(candidate_words, Sequence):
                inc_res_words = candidate_words
            if len(results_data) >= 5 and isinstance(results_data[3], int) and isinstance(results_data[4], int):
                base_word = results_data[3]
                dirty_start_line = max(0, results_data[4])
                has_tail_payload = True

        had_bits_in_dirty_range = False
        if has_tail_payload:
            had_bits_in_dirty_range = filter_results.any_in_range(dirty_start_line, filter_results.size)
            filter_results.clear_from(dirty_start_line)
            if inc_res_words and any(inc_res_words):
                filter_results.merge_chunk_words(base_word, inc_res_words)
                has_new_hits = True
        elif inc_res_words and any(inc_res_words):
            filter_results.or_words(inc_res_words)
            has_new_hits = True

        context_after = self.tab.filter_context_after
        old_all_len = len(filter_all_lines)
        has_new_filtered_lines = False

        if has_tail_payload:
            filter_results.expand_context_incremental(filter_all_lines, dirty_start_line, context_after)
            tail_visible = dirty_start_line < old_total and filter_all_lines.any_in_range(
                dirty_start_line, filter_all_lines.size
            )
            if has_new_hits or had_bits_in_dirty_range or tail_visible or len(filter_all_lines) != old_all_len:
                has_new_filtered_lines = True
        elif context_after > 0:
            filter_results.expand_context_incremental(filter_all_lines, old_total, context_after)
            if len(filter_all_lines) > old_all_len or has_new_hits:
                has_new_filtered_lines = True
        else:
            filter_all_lines.resize(new_total_lines)
            if has_new_hits and inc_res_words:
                filter_all_lines.or_words(inc_res_words)
                has_new_filtered_lines = True

        self.apply_follow_new_lines(mtime_str, ctime_str, force_reload=has_new_filtered_lines)

        # Jeśli w międzyczasie przybyły kolejne linie, uruchom kolejny worker dla oczekujących linii
        if self.tab.follow_active and (self.tab.inc_filter_dirty_from is not None or self.tab.inc_pending_lines > 0):
            indexer = self.tab.indexer
            total_now = indexer.line_count if indexer is not None else 0
            start_line = (
                self.tab.inc_filter_dirty_from
                if self.tab.inc_filter_dirty_from is not None
                else max(0, total_now - self.tab.inc_pending_lines)
            )
            pending = max(1, total_now - start_line)
            self.tab.inc_pending_lines = 0
            self.tab.inc_filter_dirty_from = None
            self._start_incremental_filter(pending, mtime_str, ctime_str, start_line=start_line)

    def apply_follow_new_lines(self, mtime_str: str, ctime_str: str, force_reload: bool = False) -> None:
        if mtime_str:
            self.tab.follow_last_mtime_str = mtime_str
        if ctime_str:
            self.tab.follow_last_ctime_str = ctime_str

        is_filtered = bool(self.tab.filter_active and self.tab.filter_results is not None)
        should_reload = force_reload or not is_filtered

        # Sprawdź czy ta zakładka jest aktywna w UI (dla kart w tle odraczamy ciężkie renderowanie)
        is_active = self.tab.main_window.tabs.currentWidget() == self.tab
        if not is_active:
            if should_reload:
                self.tab.needs_follow_refresh = True
            return

        if is_filtered:
            filter_all = self.tab.filter_all_lines
            total_lines = len(filter_all) if filter_all is not None else 0
            last_start = max(0, total_lines - self.tab.window_size_lines)
        else:
            indexer = self.tab.indexer
            line_count = indexer.line_count if indexer else 0
            last_start = max(0, line_count - self.tab.window_size_lines)

        self.tab.ignore_scroll_events = True
        try:
            self.tab.load_window(at_line=last_start, force_reload=should_reload)
        finally:
            self.tab.ignore_scroll_events = False

        def _scroll_down() -> None:
            if not self.tab.ignore_scroll_events:
                self.tab.ignore_scroll_events = True
                self.tab.text.verticalScrollBar().setValue(self.tab.text.verticalScrollBar().maximum())
                self.tab.ignore_scroll_events = False

        QTimer.singleShot(0, _scroll_down)
        self._set_follow_status(mtime_str, ctime_str)

    @Slot(object, int, int)
    def on_follow_reindex(self, idx: LineIndexer, new_size: int, new_inode: int) -> None:
        if self.tab.indexer is not None:
            try:
                self.tab.indexer.close()
            except (OSError, RuntimeError):
                pass
        self.tab.indexer = idx
        self.tab.last_file_size = new_size if idx.is_compressed else idx.size
        if new_inode != 0:
            self.tab.last_file_inode = new_inode
        file_path = self.tab.file_path
        if file_path:
            try:
                st = Path(file_path).stat()
                self.tab.file_mtime_at_open = st.st_mtime_ns
                self.tab.file_size_at_open = st.st_size
            except OSError:
                pass
        self.tab.inc_pending_lines = 0
        self.tab.inc_filter_dirty_from = None
        self.tab.follow_idle_polls = 0
        reapplied = self._reset_search_and_filter_after_reindex(saved_line=0)
        if not reapplied:
            last_start = max(0, idx.line_count - self.tab.window_size_lines)
            self.tab.ignore_scroll_events = True
            try:
                self.tab.load_window(at_line=last_start, force_reload=True)
                self.tab.text.verticalScrollBar().setValue(self.tab.text.verticalScrollBar().maximum())
            finally:
                self.tab.ignore_scroll_events = False
        try:
            mtime = Path(file_path).stat().st_mtime if file_path else 0
            mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mtime))
        except OSError:
            mtime_str = "?"
        ctime_str = time.strftime("%H:%M:%S")
        if not reapplied:
            self._set_follow_status(mtime_str, ctime_str)

    @Slot(str)
    def on_follow_reindex_failed(self, _err: str) -> None:
        self.tab.set_status(self.tab.t("st_follow_reindex_failed"))
