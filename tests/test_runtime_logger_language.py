"""Keep runtime logger messages free of Han characters."""
from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path


_HAN = re.compile(r"[\u3400-\u9fff]")
_LOG_METHODS = {"debug", "info", "warning", "error", "exception", "critical", "log"}
_ROOT = Path(__file__).resolve().parents[1]
_RUNTIME_ROOTS = (_ROOT / "core", _ROOT / "config", _ROOT / "webui")
_ENTRYPOINTS = (_ROOT / "main.py", _ROOT / "web.py", _ROOT / "wsgi.py")


def _runtime_files() -> list[Path]:
    files = [path for root in _RUNTIME_ROOTS for path in root.rglob("*.py")]
    files.extend(path for path in _ENTRYPOINTS if path.exists())
    return sorted(path for path in files if "artifacts" not in path.parts)


def _logger_literals(node: ast.AST) -> list[str]:
    return [
        child.value
        for child in ast.walk(node)
        if isinstance(child, ast.Constant) and isinstance(child.value, str)
    ]


def _han_logger_messages(path: Path) -> list[tuple[int, str]]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    parents = {
        child: parent
        for parent in ast.walk(tree)
        for child in ast.iter_child_nodes(parent)
    }
    findings: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr not in _LOG_METHODS:
            continue
        if not isinstance(node.func.value, ast.Name) or node.func.value.id not in {"logger", "logging"}:
            continue
        if not node.args:
            continue

        literals = [(node.lineno, value) for value in _logger_literals(node)]
        argument_names = {
            child.id
            for arg in node.args
            for child in ast.walk(arg)
            if isinstance(child, ast.Name)
        }
        scope = parents.get(node)
        while scope is not None and not isinstance(scope, (ast.FunctionDef, ast.AsyncFunctionDef)):
            scope = parents.get(scope)
        if scope is not None and argument_names:
            pending = list(scope.body)
            while pending:
                candidate = pending.pop()
                if isinstance(candidate, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                pending.extend(ast.iter_child_nodes(candidate))
                if not isinstance(candidate, (ast.Assign, ast.AnnAssign)):
                    continue
                targets = candidate.targets if isinstance(candidate, ast.Assign) else [candidate.target]
                if not any(
                    isinstance(target, ast.Name) and target.id in argument_names
                    for target in targets
                ):
                    continue
                value = candidate.value
                if isinstance(value, (ast.Constant, ast.JoinedStr)):
                    literals.extend(
                        (value.lineno, item)
                        for item in _logger_literals(value)
                    )
        findings.extend((line, literal) for line, literal in literals if _HAN.search(literal))
    return findings


class RuntimeLoggerLanguageTests(unittest.TestCase):
    def test_logger_messages_do_not_contain_han(self):
        findings = {
            str(path.relative_to(_ROOT)): entries
            for path in _runtime_files()
            if (entries := _han_logger_messages(path))
        }
        self.assertEqual(findings, {}, findings)


if __name__ == "__main__":
    unittest.main()
