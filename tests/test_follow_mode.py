import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from log_viewer.config import UserConfig
from log_viewer.indexer import LineIndexer
from log_viewer.log_tab import LogTab
from log_viewer.main_window import LogViewerWindow
from PySide6 import QtWidgets


def _ensure_app() -> None:
    if QtWidgets.QApplication.instance() is None:
        QtWidgets.QApplication(sys.argv)


def _create_window(tmp_path: Path, name: str = "cfg.json") -> LogViewerWindow:
    _ensure_app()
    cfg = UserConfig(config_path=str(tmp_path / name))
    return LogViewerWindow(config=cfg)


def _open_tab_with_indexer(window: LogViewerWindow, path: str) -> LogTab:
    with patch("log_viewer.controllers.tab_file_controller.FileController.open_file"):
        tab = window.open_file_in_tab(path)
    assert tab is not None
    tab.indexer = LineIndexer(path, progress_cb=None, encoding="utf-8", index_interval_bytes=1024 * 1024)
    tab.file_path = path
    return tab


def test_follow_toggles_and_scrolls_to_bottom(temp_log_file, tmp_path: Path):
    window = _create_window(tmp_path, "cfg1.json")
    try:
        path = temp_log_file(num_lines=100)
        tab = _open_tab_with_indexer(window, path)

        # Przewijamy gdzies na gore
        tab.text.verticalScrollBar().setValue(0)
        assert tab.text.verticalScrollBar().value() == 0

        # Wlaczamy follow - powinnismy od razu zjechac na sam dol
        tab.cmd_toggle_follow()
        assert tab.follow_active is True

        # Skoro nie mamy zmockowanego GUI event loop, sprawdzamy po prostu czy
        # funkcja setowana jest do maksymalnej wartosci
        max_val = tab.text.verticalScrollBar().maximum()
        assert tab.text.verticalScrollBar().value() == max_val
    finally:
        window.close()


def test_follow_new_lines_scrolls_to_bottom(temp_log_file, tmp_path: Path):
    window = _create_window(tmp_path, "cfg2.json")
    try:
        path = temp_log_file(num_lines=100)
        tab = _open_tab_with_indexer(window, path)

        # Ustawiamy stan recznie, wlaczajac follow, i dajac troche w gore by pokazac roznice
        tab.follow_active = True
        tab.text.verticalScrollBar().setValue(0)

        # Symulujemy dodanie nowych linii z wewnetrznej metody
        with patch.object(tab, "set_status"):
            tab.file_controller.on_follow_new_lines(new_line_count=5)

        max_val = tab.text.verticalScrollBar().maximum()
        assert tab.text.verticalScrollBar().value() == max_val
    finally:
        window.close()


def test_follow_background_tab_defers_render(temp_log_file, tmp_path: Path):
    window = _create_window(tmp_path, "cfg3.json")
    try:
        path1 = temp_log_file(num_lines=50)
        path2 = temp_log_file(num_lines=50)

        tab1 = _open_tab_with_indexer(window, path1)
        tab2 = _open_tab_with_indexer(window, path2)

        # Aktywna jest tab2 (druga otwarta karta)
        assert window.tabs.currentWidget() == tab2

        # Włączamy follow na karcie 1 (która jest w tle)
        tab1.follow_active = True
        tab1.needs_follow_refresh = False

        # Symulujemy przybycie nowych linii na karcie 1 (w tle)
        with patch.object(tab1, "set_status"):
            tab1.file_controller.apply_follow_new_lines("mtime", "ctime", force_reload=True)

        # Karta w tle powinna odłożyć renderowanie i ustawić flagę needs_follow_refresh
        assert tab1.needs_follow_refresh is True

        # Przełączamy na kartę 1 w UI
        window.tabs.setCurrentWidget(tab1)
        # Flaga needs_follow_refresh powinna zostać skonsumowana
        assert tab1.needs_follow_refresh is False
    finally:
        window.close()


def test_async_incremental_update_above_threshold(tmp_path: Path, qtbot):
    """Dopisanie powyżej ASYNC_UPDATE_THRESHOLD_BYTES uruchamia IncrementalIndexWorker i aktualizuje last_file_size."""
    from log_viewer.helpers import ASYNC_UPDATE_THRESHOLD_BYTES

    window = _create_window(tmp_path, "cfg_async_inc.json")
    try:
        log_path = tmp_path / "async_growth.log"
        log_path.write_bytes(b"initial 0\ninitial 1\n")
        path = str(log_path)
        tab = _open_tab_with_indexer(window, path)
        assert tab.indexer is not None
        tab.last_file_size = tab.indexer.size
        tab.last_file_inode = log_path.stat().st_ino

        # 1. Ścieżka _check_for_updates_once (F5)
        chunk_line = b"2026-11-29 [INFO] async growth payload line 0123456789abcdef\n"
        repeat_count = (ASYNC_UPDATE_THRESHOLD_BYTES // len(chunk_line)) + 100
        with open(log_path, "ab") as f:
            f.write(chunk_line * repeat_count)
        expected_size_1 = log_path.stat().st_size

        with patch.object(tab, "set_status"):
            tab.file_controller._check_for_updates_once()
            assert tab.inc_index_worker is not None
            qtbot.waitUntil(
                lambda: (
                    tab.inc_index_worker is None and tab.indexer is not None and tab.indexer.size == expected_size_1
                ),
                timeout=5000,
            )

        assert tab.indexer.line_count == 2 + repeat_count
        assert tab.last_file_size == tab.indexer.size

        # 2. Ścieżka follow_poll z aktywnym Follow
        tab.follow_active = True
        with open(log_path, "ab") as f:
            f.write(chunk_line * repeat_count)
        expected_size_2 = log_path.stat().st_size

        with (
            patch.object(tab, "set_status"),
            patch("log_viewer.controllers.tab_file_controller.QTimer.singleShot"),
        ):
            tab.file_controller.follow_poll()
            assert tab.inc_index_worker is not None
            qtbot.waitUntil(
                lambda: (
                    tab.inc_index_worker is None and tab.indexer is not None and tab.indexer.size == expected_size_2
                ),
                timeout=5000,
            )

        assert tab.indexer.line_count == 2 + 2 * repeat_count
        assert tab.last_file_size == tab.indexer.size
    finally:
        window.close()


def test_follow_background_tab_without_filter_refreshes_on_activate(tmp_path: Path):
    """Karta w tle bez filtra musi ustawić needs_follow_refresh przy on_follow_new_lines i odświeżyć się po powrocie."""
    window = _create_window(tmp_path, "cfg_bg_nofilter.json")
    try:
        log1 = tmp_path / "bg1.log"
        log2 = tmp_path / "bg2.log"
        log1.write_bytes(b"bg1 initial 0\nbg1 initial 1\n")
        log2.write_bytes(b"bg2 initial 0\n")

        tab1 = _open_tab_with_indexer(window, str(log1))
        tab1.load_window(at_line=0)
        tab2 = _open_tab_with_indexer(window, str(log2))
        tab2.load_window(at_line=0)
        assert window.tabs.currentWidget() == tab2

        tab1.follow_active = True
        tab1.needs_follow_refresh = False

        with open(log1, "ab") as f:
            f.write(b"bg1 appended line 2\nbg1 appended line 3\n")
        assert tab1.indexer is not None
        added = tab1.indexer.update_from(log1.stat().st_size, use_dedicated_handle=True)
        assert added == 2

        tab1.file_controller.on_follow_new_lines(added, "2026-12-06 22:00:00", "22:00:01")
        assert tab1.needs_follow_refresh is True

        # Powrót na kartę 1 powinien skonsumować flagę, wyrenderować nowe linie i zachować status Follow
        window.tabs.setCurrentWidget(tab1)
        assert tab1.needs_follow_refresh is False
        assert "bg1 appended line 3" in tab1.text.toPlainText()
        assert "2026-12-06 22:00:00" in window.statusBar().currentMessage()
    finally:
        window.close()


def test_follow_does_not_latch_stale_stat_size_on_zero_read(tmp_path: Path, qtbot):
    """Gdy stat() na NFS zwraca większy rozmiar zanim spłyną dane (0 bajtów odczytu), last_file_size nie zatrzaskuje się."""
    window = _create_window(tmp_path, "cfg_nfs_stale.json")
    try:
        log_path = tmp_path / "nfs_lag.log"
        log_path.write_bytes(b"line 0\nline 1\n")
        tab = _open_tab_with_indexer(window, str(log_path))
        assert tab.indexer is not None
        tab.load_window(at_line=0)
        initial_size = tab.indexer.size
        tab.last_file_size = initial_size
        tab.last_file_inode = log_path.stat().st_ino
        tab.follow_active = True

        # 1. Symulacja rozjazdu metadanych NFS: probe_stat raportuje +30 bajtów, lecz plik nadal ma stary EOF
        real_stat = log_path.stat()
        fake_stat = os.stat_result(
            (
                real_stat.st_mode,
                real_stat.st_ino,
                real_stat.st_dev,
                real_stat.st_nlink,
                real_stat.st_uid,
                real_stat.st_gid,
                initial_size + 30,
                real_stat.st_atime,
                real_stat.st_mtime,
                real_stat.st_ctime,
            )
        )

        with (
            patch.object(tab.indexer, "probe_stat", return_value=fake_stat),
            patch("log_viewer.controllers.tab_file_controller.QTimer.singleShot") as mock_timer,
        ):
            tab.file_controller.follow_poll()
            qtbot.waitUntil(lambda: tab.inc_index_worker is None, timeout=5000)

            assert tab.indexer.size == initial_size
            assert tab.last_file_size == initial_size
            # Ponowienie powinno zostać zaplanowane w szybkim interwale 200 ms
            mock_timer.assert_called_with(200, tab.file_controller.follow_poll)

        # 2. Dane docierają do pliku — kolejny cykl follow_poll musi je doczytać i pokazać
        with open(log_path, "ab") as f:
            f.write(b"line 2 arrived after lag\n")
        expected_size = log_path.stat().st_size

        with patch("log_viewer.controllers.tab_file_controller.QTimer.singleShot"):
            tab.file_controller.follow_poll()
            qtbot.waitUntil(
                lambda: tab.inc_index_worker is None and tab.indexer is not None and tab.indexer.size == expected_size,
                timeout=5000,
            )

        assert tab.indexer.line_count == 3
        assert tab.last_file_size == expected_size
        assert "line 2 arrived after lag" in tab.text.toPlainText()
    finally:
        window.close()
