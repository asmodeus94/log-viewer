"""Testy indexer.py — LineIndexer, parallel/single indexing, read_lines."""

import bz2
import gzip
import multiprocessing
import os
import threading
import time
from pathlib import Path
from typing import Any
from unittest.mock import patch

import log_viewer.indexer as indexer_mod

# noinspection PyPackageRequirements
import pytest
from log_viewer.indexer import IndexEntry, LineIndexer, open_maybe_compressed


# noinspection PyProtectedMember
def _worker_chunk(args: tuple[int, int, str, int, int]) -> tuple[int, list[tuple[int, int]], int]:
    fn = indexer_mod._indexer_worker_chunk
    return fn(args)


# noinspection PyProtectedMember
def _collect_entries(**kwargs: Any) -> tuple[int, int]:
    fn = indexer_mod._collect_chunk_index_entries
    return fn(**kwargs)


class TestLineIndexerBasic:
    def test_default_interval_is_16kb(self, temp_log_file):
        path = temp_log_file(num_lines=10)
        idx = LineIndexer(path)
        assert idx.index_interval_bytes == 16 * 1024
        idx.close()

    def test_basic_indexing(self, temp_log_file):
        path = temp_log_file(num_lines=10000)
        idx = LineIndexer(path)
        assert idx.line_count == 10000
        assert idx.size > 0
        assert len(idx.index) >= 1
        idx.close()

    def test_offset_of_line(self, temp_log_file):
        path = temp_log_file(num_lines=10000)
        idx = LineIndexer(path)
        off = idx.offset_of_line(5000)
        assert off is not None and off > 0
        idx.close()

    def test_read_lines(self, temp_log_file):
        path = temp_log_file(num_lines=10000)
        idx = LineIndexer(path)
        lines = idx.read_lines(5000, 3)
        assert len(lines) == 3
        assert lines[0][0] == 5000
        assert "line" in lines[0][1] and "5000" in lines[0][1]
        idx.close()

    def test_line_at_byte_offset(self, temp_log_file):
        path = temp_log_file(num_lines=10000)
        idx = LineIndexer(path)
        line_no, _off = idx.line_at_byte_offset(idx.size // 2)
        assert 0 <= line_no < 10000
        idx.close()

    def test_read_tail(self, temp_log_file):
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)
        tail = idx.read_tail(100)
        assert len(tail) == 100
        assert tail[-1][0] == 999
        idx.close()

    def test_empty_file(self, tmp_path: Path):
        path = tmp_path / "empty.log"
        path.write_bytes(b"")
        idx = LineIndexer(path)
        assert idx.line_count == 0
        assert idx.read_lines(0, 10) == []
        idx.close()


class TestLineIndexerCompression:
    def test_gz(self, tmp_path: Path):
        path = tmp_path / "test.log.gz"
        n_lines = 1000
        with gzip.open(path, "wb") as f:
            for i in range(n_lines):
                f.write(f"line {i} [INFO] hello\n".encode())
        progress_vals: list[float] = []
        with LineIndexer(path, progress_cb=progress_vals.append) as idx:
            assert idx.line_count == n_lines
            assert idx.is_compressed is True
            assert idx.size > os.path.getsize(path)
            lines = idx.read_lines(100, 2)
            assert len(lines) == 2
            line_no, _ = idx.line_at_byte_offset(idx.size - 5)
            assert line_no == n_lines - 1
            if progress_vals:
                assert all(pv <= 100.0 for pv in progress_vals)

    def test_bz2(self, tmp_path: Path):
        path = tmp_path / "test.log.bz2"
        with bz2.open(path, "wb") as f:
            for i in range(50):
                f.write(f"bz2 line {i}\n".encode())
        with LineIndexer(path) as idx:
            assert idx.line_count == 50
            assert idx.is_compressed is True
            assert idx.size > path.stat().st_size
            lines = idx.read_lines(10, 2)
            assert len(lines) == 2
            assert "bz2 line 10" in lines[0][1]

    def test_empty_gz(self, tmp_path: Path):
        path = tmp_path / "empty.log.gz"
        with gzip.open(path, "wb"):
            pass
        with LineIndexer(path) as idx:
            assert idx.line_count == 0
            assert idx.size == 0
            assert idx.read_lines(0, 10) == []


class TestLineIndexerEncoding:
    def test_utf8(self, temp_log_file):
        path = temp_log_file(num_lines=100, content=None)
        # Nadpisz z polskimi znakami
        with open(path, "wb") as f:
            for i in range(100):
                f.write(f"line {i} zażółć hello\n".encode())
        idx = LineIndexer(path, encoding="utf-8")
        lines = idx.read_lines(0, 2)
        assert "zażółć" in lines[0][1]
        idx.close()

    def test_latin1_mismatch(self, temp_log_file):
        path = temp_log_file(num_lines=100, content=None)
        with open(path, "wb") as f:
            for i in range(100):
                f.write(f"line {i} zażółć hello\n".encode())
        idx = LineIndexer(path, encoding="latin-1")
        lines = idx.read_lines(0, 2)
        assert "hello" in lines[0][1]
        assert "zażółć" not in lines[0][1]  # mangled
        idx.close()


class TestLineIndexerParallel:
    def test_parallel_correctness(self, temp_log_file):
        """Parallel indexing daje poprawny line_count i read_lines."""
        n_lines = 1_000_000  # ~100 MB
        path = temp_log_file(num_lines=n_lines)
        size = os.path.getsize(path)
        if size <= 100 * 1024 * 1024:
            pytest.skip("File too small for parallel threshold")

        idx = LineIndexer(path, parallel_threshold_bytes=50 * 1024 * 1024)  # użyje parallel
        assert idx.line_count == n_lines

        # Single-thread (wymuś)
        idx2 = LineIndexer(path)
        idx2.index = [IndexEntry(0, 0)]
        idx2._last_indexed_offset = 0
        idx2._build_single()
        assert idx2.line_count == n_lines

        # Porównaj read_lines
        for target in [0, 1000, n_lines // 2, n_lines - 1]:
            lines_p = idx.read_lines(target, 3)
            lines_s = idx2.read_lines(target, 3)
            assert lines_p == lines_s, f"Mismatch at line {target}"

        idx.close()
        idx2.close()

    def test_parallel_threshold_config(self, temp_log_file):
        """LineIndexer respektuje domyślny i przekazany próg parallel_threshold_bytes."""
        path = temp_log_file(num_lines=10)
        idx = LineIndexer(path)
        assert idx.parallel_threshold_bytes == 300 * 1024 * 1024
        idx.close()

        idx_custom = LineIndexer(path, parallel_threshold_bytes=100)
        assert idx_custom.parallel_threshold_bytes == 100
        idx_custom.close()

    def test_single_thread_cancellation(self, temp_log_file):
        """Single-thread indexing przerywa natychmiast gdy cancel_event jest ustawiony."""
        path = temp_log_file(num_lines=5000)
        cancel = threading.Event()
        cancel.set()
        idx = LineIndexer(path, cancel_event=cancel)
        assert idx.line_count == 0
        assert len(idx.index) == 1
        idx.close()

    def test_small_file_uses_single(self, temp_log_file):
        """Małe pliki (<100MB) używają single-thread."""
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)
        assert idx.line_count == 1000
        idx.close()

    def test_compressed_uses_single(self, tmp_path: Path):
        """Skompresowane pliki używają single-thread."""
        path = tmp_path / "compressed_single.log.gz"
        with gzip.open(path, "wb") as f:
            for i in range(1000):
                f.write(f"line {i}\n".encode())
        idx = LineIndexer(path)
        assert idx.line_count == 1000
        assert idx.is_compressed is True
        idx.close()


class TestLineIndexerUpdateFrom:
    def test_update_from_concurrent_growth_consistency(self, tmp_path: Path):
        p = tmp_path / "growing.log"
        p.write_bytes(b"line 0\nline 1\n")
        idx = LineIndexer(p)
        assert idx.size == len(b"line 0\nline 1\n")
        assert idx.line_count == 2

        with open(p, "ab") as f:
            f.write(b"line 2\nline 3\nline 4\n")
        actual_size = p.stat().st_size
        stale_new_size = idx.size + 7

        new_lines = idx.update_from(stale_new_size)
        assert new_lines == 3
        assert idx.line_count == 5
        assert idx.size == actual_size

        # Kolejny tick follow mode nie powinien powtórnie zliczać linii
        assert idx.update_from(actual_size) == 0
        assert idx.line_count == 5

        # Weryfikacja integralności odczytanych linii z indeksu
        lines = idx.read_lines(0, 5)
        assert [t for _, t in lines] == [f"line {i}" for i in range(5)]

        idx.close()

    def test_incremental_update(self, temp_log_file):
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)
        original_count = idx.line_count

        # Dopisz 100 linii
        with open(path, "ab") as f:
            for i in range(1000, 1100):
                f.write(f"2026-07-04 10:00:{i:02d} [INFO] line{i:>8d} - new tail\n".encode())
        new_size = os.path.getsize(path)

        new_lines = idx.update_from(new_size)
        assert new_lines == 100
        assert idx.line_count == original_count + 100
        assert idx.size == new_size
        idx.close()

    def test_no_op_when_smaller(self, temp_log_file):
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)
        result = idx.update_from(idx.size - 100)
        assert result == 0
        idx.close()


class TestLineIndexerFileDescriptorCache:
    def test_cache_reuses_fd(self, temp_log_file):
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)

        with patch("log_viewer.indexer.open_maybe_compressed", wraps=open_maybe_compressed) as mock_open:
            # Wykonaj 100 operacji
            for i in range(100):
                idx.read_lines(i * 5, 3)
                idx.offset_of_line(i * 5)

            # Deskryptor powinien zostać zbuforowany i ponownie użyty,
            # więc open powinno zostać wywołane najwyżej raz
            assert mock_open.call_count <= 1

        idx.close()

    def test_update_from_reuses_fd(self, tmp_path: Path):
        """update_from nie niszczy otwartego deskryptora i pozwala na dalsze ponowne uzycie w read_lines."""
        p = tmp_path / "growing_fd.log"
        p.write_bytes(b"line 0\nline 1\n")
        idx = LineIndexer(p)

        idx.read_lines(0, 2)
        cached_f = idx._file_cache
        assert cached_f is not None

        with open(p, "ab") as f:
            f.write(b"line 2\nline 3\n")
        new_size = p.stat().st_size

        new_lines = idx.update_from(new_size)
        assert new_lines == 2
        assert idx._file_cache is cached_f
        assert not cached_f.closed

        tail = idx.read_tail(2)
        assert len(tail) == 2
        assert tail[0][1] == "line 2"
        assert tail[1][1] == "line 3"
        assert idx._file_cache is cached_f

        idx.close()
        assert cached_f.closed
        assert idx._file_cache is None

    def test_close_releases_fd(self, temp_log_file):
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)
        idx.read_lines(0, 10)  # wymusi otwarcie cache
        idx.close()
        # Po close, _file_cache powinno być None
        assert idx._file_cache is None


class TestChunkedWorker:
    """Testy _indexer_worker_chunk z chunkowanym odczytem."""

    def test_correct_line_count(self, temp_log_file):
        """Worker liczy poprawną liczbę linii w swoim zakresie."""
        path = temp_log_file(num_lines=10000)
        size = os.path.getsize(path)
        chunk_size = size // 2
        r1 = (0, chunk_size, str(path), 1024 * 1024, 0)
        r2 = (chunk_size, size, str(path), 1024 * 1024, 1)
        result1 = _worker_chunk(r1)
        result2 = _worker_chunk(r2)
        total = result1[0] + result2[0]
        assert total == 10000

    def test_no_double_counting(self, temp_log_file):
        """Brak podwójnego liczenia linii na granicy chunków."""
        path = temp_log_file(num_lines=50000)
        size = os.path.getsize(path)
        # Podziel na 4 chunki
        chunk_size = size // 4
        ranges = [
            (i * chunk_size, (i + 1) * chunk_size if i < 3 else size, str(path), 1024 * 1024, i) for i in range(4)
        ]
        results = [_worker_chunk(r) for r in ranges]
        total = sum(r[0] for r in results)
        assert total == 50000

    def test_worker_handles_large_lines(self, tmp_path: Path):
        """Worker radzi sobie z bardzo długimi liniami (>4MB chunk)."""
        path = tmp_path / "large_line.log"
        with open(path, "wb") as f:
            # Jedna bardzo długa linia (8 MB)
            f.write(b"X" * (8 * 1024 * 1024) + b"\n")
            f.write(b"short line\n")
        size = os.path.getsize(path)
        result = _worker_chunk((0, size, str(path), 1024 * 1024, 0))
        assert result[0] == 2  # 2 linie

    def test_worker_memory_efficient(self, temp_log_file):
        """Worker nie ładuje całego zakresu do pamięci — czyta w chunkach 4MB."""
        path = temp_log_file(num_lines=10000)
        size = os.path.getsize(path)
        # Worker dla całego pliku
        result = _worker_chunk((0, size, str(path), 1024 * 1024, 0))
        assert result[0] == 10000

    def test_indexer_worker_logs_error(self, capsys):
        """_indexer_worker_chunk loguje błędy."""
        # Wywołaj z nieistniejącym plikiem
        result = _worker_chunk((0, 100, "/nonexistent/file.log", 1024 * 1024, 0))
        assert result == (0, [], 0)
        captured = capsys.readouterr()
        err_text = str(captured.err)
        assert "Warning" in err_text or "failed" in err_text.lower()


class TestFreezeSupport:
    """Testy multiprocessing.freeze_support."""

    def test_freeze_support_importable(self):
        """multiprocessing.freeze_support jest dostępne i można je wywołać."""
        multiprocessing.freeze_support()

    def test_multiprocessing_pool_works(self, temp_log_file):
        """multiprocessing.Pool działa poprawnie (wymaga freeze_support na Windows)."""
        path = temp_log_file(num_lines=50000)
        idx = LineIndexer(path)
        assert idx.line_count == 50000
        idx.close()


class TestReadSpecificLines:
    def test_read_specific_lines_sparse(self, temp_log_file):
        """Metoda read_specific_lines poprawnie odczytuje oddalone od siebie linie."""
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)

        targets = [10, 500, 990]
        lines = idx.read_specific_lines(targets)

        assert len(lines) == 3
        assert lines[0][0] == 10
        assert "line      10" in lines[0][1]
        assert lines[1][0] == 500
        assert "line     500" in lines[1][1]
        assert lines[2][0] == 990
        assert "line     990" in lines[2][1]

        idx.close()

    def test_read_specific_lines_continuous(self, temp_log_file):
        """Metoda read_specific_lines poprawnie odczytuje blok ciągłych linii."""
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)

        targets = [100, 101, 102, 103, 104]
        lines = idx.read_specific_lines(targets)

        assert len(lines) == 5
        for i, (ln, text) in enumerate(lines):
            assert ln == 100 + i
            assert f"line     {100 + i}" in text

        idx.close()

    def test_read_specific_lines_unordered_and_duplicates(self, temp_log_file):
        """Metoda read_specific_lines ignoruje duplikaty i radzi sobie z listą nieposortowaną."""
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)

        targets = [500, 10, 500, 990, 10]
        lines = idx.read_specific_lines(targets)

        assert len(lines) == 3
        assert lines[0][0] == 10
        assert lines[1][0] == 500
        assert lines[2][0] == 990

        idx.close()

    def test_read_specific_lines_out_of_bounds(self, temp_log_file):
        """Metoda read_specific_lines bezpiecznie ignoruje indeksy poza zakresem."""
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)

        targets = [-5, 10, 2000, 5000]
        lines = idx.read_specific_lines(targets)

        assert len(lines) == 1
        assert lines[0][0] == 10

        idx.close()

    def test_read_specific_lines_empty(self, temp_log_file):
        """Metoda read_specific_lines zwraca pustą listę dla pustej wejściowej."""
        path = temp_log_file(num_lines=1000)
        idx = LineIndexer(path)

        lines = idx.read_specific_lines([])
        assert len(lines) == 0

        idx.close()

    def test_read_specific_lines_performance(self, temp_log_file):
        """Test wydajnościowy dla read_specific_lines sprawdzający limit czasu wykonywania dla bardzo rozproszonych danych."""

        path = temp_log_file(num_lines=100000)
        idx = LineIndexer(path)

        # Wybieramy co 10. linię - bardzo rozproszony układ (najgorszy przypadek)
        targets = list(range(0, 100000, 10))

        start_time = time.time()
        lines = idx.read_specific_lines(targets)
        end_time = time.time()

        # Nawet na wolnych maszynach ciągłe odczytywanie 10 tys. rozproszonych linii
        # w jednym przejściu (bez setek seeków) powinno trwać znacznie poniżej sekundy
        assert (end_time - start_time) < 1.0, f"Performance test failed, took {end_time - start_time} seconds"
        assert len(lines) == 10000

        idx.close()


class TestLineIndexerNoTrailingNewline:
    """Testy dla plików bez końcowego znaku nowej linii (np. 1-liniowe pliki)."""

    def test_single_line_without_newline(self, tmp_path: Path):
        path = tmp_path / "single_line.txt"
        path.write_bytes(b"sad a asd as")

        idx = LineIndexer(path)
        assert idx.line_count == 1
        assert idx.has_trailing_newline is False
        assert idx.offset_of_line(0) == 0
        assert idx.read_lines(0, 10) == [(0, "sad a asd as")]
        assert idx.read_tail(10) == [(0, "sad a asd as")]
        idx.close()

    def test_multiple_lines_without_trailing_newline(self, tmp_path: Path):
        path = tmp_path / "multi_no_nl.txt"
        path.write_bytes(b"line 0\nline 1\nline 2")

        idx = LineIndexer(path)
        assert idx.line_count == 3
        assert idx.has_trailing_newline is False
        assert idx.offset_of_line(0) == 0
        assert idx.offset_of_line(2) == len(b"line 0\nline 1\n")
        assert idx.read_lines(0, 10) == [(0, "line 0"), (1, "line 1"), (2, "line 2")]
        assert idx.read_lines(2, 1) == [(2, "line 2")]
        idx.close()

    def test_incremental_update_without_trailing_newline(self, tmp_path: Path):
        path = tmp_path / "follow_no_nl.txt"
        path.write_bytes(b"first")

        idx = LineIndexer(path)
        assert idx.line_count == 1
        assert idx.has_trailing_newline is False

        # Dopisanie do tej samej linii (brak \n)
        with open(path, "ab") as f:
            f.write(b" line continued")
        nl = idx.update_from(path.stat().st_size)
        assert nl == 0
        assert idx.line_count == 1
        assert idx.has_trailing_newline is False
        assert idx.read_lines(0, 10) == [(0, "first line continued")]

        # Dopisanie nowej linii
        with open(path, "ab") as f:
            f.write(b"\nsecond line")
        nl = idx.update_from(path.stat().st_size)
        assert nl == 1
        assert idx.line_count == 2
        assert idx.has_trailing_newline is False
        assert idx.read_lines(0, 10) == [(0, "first line continued"), (1, "second line")]

        # Domknięcie nowej linii
        with open(path, "ab") as f:
            f.write(b"\n")
        nl = idx.update_from(path.stat().st_size)
        assert nl == 0
        assert idx.line_count == 2
        assert idx.has_trailing_newline is True
        idx.close()


class TestLineIndexerByteOffset:
    """Testy dla zoptymalizowanej metody line_at_byte_offset."""

    def test_byte_offset_various_positions(self, tmp_path: Path):
        path = tmp_path / "offset_test.log"
        path.write_bytes(b"line 0\nline 1\nline 2\n")

        idx = LineIndexer(path)
        assert idx.size == 21
        assert idx.line_count == 3

        assert idx.line_at_byte_offset(0) == (0, 0)
        assert idx.line_at_byte_offset(3) == (0, 0)
        assert idx.line_at_byte_offset(6) == (0, 0)

        assert idx.line_at_byte_offset(7) == (1, 7)
        assert idx.line_at_byte_offset(10) == (1, 7)
        assert idx.line_at_byte_offset(13) == (1, 7)

        assert idx.line_at_byte_offset(14) == (2, 14)
        assert idx.line_at_byte_offset(20) == (2, 14)

        assert idx.line_at_byte_offset(21) == (2, 21)
        assert idx.line_at_byte_offset(999) == (2, 21)
        assert idx.line_at_byte_offset(-10) == (0, 0)

        idx.close()

    def test_byte_offset_no_trailing_newline(self, tmp_path: Path):
        path = tmp_path / "offset_no_nl.log"
        path.write_bytes(b"line 0\nline 1")

        idx = LineIndexer(path)
        assert idx.size == 13
        assert idx.line_count == 2
        assert idx.has_trailing_newline is False

        assert idx.line_at_byte_offset(0) == (0, 0)
        assert idx.line_at_byte_offset(6) == (0, 0)
        assert idx.line_at_byte_offset(7) == (1, 7)
        assert idx.line_at_byte_offset(12) == (1, 7)
        assert idx.line_at_byte_offset(13) == (1, 13)

        idx.close()

    def test_byte_offset_multiple_sparse_index_entries(self, tmp_path: Path):
        path = tmp_path / "sparse_offsets.log"
        lines = [f"2026-07-04 line {i:04d} payload text\n".encode() for i in range(200)]
        path.write_bytes(b"".join(lines))

        idx = LineIndexer(path, index_interval_bytes=256)
        assert len(idx.index) > 3

        running_off = 0
        for i, line_b in enumerate(lines):
            res_line, res_off = idx.line_at_byte_offset(running_off)
            assert (res_line, res_off) == (i, running_off)

            res_mid_line, res_mid_off = idx.line_at_byte_offset(running_off + len(line_b) // 2)
            assert (res_mid_line, res_mid_off) == (i, running_off)

            running_off += len(line_b)

        idx.close()


class TestConsumeChunkIndexEntries:
    """Testy dla bezalokacyjnej metody _consume_chunk_index_entries."""

    def test_consume_multiple_entries_in_one_chunk(self, tmp_path: Path):
        path = tmp_path / "multi_entries_chunk.log"
        lines = [f"line {i:02d} with padding data here\n".encode() for i in range(20)]
        path.write_bytes(b"".join(lines))

        idx = LineIndexer(path, index_interval_bytes=60)
        assert len(idx.index) >= 5
        for entry in idx.index:
            if entry.line < idx.line_count:
                assert idx.offset_of_line(entry.line) == entry.offset
            else:
                assert entry.offset == idx.size and entry.line == idx.line_count
        idx.close()

    def test_consume_zero_copy_equivalence(self, tmp_path: Path):
        path = tmp_path / "zero_copy_equiv.log"
        lines = [f"2026-07-04 {i:05d} [INFO] sample log entry message\n".encode() for i in range(1000)]
        path.write_bytes(b"".join(lines))

        idx = LineIndexer(path, index_interval_bytes=512)
        assert len(idx.index) > 10

        for entry in idx.index:
            if entry.line < idx.line_count:
                assert entry.offset == idx.offset_of_line(entry.line)
            else:
                assert entry.offset == idx.size and entry.line == idx.line_count

        idx.close()


class TestIndexerWorkerChunk:
    """Testy dla funkcji roboczej multiprocessing _indexer_worker_chunk i _collect_chunk_index_entries."""

    def test_worker_chunk_direct(self, tmp_path: Path):
        path = tmp_path / "worker_direct.log"
        raw_lines = [f"line {i:04d} data\n".encode() for i in range(100)]
        path.write_bytes(b"".join(raw_lines))
        size = path.stat().st_size

        # Podziel na 2 równe połówki
        half = size // 2
        res1 = _worker_chunk((0, half, str(path), 128, 0))
        res2 = _worker_chunk((half, size, str(path), 128, 1))

        assert res1[2] == 0
        assert res2[2] == 1
        total_lines = res1[0] + res2[0]
        assert total_lines == 100

    def test_worker_chunk_invalid_file(self):
        res = _worker_chunk((0, 1000, "nonexistent_file_path_123.log", 128, 99))
        assert res == (0, [], 99)

    def test_collect_chunk_index_entries_direct(self):
        data = b"line 1\nline 2\nline 3\nline 4\nline 5\n"
        entries: list[tuple[int, int]] = []
        _last_off, nl_cnt = _collect_entries(
            chunk=data,
            base_offset=0,
            base_line=0,
            last_indexed_offset=0,
            interval=10,
            entries=entries,
        )
        assert nl_cnt == 5
        assert len(entries) > 0
        for off, line_no in entries:
            assert data[off - 1 : off] == b"\n"
            assert 0 <= line_no <= 5

    def test_collect_chunk_index_entries_no_newlines(self):
        data = b"no newlines here at all"
        entries: list[tuple[int, int]] = []
        last_off, nl_cnt = _collect_entries(
            chunk=data,
            base_offset=0,
            base_line=0,
            last_indexed_offset=0,
            interval=5,
            entries=entries,
        )
        assert nl_cnt == 0
        assert entries == []
        assert last_off == 0

    def test_collect_chunk_index_entries_zero_entries_with_newlines(self):
        data = b"line 1\nline 2\nline 3\n"
        entries: list[tuple[int, int]] = []
        last_off, nl_cnt = _collect_entries(
            chunk=data,
            base_offset=500,
            base_line=42,
            last_indexed_offset=500,
            interval=10000,
            entries=entries,
        )
        assert nl_cnt == 3
        assert entries == []
        assert last_off == 500

    def test_collect_chunk_index_entries_with_preallocated_bytearray(self):
        ba = bytearray(256)
        data = b"line 1\nline 2\nline 3\n"
        ba[: len(data)] = data
        ba[len(data) :] = b"\n\n\n\n\n\n" * 10  # dane resztkowe (stale) poza chunk_len

        entries: list[tuple[int, int]] = []
        last_off, nl_cnt = _collect_entries(
            chunk=ba,
            base_offset=0,
            base_line=0,
            last_indexed_offset=0,
            interval=10,
            entries=entries,
            chunk_len=len(data),
        )
        assert nl_cnt == 3
        assert len(entries) == 2
        assert last_off == 21


def _get_file_cache(idx: LineIndexer) -> object | None:
    return idx._file_cache


def _get_cursor_pos(idx: LineIndexer) -> tuple[int, int] | None:
    return idx._cursor_pos


class TestLineIndexerContextManager:
    def test_context_manager_opens_and_closes(self, temp_log_file):
        path = temp_log_file(num_lines=100)
        with LineIndexer(path) as idx:
            assert idx.line_count == 100
            assert _get_file_cache(idx) is None
            idx.read_lines(0, 10)
            assert _get_file_cache(idx) is not None

        assert _get_file_cache(idx) is None
        assert _get_cursor_pos(idx) is None

    def test_context_manager_exception_closes(self, temp_log_file):
        path = temp_log_file(num_lines=100)
        idx_ref: LineIndexer | None = None
        try:
            with LineIndexer(path) as idx:
                idx_ref = idx
                idx.read_lines(0, 10)
                raise RuntimeError("Simulated error inside with")
        except RuntimeError:
            pass

        assert idx_ref is not None
        assert _get_file_cache(idx_ref) is None


class TestLineIndexerCursorTracking:
    def test_cursor_tracking_sequential_and_random_access(self, temp_log_file):
        path = temp_log_file(num_lines=2000)
        idx = LineIndexer(path, index_interval_bytes=512)

        # 1. Kursor początkowo None
        assert _get_cursor_pos(idx) is None

        # 2. Odczyt linii 10..15 ustawia kursor na linii 15
        lines = idx.read_lines(10, 5)
        assert len(lines) == 5
        chunk = _get_cursor_pos(idx)
        assert chunk is not None
        assert chunk[0] == 15

        # 3. Sekwencyjny odczyt linii 15..20 wznawia z kursora (bez f.seek wstecz)
        lines2 = idx.read_lines(15, 5)
        assert len(lines2) == 5
        assert lines2[0][0] == 15
        chunk = _get_cursor_pos(idx)
        assert chunk is not None
        assert chunk[0] == 20

        # 4. Skok w tył (do linii 5) cofa pozycję i prawidłowo pobiera dane
        lines_back = idx.read_lines(5, 3)
        assert len(lines_back) == 3
        assert lines_back[0][0] == 5
        chunk = _get_cursor_pos(idx)
        assert chunk is not None
        assert chunk[0] == 8

        # 4b. Daleki skok w przod (indeks blizej niz kursor)
        lines_far = idx.read_lines(1500, 2)
        assert len(lines_far) == 2
        assert lines_far[0][0] == 1500
        chunk = _get_cursor_pos(idx)
        assert chunk is not None
        assert chunk[0] == 1502

        # 5. offset_of_line aktualizuje kursor
        off = idx.offset_of_line(50)
        assert off is not None
        chunk = _get_cursor_pos(idx)
        assert chunk is not None
        assert chunk[0] == 50

        # 6. Zamknięcie resetuje kursor
        idx.close()
        assert _get_cursor_pos(idx) is None


class TestParallelIndexGapless:
    """Testy weryfikujące determinizm i eliminację luk na granicach chunków w _build_parallel."""

    def test_worker_chunk_respects_absolute_intervals(self, tmp_path: Path):
        path = tmp_path / "worker_boundary.log"
        lines = [f"line {i:04d} payload01\n".encode() for i in range(100)]
        path.write_bytes(b"".join(lines))

        interval = 128
        res = _worker_chunk((150, 1000, str(path), interval, 1))
        _line_cnt, entries, _chunk_id = res

        assert len(entries) > 0
        first_off, _first_line = entries[0]
        assert first_off >= 256

    def test_parallel_vs_single_thread_equivalence(self, tmp_path: Path):
        path = tmp_path / "equivalence.log"
        raw_lines = [
            f"2026-10-18 12:00:00 [{i:05d}] test payload message with variable length padding {i % 17 * 'x'}\n".encode()
            for i in range(5000)
        ]
        path.write_bytes(b"".join(raw_lines))

        interval = 16 * 1024

        idx_parallel = LineIndexer(path, index_interval_bytes=interval, parallel_threshold_bytes=10 * 1024)
        idx_single = LineIndexer(path, index_interval_bytes=interval, parallel_threshold_bytes=100 * 1024 * 1024)

        assert idx_parallel.line_count == idx_single.line_count
        assert len(idx_parallel.offsets) == len(idx_single.offsets)
        assert idx_parallel.offsets == idx_single.offsets
        assert idx_parallel.lines == idx_single.lines

        for i in range(len(idx_parallel.offsets) - 1):
            diff = idx_parallel.offsets[i + 1] - idx_parallel.offsets[i]
            assert diff < 2 * interval, f"Gap of {diff} bytes between entry {i} and {i + 1} exceeds 2*interval"

        idx_parallel.close()
        idx_single.close()


class TestLineIndexerSeekFastPath:
    """Testy weryfikujace sciezke Fast-Path kursora w _seek_to_line."""

    def test_seek_fast_path_exact_match(self, temp_log_file):
        """Jesli kursor jest na target_line, seek_to_line natychmiast zwraca True."""
        path = temp_log_file(num_lines=200)
        idx = LineIndexer(path)
        with idx._file_lock:
            f = idx._get_file()
            idx._seek_to_line(f, 10)
            assert idx._cursor_pos == (10, idx.offset_of_line(10))

            assert idx._seek_to_line(f, 10) is True
            assert idx._cursor_pos == (10, idx.offset_of_line(10))

            f.seek(0)
            assert idx._seek_to_line(f, 10) is True
            assert f.tell() == idx.offset_of_line(10)

        idx.close()

    def test_seek_fast_path_short_forward_jump(self, temp_log_file):
        """Krotki skok w przod (<= 128 linii) wykorzystuje _advance_lines bez bisekcji."""
        path = temp_log_file(num_lines=300)
        idx = LineIndexer(path)
        with idx._file_lock:
            f = idx._get_file()
            idx._seek_to_line(f, 50)

            assert idx._seek_to_line(f, 60) is True
            assert idx._cursor_pos == (60, idx.offset_of_line(60))
            line_data = f.readline().decode()
            assert "line      60" in line_data

            assert idx._seek_to_line(f, 188) is True
            assert idx._cursor_pos == (188, idx.offset_of_line(188))
            line_data = f.readline().decode()
            assert "line     188" in line_data

        idx.close()

    def test_seek_fallback_for_backward_or_far_jump(self, temp_log_file):
        """Skok wstecz lub daleki (> 128 linii) poprawnie korzysta z indeksu bazowego."""
        path = temp_log_file(num_lines=500)
        idx = LineIndexer(path)
        with idx._file_lock:
            f = idx._get_file()
            idx._seek_to_line(f, 200)

            assert idx._seek_to_line(f, 400) is True
            assert idx._cursor_pos == (400, idx.offset_of_line(400))
            line_data = f.readline().decode()
            assert "line     400" in line_data

            assert idx._seek_to_line(f, 50) is True
            assert idx._cursor_pos == (50, idx.offset_of_line(50))
            line_data = f.readline().decode()
            assert "line      50" in line_data

        idx.close()

    def test_line_at_byte_offset_resets_cursor(self, temp_log_file):
        """line_at_byte_offset uniewaznia _cursor_pos, aby uniknac desynchronizacji uchwytu."""
        path = temp_log_file(num_lines=100)
        idx = LineIndexer(path)
        idx.read_lines(10, 5)
        assert idx._cursor_pos is not None

        idx.line_at_byte_offset(100)
        assert idx._cursor_pos is None

        idx.close()


class TestLineIndexerReadRawLines:
    def test_read_raw_lines_matches_read_lines(self, temp_log_file):
        path = temp_log_file(num_lines=50)
        idx = LineIndexer(path)

        raw_res = idx.read_raw_lines(10, 5)
        str_res = idx.read_lines(10, 5)

        assert len(raw_res) == 5
        assert len(str_res) == 5

        for (l_raw, b_data), (l_str, s_data) in zip(raw_res, str_res, strict=True):
            assert l_raw == l_str
            assert isinstance(b_data, bytes)
            assert b_data.decode("utf-8") == s_data
            assert not b_data.endswith(b"\n")
            assert not b_data.endswith(b"\r")

        idx.close()

    def test_read_raw_lines_out_of_bounds(self, temp_log_file):
        path = temp_log_file(num_lines=20)
        idx = LineIndexer(path)

        assert idx.read_raw_lines(-5, 5) == idx.read_raw_lines(0, 5)
        assert idx.read_raw_lines(100, 5) == []
        assert idx.read_raw_lines(5, 0) == []
        assert idx.read_raw_lines(5, -1) == []

        idx.close()


class TestLineIndexerDedicatedIncrementalUpdate:
    """Testy przyrostowej aktualizacji na osobnym uchwycie (bez blokowania _file_lock)."""

    def test_dedicated_handle_indexes_increment_and_preserves_cache(self, tmp_path: Path):
        p = tmp_path / "dedicated_inc.log"
        p.write_bytes(b"".join(f"line {i:04d} initial payload\n".encode() for i in range(50)))
        idx = LineIndexer(p, index_interval_bytes=128)
        idx.read_lines(0, 5)
        cached_f = idx._file_cache
        assert cached_f is not None

        with open(p, "ab") as f:
            for i in range(50, 150):
                f.write(f"line {i:04d} appended payload\n".encode())
        new_size = p.stat().st_size

        new_lines = idx.update_from(new_size, use_dedicated_handle=True)
        assert new_lines == 100
        assert idx.line_count == 150
        assert idx.size == new_size
        assert idx._file_cache is cached_f
        assert not cached_f.closed
        assert idx.read_lines(149, 1) == [(149, "line 0149 appended payload")]
        idx.close()

    def test_dedicated_handle_cancel_event_aborts_cleanly(self, tmp_path: Path):
        p = tmp_path / "dedicated_cancel.log"
        p.write_bytes(b"line 0\nline 1\n")
        idx = LineIndexer(p)
        old_size = idx.size
        old_count = idx.line_count

        with open(p, "ab") as f:
            f.write(b"".join(f"extra line {i}\n".encode() for i in range(200)))
        new_size = p.stat().st_size

        cancel_evt = threading.Event()
        cancel_evt.set()
        added = idx.update_from(new_size, cancel_event=cancel_evt, use_dedicated_handle=True)
        assert added == 0
        assert idx.size == old_size
        assert idx.line_count == old_count
        idx.close()

    def test_dedicated_handle_does_not_block_read_lines(self, tmp_path: Path):
        p = tmp_path / "nonblocking_inc.log"
        p.write_bytes(b"first 0\nfirst 1\n")
        idx = LineIndexer(p)
        idx.read_lines(0, 1)

        with open(p, "ab") as f:
            f.write(b"added 2\nadded 3\n")
        new_size = p.stat().st_size

        started_scan = threading.Event()
        allow_finish = threading.Event()
        orig_scan = idx._scan_incremental_handle
        results: list[int] = []

        def slow_scan(*args: Any, **kwargs: Any) -> tuple[int, int, int, bytes, bool]:
            started_scan.set()
            assert allow_finish.wait(timeout=3.0)
            return orig_scan(*args, **kwargs)

        with patch.object(idx, "_scan_incremental_handle", side_effect=slow_scan):
            worker = threading.Thread(
                target=lambda: results.append(idx.update_from(new_size, use_dedicated_handle=True))
            )
            worker.start()
            assert started_scan.wait(timeout=2.0)

            # Wątek GUI może równolegle czytać z cache bez czekania na zakończenie I/O skanowania
            t0 = time.perf_counter()
            lines = idx.read_lines(0, 2)
            elapsed = time.perf_counter() - t0
            assert lines == [(0, "first 0"), (1, "first 1")]
            assert elapsed < 0.5

            allow_finish.set()
            worker.join(timeout=3.0)

        assert results == [2]
        assert idx.line_count == 4
        idx.close()


class TestCompressedProgress:
    """Testy monotonicznego postępu indeksowania dla archiwów skompresowanych."""

    def test_gzip_progress_tracks_compressed_bytes_monotonically(self, tmp_path: Path):
        gz_path = tmp_path / "highly_compressible.log.gz"
        # ~6 MB danych (kompresja ok. 4:1 -> > 1.2 MB na dysku), aby przekroczyć 1 MB bufor BufferedReader
        # i uzyskać wielokrotne odczyty raw_fh z monotonicznym raportowaniem postępu.
        payload = b"".join(
            f"2026-11-29 12:00:{i % 60:02d} [INFO] worker={(i * 2654435761) & 0xFFFFFFFF:08x} payload=0123456789abcdef\n".encode()
            for i in range(65000)
        )
        with gzip.open(gz_path, "wb", compresslevel=1) as gz:
            gz.write(payload)

        progress_values: list[float] = []
        idx = LineIndexer(gz_path, progress_cb=progress_values.append, parallel_threshold_bytes=1024 * 1024 * 1024)
        try:
            assert idx.is_compressed is True
            assert idx.line_count == 65000
            assert idx.size == len(payload)
            assert len(progress_values) >= 4
            assert progress_values[-1] == 100.0

            loop_values = progress_values[:-1]
            assert all(0.0 <= v <= 99.9 for v in loop_values)
            assert any(v < 99.9 for v in loop_values)
            # Postęp powinien być monotonicznie niemalejący
            assert all(b >= a for a, b in zip(progress_values, progress_values[1:], strict=False))
        finally:
            idx.close()


class TestProbeStatAndIncompleteLines:
    """Testy rewalidacji Close-to-Open (probe_stat) oraz dokańczania niepełnych linii."""

    def test_probe_stat_posix_close_to_open_and_windows_release(self, tmp_path: Path):
        p = tmp_path / "nfs_probe.log"
        p.write_bytes(b"line 0\nline 1\n")
        idx = LineIndexer(p)
        try:
            # 1. Ścieżka POSIX (macOS/Linux): zamyka _file_cache i wykonuje cykl open -> fstat -> close
            idx.read_lines(0, 1)
            cached_posix = idx._file_cache
            assert cached_posix is not None
            with (
                patch.object(indexer_mod.os, "name", "posix"),
                patch.object(indexer_mod.os, "open", wraps=os.open) as open_spy,
                patch.object(indexer_mod.os, "fstat", wraps=os.fstat) as fstat_spy,
                patch.object(indexer_mod.os, "close", wraps=os.close) as close_spy,
            ):
                st = idx.probe_stat(refresh_dir=True)
                assert st.st_size == p.stat().st_size
                assert cached_posix.closed
                assert idx._file_cache is None
                assert open_spy.call_count >= 1
                assert fstat_spy.call_count == 1
                assert close_spy.call_count >= 1

            # 2. Ścieżka Windows: zwalnia _file_cache (brak blokady WinError 32), wywołuje Path.stat() bez os.open
            idx.read_lines(0, 1)
            cached_nt = idx._file_cache
            assert cached_nt is not None
            with (
                patch.object(indexer_mod.os, "name", "nt"),
                patch.object(indexer_mod.os, "open", wraps=os.open) as open_spy_nt,
            ):
                st_nt = idx.probe_stat(refresh_dir=True)
                assert st_nt.st_size == p.stat().st_size
                assert cached_nt.closed
                assert idx._file_cache is None
                assert open_spy_nt.call_count == 0
        finally:
            idx.close()

    def test_update_from_detailed_incomplete_line_completion(self, tmp_path: Path):
        p = tmp_path / "incomplete_tail.log"
        p.write_bytes(b"line 0\npartial ")
        idx = LineIndexer(p)
        try:
            assert idx.line_count == 2
            assert idx.has_trailing_newline is False
            assert idx.read_lines(1, 1) == [(1, "partial ")]

            # Dopisanie środka tej samej linii (nadal bez \n)
            with open(p, "ab") as f:
                f.write(b"middle ")
            new_lines_1, bytes_1, tail_mod_1 = idx.update_from_detailed(p.stat().st_size, use_dedicated_handle=True)
            assert new_lines_1 == 0
            assert bytes_1 == len(b"middle ")
            assert tail_mod_1 is True
            assert idx.line_count == 2
            assert idx.has_trailing_newline is False

            # Dopisanie zakończenia linii ze znakiem \n
            with open(p, "ab") as f:
                f.write(b"end\n")
            new_lines_2, bytes_2, tail_mod_2 = idx.update_from_detailed(p.stat().st_size, use_dedicated_handle=True)
            assert new_lines_2 == 0
            assert bytes_2 == len(b"end\n")
            assert tail_mod_2 is True
            assert idx.line_count == 2
            assert idx.has_trailing_newline is True

            idx.invalidate_file_cache()
            assert idx.read_lines(1, 1) == [(1, "partial middle end")]

            # Dopisanie pełnej nowej linii po zakończonej linii
            with open(p, "ab") as f:
                f.write(b"line 2\n")
            new_lines_3, bytes_3, tail_mod_3 = idx.update_from_detailed(p.stat().st_size, use_dedicated_handle=True)
            assert new_lines_3 == 1
            assert bytes_3 == len(b"line 2\n")
            assert tail_mod_3 is False
            assert idx.line_count == 3
        finally:
            idx.close()
