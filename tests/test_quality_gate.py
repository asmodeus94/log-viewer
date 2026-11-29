"""Testy regresyjne dla bramki jakości (scripts/ast_check.py i scripts/verify.py)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import ModuleType

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _load_script_module(module_name: str) -> ModuleType:
    """Ładuje dynamicznie moduł z katalogu scripts/ bez ostrzeżeń PyUnresolvedReferences w IDE."""
    if str(SCRIPTS_DIR) not in sys.path:
        sys.path.insert(0, str(SCRIPTS_DIR))
    script_path = SCRIPTS_DIR / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = mod
    spec.loader.exec_module(mod)
    return mod


ast_check: ModuleType = _load_script_module("ast_check")
verify: ModuleType = _load_script_module("verify")


def test_ast_check_detects_duplicated_code_with_renamed_variables(tmp_path: Path) -> None:
    """Sprawdza wykrywanie zanonimizowanych duplikatów o wadze >= 65 (przypadek workers.py)."""
    sample = tmp_path / "sample_dup.py"
    sample.write_text(
        """
def branch_a(edits: dict[int, str | None], out: object, raw: bytes, line_no: int) -> int:
    count = 0
    if line_no in edits:
        new_text = edits[line_no]
        if new_text is not None:
            out.write(
                new_text.rstrip("\\r\\n").encode("utf-8", errors="replace")
                + raw
            )
            count += 1
        return count
    out.write(raw)
    return 1


def branch_b(edits: dict[int, str | None], out: object, raw: bytes, target_line: int) -> int:
    count = 0
    if target_line in edits:
        new_text = edits[target_line]
        if new_text is not None:
            out.write(
                new_text.rstrip("\\r\\n").encode("utf-8", errors="replace")
                + raw
            )
            count += 1
        return count
    out.write(raw)
    return 1
""".lstrip(),
        encoding="utf-8",
    )
    issues = ast_check.check_duplicated_code([sample], tmp_path)
    assert any("DuplicatedCode" in iss for iss in issues)


def test_ast_check_detects_getattr_collection_without_isinstance(tmp_path: Path) -> None:
    """Sprawdza wykrywanie pętli po liście z getattr(..., None) bez isinstance() (przypadek main_window.py)."""
    bad_file = tmp_path / "bad_toolbar.py"
    bad_file.write_text(
        """
def update_ui(self: object, has_tabs: bool) -> None:
    widgets = [
        getattr(self, "btn_a", None),
        getattr(self, "btn_b", None),
    ]
    for w in widgets:
        if w is not None:
            w.setEnabled(has_tabs)
""".lstrip(),
        encoding="utf-8",
    )
    bad_issues = ast_check.check_ide_type_pitfalls([bad_file], tmp_path)
    assert any("PyUnresolvedReferences" in iss and "w.setEnabled" in iss for iss in bad_issues)

    good_file = tmp_path / "good_toolbar.py"
    good_file.write_text(
        """
class QWidget:
    def setEnabled(self, state: bool) -> None:
        pass


def update_ui(self: object, has_tabs: bool) -> None:
    widgets = [
        getattr(self, "btn_a", None),
        getattr(self, "btn_b", None),
    ]
    for w in widgets:
        if isinstance(w, QWidget):
            w.setEnabled(has_tabs)
""".lstrip(),
        encoding="utf-8",
    )
    good_issues = ast_check.check_ide_type_pitfalls([good_file], tmp_path)
    assert good_issues == []


def test_ast_check_detects_dynamic_getattr_call_iteration(tmp_path: Path) -> None:
    """Sprawdza wykrywanie iteracji po wyniku funkcji z getattr(..., None) bez isinstance() (przypadek widgets.py)."""
    bad_file = tmp_path / "bad_prefetch.py"
    bad_file.write_text(
        """
def prefetch(indexer: object, missing: list[int]) -> dict[int, str]:
    read_specific = getattr(indexer, "read_specific_lines", None)
    if not callable(read_specific):
        return {}
    fetched = read_specific(missing)
    return {int(ln): str(txt) for ln, txt in fetched}
""".lstrip(),
        encoding="utf-8",
    )
    bad_issues = ast_check.check_ide_type_pitfalls([bad_file], tmp_path)
    assert any("PyTypeChecker" in iss and "'fetched'" in iss for iss in bad_issues)

    good_file = tmp_path / "good_prefetch.py"
    good_file.write_text(
        """
from collections.abc import Iterable


def prefetch(indexer: object, missing: list[int]) -> dict[int, str]:
    read_specific = getattr(indexer, "read_specific_lines", None)
    if not callable(read_specific):
        return {}
    fetched = read_specific(missing)
    fetched_map: dict[int, str] = {}
    if isinstance(fetched, Iterable):
        for ln, txt in fetched:
            fetched_map[int(ln)] = str(txt)
    return fetched_map
""".lstrip(),
        encoding="utf-8",
    )
    good_issues = ast_check.check_ide_type_pitfalls([good_file], tmp_path)
    assert good_issues == []


def test_ast_check_detects_uncast_subscript_append(tmp_path: Path) -> None:
    """Sprawdza wykrywanie e[idx] i int(e[idx]) w .append() nad Sequence[Any] (przypadek indexer.py)."""
    bad_file = tmp_path / "bad_index.py"
    bad_file.write_text(
        """
from collections.abc import Sequence
from typing import Any


def set_index(entries: Sequence[Any]) -> list[int]:
    offsets: list[int] = []
    for e in entries:
        if isinstance(e, (tuple, list)):
            offsets.append(e[0])
            offsets.append(int(e[1]))
    return offsets
""".lstrip(),
        encoding="utf-8",
    )
    bad_issues = ast_check.check_ide_type_pitfalls([bad_file], tmp_path)
    assert len(bad_issues) == 2
    assert all("PyTypeChecker" in iss and "e[...]" in iss for iss in bad_issues)

    good_file = tmp_path / "good_index.py"
    good_file.write_text(
        """
from collections.abc import Sequence


def set_index(entries: Sequence[tuple[int, int] | list[int]]) -> list[int]:
    offsets: list[int] = []
    for e in entries:
        if isinstance(e, (tuple, list)):
            raw_off = e[0]
            if isinstance(raw_off, int):
                offsets.append(raw_off)
    return offsets
""".lstrip(),
        encoding="utf-8",
    )
    good_issues = ast_check.check_ide_type_pitfalls([good_file], tmp_path)
    assert good_issues == []


def test_ast_check_detects_subscript_attribute_after_isinstance(tmp_path: Path) -> None:
    """Sprawdza wykrywanie dostępu x[idx].attr po isinstance(x[idx], ...) (przypadek ast_check.py)."""
    bad_file = tmp_path / "bad_sub_isinst.py"
    bad_file.write_text(
        """
import ast


def check(call_n: ast.Call) -> bool:
    if len(call_n.args) == 1 and isinstance(call_n.args[0], ast.Subscript):
        return isinstance(call_n.args[0].value, ast.Name)
    return False
""".lstrip(),
        encoding="utf-8",
    )
    bad_issues = ast_check.check_ide_type_pitfalls([bad_file], tmp_path)
    assert any("PyUnresolvedReferences" in iss and "call_n.args[0].value" in iss for iss in bad_issues)

    good_file = tmp_path / "good_sub_isinst.py"
    good_file.write_text(
        """
import ast


def check(call_n: ast.Call) -> bool:
    if len(call_n.args) == 1:
        arg0 = call_n.args[0]
        if isinstance(arg0, ast.Subscript):
            return isinstance(arg0.value, ast.Name)
    return False
""".lstrip(),
        encoding="utf-8",
    )
    good_issues = ast_check.check_ide_type_pitfalls([good_file], tmp_path)
    assert good_issues == []


def test_ast_check_detects_broad_exceptions(tmp_path: Path) -> None:
    """Sprawdza wykrywanie klauzul except Exception i gołego except: (przypadek verify.py)."""
    bad_file = tmp_path / "bad_exc.py"
    bad_file.write_text(
        """
def load() -> None:
    try:
        x = 1
    except Exception:
        pass
""".lstrip(),
        encoding="utf-8",
    )
    bad_issues = ast_check.check_broad_exceptions([bad_file], tmp_path)
    assert any("PyBroadException" in iss for iss in bad_issues)

    good_file = tmp_path / "good_exc.py"
    good_file.write_text(
        """
def load() -> None:
    try:
        x = 1
    except (OSError, ValueError):
        pass
""".lstrip(),
        encoding="utf-8",
    )
    good_issues = ast_check.check_broad_exceptions([good_file], tmp_path)
    assert good_issues == []


def test_sarif_active_vs_resolved_distinguishes_type_fixes(tmp_path: Path) -> None:
    """Sprawdza rozróżnianie w _is_sarif_issue_active aktywnych i naprawionych problemów z raportów SARIF."""
    # 1. Nierozwiązany i rozwiązany przypadek e[0] / int(e[0]) -> raw_offset = e[0] + isinstance
    idx_bad = tmp_path / "idx_bad.py"
    idx_bad.write_text(
        "from collections.abc import Sequence\nfrom typing import Any\n"
        "def f(entries: Sequence[Any]) -> None:\n    out = []\n    for e in entries:\n"
        "        if isinstance(e, (tuple, list)):\n            out.append(int(e[0]))\n",
        encoding="utf-8",
    )
    assert (
        verify._is_sarif_issue_active(
            idx_bad,
            tmp_path,
            "PyTypeChecker",
            7,
            "e[0]",
            "No overload of 'int' matches the arguments.",
        )
        is True
    )

    idx_good = tmp_path / "idx_good.py"
    idx_good.write_text(
        "from collections.abc import Sequence\n"
        "def f(entries: Sequence[tuple[int, int] | list[int]]) -> None:\n    out = []\n    for e in entries:\n"
        "        if isinstance(e, (tuple, list)):\n"
        "            raw_offset = e[0]\n"
        "            if isinstance(raw_offset, int):\n"
        "                out.append(raw_offset)\n",
        encoding="utf-8",
    )
    assert (
        verify._is_sarif_issue_active(
            idx_good,
            tmp_path,
            "PyTypeChecker",
            6,
            "e[0]",
            "No overload of 'int' matches the arguments.",
        )
        is False
    )

    # 2. Nierozwiązany i rozwiązany przypadek isinstance(w, ...) vs isinstance(call_n.args[0], ...)
    tb_bad = tmp_path / "tb_bad.py"
    tb_bad.write_text(
        "def f(self: object) -> None:\n    items = [getattr(self, 'a', None)]\n"
        "    for w in items:\n        if w is not None:\n            w.setEnabled(True)\n",
        encoding="utf-8",
    )
    assert verify._is_sarif_issue_active(tb_bad, tmp_path, "PyUnresolvedReferences", 5, "w.setEnabled") is True

    tb_good = tmp_path / "tb_good.py"
    tb_good.write_text(
        "class QWidget:\n    def setEnabled(self, s: bool) -> None: pass\n"
        "def f(self: object) -> None:\n    items = [getattr(self, 'a', None)]\n"
        "    for w in items:\n        if isinstance(w, QWidget):\n            w.setEnabled(True)\n",
        encoding="utf-8",
    )
    assert verify._is_sarif_issue_active(tb_good, tmp_path, "PyUnresolvedReferences", 6, "w.setEnabled") is False

    sub_bad = tmp_path / "sub_bad.py"
    sub_bad.write_text(
        "import ast\ndef f(call_n: ast.Call) -> bool:\n"
        "    return isinstance(call_n.args[0], ast.Subscript) and isinstance(call_n.args[0].value, ast.Name)\n",
        encoding="utf-8",
    )
    assert verify._is_sarif_issue_active(sub_bad, tmp_path, "PyUnresolvedReferences", 3, "call_n.args[0].value") is True

    # 3. PyBroadException aktywny vs rozwiązany
    exc_bad = tmp_path / "exc_bad.py"
    exc_bad.write_text("def g() -> None:\n    try:\n        pass\n    except Exception:\n        pass\n")
    assert verify._is_sarif_issue_active(exc_bad, tmp_path, "PyBroadException", 4, "Exception") is True

    exc_good = tmp_path / "exc_good.py"
    exc_good.write_text("def g() -> None:\n    try:\n        pass\n    except OSError:\n        pass\n")
    assert verify._is_sarif_issue_active(exc_good, tmp_path, "PyBroadException", 4, "Exception") is False

    # 4. Nieznany PyTypeChecker pozostaje aktywny (nie jest fałszywie wyciszany)
    unknown_bad = tmp_path / "unknown_bad.py"
    unknown_bad.write_text("def g(x: str) -> int:\n    return takes_int(x)\n", encoding="utf-8")
    assert verify._is_sarif_issue_active(unknown_bad, tmp_path, "PyTypeChecker", 2, "takes_int(x)") is True


def test_ast_check_detects_regexp_pitfalls(tmp_path: Path) -> None:
    """Sprawdza wykrywanie RegExpSingleCharAlternation oraz RegExpUnnecessaryNonCapturingGroup."""
    bad_file = tmp_path / "bad_re.py"
    bad_file.write_text(
        """
import re


def parse(s: str, alt: str) -> object:
    m1 = re.search(r":(\\d+)(?::|\\s)", s)
    m2 = re.compile(rf"\\b(?:{alt})\\(")
    return m1, m2
""".lstrip(),
        encoding="utf-8",
    )
    bad_issues = ast_check.check_regexp_pitfalls([bad_file], tmp_path)
    assert any("RegExpSingleCharAlternation" in iss for iss in bad_issues)
    assert any("RegExpUnnecessaryNonCapturingGroup" in iss for iss in bad_issues)

    good_file = tmp_path / "good_re.py"
    good_file.write_text(
        """
import re


def parse(s: str, name: str) -> object:
    m1 = re.search(r":(\\d+)[:\\s]", s)
    m2 = re.compile(rf"\\b{name}\\(")
    m3 = re.compile(r"\\b(?:true|false)\\b")
    m4 = re.compile(r"(?:\\.\\d+)?")
    return m1, m2, m3, m4
""".lstrip(),
        encoding="utf-8",
    )
    good_issues = ast_check.check_regexp_pitfalls([good_file], tmp_path)
    assert good_issues == []


def test_ast_check_detects_short_8_line_anonymized_duplicate(tmp_path: Path) -> None:
    """Sprawdza wykrywanie 8-liniowych zanonimizowanych duplikatów (przypadek tab_edit_controller.py)."""
    sample = tmp_path / "dup_edit.py"
    sample.write_text(
        """
class Ctrl:
    def on_a(self, err: str) -> None:
        self._close(self.tab.save_progress)
        self.tab.save_progress = None
        if err == "cancelled":
            self.tab.set_status(self.tab.t("st_cancelled"))
        else:
            QMessageBox.critical(
                self.tab.main_window, self.tab.t("app_title"), self.tab.t("msg_save_error").format(err=err)
            )

    def on_b(self, err: str) -> None:
        self._close(self.tab.save_as_progress)
        self.tab.save_as_progress = None
        if err == "cancelled":
            self.tab.set_status(self.tab.t("st_cancelled"))
        else:
            QMessageBox.critical(
                self.tab.main_window, self.tab.t("app_title"), self.tab.t("msg_save_error").format(err=err)
            )
""".lstrip(),
        encoding="utf-8",
    )
    issues = ast_check.check_duplicated_code([sample], tmp_path)
    assert any("DuplicatedCode" in iss for iss in issues)


def test_ast_check_detects_chained_optional_self_attr_and_sarif_resolution(tmp_path: Path) -> None:
    """Sprawdza wykrywanie self.tab.<opt_attr> przekazywanego po przypisaniu oraz rozróżnianie w SARIF."""
    bad_file = tmp_path / "ctrl_bad.py"
    bad_file.write_text(
        """
class DummyTab:
    def __init__(self) -> None:
        self.engine: object | None = None


class Ctrl:
    def __init__(self, tab: DummyTab) -> None:
        self.tab = tab

    def run(self) -> None:
        if self.tab.engine is not None:
            self.tab.engine = None
        self.tab.engine = object()
        consume(self.tab.engine)
""".lstrip(),
        encoding="utf-8",
    )
    bad_issues = ast_check.check_ide_type_pitfalls([bad_file], tmp_path)
    assert any("PyTypeChecker" in iss and "'self.tab.engine'" in iss for iss in bad_issues)
    assert (
        verify._is_sarif_issue_active(
            bad_file,
            tmp_path,
            "PyTypeChecker",
            14,
            "self.tab.engine",
            "Expected type 'Engine', got 'Engine | None' instead",
        )
        is True
    )

    good_file = tmp_path / "ctrl_good.py"
    good_file.write_text(
        """
class DummyTab:
    def __init__(self) -> None:
        self.engine: object | None = None


class Ctrl:
    def __init__(self, tab: DummyTab) -> None:
        self.tab = tab

    def run(self) -> None:
        if self.tab.engine is not None:
            self.tab.engine = None
        engine = object()
        self.tab.engine = engine
        consume(engine)
""".lstrip(),
        encoding="utf-8",
    )
    good_issues = ast_check.check_ide_type_pitfalls([good_file], tmp_path)
    assert good_issues == []
    assert (
        verify._is_sarif_issue_active(
            good_file,
            tmp_path,
            "PyTypeChecker",
            15,
            "self.tab.engine",
            "Expected type 'Engine', got 'Engine | None' instead",
        )
        is False
    )


def test_check_test_conventions_detects_script_imports_and_controller_patch_object(tmp_path: Path) -> None:
    """Sprawdza wykrywanie bezpośrednich importów z scripts/ oraz patch.object(tab.*_controller, ...) w testach."""
    scripts_dir = tmp_path / "scripts"
    scripts_dir.mkdir()
    (scripts_dir / "verify.py").write_text("x = 1\n", encoding="utf-8")

    tests_dir = tmp_path / "tests"
    tests_dir.mkdir()
    bad_test = tests_dir / "test_sample.py"
    bad_test.write_text(
        """
from unittest.mock import patch
import verify


def test_bad(tab: object) -> None:
    with patch.object(tab.file_controller, "start_reindex"):
        pass
""".lstrip(),
        encoding="utf-8",
    )

    issues = ast_check.check_test_conventions(tests_dir, tmp_path)
    assert len(issues) == 2
    assert any("direct 'import verify'" in i for i in issues)
    assert any("patch.object(tab.file_controller, ...)" in i for i in issues)
