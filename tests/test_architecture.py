"""Testy architektoniczne weryfikujące brak warstwy dynamicznej delegacji i aliasów metod."""

import ast
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from log_viewer.log_tab import LogTab
from log_viewer.main_window import LogViewerWindow

ROOT = Path(__file__).resolve().parent.parent


def test_main_window_has_no_dynamic_delegation() -> None:
    """LogViewerWindow nie definiuje __getattr__ ani _delegate_to_tab, a cmd_set_encoding jest globalne."""
    assert "__getattr__" not in LogViewerWindow.__dict__
    assert "_delegate_to_tab" not in LogViewerWindow.__dict__
    assert "current_tab" in LogViewerWindow.__dict__
    assert "cmd_set_encoding" in LogViewerWindow.__dict__
    assert "cmd_set_encoding" not in LogTab.__dict__

    source = (ROOT / "log_viewer" / "main_window.py").read_text(encoding="utf-8")
    tree = ast.parse(source, filename="log_viewer/main_window.py")
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "LogViewerWindow":
            method_names = {
                stmt.name for stmt in node.body if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef))
            }
            assert "__getattr__" not in method_names
            assert "_delegate_to_tab" not in method_names


def test_no_underscore_method_aliases_in_tab_and_controllers() -> None:
    """Klasy w LogTab oraz kontrolerach nie zawierają przypisań aliasujących foo = _foo."""
    targets = [ROOT / "log_viewer" / "log_tab.py", *sorted((ROOT / "log_viewer" / "controllers").glob("*.py"))]
    aliases_found: list[str] = []

    for file_path in targets:
        rel = file_path.relative_to(ROOT).as_posix()
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=rel)
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if not isinstance(stmt, ast.Assign) or not isinstance(stmt.value, ast.Name):
                    continue
                rhs = stmt.value.id
                if not rhs.startswith("_"):
                    continue
                for target in stmt.targets:
                    if isinstance(target, ast.Name) and target.id == rhs.lstrip("_"):
                        aliases_found.append(f"{rel}:{stmt.lineno} ({node.name}: {target.id} = {rhs})")

    assert not aliases_found, f"Wykryto zakazane aliasy metod: {aliases_found}"


def test_controllers_type_tab_explicitly() -> None:
    """Kontrolery w log_viewer/controllers/ nie używają luźnej adnotacji tab: Any w __init__."""
    controller_files = sorted((ROOT / "log_viewer" / "controllers").glob("*.py"))
    bad_annotations: list[str] = []

    for file_path in controller_files:
        if file_path.name == "__init__.py":
            continue
        rel = file_path.relative_to(ROOT).as_posix()
        tree = ast.parse(file_path.read_text(encoding="utf-8"), filename=rel)
        for node in tree.body:
            if not isinstance(node, ast.ClassDef):
                continue
            for stmt in node.body:
                if isinstance(stmt, ast.FunctionDef) and stmt.name == "__init__":
                    for arg in stmt.args.args:
                        if arg.arg == "tab" and arg.annotation is not None:
                            ann_text = ast.unparse(arg.annotation)
                            if ann_text != "LogTab":
                                bad_annotations.append(f"{rel}:{stmt.lineno} ({node.name}.__init__: tab: {ann_text})")

    assert not bad_annotations, f"Nieprawidłowe adnotacje parametru tab: {bad_annotations}"
