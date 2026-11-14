import pytest

from app.repo_intel import (
    MAX_BRIEF_CHARS,
    MAX_INDEXED_FILES,
    build_repository_index,
    extract_structure,
    language_for,
    normalize_path,
    resolve_internal_import,
)


def test_normalize_path_rejects_escapes_and_keeps_posix_style():
    assert normalize_path("src\\app\\main.py") == "src/app/main.py"
    assert normalize_path("./src/../src/main.py") == "src/main.py"
    assert normalize_path("../outside.py") == ""
    assert normalize_path("/etc/passwd") == ""
    assert normalize_path("C:/project/main.py") == ""
    assert normalize_path("") == ""


def test_language_detection_covers_source_manifests_and_unknown_suffixes():
    assert language_for("app/main.py") == "python"
    assert language_for("src/App.tsx") == "typescript"
    assert language_for("desktop/main.cjs") == "javascript"
    assert language_for("requirements.txt") == "text"
    assert language_for("Makefile") == "other"


def test_python_structure_collects_classes_methods_functions_and_imports():
    content = (
        "import os\n"
        "from .models import Note\n"
        "from ..shared import util\n"
        "\n"
        "class Api:\n"
        "    def health(self):\n"
        "        return 'ok'\n"
        "\n"
        "async def build():\n"
        "    return Api()\n"
    )
    symbols, imports = extract_structure("app/api.py", "python", content)
    assert {"name": "Api", "kind": "class", "line": 5} in symbols
    assert {"name": "Api.health", "kind": "method", "line": 6} in symbols
    assert {"name": "build", "kind": "function", "line": 9} in symbols
    assert imports == ["os", ".models", "..shared"]


def test_python_structure_falls_back_to_patterns_for_truncated_source():
    truncated = (
        "from fastapi import FastAPI\n"
        "from .models import Note\n"
        "\n"
        "class Api:\n"
        "    def health(self):\n"
        "        return 'ok'\n"
        "\n"
        "def handler(event):\n"
        "    return event\n"
        "def truncated_at_the_4000_character_cap(\n"
    )
    symbols, imports = extract_structure("app/api.py", "python", truncated)
    names = {symbol["name"]: symbol["kind"] for symbol in symbols}
    assert names["Api"] == "class"
    assert names["health"] == "function"
    assert names["handler"] == "function"
    assert imports == ["fastapi", ".models"]


def test_script_structure_collects_imports_and_exported_symbols():
    content = (
        "import { useEffect } from 'react'\n"
        "import { api } from './api'\n"
        "const local = require('./legacy.cjs')\n"
        "\n"
        "export const CHAT_VIEW = 'chat'\n"
        "export function App() {\n"
        "  return CHAT_VIEW\n"
        "}\n"
        "export class Store {}\n"
        "export interface Props { view: string }\n"
    )
    symbols, imports = extract_structure("src/App.tsx", "typescript", content)
    names = {symbol["name"]: symbol["kind"] for symbol in symbols}
    assert names["App"] == "function"
    assert names["Store"] == "class"
    assert names["CHAT_VIEW"] == "const"
    assert names["Props"] == "type"
    assert imports == ["react", "./api", "./legacy.cjs"]


def test_python_import_resolution_handles_relative_and_absolute_modules():
    known = {"app/main.py", "app/models.py", "app/pkg/__init__.py", "app/pkg/util.py"}
    assert resolve_internal_import(".models", "app/main.py", "python", known) == "app/models.py"
    assert resolve_internal_import(".pkg.util", "app/main.py", "python", known) == "app/pkg/util.py"
    assert resolve_internal_import("app.models", "app/main.py", "python", known) == "app/models.py"
    assert resolve_internal_import("fastapi", "app/main.py", "python", known) is None
    assert resolve_internal_import(".missing", "app/main.py", "python", known) is None


def test_script_import_resolution_handles_extensions_and_index_files():
    known = {"src/App.tsx", "src/api.ts", "src/hooks/index.ts", "src/lib/util.js"}
    assert resolve_internal_import("./api", "src/App.tsx", "typescript", known) == "src/api.ts"
    assert resolve_internal_import("./hooks", "src/App.tsx", "typescript", known) == "src/hooks/index.ts"
    assert resolve_internal_import("./lib/util", "src/App.tsx", "typescript", known) == "src/lib/util.js"
    assert resolve_internal_import("react", "src/App.tsx", "typescript", known) is None
    assert resolve_internal_import("../outside", "src/App.tsx", "typescript", known) is None


def test_index_reports_languages_edges_hotspots_and_entry_points():
    files = [
        {"path": "backend/app/main.py", "content": "from .assistant import reply\nfrom .models import Note\n"},
        {"path": "backend/app/assistant.py", "content": "from .models import Note\ndef reply():\n    return Note\n"},
        {"path": "backend/app/models.py", "content": "class Note:\n    pass\n"},
        {"path": "frontend/src/main.tsx", "content": "import { App } from './App'\n"},
        {"path": "frontend/src/App.tsx", "content": "import { api } from './api'\nexport function App() { return api }\n"},
        {"path": "frontend/src/api.ts", "content": "export const api = '/api'\n"},
        {"path": "package.json", "content": '{"dependencies": {"react": "^18.3.1", "vite": "^6.0.5"}}'},
        {"path": "backend/requirements.txt", "content": "fastapi>=0.115\npytest>=8.0\n"},
    ]
    index = build_repository_index(files, project_name="nova")

    assert index["project_name"] == "nova"
    assert index["indexed_files"] == 8
    assert index["languages"]["python"] == 3
    assert index["languages"]["typescript"] == 3
    assert index["frameworks"] == ["fastapi", "pytest", "react", "vite"]
    assert index["entry_points"] == ["backend/app/main.py", "frontend/src/main.tsx"]
    assert index["hotspots"][0] == {"path": "backend/app/models.py", "imported_by": 2}
    assert ["frontend/src/App.tsx", "frontend/src/api.ts"] in index["edges"]
    assert ["backend/app/main.py", "backend/app/assistant.py"] in index["edges"]
    assert index["total_lines"] == sum(file["content"].count("\n") + 1 for file in files)


def test_index_brief_is_bounded_and_never_echoes_file_bodies():
    body = "def handler():\n    return '" + "x" * 5000 + "'\n"
    files = [
        {"path": f"src/module_{index}.py", "content": body}
        for index in range(MAX_INDEXED_FILES + 25)
    ]
    index = build_repository_index(files, project_name="big")
    assert index["truncated"] is True
    assert index["indexed_files"] == MAX_INDEXED_FILES
    assert len(index["brief"]) <= MAX_BRIEF_CHARS
    assert "module_0.py" in index["brief"]
    assert "x" * 200 not in index["brief"]


def test_index_ignores_unusable_paths_and_empty_content():
    index = build_repository_index([
        {"path": "../escape.py", "content": "print('nope')"},
        {"path": "app/empty.py", "content": ""},
        {"path": "app/real.py", "content": "def real():\n    return True\n"},
        {"path": "app/real.py", "content": "def duplicate():\n    return True\n"},
    ], project_name="small")
    assert [file["path"] for file in index["files"]] == ["app/real.py"]
    assert index["file_count"] == 4
    assert index["indexed_files"] == 1


def test_go_and_rust_symbols_are_detected_without_a_parser():
    go_symbols, _ = extract_structure("main.go", "go", "func main() {\n}\nfunc helper() {\n}\n")
    assert [symbol["name"] for symbol in go_symbols] == ["main", "helper"]
    rust_symbols, _ = extract_structure("lib.rs", "rust", "pub fn run() {\n}\nstruct Engine {\n}\n")
    assert [symbol["name"] for symbol in rust_symbols] == ["run", "Engine"]


def test_truncated_files_are_marked_in_the_brief():
    index = build_repository_index([
        {"path": "app/long.py", "content": "def first():\n    return 1\n", "truncated": True},
        {"path": "app/short.py", "content": "def second():\n    return 2\n"},
    ], project_name="partial")
    assert index["files"][0]["truncated"] is True
    assert "[python, 3+ lines]" in index["brief"]
    assert "[python, 3 lines]" in index["brief"]
