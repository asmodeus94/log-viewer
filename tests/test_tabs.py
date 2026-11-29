import gc
import os
import sys
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import log_viewer.log_tab as log_tab_mod
from log_viewer.config import UserConfig
from log_viewer.controllers.tab_file_controller import FileController
from log_viewer.log_tab import LogTab
from log_viewer.main_window import LogViewerWindow
from PySide6 import QtWidgets


def _create_window(tmp_path: Path, name: str = "cfg.json") -> LogViewerWindow:
    _ = QtWidgets.QApplication.instance() or QtWidgets.QApplication(sys.argv)
    cfg = UserConfig(config_path=str(tmp_path / name))
    return LogViewerWindow(config=cfg)


def _open_mocked_tab(window: LogViewerWindow, path: str) -> LogTab:
    with patch("log_viewer.log_tab.LogTab.open_file"):
        tab = window.open_file_in_tab(path)
    assert tab is not None
    tab.file_path = path
    return tab


def test_duplicate_file_tab_names(temp_log_file, tmp_path):
    window = _create_window(tmp_path, "dup_tabs.json")
    path = temp_log_file(num_lines=10)
    base_name = Path(path).name

    # 1. otwarcie
    _open_mocked_tab(window, path)
    assert window.tabs.count() == 1
    assert window.tabs.tabText(0) == base_name

    # 2. otwarcie
    _open_mocked_tab(window, path)
    assert window.tabs.count() == 2
    assert window.tabs.tabText(1) == f"{base_name} [A]"

    # 3. otwarcie
    _open_mocked_tab(window, path)
    assert window.tabs.count() == 3
    assert window.tabs.tabText(2) == f"{base_name} [B]"


def test_window_title_updates_on_tab_change(temp_log_file, tmp_path):
    window = _create_window(tmp_path, "title_tabs.json")

    path1 = temp_log_file(num_lines=10)
    base_name1: str = Path(path1).name

    path2 = temp_log_file(num_lines=10)
    base_name2: str = Path(path2).name

    app_title = window.t("app_title")

    # Powinno pokazywać domyślny tytuł jeśli nie ma zakładek
    assert window.windowTitle() == app_title

    # Otwarcie pierwszego pliku
    t1 = _open_mocked_tab(window, path1)
    window._on_tab_title_changed(t1, base_name1)
    window.tabs.setCurrentWidget(t1)
    assert window.windowTitle() == f"{base_name1} - {app_title}"

    # Otwarcie drugiego pliku
    t2 = _open_mocked_tab(window, path2)
    window._on_tab_title_changed(t2, base_name2)
    window.tabs.setCurrentWidget(t2)
    assert window.windowTitle() == f"{base_name2} - {app_title}"

    # Zamknięcie pierwszego pliku
    window.cmd_close_tab()  # Zamyka obecny czyli path2
    assert window.windowTitle() == f"{base_name1} - {app_title}"

    # Zamknięcie drugiego pliku
    window.cmd_close_tab()  # Zamyka obecny czyli path1
    assert window.windowTitle() == app_title


def test_cmd_reload_clears_edits_if_accepted(temp_log_file, tmp_path):
    window = _create_window(tmp_path, "reload_tabs.json")
    path = temp_log_file(num_lines=10)

    with patch("log_viewer.controllers.tab_file_controller.FileController.open_file"):
        tab = window.open_file_in_tab(path)
    assert tab is not None

    tab.file_path = path
    tab.assigned_title = "mocked_title"
    tab.edit_buffer.set(0, "Zmieniona linia")
    assert len(tab.edit_buffer) == 1

    controller: FileController = tab.file_controller
    edit_buf = tab.edit_buffer
    with (
        patch(
            "PySide6.QtWidgets.QMessageBox.question",
            return_value=QtWidgets.QMessageBox.StandardButton.Yes,
        ),
        patch.object(controller, "open_file", side_effect=lambda *_a, **_kw: edit_buf.clear()),
    ):
        window.cmd_reload()

    assert len(tab.edit_buffer) == 0


def test_qthread_survives_tab_closure(temp_log_file, tmp_path):
    """Weryfikuje, że w czasie działania wątku usunięcie zakładki nie powoduje utraty referencji i błędu (GC)."""
    window = _create_window(tmp_path, "qthread_tabs.json")

    # Tworzymy duży plik by wymusić dłuższe działanie IndexerWorker
    path = temp_log_file(num_lines=100000)

    # Dodajemy zakładkę (startuje indexer_thread)
    tab = window.open_file_in_tab(path)
    assert tab is not None

    thread = tab.indexer_thread
    assert thread is not None

    # Upewniamy się, że został dodany do rejestru
    running_tasks = log_tab_mod._running_tasks
    found = any(t == thread for t, _w in running_tasks)
    assert found is True

    index = window.tabs.indexOf(tab)
    window._on_tab_close_requested(index)

    # Wymuszamy Garbage Collection aby sprawdzić czy wątek zginie zanim zostanie usunięty
    del tab
    gc.collect()


def test_tab_middle_click_closes_tab(temp_log_file, tmp_path):
    """Weryfikuje, że kliknięcie środkowego przycisku myszy (kółka) na karcie zamyka tę kartę."""
    from PySide6.QtCore import QEvent, QPointF, Qt
    from PySide6.QtGui import QMouseEvent

    window = _create_window(tmp_path, "middle_click.json")
    path = temp_log_file(num_lines=10)
    _open_mocked_tab(window, path)

    assert window.tabs.count() == 1

    # Przycisk zamykania zakładki powinien być usunięty (None)
    assert window.tabs.tabBar().tabButton(0, QtWidgets.QTabBar.ButtonPosition.RightSide) is None

    # Symulacja kliknięcia środkowym przyciskiem myszy (kółkiem) na karcie 0
    rect = window.tabs.tabBar().tabRect(0)
    click_pos = rect.center()

    mouse_event = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        QPointF(click_pos),
        Qt.MouseButton.MiddleButton,
        Qt.MouseButton.MiddleButton,
        Qt.KeyboardModifier.NoModifier,
    )

    # Wywołanie eventFilter na tabBar
    window.eventFilter(window.tabs.tabBar(), mouse_event)

    # Karta powinna zostać zamknięta
    assert window.tabs.count() == 0


def test_per_tab_filter_isolation(tmp_path, qtbot):
    """Weryfikuje, że każda karta utrzymuje w pełni niezależny stan filtra i parametrów."""
    window = _create_window(tmp_path, "config.json")

    file1 = tmp_path / "app1.log"
    file2 = tmp_path / "app2.log"

    lines1 = [f"F1 Line {i} ERR-error" if i % 10 == 0 else f"F1 Line {i} info" for i in range(50)]
    lines2 = [f"F2 Line {i} WARN-warning" if i % 5 == 0 else f"F2 Line {i} info" for i in range(50)]

    file1.write_text("\n".join(lines1) + "\n", encoding="utf-8")
    file2.write_text("\n".join(lines2) + "\n", encoding="utf-8")

    tab1 = window.open_file_in_tab(str(file1))
    tab2 = window.open_file_in_tab(str(file2))

    assert tab1 is not None
    assert tab2 is not None
    t1: LogTab = tab1
    t2: LogTab = tab2

    # Poczekaj na załadowanie obu plików
    qtbot.waitUntil(lambda: t1.indexer is not None and t2.indexer is not None, timeout=3000)

    def _apply_filter_and_wait(tab: LogTab, pattern: str, context: int) -> None:
        window.tabs.setCurrentWidget(tab)
        window.filter_entry.setText(pattern)
        window.filter_context_spin.setValue(context)
        tab.filter_controller.cmd_apply_filter()
        qtbot.waitUntil(
            lambda: tab.filter_active and tab.filter_results is not None and len(tab.filter_results) > 0,
            timeout=3000,
        )

    # 1. Zastosuj filtr ERR- na tab1 z kontekstem 2
    _apply_filter_and_wait(t1, "ERR-", 2)
    assert t1.filter_pattern == "ERR-"
    assert t1.filter_context_after == 2
    assert t1.filter_results is not None
    assert len(t1.filter_results) == 5  # linie: 0, 10, 20, 30, 40

    # 2. Zastosuj filtr WARN- na tab2 z kontekstem 0
    _apply_filter_and_wait(t2, "WARN-", 0)
    assert t2.filter_pattern == "WARN-"
    assert t2.filter_context_after == 0
    assert t2.filter_results is not None
    assert len(t2.filter_results) == 10  # linie: 0, 5, 10, 15, 20, 25, 30, 35, 40, 45

    # 3. Przełącz na tab1 — sprawdź toolbar i stan tab1
    window.tabs.setCurrentWidget(t1)
    assert window.filter_entry.text() == "ERR-"
    assert window.filter_context_spin.value() == 2
    assert t1.filter_active is True
    assert t1.filter_pattern == "ERR-"
    assert t1.filter_results is not None
    assert len(t1.filter_results) == 5

    # 4. Przełącz na tab2 — sprawdź toolbar i stan tab2
    window.tabs.setCurrentWidget(t2)
    assert window.filter_entry.text() == "WARN-"
    assert window.filter_context_spin.value() == 0
    assert t2.filter_active is True
    assert t2.filter_pattern == "WARN-"
    assert t2.filter_results is not None
    assert len(t2.filter_results) == 10

    # 5. Wyczyść filtr na tab2 — tab1 powinien pozostać przefiltrowany
    t2.filter_controller.cmd_clear_filter()
    assert t2.filter_active is False
    assert window.filter_entry.text() == ""

    window.tabs.setCurrentWidget(t1)
    assert t1.filter_active is True
    assert t1.filter_pattern == "ERR-"
    assert t1.filter_results is not None
    assert len(t1.filter_results) == 5
    assert window.filter_entry.text() == "ERR-"


def test_cmd_set_encoding_with_no_tabs(tmp_path):
    """Zmiana globalnego kodowania działa również przy 0 otwartych kartach."""
    window = _create_window(tmp_path, "enc_no_tabs.json")
    try:
        assert window.tabs.count() == 0
        assert window.encoding == "utf-8"

        window.cmd_set_encoding("cp1250")

        assert window.encoding == "cp1250"
        assert window.config.get("encoding") == "cp1250"

        # Ponowne ustawienie tej samej wartości jest bezpiecznym no-op
        window.cmd_set_encoding("cp1250")
        assert window.encoding == "cp1250"
    finally:
        window.close()
        window.deleteLater()
        QtWidgets.QApplication.processEvents()


def test_cmd_set_encoding_reindexes_all_tabs(tmp_path, qtbot):
    """Zmiana globalnego kodowania dla kodowań jednobajtowych LF aktualizuje wszystkie karty bez reindeksacji."""
    window = _create_window(tmp_path, "enc_multi_tabs.json")
    try:
        file1 = tmp_path / "cp1250_1.log"
        file2 = tmp_path / "cp1250_2.log"
        file1.write_bytes("linia 1: zażółć gęślą jaźń\n".encode("cp1250"))
        file2.write_bytes("linia 2: Zażółć Gęślą Jaźń\n".encode("cp1250"))

        tab1 = window.open_file_in_tab(str(file1))
        tab2 = window.open_file_in_tab(str(file2))
        assert tab1 is not None and tab2 is not None
        t1: LogTab = tab1
        t2: LogTab = tab2

        qtbot.waitUntil(lambda: t1.indexer is not None and t2.indexer is not None, timeout=3000)
        old_idx1 = t1.indexer
        old_idx2 = t2.indexer

        with (
            patch.object(t1, "start_reindex", wraps=t1.start_reindex) as spy1,
            patch.object(t2, "start_reindex", wraps=t2.start_reindex) as spy2,
        ):
            window.cmd_set_encoding("cp1250")

            assert spy1.call_count == 0
            assert spy2.call_count == 0
            assert window.encoding == "cp1250"
            assert window.config.get("encoding") == "cp1250"
            assert t1.encoding == "cp1250"
            assert t2.encoding == "cp1250"
            assert t1.indexer is old_idx1
            assert t2.indexer is old_idx2

        assert t1.indexer is not None and t2.indexer is not None
        assert t1.indexer.encoding == "cp1250"
        assert t2.indexer.encoding == "cp1250"
        assert "zażółć gęślą jaźń" in t1.indexer.read_lines(0, 1)[0][1]
        assert "Zażółć Gęślą Jaźń" in t2.indexer.read_lines(0, 1)[0][1]
        assert "zażółć gęślą jaźń" in t1.text.toPlainText()
        assert "Zażółć Gęślą Jaźń" in t2.text.toPlainText()
    finally:
        window.close()
        window.deleteLater()
        QtWidgets.QApplication.processEvents()


def test_cmd_set_encoding_fallback_for_non_single_byte_lf(tmp_path, qtbot):
    """Kodowanie spoza SINGLE_BYTE_LF_ENCODINGS wymusza pełną ścieżkę start_reindex."""
    window = _create_window(tmp_path, "enc_fallback.json")
    try:
        log_file = tmp_path / "fallback.log"
        log_file.write_bytes(b"alpha\nbeta\n")

        raw_tab = window.open_file_in_tab(str(log_file))
        assert raw_tab is not None
        tab: LogTab = raw_tab
        qtbot.waitUntil(lambda: tab.indexer is not None, timeout=3000)

        file_ctrl: FileController = tab.file_controller
        with (
            patch.object(file_ctrl, "stop_background_threads") as stop_spy,
            patch.object(tab, "start_reindex") as reindex_spy,
        ):
            window.cmd_set_encoding("utf-16")
            assert stop_spy.call_count == 1
            assert reindex_spy.call_count == 1
    finally:
        window.close()
        window.deleteLater()
        QtWidgets.QApplication.processEvents()


def test_cmd_set_encoding_reapplies_filter_and_syncs_indexing_tab(tmp_path, qtbot):
    """Zmiana kodowania przelicza aktywny filtr i synchronizuje kodowanie w on_index_done."""
    from log_viewer.indexer import LineIndexer

    window = _create_window(tmp_path, "enc_filter_sync.json")
    try:
        filtered_file = tmp_path / "filtered_cp1250.log"
        filtered_file.write_bytes("linia 0: wspolna\nlinia 1: zażółć błąd\nlinia 2: koniec\n".encode("cp1250"))
        raw_filt = window.open_file_in_tab(str(filtered_file))
        assert raw_filt is not None
        t_filt: LogTab = raw_filt
        qtbot.waitUntil(lambda: t_filt.indexer is not None, timeout=3000)

        with patch.object(QtWidgets.QMessageBox, "information"):
            window.filter_entry.setText("wspolna|zażółć")
            window.filter_regex_cb.setChecked(True)
            window.cmd_apply_filter()
            qtbot.waitUntil(
                lambda: t_filt.filter_active and t_filt.filter_results is not None and len(t_filt.filter_results) == 1,
                timeout=3000,
            )
            res1 = t_filt.filter_results
            assert res1 is not None
            assert list(res1) == [0]

            # Przełączenie na cp1250 bez reindeksu powinno automatycznie przeliczyć filtr
            with patch.object(t_filt, "start_reindex") as reindex_spy:
                window.cmd_set_encoding("cp1250")
                assert reindex_spy.call_count == 0

            qtbot.waitUntil(
                lambda: t_filt.filter_results is not None and len(t_filt.filter_results) == 2,
                timeout=3000,
            )
            res2 = t_filt.filter_results
            assert res2 is not None
            assert list(res2) == [0, 1]

        # Symulacja zakończenia indeksowania ze starym kodowaniem "utf-8" po zmianie globalnego kodowania na "cp1250"
        t_late = _open_mocked_tab(window, str(filtered_file))
        late_idx = LineIndexer(str(filtered_file), encoding="utf-8")
        late_ctrl: FileController = t_late.file_controller
        with patch.object(late_ctrl, "start_reindex") as late_reindex_spy:
            late_ctrl.on_index_done(late_idx)
            assert late_reindex_spy.call_count == 0
        assert late_idx.encoding == "cp1250"
    finally:
        window.close()
        window.deleteLater()
        QtWidgets.QApplication.processEvents()
