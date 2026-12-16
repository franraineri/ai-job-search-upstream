import ast
import unittest
from pathlib import Path
from typing import Dict, Iterator, List, Tuple

from tools import paths

TOOLS_DIR = paths.ROOT_DIR / "tools"
LOCATION_OWNERS = {"paths.py"}
SETTINGS_OWNERS = {"settings.py"}
ROOT_NAMES = {"ROOT_DIR", "ROOT"}
REPO_LOCATIONS = {"config", "profile", "reports", "documents", "templates", "backups", "gmail_sync", ".env", "job_search.db", ".cache"}


def parsed_modules() -> Iterator[Tuple[Path, ast.AST]]:
    for path in sorted(TOOLS_DIR.glob("*.py")):
        yield path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path))


def uses_tools_package(tree: ast.AST) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.split(".")[0] == "tools":
            return True
        if isinstance(node, ast.Import) and any(alias.name.split(".")[0] == "tools" for alias in node.names):
            return True
    return False


def parent_map(tree: ast.AST) -> Dict[ast.AST, ast.AST]:
    return {child: node for node in ast.walk(tree) for child in ast.iter_child_nodes(node)}


def is_root_bootstrap(node: ast.AST, parents: Dict[ast.AST, ast.AST]) -> bool:
    parent = parents.get(node)
    while parent is not None and not isinstance(parent, ast.Assign):
        parent = parents.get(parent)
    return isinstance(parent, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "ROOT_DIR" for t in parent.targets)


def call_name(node: ast.Call) -> str:
    func = node.func
    parts: List[str] = []
    while isinstance(func, ast.Attribute):
        parts.append(func.attr)
        func = func.value
    if isinstance(func, ast.Name):
        parts.append(func.id)
    return ".".join(reversed(parts))


class ArchitectureTests(unittest.TestCase):
    def test_repository_locations_come_from_tools_paths(self):
        offenders = []
        for path, tree in parsed_modules():
            if path.name in LOCATION_OWNERS or not uses_tools_package(tree):
                continue
            parents = parent_map(tree)
            for node in ast.walk(tree):
                if isinstance(node, ast.Name) and node.id == "__file__" and not is_root_bootstrap(node, parents):
                    offenders.append(f"{path.name}:{node.lineno} uses __file__ to build a location")
                if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Div):
                    names_root = isinstance(node.left, ast.Name) and node.left.id in ROOT_NAMES
                    literal = isinstance(node.right, ast.Constant) and node.right.value in REPO_LOCATIONS
                    if names_root and literal:
                        offenders.append(f"{path.name}:{node.lineno} builds {node.left.id} / {node.right.value!r}")
        self.assertEqual(offenders, [], "import the location from tools.paths instead")

    def test_ai_job_search_variables_are_read_through_settings(self):
        offenders = []
        for path, tree in parsed_modules():
            if path.name in SETTINGS_OWNERS:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Call) and call_name(node) in {"os.environ.get", "os.getenv"} and node.args:
                    first = node.args[0]
                    if isinstance(first, ast.Constant) and str(first.value).startswith("AI_JOB_SEARCH_"):
                        offenders.append(f"{path.name}:{node.lineno} reads {first.value}")
        self.assertEqual(offenders, [], "add a field to tools.settings.Settings instead")


if __name__ == "__main__":
    unittest.main()
