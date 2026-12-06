"""QThread workers — asynchroniczne indeksowanie, filtrowanie, zapis."""

from __future__ import annotations

import array
import bisect
import errno
import threading
from collections.abc import Mapping
from pathlib import Path
from typing import IO, Any

from PySide6.QtCore import QObject, Signal, Slot

from .bitset import Bitset
from .edit_buffer import EditBuffer
from .exceptions import CompressedSaveError, FileChangedError, SaveCancelledError
from .filter_engine import FilterEngine, FilterStrategy, PlainTextStrategy, RegexStrategy
from .helpers import extract_line_ending, open_maybe_compressed
from .indexer import LineIndexer


class IndexerWorker(QObject):
    """Worker budujący LineIndexer w tle. Emituje sygnały z main thread.

    Możliwy do anulowania — cancel() ustawia flagę, którą _build_parallel
    sprawdza w pętli imap_unordered. Po anulowaniu finished NIE jest emitowane
    (emitowany jest error z komunikatem „cancelled").
    """

    progress = Signal(float)
    finished = Signal(object)  # LineIndexer
    error = Signal(str)

    def __init__(self, path: str, encoding: str, index_interval_bytes: int):
        super().__init__()
        self._path = path
        self._encoding = encoding
        self._index_interval_bytes = index_interval_bytes
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        """Żąda anulowania. Bezpieczne do wywołania z głównego wątku."""
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    @Slot()
    def run(self) -> None:
        try:

            def progress_cb(pct: float) -> None:
                self.progress.emit(pct)

            # Przekaż cancel_event do LineIndexer — sprawdzi go w pętli
            # imap_unordered i przerwie indeksowanie.
            idx = LineIndexer(
                self._path,
                progress_cb=progress_cb,
                encoding=self._encoding,
                index_interval_bytes=self._index_interval_bytes,
                cancel_event=self._cancel_event,
            )
            if self._cancel_event.is_set():
                self.error.emit("cancelled")
                return
            self.finished.emit(idx)
        except BaseException as e:
            self.error.emit(str(e))


class IncrementalIndexWorker(QObject):
    """Worker wykonujący sondowanie metadanych (Close-to-Open) i przyrostową aktualizację LineIndexer w tle."""

    finished = Signal(int, int)  # (new_lines, new_size) — kompatybilność wsteczna
    poll_finished = Signal(object)  # (new_lines, bytes_read, tail_mod, idx_size, obs_size, inode, mtime, reindex)
    error = Signal(str)

    def __init__(
        self,
        indexer: LineIndexer,
        target_size: int | None = None,
        *,
        probe_mode: bool = False,
        last_inode: int = 0,
        last_observed_size: int = 0,
        refresh_dir: bool = False,
    ) -> None:
        super().__init__()
        self._indexer = indexer
        self._target_size = target_size
        self._probe_mode = probe_mode
        self._last_inode = last_inode
        self._last_observed_size = last_observed_size
        self._refresh_dir = refresh_dir
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        """Żąda przerwania skanowania przyrostu. Bezpieczne do wywołania z głównego wątku."""
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _probe_with_estale_retry(self) -> tuple[int, int, float, bool]:
        """Pobiera (size, inode, mtime, estale_unresolved) z ponowieniem przy Stale NFS File Handle."""
        estale_code = getattr(errno, "ESTALE", -1)
        try:
            st = self._indexer.probe_stat(refresh_dir=self._refresh_dir)
            return st.st_size, st.st_ino, float(st.st_mtime), False
        except OSError as exc:
            if estale_code != -1 and exc.errno == estale_code:
                self._indexer.invalidate_file_cache()
                try:
                    st = self._indexer.probe_stat(refresh_dir=True)
                    return st.st_size, st.st_ino, float(st.st_mtime), False
                except OSError:
                    if self._indexer.path.is_file():
                        return 0, 0, 0.0, True
                    raise
            raise

    @Slot()
    def run(self) -> None:
        try:
            if self._cancel_event.is_set():
                self.error.emit("cancelled")
                return

            if self._probe_mode:
                obs_size, current_inode, mtime_sec, force_reindex = self._probe_with_estale_retry()
                if self._cancel_event.is_set():
                    self.error.emit("cancelled")
                    return

                if force_reindex:
                    self.poll_finished.emit((0, 0, False, self._indexer.size, obs_size, current_inode, mtime_sec, True))
                    self.finished.emit(0, self._indexer.size)
                    return

                inode_changed = self._last_inode != 0 and current_inode != self._last_inode
                baseline_size = self._last_observed_size if self._indexer.is_compressed else self._indexer.size
                truncated = obs_size < baseline_size
                if inode_changed or truncated:
                    self.poll_finished.emit((0, 0, False, self._indexer.size, obs_size, current_inode, mtime_sec, True))
                    self.finished.emit(0, self._indexer.size)
                    return

                new_lines = 0
                bytes_read = 0
                tail_modified = False
                if not self._indexer.is_compressed and obs_size > self._indexer.size:
                    new_lines, bytes_read, tail_modified = self._indexer.update_from_detailed(
                        obs_size,
                        cancel_event=self._cancel_event,
                        use_dedicated_handle=True,
                    )
                    if self._cancel_event.is_set():
                        self.error.emit("cancelled")
                        return
                    if bytes_read > 0:
                        self._indexer.invalidate_file_cache()

                self.poll_finished.emit(
                    (
                        new_lines,
                        bytes_read,
                        tail_modified,
                        self._indexer.size,
                        obs_size,
                        current_inode,
                        mtime_sec,
                        False,
                    )
                )
                self.finished.emit(new_lines, self._indexer.size)
                return

            target = self._target_size if self._target_size is not None else self._indexer.size
            new_lines, bytes_read, tail_modified = self._indexer.update_from_detailed(
                target,
                cancel_event=self._cancel_event,
                use_dedicated_handle=True,
            )
            if self._cancel_event.is_set():
                self.error.emit("cancelled")
                return
            if bytes_read > 0 and not self._indexer.is_compressed:
                self._indexer.invalidate_file_cache()
            self.poll_finished.emit((new_lines, bytes_read, tail_modified, self._indexer.size, target, 0, 0.0, False))
            self.finished.emit(new_lines, self._indexer.size)
        except BaseException as e:
            self.error.emit(str(e))


class FilterWorker(QObject):
    """Worker uruchamiający FilterEngine w tle."""

    progress = Signal(float, int, str, object)  # pct, hits, state, partial_results (array lub None)
    finished = Signal(
        object, object, object, object, object, object
    )  # results, context_lines, filter_all_lines, hit_text_map, hit_lines_set, error

    def __init__(
        self,
        engine: FilterEngine,
        pattern: str,
        use_regex: bool,
        case_sensitive: bool,
        negate: bool,
        context_after: int = 0,
        search_in_filter: bool = False,
        filtered_lines: Bitset | None = None,
    ):
        super().__init__()
        self._engine = engine
        self._pattern = pattern
        self._use_regex = use_regex
        self._case_sensitive = case_sensitive
        self._negate = negate
        self._context_after = context_after
        self._search_in_filter = search_in_filter
        self._filtered_lines = filtered_lines
        self._filtered_hits_count = 0

    @Slot()
    def run(self) -> None:
        try:
            current_size = Path(self._engine.path).stat().st_size
            if current_size > self._engine.indexer.size:
                self._engine.indexer.update_from(current_size)
        except OSError:
            pass

        self._filtered_hits_count = 0

        def on_progress(pct: float, hits: int, state: str = "filtering", partial_results: object = None) -> None:
            if state == "context":
                self.progress.emit(pct, hits, state, None)
                return

            res_to_emit = partial_results
            hits_to_emit = hits

            # Optymalizacja 3.1: Maskowanie search_in_filter i zliczanie trafień w tle w workerze zamiast na wątku GUI
            if self._search_in_filter and self._filtered_lines is not None:
                if isinstance(partial_results, tuple) and len(partial_results) == 2:
                    base_word, words = partial_results
                    filtered_words = self._filtered_lines.words
                    flen = len(filtered_words)
                    masked_words = array.array("Q", words)
                    local_count = 0
                    for i in range(len(masked_words)):
                        w_idx = base_word + i
                        if w_idx < flen:
                            masked_words[i] &= filtered_words[w_idx]
                        else:
                            masked_words[i] = 0
                        local_count += masked_words[i].bit_count()

                    self._filtered_hits_count += local_count
                    hits_to_emit = self._filtered_hits_count
                    res_to_emit = (base_word, masked_words) if local_count > 0 else None
                elif isinstance(partial_results, Bitset):
                    res_and = partial_results & self._filtered_lines
                    local_count = len(res_and)
                    self._filtered_hits_count += local_count
                    hits_to_emit = self._filtered_hits_count
                    res_to_emit = res_and if local_count > 0 else None
                elif isinstance(partial_results, list):
                    filtered_set = self._filtered_lines
                    matched = [x for x in partial_results if x in filtered_set]
                    local_count = len(matched)
                    self._filtered_hits_count += local_count
                    hits_to_emit = self._filtered_hits_count
                    res_to_emit = matched if local_count > 0 else None
                else:
                    hits_to_emit = self._filtered_hits_count

            self.progress.emit(pct, hits_to_emit, state, res_to_emit)

        def on_done(results: Any, error: str | None) -> None:
            if error or not results or len(results) == 0:
                self.finished.emit(None, set(), None, {}, set(), error)
                return

            if self._context_after > 0:
                self.progress.emit(100.0, len(results), "context", None)
                filter_all_lines = results.expand_context(self._context_after)
                res_tuple = results.to_raw()
                all_tuple = filter_all_lines.to_raw()
            else:
                self.progress.emit(100.0, len(results), "filtering", None)
                res_tuple = results.to_raw()
                all_tuple = res_tuple

            self.finished.emit(res_tuple, set(), all_tuple, {}, set(), error)

        self._engine.start(
            self._pattern,
            self._use_regex,
            self._case_sensitive,
            self._negate,
            on_progress,
            on_done,
            search_in_filter=self._search_in_filter,
            filtered_lines=self._filtered_lines,
        )


class SaveWorker(QObject):
    """Worker zapisujący edycje w tle."""

    progress = Signal(float)
    finished = Signal(str)  # backup_path
    error = Signal(str)
    file_changed = Signal(str)
    compressed = Signal(str)

    def __init__(
        self,
        edit_buffer: EditBuffer,
        file_path: str,
        expected_mtime: float,
        expected_size: int,
        encoding: str = "utf-8",
    ):
        super().__init__()
        self._edit_buffer = edit_buffer
        self._file_path = file_path
        self._expected_mtime = expected_mtime
        self._expected_size = expected_size
        self._encoding = encoding
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        """Żąda anulowania zapisu. Bezpieczne do wywołania z głównego wątku."""
        self._cancel_event.set()

    @Slot()
    def run(self) -> None:
        try:

            def progress_cb(pct: float) -> None:
                self.progress.emit(pct)

            backup_path = self._edit_buffer.save_to_file(
                self._file_path,
                progress_cb=progress_cb,
                expected_mtime=self._expected_mtime,
                expected_size=self._expected_size,
                encoding=self._encoding,
                cancel_check=self._cancel_event.is_set,
            )
            self.finished.emit(backup_path)
        except BaseException as e:
            if isinstance(e, FileChangedError):
                self.file_changed.emit(str(e))
            elif isinstance(e, CompressedSaveError):
                self.compressed.emit(str(e))
            elif isinstance(e, SaveCancelledError):
                self.error.emit("cancelled")
            else:
                self.error.emit(str(e))


class SaveAsWorker(QObject):
    """Worker zapisujący zawartość (wraz z modyfikacjami z edit_buffer) do nowego pliku w tle."""

    progress = Signal(float)
    finished = Signal()
    error = Signal(str)

    def __init__(
        self, edit_buffer: EditBuffer, src_path: str, dst_path: str, encoding: str = "utf-8", total_lines: int = 0
    ):
        super().__init__()
        self._edit_buffer = edit_buffer
        self._src_path = src_path
        self._dst_path = dst_path
        self._encoding = encoding
        self._total_lines = total_lines
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    @Slot()
    def run(self) -> None:
        try:
            edits = self._edit_buffer.edits
            cancel_set = self._cancel_event.is_set

            with open_maybe_compressed(self._src_path, "rb") as src, open_maybe_compressed(self._dst_path, "wb") as dst:
                if not edits:
                    total_bytes = 0
                    try:
                        total_bytes = Path(self._src_path).stat().st_size
                    except OSError:
                        pass
                    bytes_copied = 0
                    chunk_size = 16 * 1024 * 1024
                    while True:
                        if cancel_set():
                            break
                        chunk = src.read(chunk_size)
                        if not chunk:
                            break
                        dst.write(chunk)
                        bytes_copied += len(chunk)
                        if total_bytes > 0:
                            self.progress.emit(min(100.0, bytes_copied / total_bytes * 100.0))
                else:
                    last_progress_lines = 0
                    for line_no, raw in enumerate(src):
                        if line_no in edits:
                            new_text = edits[line_no]
                            if new_text is not None:
                                dst.write(
                                    new_text.rstrip("\r\n").encode(self._encoding, errors="replace")
                                    + extract_line_ending(raw)
                                )
                        else:
                            dst.write(raw)

                        if self._total_lines and (line_no - last_progress_lines) > 5000:
                            if cancel_set():
                                break
                            self.progress.emit(line_no / self._total_lines * 100.0)
                            last_progress_lines = line_no

            if cancel_set():
                self.error.emit("cancelled")
                try:
                    Path(self._dst_path).unlink()
                except OSError:
                    pass
                return

            self.finished.emit()
        except BaseException as e:
            self.error.emit(str(e))


def _seek_file_to_line(f: Any, target_line: int, indexer: LineIndexer) -> bool:
    lines = indexer.lines
    offsets = indexer.offsets
    if not lines or not offsets:
        return False
    idx = max(0, bisect.bisect_right(lines, target_line) - 1)
    if idx >= len(offsets):
        idx = len(offsets) - 1
    start_offset = offsets[idx]
    start_line = lines[idx]
    f.seek(start_offset)
    needed = target_line - start_line
    return LineIndexer.advance_lines(f, needed)


class ExportWorker(QObject):
    """Worker eksportujący wyniki filtrowania lub pełny plik z uwzględnieniem edycji z edit_buffer."""

    progress = Signal(float)
    finished = Signal(int)  # count
    error = Signal(str)

    def __init__(
        self,
        edit_buffer: EditBuffer,
        src_path: str,
        dst_path: str,
        encoding: str = "utf-8",
        filter_active: bool = False,
        filter_results: Bitset | None = None,
        total_lines: int = 0,
        indexer: LineIndexer | None = None,
    ) -> None:
        super().__init__()
        self._edit_buffer = edit_buffer
        self._src_path = src_path
        self._dst_path = dst_path
        self._encoding = encoding
        self._filter_active = filter_active
        self._filter_results = filter_results
        self._total_lines = total_lines
        self._indexer = indexer
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def _write_line_with_edits(
        self,
        out: IO[bytes],
        line_no: int,
        raw: bytes,
        edits: Mapping[int, str | None],
    ) -> int:
        """Zapisuje pojedynczą linię do strumienia wyjściowego z uwzględnieniem bufora edycji."""
        if line_no in edits:
            new_text = edits[line_no]
            if new_text is not None:
                out.write(new_text.rstrip("\r\n").encode(self._encoding, errors="replace") + extract_line_ending(raw))
                return 1
            return 0
        out.write(raw)
        return 1

    @Slot()
    def run(self) -> None:
        try:
            count = 0

            cancel_set = self._cancel_event.is_set
            edits = self._edit_buffer.edits

            with open_maybe_compressed(self._src_path, "rb") as src, open_maybe_compressed(self._dst_path, "wb") as out:
                if not self._filter_active:
                    if not edits:
                        total_bytes = 0
                        try:
                            total_bytes = Path(self._src_path).stat().st_size
                        except OSError:
                            pass
                        bytes_copied = 0
                        chunk_size = 16 * 1024 * 1024
                        last_byte = b""
                        while True:
                            if cancel_set():
                                break
                            chunk = src.read(chunk_size)
                            if not chunk:
                                break
                            out.write(chunk)
                            bytes_copied += len(chunk)
                            last_byte = chunk[-1:]
                            if self._total_lines <= 0:
                                count += chunk.count(b"\n")
                            if total_bytes > 0:
                                self.progress.emit(min(100.0, bytes_copied / total_bytes * 100.0))
                        if self._total_lines > 0:
                            count = self._total_lines
                        elif bytes_copied > 0 and last_byte != b"\n":
                            count += 1
                    else:
                        last_progress_lines = 0
                        for line_no, raw in enumerate(src):
                            count += self._write_line_with_edits(out, line_no, raw, edits)

                            if self._total_lines and (line_no - last_progress_lines) > 5000:
                                if cancel_set():
                                    break
                                self.progress.emit(line_no / self._total_lines * 100.0)
                                last_progress_lines = line_no
                elif self._filter_results is not None:
                    total_hits = len(self._filter_results)
                    if total_hits > 0:
                        current_line = 0
                        last_progress_lines = 0
                        can_seek = (
                            self._indexer is not None and not self._indexer.is_compressed and hasattr(src, "seek")
                        )

                        for target_line in self._filter_results:
                            if cancel_set():
                                break

                            if target_line < current_line:
                                continue

                            gap = target_line - current_line
                            if gap > 128 and can_seek:
                                assert self._indexer is not None
                                if not _seek_file_to_line(src, target_line, self._indexer):
                                    break
                                current_line = target_line
                            else:
                                while current_line < target_line:
                                    skipped = src.readline()
                                    if not skipped:
                                        break
                                    current_line += 1
                                if current_line < target_line:
                                    break

                            raw = src.readline()
                            if not raw:
                                break
                            current_line += 1

                            count += self._write_line_with_edits(out, target_line, raw, edits)

                            if self._total_lines and (target_line - last_progress_lines) > 5000:
                                self.progress.emit(target_line / self._total_lines * 100.0)
                                last_progress_lines = target_line

            if cancel_set():
                self.error.emit("cancelled")
                try:
                    Path(self._dst_path).unlink()
                except OSError:
                    pass
                return

            self.finished.emit(count)
        except BaseException as e:
            self.error.emit(str(e))


class IncrementalFilterWorker(QObject):
    """Worker wykonujący szybkie, inkrementalne wyszukiwanie w locie (dla nowych danych w Follow)."""

    finished = Signal(object)  # zwraca: krotkę z danymi trafień (res_tuple)

    def __init__(
        self,
        indexer: LineIndexer,
        start_line: int,
        end_line: int,
        pattern: str,
        use_regex: bool,
        case_sensitive: bool,
        negate: bool,
        encoding: str,
    ) -> None:
        super().__init__()
        self._indexer = indexer
        self._start_line = start_line
        self._end_line = end_line
        self._pattern = pattern
        self._use_regex = use_regex
        self._case_sensitive = case_sensitive
        self._negate = negate
        self._encoding = encoding
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        """Anuluje działanie workera inkrementalnego filtrowania."""
        self._cancel_event.set()

    @Slot()
    def run(self) -> None:
        results_array = array.array("Q")
        # Bezpieczne tłumienie wyjątków w wątku pobocznym przy przerwaniu wyszukiwania (stabilność QThread)
        # noinspection PyBroadException
        try:
            strategy: FilterStrategy
            if self._use_regex:
                strategy = RegexStrategy(self._pattern, self._case_sensitive, self._negate, self._encoding)
            else:
                strategy = PlainTextStrategy(self._pattern, self._case_sensitive, self._negate, self._encoding)

            start_offset = self._indexer.offset_of_line(self._start_line)
            if start_offset is not None and not self._indexer.is_compressed:
                chunk_size = 16 * 1024 * 1024
                current_line = self._start_line
                carry = b""
                with open(str(self._indexer.path), "rb") as f:
                    f.seek(start_offset)
                    while not self._cancel_event.is_set():
                        chunk = f.read(chunk_size)
                        if not chunk:
                            break
                        data = carry + chunk if carry else chunk
                        last_nl = data.rfind(b"\n")
                        if last_nl != -1:
                            complete_data = data[: last_nl + 1]
                            carry = data[last_nl + 1 :]
                        else:
                            carry = data
                            continue

                        hits = strategy.match_chunk(complete_data, current_line)
                        results_array.extend(hits)
                        current_line += complete_data.count(b"\n")

                    if not self._cancel_event.is_set() and carry:
                        hits = strategy.match_chunk(carry, current_line)
                        results_array.extend(hits)
            else:
                raw_lines = self._indexer.read_raw_lines(self._start_line, self._end_line - self._start_line)
                cancel_set = self._cancel_event.is_set
                for line_no, raw in raw_lines:
                    if cancel_set():
                        return
                    if strategy.match(raw):
                        results_array.append(line_no)
        except BaseException:
            pass

        if self._cancel_event.is_set():
            return

        start_line = max(0, self._start_line)
        base_word = start_line >> 6
        end_words = (self._end_line + 63) >> 6 if self._end_line > 0 else 0
        tail_word_count = max(0, end_words - base_word)
        tail_words = array.array("Q", [0] * tail_word_count)
        hit_count = 0
        for line_no in results_array:
            if start_line <= line_no < self._end_line:
                w_idx = (line_no >> 6) - base_word
                bit_mask = 1 << (line_no & 63)
                if not (tail_words[w_idx] & bit_mask):
                    tail_words[w_idx] |= bit_mask
                    hit_count += 1

        res_tuple: tuple[int, array.array[int], int, int, int] = (
            self._end_line,
            tail_words,
            hit_count,
            base_word,
            start_line,
        )

        self.finished.emit(res_tuple)
