"""Tests for modules.extraction.edges module."""

from __future__ import annotations

from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from deriva.adapters.treesitter.models import ExtractedMethod
from deriva.modules.extraction.base import generate_method_node_id
from deriva.modules.extraction.edges import (
    ALL_EDGE_TYPES,
    PYTHON_STDLIB,
    EdgeType,
    _build_method_lookup,
    _extract_type_names,
    _resolve_absolute_import,
    _resolve_import,
    _resolve_relative_import,
    extract_edges_batch,
    extract_edges_from_file,
)

# =============================================================================
# EdgeType Enum Tests
# =============================================================================


class TestEdgeType:
    """Tests for EdgeType enum."""

    def test_imports_value(self):
        """Should have IMPORTS edge type."""
        assert EdgeType.IMPORTS.value == "IMPORTS"

    def test_uses_value(self):
        """Should have USES edge type."""
        assert EdgeType.USES.value == "USES"

    def test_calls_value(self):
        """Should have CALLS edge type."""
        assert EdgeType.CALLS.value == "CALLS"

    def test_decorated_by_value(self):
        """Should have DECORATED_BY edge type."""
        assert EdgeType.DECORATED_BY.value == "DECORATED_BY"

    def test_references_value(self):
        """Should have REFERENCES edge type."""
        assert EdgeType.REFERENCES.value == "REFERENCES"


class TestAllEdgeTypes:
    """Tests for ALL_EDGE_TYPES constant."""

    def test_contains_all_edge_types(self):
        """Should contain all edge types."""
        assert EdgeType.IMPORTS in ALL_EDGE_TYPES
        assert EdgeType.USES in ALL_EDGE_TYPES
        assert EdgeType.CALLS in ALL_EDGE_TYPES
        assert EdgeType.DECORATED_BY in ALL_EDGE_TYPES
        assert EdgeType.REFERENCES in ALL_EDGE_TYPES

    def test_has_five_types(self):
        """Should have exactly 5 edge types."""
        assert len(ALL_EDGE_TYPES) == 5


# =============================================================================
# _resolve_relative_import Tests
# =============================================================================


class TestResolveRelativeImport:
    """Tests for _resolve_relative_import function."""

    def test_resolves_single_dot_import_same_dir(self):
        """Should resolve single-dot relative import in same directory."""
        all_files = {"models.py"}
        result = _resolve_relative_import(
            module=".models",
            current_file="main.py",
            all_file_paths=all_files,
        )
        assert result == "models.py"

    def test_returns_none_for_not_found(self):
        """Should return None when import cannot be resolved."""
        all_files = {"other.py"}
        result = _resolve_relative_import(
            module=".models",
            current_file="main.py",
            all_file_paths=all_files,
        )
        assert result is None

    def test_handles_empty_module_after_dots(self):
        """Should handle import with just dots (package import)."""
        all_files = {"__init__.py"}
        result = _resolve_relative_import(
            module=".",
            current_file="main.py",
            all_file_paths=all_files,
        )
        # Should look for __init__.py in current dir
        assert result == "__init__.py" or result is None


# =============================================================================
# _resolve_absolute_import Tests
# =============================================================================


class TestResolveAbsoluteImport:
    """Tests for _resolve_absolute_import function."""

    def test_resolves_simple_module(self):
        """Should resolve simple module name."""
        all_files = {"utils.py"}
        result = _resolve_absolute_import(
            module="utils",
            all_file_paths=all_files,
        )
        assert result == "utils.py"

    def test_resolves_nested_module(self):
        """Should resolve nested module path."""
        all_files = {"src/utils/helpers.py"}
        result = _resolve_absolute_import(
            module="src.utils.helpers",
            all_file_paths=all_files,
        )
        assert result == "src/utils/helpers.py"

    def test_resolves_package_init(self):
        """Should resolve to package __init__.py."""
        all_files = {"mypackage/__init__.py"}
        result = _resolve_absolute_import(
            module="mypackage",
            all_file_paths=all_files,
        )
        assert result == "mypackage/__init__.py"

    def test_returns_none_for_not_found(self):
        """Should return None when module not found."""
        all_files = {"other.py"}
        result = _resolve_absolute_import(
            module="utils",
            all_file_paths=all_files,
        )
        assert result is None

    def test_resolves_submodule_to_parent(self):
        """Should resolve submodule to parent file if exists."""
        all_files = {"utils.py"}
        result = _resolve_absolute_import(
            module="utils.helper",  # utils.helper -> utils.py
            all_file_paths=all_files,
        )
        assert result == "utils.py"


# =============================================================================
# _resolve_import Tests
# =============================================================================


class TestResolveImport:
    """Tests for _resolve_import function."""

    def test_resolves_internal_import(self):
        """Should identify internal imports."""
        all_files = {"src/models.py"}
        external_packages = {"flask", "django"}
        result = _resolve_import(
            module="src.models",
            current_file="src/main.py",
            all_file_paths=all_files,
            external_packages=external_packages,
        )
        assert result["type"] == "internal"
        assert result["target_path"] == "src/models.py"

    def test_resolves_external_import(self):
        """Should identify external imports."""
        all_files = {"src/main.py"}
        external_packages = {"flask", "django"}
        result = _resolve_import(
            module="flask.views",
            current_file="src/main.py",
            all_file_paths=all_files,
            external_packages=external_packages,
        )
        assert result["type"] == "external"
        assert result["package"] == "flask"

    def test_a_dotted_distribution_is_matched_whole_before_its_top_level_name(self):
        """zope.interface is declared as itself: the import is matched against the declared packages by its full module
        and then by its shorter prefixes, longest first, before the top-level name alone."""
        for module in ("zope.interface", "zope.interface.declarations"):
            result = _resolve_import(module=module, current_file="src/main.py", all_file_paths={"src/main.py"}, external_packages={"zope.interface", "flask"})
            assert (result["type"], result["package"]) == ("external", "zope.interface")
        other = _resolve_import(module="zope.schema", current_file="src/main.py", all_file_paths={"src/main.py"}, external_packages={"zope.interface"})
        assert (other["type"], other["package"]) == ("external", "zope")  # an undeclared one keeps its top-level name

    def test_resolves_stdlib_import(self):
        """Should identify stdlib imports."""
        all_files = {"src/main.py"}
        external_packages = {"flask"}
        result = _resolve_import(
            module="os.path",
            current_file="src/main.py",
            all_file_paths=all_files,
            external_packages=external_packages,
        )
        assert result["type"] == "stdlib"
        assert result["module"] == "os"

    def test_resolves_relative_import(self):
        """Should resolve relative imports."""
        all_files = {"src/models.py"}
        external_packages = set()
        result = _resolve_import(
            module=".models",
            current_file="src/main.py",
            all_file_paths=all_files,
            external_packages=external_packages,
        )
        assert result["type"] == "internal"
        assert result["target_path"] == "src/models.py"

    def test_handles_unresolved_relative(self):
        """Should handle unresolved relative imports."""
        all_files = {"src/main.py"}
        external_packages = set()
        result = _resolve_import(
            module=".nonexistent",
            current_file="src/main.py",
            all_file_paths=all_files,
            external_packages=external_packages,
        )
        assert result["type"] == "unknown"
        assert "relative_not_found" in result.get("reason", "")

    def test_defaults_to_external_for_unknown(self):
        """Should default to external for unknown packages."""
        all_files = {"src/main.py"}
        external_packages = set()
        result = _resolve_import(
            module="unknown_package",
            current_file="src/main.py",
            all_file_paths=all_files,
            external_packages=external_packages,
        )
        assert result["type"] == "external"
        assert result["package"] == "unknown_package"


# =============================================================================
# _build_method_lookup Tests
# =============================================================================


class TestBuildMethodLookup:
    """Tests for _build_method_lookup function."""

    def test_builds_lookup_from_methods(self):
        """Should build lookup dict from methods."""
        mock_method1 = MagicMock()
        mock_method1.name = "func_a"
        mock_method1.class_name = None
        mock_method1.line_start = 1
        mock_method1.line_end = 10

        mock_method2 = MagicMock()
        mock_method2.name = "method_b"
        mock_method2.class_name = "MyClass"
        mock_method2.line_start = 20
        mock_method2.line_end = 30

        methods = [mock_method1, mock_method2]

        result = _build_method_lookup(cast("list[ExtractedMethod]", methods))

        # Keys are just method names, not "ClassName.method"
        assert "func_a" in result
        assert "method_b" in result

    def test_handles_empty_list(self):
        """Should return empty dict for empty list."""
        result = _build_method_lookup([])
        assert not result  # Empty dict is falsey

    def test_handles_duplicate_names(self):
        """Should append duplicate names to list."""
        mock_method1 = MagicMock()
        mock_method1.name = "func"
        mock_method1.class_name = None
        mock_method1.line_start = 1
        mock_method1.line_end = 10

        mock_method2 = MagicMock()
        mock_method2.name = "func"
        mock_method2.class_name = "MyClass"
        mock_method2.line_start = 20
        mock_method2.line_end = 30

        methods = [mock_method1, mock_method2]

        result = _build_method_lookup(cast("list[ExtractedMethod]", methods))

        assert "func" in result
        # Both methods should be in the list
        assert len(result["func"]) == 2


# =============================================================================
# _extract_type_names Tests
# =============================================================================


class TestExtractTypeNames:
    """Tests for _extract_type_names function."""

    def test_extracts_simple_type(self):
        """Should extract simple type name."""
        result = _extract_type_names("MyClass")
        assert "MyClass" in result

    def test_extracts_from_generic(self):
        """Should extract type from generic annotation."""
        result = _extract_type_names("List[MyClass]")
        assert "MyClass" in result
        assert "List" not in result  # List is a container

    def test_extracts_multiple_types(self):
        """Should extract multiple types from union."""
        result = _extract_type_names("Union[TypeA, TypeB]")
        assert "TypeA" in result
        assert "TypeB" in result

    def test_handles_optional(self):
        """Should handle Optional type."""
        result = _extract_type_names("Optional[MyType]")
        assert "MyType" in result
        assert "Optional" not in result

    def test_removes_quotes(self):
        """Should remove quotes from forward references."""
        result = _extract_type_names('"MyForwardRef"')
        assert "MyForwardRef" in result

    def test_ignores_builtin_containers(self):
        """Should ignore builtin container types."""
        result = _extract_type_names("Dict[str, List[int]]")
        # Only PascalCase names that aren't containers
        assert "Dict" not in result
        assert "List" not in result

    def test_extracts_from_nested_generic(self):
        """Should extract from deeply nested generics."""
        result = _extract_type_names("List[Dict[str, UserModel]]")
        assert "UserModel" in result

    def test_returns_empty_for_primitives(self):
        """Should return empty set for primitive types only."""
        result = _extract_type_names("str")
        assert len(result) == 0

    def test_handles_callable(self):
        """Should handle Callable type annotations."""
        result = _extract_type_names("Callable[[InputType], OutputType]")
        assert "InputType" in result
        assert "OutputType" in result


# =============================================================================
# Python Stdlib Tests
# =============================================================================


class TestPythonStdlib:
    """Tests for PYTHON_STDLIB constant."""

    def test_contains_common_modules(self):
        """Should contain common stdlib modules."""
        assert "os" in PYTHON_STDLIB
        assert "sys" in PYTHON_STDLIB
        assert "json" in PYTHON_STDLIB
        assert "re" in PYTHON_STDLIB
        assert "pathlib" in PYTHON_STDLIB
        assert "typing" in PYTHON_STDLIB
        assert "collections" in PYTHON_STDLIB
        assert "datetime" in PYTHON_STDLIB

    def test_does_not_contain_external_packages(self):
        """Should not contain external packages."""
        assert "flask" not in PYTHON_STDLIB
        assert "django" not in PYTHON_STDLIB
        assert "numpy" not in PYTHON_STDLIB
        assert "pandas" not in PYTHON_STDLIB


# =============================================================================
# extract_edges_from_file Tests
# =============================================================================


class TestExtractEdgesFromFile:
    """Tests for extract_edges_from_file function."""

    def test_returns_result_dict(self):
        """Should return a result dictionary."""
        mock_tsm = MagicMock()
        mock_tsm.get_handler.return_value = None

        with patch("deriva.modules.extraction.edges.TreeSitterManager", return_value=mock_tsm):
            result = extract_edges_from_file(
                file_path="test.py",
                file_content="print('hello')",
                repo_name="test-repo",
                external_packages=set(),
                all_file_paths={"test.py"},
            )

        assert "success" in result
        assert "data" in result
        assert "errors" in result

    def test_handles_unsupported_language(self):
        """Should handle unsupported file types gracefully."""
        mock_tsm = MagicMock()
        mock_tsm.get_handler.return_value = None

        with patch("deriva.modules.extraction.edges.TreeSitterManager", return_value=mock_tsm):
            result = extract_edges_from_file(
                file_path="test.txt",  # Unsupported
                file_content="some text",
                repo_name="test-repo",
                external_packages=set(),
                all_file_paths={"test.txt"},
            )

        assert result["success"] is True
        assert len(result["data"]["edges"]) == 0


# =============================================================================
# extract_edges_batch Tests
# =============================================================================


class TestExtractEdgesBatch:
    """Tests for extract_edges_batch function."""

    def test_returns_result_dict(self):
        """Should return a result dictionary."""
        result = extract_edges_batch(
            files=[],
            repo_name="test-repo",
            repo_path="/repo",
        )

        assert "success" in result
        assert "data" in result
        assert "errors" in result
        assert "stats" in result

    def test_handles_empty_files(self):
        """Should handle empty file list."""
        result = extract_edges_batch(
            files=[],
            repo_name="test-repo",
            repo_path="/repo",
        )

        assert result["success"] is True
        assert len(result["data"]["edges"]) == 0

    def test_stats_includes_required_fields(self):
        """Should include required stats fields."""
        result = extract_edges_batch(
            files=[],
            repo_name="test-repo",
            repo_path="/repo",
        )

        stats = result["stats"]
        assert "files_processed" in stats
        assert "total_edges" in stats
        assert "imports" in stats
        assert "calls" in stats

    def test_processes_python_file_with_content(self):
        """Should process Python file with content provided."""
        files = [
            {
                "path": "main.py",
                "file_type": "source",
                "subtype": "python",
                "content": "import os\n\ndef hello():\n    print('hello')\n",
            }
        ]
        result = extract_edges_batch(
            files=files,
            repo_name="test-repo",
            repo_path="/repo",
        )

        assert result["success"] is True
        assert result["stats"]["files_processed"] == 1

    def test_filters_non_source_files(self):
        """Should filter out non-source files."""
        files = [
            {"path": "README.md", "file_type": "documentation", "subtype": "markdown"},
            {"path": "main.py", "file_type": "source", "subtype": "python", "content": "x = 1"},
        ]
        result = extract_edges_batch(
            files=files,
            repo_name="test-repo",
            repo_path="/repo",
        )

        # Only Python file should be processed
        assert result["stats"]["files_processed"] == 1

    def test_filters_unsupported_languages(self):
        """Should filter out unsupported language files."""
        files = [
            {"path": "main.rb", "file_type": "source", "subtype": "ruby", "content": "puts 'hi'"},
        ]
        result = extract_edges_batch(
            files=files,
            repo_name="test-repo",
            repo_path="/repo",
        )

        assert result["stats"]["files_processed"] == 0

    def test_calls_progress_callback(self):
        """Should call progress callback for each file."""
        progress_calls = []

        def callback(current, total, path):
            progress_calls.append((current, total, path))

        files = [
            {"path": "a.py", "file_type": "source", "subtype": "python", "content": "x = 1"},
            {"path": "b.py", "file_type": "source", "subtype": "python", "content": "y = 2"},
        ]
        extract_edges_batch(
            files=files,
            repo_name="test-repo",
            repo_path="/repo",
            progress_callback=callback,
        )

        assert len(progress_calls) == 2
        assert progress_calls[0] == (1, 2, "a.py")
        assert progress_calls[1] == (2, 2, "b.py")

    def test_aggregates_stats_from_multiple_files(self):
        """Should aggregate stats from multiple files."""
        files = [
            {
                "path": "a.py",
                "file_type": "source",
                "subtype": "python",
                "content": "import os\nimport sys\n",
            },
            {
                "path": "b.py",
                "file_type": "source",
                "subtype": "python",
                "content": "import json\n",
            },
        ]
        result = extract_edges_batch(
            files=files,
            repo_name="test-repo",
            repo_path="/repo",
        )

        assert result["stats"]["files_processed"] == 2

    def test_the_java_file_index_is_built_once_per_batch(self):
        """Every Java file with imports resolves against one index of the repository's Java files, not a fresh scan per file."""
        java = "package org.acme;\nimport org.acme.util.Error;\nclass Op%d { void f() { new Error(); } }\n"
        files = [{"path": f"src/org/acme/Op{i}.java", "file_type": "source", "subtype": "java", "content": java % i} for i in range(3)]
        files.append({"path": "src/org/acme/util/Error.java", "file_type": "source", "subtype": "java", "content": "package org.acme.util;\nclass Error {}\n"})

        from deriva.modules.extraction import edges as edges_module

        with patch.object(edges_module, "_java_file_index", wraps=edges_module._java_file_index) as index:
            result = extract_edges_batch(files=files, repo_name="r", repo_path="/repo")

        assert index.call_count == 1
        assert result["stats"]["imports"]["internal"] == 3


# =============================================================================
# _extract_import_edges Tests
# =============================================================================


class TestExtractImportEdges:
    """Tests for _extract_import_edges function."""

    def test_creates_imports_edge_for_internal_import(self):
        """Should create IMPORTS edge for internal imports."""
        from deriva.adapters.treesitter.models import ExtractedImport
        from deriva.modules.extraction.edges import _extract_import_edges

        imports = [ExtractedImport(module="models", names=["User"], line=1, is_from_import=True)]
        all_files = {"main.py", "models.py"}

        edges, _nodes, stats = _extract_import_edges(
            imports=imports,
            file_path="main.py",
            repo_name="test-repo",
            all_file_paths=all_files,
            external_packages=set(),
            edge_types={EdgeType.IMPORTS, EdgeType.USES},
        )

        assert stats["internal"] == 1
        assert len(edges) == 1
        assert edges[0]["relationship_type"] == "IMPORTS"

    def test_creates_uses_edge_for_external_import(self):
        """Should create USES edge for external imports."""
        from deriva.adapters.treesitter.models import ExtractedImport
        from deriva.modules.extraction.edges import _extract_import_edges

        imports = [ExtractedImport(module="flask", names=["Flask"], line=1, is_from_import=True)]

        edges, _nodes, stats = _extract_import_edges(
            imports=imports,
            file_path="main.py",
            repo_name="test-repo",
            all_file_paths={"main.py"},
            external_packages={"flask"},
            edge_types={EdgeType.IMPORTS, EdgeType.USES},
        )

        assert stats["external"] == 1
        assert len(edges) == 1
        assert edges[0]["relationship_type"] == "USES"

    def test_skips_stdlib_imports(self):
        """Should skip stdlib imports."""
        from deriva.adapters.treesitter.models import ExtractedImport
        from deriva.modules.extraction.edges import _extract_import_edges

        imports = [ExtractedImport(module="os", names=["path"], line=1, is_from_import=True)]

        edges, _nodes, stats = _extract_import_edges(
            imports=imports,
            file_path="main.py",
            repo_name="test-repo",
            all_file_paths={"main.py"},
            external_packages=set(),
            edge_types={EdgeType.IMPORTS, EdgeType.USES},
        )

        # os is stdlib, so no edges created
        assert len(edges) == 0
        assert stats["unresolved"] == 1

    def test_respects_edge_type_filter(self):
        """Should respect edge type filter."""
        from deriva.adapters.treesitter.models import ExtractedImport
        from deriva.modules.extraction.edges import _extract_import_edges

        imports = [
            ExtractedImport(module="models", names=["User"], line=1, is_from_import=True),
            ExtractedImport(module="flask", names=["Flask"], line=2, is_from_import=True),
        ]

        # Only request IMPORTS, not USES
        edges, _nodes, stats = _extract_import_edges(
            imports=imports,
            file_path="main.py",
            repo_name="test-repo",
            all_file_paths={"main.py", "models.py"},
            external_packages={"flask"},
            edge_types={EdgeType.IMPORTS},  # No USES
        )

        # Should only have IMPORTS edge, not USES
        assert len(edges) == 1
        assert edges[0]["relationship_type"] == "IMPORTS"


class TestJavaAndScriptImports:
    """Java imports resolve to the repository file that declares the class; script imports by relative path."""

    @staticmethod
    def _edges(imports, file_path, all_files, stdlib=None, aliases=()):
        from deriva.adapters.treesitter.models import FilterConstants
        from deriva.modules.extraction.edges import _extract_import_edges

        return _extract_import_edges(
            imports=imports,
            file_path=file_path,
            repo_name="r",
            all_file_paths=all_files,
            external_packages=set(),
            edge_types={EdgeType.IMPORTS, EdgeType.USES},
            filter_constants=FilterConstants(stdlib_modules=stdlib or set()),
            script_aliases=aliases,
        )

    def test_a_script_sub_path_import_is_its_package(self):
        """A bare specifier names its package by its first segment, or two for a scoped one: aws-cdk-lib/aws-s3 is
        aws-cdk-lib, @scope/pkg/sub is @scope/pkg; a node: builtin is the standard library."""
        from deriva.adapters.treesitter.models import ExtractedImport

        imports = [ExtractedImport(module=m, names=["x"]) for m in ("aws-cdk-lib/aws-s3", "aws-cdk-lib", "@scope/pkg/sub", "lodash/fp", "node:fs")]
        edges, nodes, _ = self._edges(imports, "app/stack.ts", {"app/stack.ts"}, stdlib={"fs"})

        assert {(t, n) for t, n in self._targets(edges)} == {("USES", "extdep::r::aws_cdk_lib"), ("USES", "extdep::r::@scope_pkg"), ("USES", "extdep::r::lodash")}
        assert sorted(n["properties"]["dependencyName"] for n in nodes) == ["@scope/pkg", "aws-cdk-lib", "lodash"]

    def test_an_alias_import_is_own_code_found_by_its_alias_or_no_dependency(self):
        """@/... is no package: with an alias of the nearest config folder it reaches the file, without one it names
        nothing (internal, unresolved) instead of an external dependency."""
        from deriva.adapters.treesitter.models import ExtractedImport

        files = {"app/src/router/index.js", "app/src/components/Menu.js", "other/main.js"}
        imports = [ExtractedImport(module="@/components/Menu", names=["Menu"])]

        aliased, nodes, _ = self._edges(imports, "app/src/router/index.js", files, aliases=(("app", "@/", "app/src/"),))
        plain, plain_nodes, stats = self._edges(imports, "other/main.js", files, aliases=(("app", "@/", "app/src/"),))

        assert self._targets(aliased) == {("IMPORTS", "file::r::app_src_components_Menu.js")} and nodes == []
        assert plain == [] and plain_nodes == [] and stats["unresolved"] == 1

    def test_an_exact_alias_reaches_its_file_and_only_its_own_specifier(self):
        """An exact alias ("jquery" to vendor/jquery/dist/jquery) is the file it names; a specifier that only starts
        with the key (jquery-ui, jquery/plugin) stays a package. A root alias (empty target) reaches root files."""
        from deriva.adapters.treesitter.models import ExtractedImport

        files = {"vendor/jquery/dist/jquery.js", "src/main.ts", "lib/util.ts"}
        aliases = (("", "@/", ""), ("", "jquery", "vendor/jquery/dist/jquery"))
        imports = [ExtractedImport(module=m, names=["x"]) for m in ("jquery", "jquery-ui", "jquery/plugin", "@/lib/util")]

        edges, nodes, _ = self._edges(imports, "src/main.ts", files, aliases=aliases)

        # Each import with its own edge: a swap of the two aliases' targets would fail here
        assert sorted((e["properties"]["module"], e["relationship_type"], e["to_node_id"]) for e in edges) == [
            ("@/lib/util", "IMPORTS", "file::r::lib_util.ts"),
            ("jquery", "IMPORTS", "file::r::vendor_jquery_dist_jquery.js"),
            ("jquery-ui", "USES", "extdep::r::jquery_ui"),
            ("jquery/plugin", "USES", "extdep::r::jquery"),
        ]
        assert sorted(n["properties"]["dependencyName"] for n in nodes) == ["jquery", "jquery-ui"]

    @staticmethod
    def _targets(edges):
        return {(e["relationship_type"], e["to_node_id"]) for e in edges}

    def test_a_copybook_is_found_by_its_member_name_nearest_to_the_program(self):
        """COPY names a member, not a path: the file with that stem, whatever its case or extension, in the nearest folder."""
        from deriva.adapters.treesitter.models import ExtractedImport

        files = {"app/cbl/PROGA.cbl", "app/cpy/RECA.cpy", "other/cpy/RECA.cpy", "app/cpy/recb.CPY"}
        imports = [ExtractedImport(module=m, names=[]) for m in ("RECA", "RECB", "SYSCOPY", "NOWHERE")]

        edges, nodes, stats = self._edges(imports, "app/cbl/PROGA.cbl", files, stdlib={"SYSCOPY"})

        assert self._targets(edges) == {("IMPORTS", "file::r::app_cpy_RECA.cpy"), ("IMPORTS", "file::r::app_cpy_recb.CPY")}
        # A member that is not in the repository is no package: it makes no external dependency
        assert nodes == [] and stats["internal"] == 2

    def test_a_java_import_resolves_to_the_class_file_under_any_source_root(self):
        from deriva.adapters.treesitter.models import ExtractedImport

        files = {"core/src/main/java/org/acme/crud/Op.java", "util/src/main/java/org/acme/util/Error.java"}
        edges, nodes, stats = self._edges([ExtractedImport(module="org.acme.util", names=["Error"])], "core/src/main/java/org/acme/crud/Op.java", files)

        assert self._targets(edges) == {("IMPORTS", "file::r::util_src_main_java_org_acme_util_Error.java")}
        assert nodes == [] and stats["internal"] == 1

    def test_the_same_class_in_two_modules_resolves_to_the_nearest(self):
        from deriva.adapters.treesitter.models import ExtractedImport

        files = {"a/src/main/java/org/acme/Op.java", "a/src/main/java/org/acme/util/Error.java", "b/src/main/java/org/acme/util/Error.java"}
        edges, _, _ = self._edges([ExtractedImport(module="org.acme.util", names=["Error"])], "a/src/main/java/org/acme/Op.java", files)

        assert self._targets(edges) == {("IMPORTS", "file::r::a_src_main_java_org_acme_util_Error.java")}

    def test_nested_and_static_imports_resolve_to_the_declaring_file(self):
        from deriva.adapters.treesitter.models import ExtractedImport

        files = {"src/org/acme/Op.java", "src/org/acme/util/Outer.java", "src/org/acme/util/Errors.java"}
        imports = [ExtractedImport(module="org.acme.util.Outer", names=["Inner"]), ExtractedImport(module="org.acme.util.Errors", names=["fail"], is_from_import=True)]
        edges, _, _ = self._edges(imports, "src/org/acme/Op.java", files)

        assert self._targets(edges) == {("IMPORTS", "file::r::src_org_acme_util_Outer.java"), ("IMPORTS", "file::r::src_org_acme_util_Errors.java")}

    def test_a_static_wildcard_import_resolves_to_the_declaring_file(self):
        from deriva.adapters.treesitter.models import ExtractedImport

        files = {"src/org/acme/Op.java", "src/org/acme/util/Errors.java"}
        edges, nodes, _ = self._edges([ExtractedImport(module="org.acme.util.Errors", names=["*"], is_from_import=True)], "src/org/acme/Op.java", files)

        assert self._targets(edges) == {("IMPORTS", "file::r::src_org_acme_util_Errors.java")}
        assert nodes == []

    def test_the_java_standard_library_is_no_dependency(self):
        from deriva.adapters.treesitter.models import ExtractedImport

        imports = [ExtractedImport(module="java.util", names=["List"]), ExtractedImport(module="java.util.concurrent", names=["Future"])]
        edges, nodes, _ = self._edges(imports, "src/org/acme/Op.java", {"src/org/acme/Op.java"}, stdlib={"java.util"})

        assert edges == [] and nodes == []

    def test_a_wildcard_import_of_an_own_package_is_no_external_dependency(self):
        from deriva.adapters.treesitter.models import ExtractedImport

        files = {"src/org/acme/Op.java", "src/org/acme/util/Error.java"}
        edges, nodes, _ = self._edges([ExtractedImport(module="org.acme.util", names=["*"])], "src/org/acme/Op.java", files)

        assert edges == [] and nodes == []

    def test_other_java_imports_stay_external(self):
        from deriva.adapters.treesitter.models import ExtractedImport

        edges, _, _ = self._edges([ExtractedImport(module="com.fasterxml.jackson.databind", names=["ObjectMapper"])], "src/org/acme/Op.java", {"src/org/acme/Op.java"})

        assert self._targets(edges) == {("USES", "extdep::r::com")}

    def test_a_relative_script_import_resolves_with_extension_or_index(self):
        from deriva.adapters.treesitter.models import ExtractedImport

        files = {"app/src/pages/home.component.ts", "app/src/core/data/state.service.ts", "app/src/pages/widgets/index.ts"}
        imports = [ExtractedImport(module="../core/data/state.service", names=["StateService"]), ExtractedImport(module="./widgets", names=["Chart"])]
        edges, _, _ = self._edges(imports, "app/src/pages/home.component.ts", files)

        assert self._targets(edges) == {("IMPORTS", "file::r::app_src_core_data_state.service.ts"), ("IMPORTS", "file::r::app_src_pages_widgets_index.ts")}

    def test_a_relative_script_import_above_the_repository_root_is_unresolved(self):
        from deriva.adapters.treesitter.models import ExtractedImport

        edges, nodes, stats = self._edges([ExtractedImport(module="../foo", names=["x"])], "main.ts", {"main.ts", "foo.ts"})

        assert edges == [] and nodes == [] and stats["unresolved"] == 1

    @pytest.mark.parametrize("extension", [".mts", ".cts"])
    def test_relative_imports_of_module_typescript_files_resolve(self, extension):
        from deriva.adapters.treesitter.models import ExtractedImport

        files = {f"src/main{extension}", f"src/util{extension}"}
        edges, _, _ = self._edges([ExtractedImport(module="./util", names=["x"])], f"src/main{extension}", files)

        assert self._targets(edges) == {("IMPORTS", f"file::r::src_util{extension}")}

    def test_a_script_package_import_stays_external(self):
        from deriva.adapters.treesitter.models import ExtractedImport

        edges, _, _ = self._edges([ExtractedImport(module="@angular/core", names=["Component"])], "app/src/pages/home.component.ts", {"app/src/pages/home.component.ts"})

        assert self._targets(edges) == {("USES", "extdep::r::@angular_core")}  # one id rule with the manifests


# =============================================================================
# _resolve_relative_import Advanced Tests
# =============================================================================


class TestResolveRelativeImportAdvanced:
    """Advanced tests for _resolve_relative_import function."""

    def test_resolves_double_dot_import(self):
        """Should resolve double-dot relative import.

        In Python import semantics:
        - . = current package
        - .. = parent package (1 level up)
        - ... = grandparent package (2 levels up)

        From pkg/subpkg/module.py, ..utils looks in pkg/utils.py
        """
        all_files = {"pkg/utils.py", "pkg/subpkg/module.py"}
        result = _resolve_relative_import(
            module="..utils",
            current_file="pkg/subpkg/module.py",
            all_file_paths=all_files,
        )
        # Should go up one level from pkg/subpkg to pkg
        assert result == "pkg/utils.py"

    def test_resolves_triple_dot_import(self):
        """Should resolve triple-dot relative import to root level."""
        all_files = {"utils.py", "pkg/subpkg/module.py"}
        result = _resolve_relative_import(
            module="...utils",
            current_file="pkg/subpkg/module.py",
            all_file_paths=all_files,
        )
        # Should go up two levels from pkg/subpkg to root
        assert result == "utils.py"

    def test_handles_deep_relative_import(self):
        """Should handle deeply nested relative imports."""
        all_files = {"a/base.py", "a/b/c/d.py"}
        result = _resolve_relative_import(
            module="...base",
            current_file="a/b/c/d.py",
            all_file_paths=all_files,
        )
        # Should go up two levels from a/b/c to a, then look for base
        assert result == "a/base.py"

    def test_returns_none_for_too_many_dots(self):
        """Should return None if module not found after going up directories."""
        all_files = {"other.py"}  # module.py not in files
        result = _resolve_relative_import(
            module="....module",  # Too many dots
            current_file="a/b.py",  # Only one level deep
            all_file_paths=all_files,
        )
        assert result is None

    def test_resolves_subpackage_init(self):
        """Should resolve to __init__.py for package imports."""
        all_files = {"pkg/__init__.py", "pkg/module.py"}
        result = _resolve_relative_import(
            module=".pkg",
            current_file="main.py",
            all_file_paths=all_files,
        )
        # Should resolve pkg to pkg/__init__.py
        assert result == "pkg/__init__.py" or result == "pkg.py" or result is None


# =============================================================================
# _extract_call_edges Tests
# =============================================================================


class TestExtractCallEdges:
    """Tests for _extract_call_edges function."""

    def test_creates_call_edge_for_resolved_call(self):
        """Should create CALLS edge for resolved function calls."""
        from deriva.adapters.treesitter.models import ExtractedCall
        from deriva.modules.extraction.edges import _extract_call_edges

        calls = [
            ExtractedCall(
                callee_name="helper",
                callee_qualifier=None,
                caller_name="main",
                caller_class=None,
                is_method_call=False,
                line=5,
            )
        ]
        method_lookup = {
            "main": [{"class_name": None, "line_start": 1, "line_end": 10}],
            "helper": [{"class_name": None, "line_start": 15, "line_end": 20}],
        }

        edges, stats = _extract_call_edges(
            calls=calls,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["total"] == 1
        assert stats["resolved"] == 1
        assert len(edges) == 1
        assert edges[0]["relationship_type"] == "CALLS"

    def test_skips_builtin_calls(self):
        """Should skip builtin function calls."""
        from deriva.adapters.treesitter.models import ExtractedCall
        from deriva.modules.extraction.edges import _extract_call_edges

        calls = [
            ExtractedCall(
                callee_name="print",  # builtin
                callee_qualifier=None,
                caller_name="main",
                caller_class=None,
                is_method_call=False,
                line=5,
            )
        ]
        method_lookup = {
            "main": [{"class_name": None, "line_start": 1, "line_end": 10}],
        }

        edges, stats = _extract_call_edges(
            calls=calls,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["total"] == 1
        assert stats["unresolved"] == 1
        assert len(edges) == 0

    def test_resolves_self_method_call(self):
        """Should resolve self.method() calls within same class."""
        from deriva.adapters.treesitter.models import ExtractedCall
        from deriva.modules.extraction.edges import _extract_call_edges

        calls = [
            ExtractedCall(
                callee_name="helper_method",
                callee_qualifier="self",
                caller_name="process",
                caller_class="MyClass",
                is_method_call=True,
                line=10,
            )
        ]
        method_lookup = {
            "process": [{"class_name": "MyClass", "line_start": 5, "line_end": 15}],
            "helper_method": [{"class_name": "MyClass", "line_start": 20, "line_end": 25}],
        }

        edges, stats = _extract_call_edges(
            calls=calls,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["resolved"] == 1
        assert len(edges) == 1

    def test_skips_external_qualifier_calls(self):
        """Should skip calls with external qualifiers."""
        from deriva.adapters.treesitter.models import ExtractedCall
        from deriva.modules.extraction.edges import _extract_call_edges

        calls = [
            ExtractedCall(
                callee_name="method",
                callee_qualifier="external_obj",  # Not self/cls
                caller_name="main",
                caller_class=None,
                is_method_call=True,
                line=5,
            )
        ]
        method_lookup = {
            "main": [{"class_name": None, "line_start": 1, "line_end": 10}],
            "method": [{"class_name": None, "line_start": 15, "line_end": 20}],
        }

        edges, stats = _extract_call_edges(
            calls=calls,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["unresolved"] == 1
        assert len(edges) == 0

    def test_skips_self_loops(self):
        """Should not create self-loop edges."""
        from deriva.adapters.treesitter.models import ExtractedCall
        from deriva.modules.extraction.edges import _extract_call_edges

        calls = [
            ExtractedCall(
                callee_name="recursive",
                callee_qualifier=None,
                caller_name="recursive",  # Same as callee
                caller_class=None,
                is_method_call=False,
                line=5,
            )
        ]
        method_lookup = {
            "recursive": [{"class_name": None, "line_start": 1, "line_end": 10}],
        }

        edges, stats = _extract_call_edges(
            calls=calls,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        # Should not create self-loop
        assert len(edges) == 0

    def test_handles_unresolved_caller(self):
        """Should handle case when caller cannot be resolved."""
        from deriva.adapters.treesitter.models import ExtractedCall
        from deriva.modules.extraction.edges import _extract_call_edges

        calls = [
            ExtractedCall(
                callee_name="helper",
                callee_qualifier=None,
                caller_name="unknown_caller",  # Not in lookup
                caller_class=None,
                is_method_call=False,
                line=5,
            )
        ]
        method_lookup = {
            "helper": [{"class_name": None, "line_start": 1, "line_end": 10}],
        }

        edges, stats = _extract_call_edges(
            calls=calls,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["unresolved"] == 1
        assert len(edges) == 0


# =============================================================================
# _resolve_caller Tests
# =============================================================================


class TestResolveCaller:
    """Tests for _resolve_caller function."""

    def test_resolves_single_candidate(self):
        """Should resolve when there's only one candidate."""
        from deriva.modules.extraction.edges import _resolve_caller

        method_lookup = {
            "my_func": [{"class_name": None, "line_start": 1, "line_end": 10}],
        }

        result = _resolve_caller(
            caller_name="my_func",
            caller_class=None,
            method_lookup=method_lookup,
            repo_name="test-repo",
            file_path="main.py",
        )

        assert result is not None
        assert "my_func" in result

    def test_resolves_by_class_name(self):
        """Should resolve by class name when multiple candidates exist."""
        from deriva.modules.extraction.edges import _resolve_caller

        method_lookup = {
            "method": [
                {"class_name": "ClassA", "line_start": 1, "line_end": 10},
                {"class_name": "ClassB", "line_start": 20, "line_end": 30},
            ],
        }

        result = _resolve_caller(
            caller_name="method",
            caller_class="ClassB",
            method_lookup=method_lookup,
            repo_name="test-repo",
            file_path="main.py",
        )

        assert result is not None
        assert "ClassB" in result

    def test_prefers_standalone_function(self):
        """Should prefer standalone function when no class match."""
        from deriva.modules.extraction.edges import _resolve_caller

        method_lookup = {
            "func": [
                {"class_name": "SomeClass", "line_start": 1, "line_end": 10},
                {"class_name": None, "line_start": 20, "line_end": 30},
            ],
        }

        result = _resolve_caller(
            caller_name="func",
            caller_class="OtherClass",  # Not in candidates
            method_lookup=method_lookup,
            repo_name="test-repo",
            file_path="main.py",
        )

        assert result == "method::test-repo::main.py::module::func"
        # Should resolve to standalone function (class_name=None)

    def test_returns_none_for_unknown_caller(self):
        """Should return None for unknown caller."""
        from deriva.modules.extraction.edges import _resolve_caller

        method_lookup = {}

        result = _resolve_caller(
            caller_name="unknown",
            caller_class=None,
            method_lookup=method_lookup,
            repo_name="test-repo",
            file_path="main.py",
        )

        assert result is None


# =============================================================================
# _resolve_callee Tests
# =============================================================================


class TestResolveCallee:
    """Tests for _resolve_callee function."""

    def test_resolves_simple_function(self):
        """Should resolve simple function call."""
        from deriva.modules.extraction.edges import _resolve_callee

        method_lookup = {
            "helper": [{"class_name": None, "line_start": 1, "line_end": 10}],
        }

        result = _resolve_callee(
            callee_name="helper",
            callee_qualifier=None,
            is_method_call=False,
            caller_class=None,
            method_lookup=method_lookup,
            repo_name="test-repo",
            file_path="main.py",
        )

        assert result == "method::test-repo::main.py::module::helper"

    def test_resolves_self_method(self):
        """Should resolve self.method() call."""
        from deriva.modules.extraction.edges import _resolve_callee

        method_lookup = {
            "helper": [{"class_name": "MyClass", "line_start": 1, "line_end": 10}],
        }

        result = _resolve_callee(
            callee_name="helper",
            callee_qualifier="self",
            is_method_call=True,
            caller_class="MyClass",
            method_lookup=method_lookup,
            repo_name="test-repo",
            file_path="main.py",
        )

        assert result is not None
        assert "MyClass" in result

    def test_returns_none_for_self_method_not_in_class(self):
        """Should return None when self.method not found in same class."""
        from deriva.modules.extraction.edges import _resolve_callee

        method_lookup = {
            "helper": [{"class_name": "OtherClass", "line_start": 1, "line_end": 10}],
        }

        result = _resolve_callee(
            callee_name="helper",
            callee_qualifier="self",
            is_method_call=True,
            caller_class="MyClass",  # Different class
            method_lookup=method_lookup,
            repo_name="test-repo",
            file_path="main.py",
        )

        assert result is None

    def test_skips_builtins(self):
        """Should skip builtin function calls."""
        from deriva.modules.extraction.edges import _resolve_callee

        method_lookup = {
            "len": [{"class_name": None, "line_start": 1, "line_end": 10}],
        }

        result = _resolve_callee(
            callee_name="len",  # builtin
            callee_qualifier=None,
            is_method_call=False,
            caller_class=None,
            method_lookup=method_lookup,
            repo_name="test-repo",
            file_path="main.py",
        )

        assert result is None

    def test_skips_external_qualifier(self):
        """Should skip calls with external qualifier."""
        from deriva.modules.extraction.edges import _resolve_callee

        method_lookup = {
            "method": [{"class_name": None, "line_start": 1, "line_end": 10}],
        }

        result = _resolve_callee(
            callee_name="method",
            callee_qualifier="external_obj",  # Not self/cls
            is_method_call=True,
            caller_class=None,
            method_lookup=method_lookup,
            repo_name="test-repo",
            file_path="main.py",
        )

        assert result is None

    def test_prefers_standalone_for_multiple_candidates(self):
        """Should prefer standalone function when multiple candidates exist."""
        from deriva.modules.extraction.edges import _resolve_callee

        method_lookup = {
            "func": [
                {"class_name": "SomeClass", "line_start": 1, "line_end": 10},
                {"class_name": None, "line_start": 20, "line_end": 30},
            ],
        }

        result = _resolve_callee(
            callee_name="func",
            callee_qualifier=None,
            is_method_call=False,
            caller_class=None,
            method_lookup=method_lookup,
            repo_name="test-repo",
            file_path="main.py",
        )

        # The module function, not the method of the same name
        assert result == "method::test-repo::main.py::module::func"

    @pytest.mark.parametrize(
        ("file_path", "is_method_call", "expected_class"),
        [
            ("main.py", False, None),  # a bare f() in Python is the module function
            ("main.js", False, None),
            ("Main.java", True, "Caller"),  # a bare f() in Java is this.f()
            ("Main.cs", False, "Caller"),  # a bare F() in C# is this.F(), with no target recorded
        ],
    )
    def test_a_bare_call_prefers_the_callers_own_method_only_where_the_language_calls_it(self, file_path, is_method_call, expected_class):
        from deriva.modules.extraction.edges import _resolve_callee

        method_lookup = {"func": [{"class_name": "Caller", "line_start": 1, "line_end": 10}, {"class_name": None, "line_start": 20, "line_end": 30}]}

        result = _resolve_callee("func", None, is_method_call, "Caller", method_lookup, "r", file_path)

        assert result == generate_method_node_id("r", file_path, "func", expected_class)


# =============================================================================
# _extract_decorator_edges Tests
# =============================================================================


class TestExtractDecoratorEdges:
    """Tests for _extract_decorator_edges function."""

    def test_creates_decorator_edge(self):
        """Should create DECORATED_BY edge for resolved decorator."""
        from deriva.adapters.treesitter.models import ExtractedMethod
        from deriva.modules.extraction.edges import _extract_decorator_edges

        methods = [
            ExtractedMethod(
                name="my_decorator",
                class_name=None,
                parameters=[],
                decorators=[],
                return_annotation=None,
                docstring=None,
                line_start=1,
                line_end=5,
                is_async=False,
            ),
            ExtractedMethod(
                name="decorated_func",
                class_name=None,
                parameters=[],
                decorators=["my_decorator"],
                return_annotation=None,
                docstring=None,
                line_start=10,
                line_end=15,
                is_async=False,
            ),
        ]
        method_lookup = {
            "my_decorator": [{"class_name": None, "line_start": 1, "line_end": 5}],
            "decorated_func": [{"class_name": None, "line_start": 10, "line_end": 15}],
        }

        edges, stats = _extract_decorator_edges(
            methods=methods,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["total"] == 1
        assert stats["resolved"] == 1
        assert len(edges) == 1
        assert edges[0]["relationship_type"] == "DECORATED_BY"

    def test_skips_builtin_decorators(self):
        """Should skip builtin decorators."""
        from deriva.adapters.treesitter.models import ExtractedMethod
        from deriva.modules.extraction.edges import _extract_decorator_edges

        methods = [
            ExtractedMethod(
                name="my_method",
                class_name="MyClass",
                parameters=[],
                decorators=["staticmethod", "property"],
                return_annotation=None,
                docstring=None,
                line_start=1,
                line_end=10,
                is_async=False,
            ),
        ]
        method_lookup = {
            "my_method": [{"class_name": "MyClass", "line_start": 1, "line_end": 10}],
        }

        edges, stats = _extract_decorator_edges(
            methods=methods,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["total"] == 2
        assert stats["builtin"] == 2
        assert len(edges) == 0

    def test_handles_decorator_with_arguments(self):
        """Should handle decorators with arguments."""
        from deriva.adapters.treesitter.models import ExtractedMethod
        from deriva.modules.extraction.edges import _extract_decorator_edges

        methods = [
            ExtractedMethod(
                name="my_decorator",
                class_name=None,
                parameters=[],
                decorators=[],
                return_annotation=None,
                docstring=None,
                line_start=1,
                line_end=5,
                is_async=False,
            ),
            ExtractedMethod(
                name="decorated_func",
                class_name=None,
                parameters=[],
                decorators=["my_decorator(arg1, arg2)"],  # With args
                return_annotation=None,
                docstring=None,
                line_start=10,
                line_end=15,
                is_async=False,
            ),
        ]
        method_lookup = {
            "my_decorator": [{"class_name": None, "line_start": 1, "line_end": 5}],
            "decorated_func": [{"class_name": None, "line_start": 10, "line_end": 15}],
        }

        edges, stats = _extract_decorator_edges(
            methods=methods,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["resolved"] == 1
        assert len(edges) == 1

    def test_handles_class_method_decorator(self):
        """Should handle decorators defined as class methods."""
        from deriva.adapters.treesitter.models import ExtractedMethod
        from deriva.modules.extraction.edges import _extract_decorator_edges

        methods = [
            ExtractedMethod(
                name="decorator_method",
                class_name="DecoratorClass",
                parameters=[],
                decorators=[],
                return_annotation=None,
                docstring=None,
                line_start=1,
                line_end=5,
                is_async=False,
            ),
            ExtractedMethod(
                name="decorated_func",
                class_name=None,
                parameters=[],
                decorators=["DecoratorClass.decorator_method"],
                return_annotation=None,
                docstring=None,
                line_start=10,
                line_end=15,
                is_async=False,
            ),
        ]
        method_lookup = {
            "decorator_method": [{"class_name": "DecoratorClass", "line_start": 1, "line_end": 5}],
            "decorated_func": [{"class_name": None, "line_start": 10, "line_end": 15}],
        }

        edges, stats = _extract_decorator_edges(
            methods=methods,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["resolved"] == 1

    def test_counts_unresolved_decorators(self):
        """Should count unresolved decorators."""
        from deriva.adapters.treesitter.models import ExtractedMethod
        from deriva.modules.extraction.edges import _extract_decorator_edges

        methods = [
            ExtractedMethod(
                name="decorated_func",
                class_name=None,
                parameters=[],
                decorators=["unknown_decorator"],
                return_annotation=None,
                docstring=None,
                line_start=1,
                line_end=10,
                is_async=False,
            ),
        ]
        method_lookup = {
            "decorated_func": [{"class_name": None, "line_start": 1, "line_end": 10}],
        }

        edges, stats = _extract_decorator_edges(
            methods=methods,
            method_lookup=method_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["unresolved"] == 1
        assert len(edges) == 0


# =============================================================================
# _extract_reference_edges Tests
# =============================================================================


class TestExtractReferenceEdges:
    """Tests for _extract_reference_edges function."""

    def test_creates_reference_edge_for_type_annotation(self):
        """Should create REFERENCES edge for type annotations."""
        from deriva.adapters.treesitter.models import ExtractedMethod, ExtractedType
        from deriva.modules.extraction.edges import _extract_reference_edges

        methods = [
            ExtractedMethod(
                name="process",
                class_name=None,
                parameters=[{"name": "user", "annotation": "User"}],
                decorators=[],
                return_annotation=None,
                docstring=None,
                line_start=1,
                line_end=10,
                is_async=False,
            ),
        ]
        type_lookup = {
            "User": ExtractedType(
                name="User",
                kind="class",
                bases=[],
                docstring=None,
                line_start=20,
                line_end=30,
            ),
        }

        edges, stats = _extract_reference_edges(
            methods=methods,
            type_lookup=type_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["total_annotations"] == 1
        assert stats["resolved"] == 1
        assert len(edges) == 1
        assert edges[0]["relationship_type"] == "REFERENCES"

    def test_creates_reference_for_return_annotation(self):
        """Should create REFERENCES edge for return type annotation."""
        from deriva.adapters.treesitter.models import ExtractedMethod, ExtractedType
        from deriva.modules.extraction.edges import _extract_reference_edges

        methods = [
            ExtractedMethod(
                name="get_user",
                class_name=None,
                parameters=[],
                decorators=[],
                return_annotation="User",
                docstring=None,
                line_start=1,
                line_end=10,
                is_async=False,
            ),
        ]
        type_lookup = {
            "User": ExtractedType(
                name="User",
                kind="class",
                bases=[],
                docstring=None,
                line_start=20,
                line_end=30,
            ),
        }

        edges, stats = _extract_reference_edges(
            methods=methods,
            type_lookup=type_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["total_annotations"] == 1
        assert stats["resolved"] == 1

    def test_skips_builtin_types(self):
        """Should skip builtin types."""
        from deriva.adapters.treesitter.models import ExtractedMethod
        from deriva.modules.extraction.edges import _extract_reference_edges

        methods = [
            ExtractedMethod(
                name="process",
                class_name=None,
                parameters=[{"name": "x", "annotation": "str"}],
                decorators=[],
                return_annotation="int",
                docstring=None,
                line_start=1,
                line_end=10,
                is_async=False,
            ),
        ]

        edges, stats = _extract_reference_edges(
            methods=methods,
            type_lookup={},
            file_path="main.py",
            repo_name="test-repo",
        )

        # str and int are primitives, no type names extracted
        assert stats["total_annotations"] == 2
        assert len(edges) == 0

    def test_handles_generic_types(self):
        """Should extract inner types from generics."""
        from deriva.adapters.treesitter.models import ExtractedMethod, ExtractedType
        from deriva.modules.extraction.edges import _extract_reference_edges

        methods = [
            ExtractedMethod(
                name="get_users",
                class_name=None,
                parameters=[],
                decorators=[],
                return_annotation="List[User]",
                docstring=None,
                line_start=1,
                line_end=10,
                is_async=False,
            ),
        ]
        type_lookup = {
            "User": ExtractedType(
                name="User",
                kind="class",
                bases=[],
                docstring=None,
                line_start=20,
                line_end=30,
            ),
        }

        edges, stats = _extract_reference_edges(
            methods=methods,
            type_lookup=type_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["resolved"] == 1  # User resolved

    def test_skips_self_reference(self):
        """Should not create self-reference edges."""
        from deriva.adapters.treesitter.models import ExtractedMethod, ExtractedType
        from deriva.modules.extraction.edges import _extract_reference_edges

        methods = [
            ExtractedMethod(
                name="clone",
                class_name="User",  # Method is in User class
                parameters=[],
                decorators=[],
                return_annotation="User",  # Returns same type
                docstring=None,
                line_start=1,
                line_end=10,
                is_async=False,
            ),
        ]
        type_lookup = {
            "User": ExtractedType(
                name="User",
                kind="class",
                bases=[],
                docstring=None,
                line_start=1,
                line_end=50,
            ),
        }

        edges, stats = _extract_reference_edges(
            methods=methods,
            type_lookup=type_lookup,
            file_path="main.py",
            repo_name="test-repo",
        )

        # Should not create self-loop (User method referencing User class)
        assert len(edges) == 0

    def test_counts_unresolved_types(self):
        """Should count unresolved type references."""
        from deriva.adapters.treesitter.models import ExtractedMethod
        from deriva.modules.extraction.edges import _extract_reference_edges

        methods = [
            ExtractedMethod(
                name="process",
                class_name=None,
                parameters=[{"name": "item", "annotation": "UnknownType"}],
                decorators=[],
                return_annotation=None,
                docstring=None,
                line_start=1,
                line_end=10,
                is_async=False,
            ),
        ]

        edges, stats = _extract_reference_edges(
            methods=methods,
            type_lookup={},  # No types defined
            file_path="main.py",
            repo_name="test-repo",
        )

        assert stats["unresolved"] == 1


# =============================================================================
# Exception Handling Tests
# =============================================================================


class TestExtractEdgesExceptionHandling:
    """Tests for exception handling in edge extraction."""

    def test_handles_extraction_error(self):
        """Should handle errors during extraction gracefully."""
        # Provide invalid content that might cause tree-sitter issues
        result = extract_edges_from_file(
            file_path="test.py",
            file_content="\x00\x01\x02invalid",  # Binary garbage
            repo_name="test-repo",
            all_file_paths={"test.py"},
            external_packages=set(),
        )

        # Should still return a valid result structure
        assert "success" in result
        assert "data" in result
        assert "errors" in result


def test_a_document_with_the_members_name_is_no_member():
    """COPY RECA finds RECA.cpy, not RECA.md next to the program."""
    from deriva.adapters.treesitter.models import ExtractedImport

    files = {"app/cbl/PROGA.cbl", "app/cbl/RECA.md", "other/cpy/RECA.cpy", "app/cpy/RECB"}
    imports = [ExtractedImport(module=m, names=[]) for m in ("RECA", "RECB")]

    edges, _, _ = TestJavaAndScriptImports._edges(imports, "app/cbl/PROGA.cbl", files)

    assert TestJavaAndScriptImports._targets(edges) == {("IMPORTS", "file::r::other_cpy_RECA.cpy"), ("IMPORTS", "file::r::app_cpy_RECB")}


class TestPythonSubmoduleImports:
    """``from <package> import <module>`` imports the module's file, relative or absolute."""

    def _targets(self, module, names, all_files, file_path="app/routes.py"):
        from deriva.adapters.treesitter.models import ExtractedImport
        from deriva.modules.extraction.edges import _extract_import_edges

        edges, _, _ = _extract_import_edges(
            imports=[ExtractedImport(module=module, names=names, line=1, is_from_import=True)],
            file_path=file_path,
            repo_name="r",
            all_file_paths=all_files,
            external_packages=set(),
            edge_types={EdgeType.IMPORTS, EdgeType.USES},
        )
        return sorted(e["to_node_id"].split("::")[-1] for e in edges if e["relationship_type"] == "IMPORTS")

    def test_a_relative_import_of_a_sibling_module_reaches_its_file(self):
        assert self._targets(".", ["services"], {"app/routes.py", "app/services.py", "app/models.py"}) == ["app_services.py"]

    def test_an_absolute_import_of_a_package_module_reaches_its_file(self):
        assert self._targets("app", ["services", "models"], {"app/routes.py", "app/services.py", "app/models.py", "main.py"}, "main.py") == ["app_models.py", "app_services.py"]

    def test_names_that_are_no_module_keep_the_package_target(self):
        assert self._targets(".", ["helper"], {"app/routes.py", "app/__init__.py"}) == ["app___init__.py"]
        assert self._targets(".schemas", ["Thing"], {"app/routes.py", "app/schemas.py"}) == ["app_schemas.py"]

    def test_the_calls_step_knows_the_imported_modules(self):
        from deriva.adapters.treesitter.models import ExtractedImport
        from deriva.modules.extraction.edges import _imported_paths

        imports = [ExtractedImport(module=".", names=["services"], line=1, is_from_import=True)]
        assert _imported_paths(imports, "app/routes.py", {"app/routes.py", "app/services.py"}, set()) == {"app/services.py"}


DOCKERFILE = """FROM python:3.11-slim AS build
WORKDIR /app
COPY requirements.txt /app/requirements.txt
COPY shared /app/shared
COPY --from=build /opt/venv /opt/venv
COPY services/auth/app /app/app
ENV PYTHONPATH="/app/shared:/opt/venv/lib:${PYTHONPATH}" \
    SERVICE_PORT=8000
ENV NODE_PATH=lib
"""


def test_a_folder_a_dockerfile_copies_onto_the_import_path_is_an_import_root():
    from deriva.modules.extraction.edges import import_roots

    folders = {"shared", "services", "services/auth", "services/auth/app"}

    roots, unmapped = import_roots({"services/auth/Dockerfile": DOCKERFILE}, folders)

    # /app/shared comes from the repository's shared/; /opt/venv only from another build stage; lib was never copied
    assert roots == ["shared"]
    assert unmapped == ["services/auth/Dockerfile: NODE_PATH /app/lib", "services/auth/Dockerfile: PYTHONPATH /opt/venv/lib"]


def test_a_bare_import_resolves_against_an_import_root_only_when_nothing_else_resolves_it():
    from deriva.modules.extraction.edges import _resolve_import

    paths = {"shared/security/__init__.py", "shared/middleware/__init__.py", "services/auth/app/main.py", "security/__init__.py"}

    bare = _resolve_import("middleware", "services/auth/app/main.py", paths, set(), import_roots=("shared",))
    dotted = _resolve_import("shared.middleware", "services/auth/app/main.py", paths, set(), import_roots=("shared",))
    existing = _resolve_import("security", "services/auth/app/main.py", paths, set(), import_roots=("shared",))
    external = _resolve_import("requests", "services/auth/app/main.py", paths, set(), import_roots=("shared",))

    assert bare == {"type": "internal", "target_path": "shared/middleware/__init__.py"}
    assert dotted == {"type": "internal", "target_path": "shared/middleware/__init__.py"}
    assert existing == {"type": "internal", "target_path": "security/__init__.py"}  # a repository-relative match wins
    assert external["type"] == "external"


class TestGoImports:
    """A Go import of a package of the repository's own module (go.mod) reaches the package folder's files; the standard
    library is no package; any other import is the external module that holds it."""

    MOD = "module example.com/shop\n\ngo 1.22\n\nrequire github.com/acme/router v1.4.0\n"

    @staticmethod
    def _source(path: str, content: str, subtype: str = "golang", file_type: str = "source") -> dict:
        return {"path": path, "file_type": file_type, "subtype": subtype, "content": content}

    def _edges(self, *files: dict, external: set[str] | None = None) -> dict:
        return extract_edges_batch(files=list(files), repo_name="r", repo_path="/repo", edge_types={EdgeType.IMPORTS, EdgeType.USES}, external_packages=external)

    def _go(self, main: str, external: set[str] | None = None) -> dict:
        return self._edges(
            self._source("svc/go.mod", self.MOD, "go", "dependency"),
            self._source("svc/main.go", main),
            self._source("svc/cart/cart.go", "package cart\n\ntype Cart struct{}\n"),
            self._source("svc/cart/items.go", "package cart\n\ntype Item struct{}\n"),
            self._source("svc/cart/cart_test.go", "package cart\n"),
            external=external,
        )

    def test_an_import_of_an_own_package_reaches_the_package_files_but_not_its_tests(self):
        result = self._go('package main\n\nimport (\n    "fmt"\n    "example.com/shop/cart"\n)\n\nfunc main() { fmt.Println(cart.Cart{}) }\n')

        imported = {(e["from_node_id"].rsplit("::", 1)[-1], e["to_node_id"].rsplit("::", 1)[-1]) for e in result["data"]["edges"] if e["relationship_type"] == "IMPORTS"}
        assert imported == {("svc_main.go", "svc_cart_cart.go"), ("svc_main.go", "svc_cart_items.go")}
        assert result["stats"]["imports"]["external"] == 0  # fmt is the standard library

    def test_another_module_is_external_and_named_by_its_module_path(self):
        result = self._go('package main\n\nimport "github.com/acme/router/middleware"\n\nfunc main() {}\n', external={"github.com/acme/router"})

        uses = [e for e in result["data"]["edges"] if e["relationship_type"] == "USES"]
        assert [e["to_node_id"] for e in uses] == ["extdep::r::github_com_acme_router"]  # one id rule with the manifests
        assert [n["properties"]["dependencyName"] for n in result["data"]["nodes"]] == ["github.com/acme/router"]
        assert {n["properties"]["ecosystem"] for n in result["data"]["nodes"]} == {"go"}

    def test_a_declared_module_with_a_hyphen_holds_its_subpackages(self):
        """Known packages come normalized ("-" as "_"), so the import is compared the same way: one dependency, not one per
        subpackage."""
        result = self._go('package main\n\nimport "github.com/acme/my-router/middleware"\n\nfunc main() {}\n', external={"github.com/acme/my_router"})

        assert [n["properties"]["dependencyName"] for n in result["data"]["nodes"]] == ["github.com/acme/my_router"]

    def test_an_undeclared_module_is_named_by_the_whole_path_after_its_host(self):
        result = self._go('package main\n\nimport "example.org/tools/lint"\n\nfunc main() {}\n')

        assert [n["properties"]["dependencyName"] for n in result["data"]["nodes"]] == ["example.org/tools/lint"]


class TestCsharpImports:
    """A using of a namespace the repository declares reaches the files it names; it is no external package."""

    @staticmethod
    def _source(path: str, content: str) -> dict:
        return {"path": path, "file_type": "source", "subtype": "csharp", "content": content}

    @staticmethod
    def _edges(*files: dict) -> dict:
        return extract_edges_batch(files=list(files), repo_name="r", repo_path="/repo", edge_types={EdgeType.IMPORTS, EdgeType.USES})

    @staticmethod
    def _imported(result: dict) -> set[tuple[str, str]]:
        return {(edge["from_node_id"].rsplit("::", 1)[-1], edge["to_node_id"].rsplit("::", 1)[-1]) for edge in result["data"]["edges"] if edge["relationship_type"] == "IMPORTS"}

    def test_a_using_reaches_the_files_of_the_namespace_it_names(self):
        result = self._edges(
            self._source("web/Page.cs", "using Acme.Core;\nnamespace Acme.Web;\nclass Page { Order o; }\n"),
            self._source("core/Order.cs", "namespace Acme.Core;\nclass Order { }\n"),
            self._source("core/Unused.cs", "namespace Acme.Core { class Unused { } }\n"),
        )

        assert self._imported(result) == {("web_Page.cs", "core_Order.cs")}
        assert result["stats"]["imports"]["internal"] == 1
        assert result["stats"]["imports"]["external"] == 0

    def test_a_namespace_named_only_in_the_using_line_reaches_no_file_of_that_name(self):
        """``using Acme.Core;`` names Core, but the file uses no type Core: Core.cs is not reached."""
        result = self._edges(
            self._source("web/Page.cs", "using Acme.Core;\nnamespace Acme.Web;\nclass Page { Order o; }\n"),
            self._source("core/Order.cs", "namespace Acme.Core;\nclass Order { }\n"),
            self._source("core/Core.cs", "namespace Acme.Core;\nclass Core { }\n"),
        )

        assert self._imported(result) == {("web_Page.cs", "core_Order.cs")}

    def test_an_alias_using_of_a_type_reaches_the_file_of_that_type(self):
        result = self._edges(
            self._source("web/Page.cs", "using Item = Acme.Core.Order;\nnamespace Acme.Web;\nclass Page { Item o; }\n"),
            self._source("core/Order.cs", "namespace Acme.Core;\nclass Order { }\n"),
        )

        assert self._imported(result) == {("web_Page.cs", "core_Order.cs")}
        assert result["stats"]["imports"]["external"] == 0

    def test_an_own_namespace_without_a_named_file_is_no_external_package(self):
        result = self._edges(
            self._source("web/Page.cs", "using Acme;\nusing Acme.Core;\nnamespace Acme.Web;\nclass Page { }\n"),
            self._source("core/Order.cs", "namespace Acme.Core;\nclass Order { }\n"),
        )

        assert self._imported(result) == set()
        assert not [node for node in result["data"]["nodes"] if node["properties"].get("dependencyName") == "Acme"]

    def test_another_namespace_stays_an_external_package(self):
        result = self._edges(
            self._source("web/Page.cs", "using Vendor.Tools;\nnamespace Acme.Web;\nclass Page { }\n"),
            self._source("core/Vendor.cs", "namespace Acme.Core;\nclass Vendor { }\n"),
        )

        assert self._imported(result) == set()
        assert [node["properties"]["dependencyName"] for node in result["data"]["nodes"]] == ["Vendor"]

    def test_a_using_static_reaches_the_file_of_its_type(self):
        result = self._edges(
            self._source("web/Page.cs", "using static Acme.Core.Limits;\nnamespace Acme.Web;\nclass Page { int m = Max; }\n"),
            self._source("core/Limits.cs", "namespace Acme.Core;\nstatic class Limits { public const int Max = 1; }\n"),
        )

        assert result["stats"]["imports"]["internal"] == 1
        assert result["stats"]["imports"]["external"] == 0


class TestCsharpDirectivesOnOneLine:
    """A using or namespace directive ends at its semicolon or brace: a declaration on the same line still names types."""

    _source = staticmethod(TestCsharpImports._source)
    _imported = staticmethod(TestCsharpImports._imported)
    _edges = staticmethod(TestCsharpImports._edges)

    def _order(self, page: str) -> set[tuple[str, str]]:
        return self._imported(
            self._edges(
                self._source("web/Page.cs", page),
                self._source("core/Order.cs", "namespace Acme.Core;\nclass Order { }\n"),
                self._source("core/Unused.cs", "namespace Acme.Core;\nclass Unused { }\n"),
            )
        )

    def test_a_class_after_the_using_on_its_line(self):
        assert self._order("using Acme.Core; public class Page { Order o; }\n") == {("web_Page.cs", "core_Order.cs")}

    def test_a_class_after_a_file_scoped_namespace_on_its_line(self):
        assert self._order("using Acme.Core;\nnamespace Acme.Web; class Page : Order { }\n") == {("web_Page.cs", "core_Order.cs")}

    def test_a_block_namespace_on_one_line(self):
        assert self._order("using Acme.Core;\nnamespace Acme.Web { class Page : Order { } }\n") == {("web_Page.cs", "core_Order.cs")}

    def test_a_name_only_in_the_directive_still_reaches_nothing(self):
        """The namespace's last part (Core) names a file and a type there: the directive alone still reaches neither,
        while a page that uses the type reaches its file."""
        files = lambda page: (  # noqa: E731 - a one-line helper
            self._source("web/Page.cs", page),
            self._source("core/Order.cs", "namespace Acme.Core;\nclass Order { }\n"),
            self._source("core/Core.cs", "namespace Acme.Core;\nclass Core { }\n"),
        )

        assert self._imported(self._edges(*files("using Acme.Core; namespace Acme.Web { class Page { } }\n"))) == set()
        assert self._imported(self._edges(*files("using Acme.Core; namespace Acme.Web { class Page { Core c; } }\n"))) == {("web_Page.cs", "core_Core.cs")}


class TestCsharpAliasTargets:
    """An alias of a built-in or composite type imports nothing; an alias of a type path still reaches its file; a using
    statement or declaration in a method is no directive."""

    _source = staticmethod(TestCsharpImports._source)
    _imported = staticmethod(TestCsharpImports._imported)
    _edges = staticmethod(TestCsharpImports._edges)

    def _run(self, page: str) -> dict:
        order = self._source("core/Order.cs", "namespace Acme.Core;\nclass Order { }\n")
        return self._edges(self._source("web/Page.cs", page), order)

    def test_built_in_and_composite_aliases_are_no_packages(self):
        result = self._run("using Number = int;\nusing IntArr = int[];\nusing Pair = (int, string);\nusing Name = string;\nclass Page { }\n")

        assert result["stats"]["imports"]["external"] == 0
        assert self._imported(result) == set()

    def test_an_alias_with_the_global_prefix_reaches_the_file_of_its_type(self):
        result = self._run("using Item = global::Acme.Core.Order;\nclass Page { Item i; }\n")

        assert self._imported(result) == {("web_Page.cs", "core_Order.cs")}

    def test_an_alias_to_a_namespace_starting_with_a_non_ascii_letter_reaches_its_file(self):
        """C# names may start with any letter: Élément is a namespace segment, no composite type."""
        element = self._source("élément/Order.cs", "namespace Élément.Core;\nclass Order { }\n")
        result = self._edges(self._source("web/Page.cs", "using Item = Élément.Core.Order;\nclass Page { Item i; }\n"), element)

        assert result["stats"]["imports"]["internal"] == 1 and result["stats"]["imports"]["external"] == 0
        assert self._imported(result) == {("web_Page.cs", "élément_Order.cs")}

    def test_a_using_declaration_in_a_method_still_names_its_types(self):
        page = "using Acme.Core;\nclass Page {\n    void Run() {\n        using var order = new Order();\n    }\n}\n"

        assert self._imported(self._run(page)) == {("web_Page.cs", "core_Order.cs")}

    def test_a_using_statement_in_a_method_still_names_its_types(self):
        page = "using Acme.Core;\nclass Page {\n    void Run() {\n        using (var order = new Order()) { }\n    }\n}\n"

        assert self._imported(self._run(page)) == {("web_Page.cs", "core_Order.cs")}

    def test_a_namespace_using_with_the_global_prefix_reaches_the_files_it_names(self):
        page = "using global::Acme.Core;\nclass Page { Order o; }\n"

        assert self._imported(self._run(page)) == {("web_Page.cs", "core_Order.cs")}

    def test_a_global_using_directive_still_hides_its_own_names(self):
        page = "global using Acme.Core;\nclass Page { }\n"

        assert self._imported(self._run(page)) == set()

    def test_a_using_alias_of_a_namespace_keeps_its_names_out(self):
        page = "using Core = Acme.Core;\nclass Page { Core.Order o; }\n"

        assert self._imported(self._run(page)) == {("web_Page.cs", "core_Order.cs")}

    def test_a_using_declaration_with_a_type_name_stays_code(self):
        page = "using Acme.Core;\nclass Page {\n    void Run() {\n        using Order order = new Order();\n    }\n}\n"

        assert self._imported(self._run(page)) == {("web_Page.cs", "core_Order.cs")}

    def test_a_using_static_directive_with_an_alias_like_spacing_is_still_a_directive(self):
        page = "using static   Acme.Core.Order ;\nclass Page { }\n"

        assert self._imported(self._run(page)) == {("web_Page.cs", "core_Order.cs")}


def test_script_aliases_are_read_from_tsconfig_paths_and_bundler_aliases():
    """A tsconfig or jsconfig ``paths`` entry (comments and trailing commas allowed) and a vite or webpack alias (an
    object key or a find/replacement pair) map an import prefix to a folder; each applies below its config's folder."""
    from deriva.modules.extraction.edges import script_aliases

    configs = {
        "app/tsconfig.json": '{"compilerOptions": {"baseUrl": ".", "paths": {"@/*": ["src/*"], "#lib/*": ["lib/*"],},}, /* the source root */}',
        "web/vite.config.ts": "export default { resolve: { alias: { '@': path.resolve(__dirname, './src') } } }",
        "x/vite.config.js": "alias: [{ find: '~', replacement: fileURLToPath(new URL('./lib', import.meta.url)) }]",
    }

    assert script_aliases(configs) == (("app", "#lib/", "app/lib/"), ("app", "@/", "app/src/"), ("web", "@/", "web/src/"), ("x", "~/", "x/lib/"))


def test_an_exact_paths_entry_and_a_target_at_the_root_are_aliases():
    """A ``paths`` key without a wildcard maps that one specifier to its target (no trailing slash: it is no prefix),
    and a target at the repository root is the empty prefix, not "/"."""
    from deriva.modules.extraction.edges import script_aliases

    configs = {
        "tsconfig.json": '{"compilerOptions": {"paths": {"@/*": ["*"], "jquery": ["vendor/jquery/dist/jquery"]}}}',
        "vite.config.ts": "alias: { '~': path.resolve(__dirname, '.') }",
    }

    assert script_aliases(configs) == (("", "@/", ""), ("", "jquery", "vendor/jquery/dist/jquery"), ("", "~/", ""))
