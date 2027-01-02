"""
Base classes for element derivation modules.

Provides the common generate() flow that all element modules share,
eliminating ~80% code duplication across 13 element modules.

Usage:
    # For pattern-based filtering (most modules):
    class BusinessObjectDerivation(PatternBasedDerivation):
        ELEMENT_TYPE = "BusinessObject"
        OUTBOUND_RULES = [...]
        INBOUND_RULES = [...]

        def filter_candidates(self, candidates, enrichments, max_candidates,
                              include_patterns=None, exclude_patterns=None, **kwargs):
            # Module-specific filtering logic
            ...

    # For graph-based filtering (e.g., ApplicationComponent):
    class ApplicationComponentDerivation(ElementDerivationBase):
        ELEMENT_TYPE = "ApplicationComponent"
        OUTBOUND_RULES = [...]
        INBOUND_RULES = [...]

        def filter_candidates(self, candidates, enrichments, max_candidates, **kwargs):
            # Uses community roots, PageRank, etc.
            ...
"""

from __future__ import annotations

import json
import logging
import re
from abc import ABC, abstractmethod
from collections import Counter, defaultdict
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

from deriva.adapters.archimate.models import Element, Relationship  # noqa: TID251 - known layer exception (see docs/architecture.md)
from deriva.common import current_timestamp
from deriva.modules.derivation.base import (
    DERIVATION_SCHEMA,
    NAMING_SCHEMA,
    ROLE_SCHEMA,
    Candidate,
    CandidateDecision,
    ElementPrompt,
    GenerationResult,
    GraphFilter,
    NamingConfig,
    NestedFilter,
    PerCandidateConfig,
    RelationshipLLMConfig,
    RelationshipRule,
    RoleConfig,
    UnitFilter,
    batch_candidates,
    build_choice_prompt,
    build_derivation_prompt,
    build_element,
    build_naming_prompt,
    build_role_prompt,
    build_single_candidate_prompt,
    candidate_identifier,
    choice_schema,
    choose_name,
    compute_candidate_strength,
    derive_batch_relationships,
    element_identifier,
    enrich_candidate,
    extract_response_content,
    get_enrichments_from_graph,
    guard_name,
    name_from_source,
    naming_source,
    parse_derivation_response,
    parse_role_answer,
    query_candidates,
    registered_services,
    source_casing,
    source_words,
    structural_role,
    structure_element_name,
)
from deriva.modules.derivation.refine.base import differ_in_a_code, normalize_name, similarity_ratio

if TYPE_CHECKING:
    from deriva.adapters.archimate import ArchimateManager  # noqa: TID251 - known layer exception (see docs/architecture.md)
    from deriva.adapters.graph import GraphManager  # noqa: TID251 - known layer exception (see docs/architecture.md)


def _display_key(name: str) -> str:
    """Element names within a type compare case- and space-insensitively."""
    return " ".join(name.lower().split())


def distinct_candidate_names(candidates: list[Candidate]) -> dict[str, str]:
    """Candidate id -> the name its duplicate checks use.

    Files with one name in several directories are different files (a routes file per service): each
    gets the first directory that tells it apart in front of its name. Other candidates, and files
    without a path, keep their name (a type name found in two places may be one concept).
    """
    names = {c.node_id: c.name for c in candidates}
    groups: dict[str, list[tuple[Candidate, tuple[str, ...]]]] = {}
    for c in candidates:
        path = str(c.properties.get("filePath") or c.properties.get("path") or "").replace(chr(92), "/")
        if c.node_id.startswith("file::") and c.name and "/" in path:
            groups.setdefault(c.name.lower(), []).append((c, tuple(path.split("/")[:-1])))
    for group in groups.values():
        if len({parts for _, parts in group}) < 2:
            continue
        shared = 0
        while all(len(parts) > shared for _, parts in group) and len({parts[shared] for _, parts in group}) == 1:
            shared += 1
        for c, parts in group:
            if len(parts) > shared:
                names[c.node_id] = f"{parts[shared]} {c.name}"
    return names


def _each_word_once(text: str) -> str:
    """The words of ``text`` in order, each once (compared case-insensitively)."""
    seen: set[str] = set()
    words: list[str] = []
    for word in text.split():
        if word.casefold() not in seen:
            seen.add(word.casefold())
            words.append(word)
    return " ".join(words)


def _compact(words: list[str]) -> str:
    return "".join(w.casefold() for w in words)


def _merge_channel(container: str, channel: str) -> str:
    """A unit interface's name: the component's name and the channel words, merged on their longest overlap.

    The longest leading run of channel words that, compared without spaces and case, equals a trailing run
    of the component's words is not repeated ("Shop Batch" + "Batch Jobs" -> "Shop Batch Jobs";
    "WebUI" meets "Web UI"). When no channel word is left, "Interface" goes at the end, so the name never
    equals the component's.
    """
    words, channel_words = container.split(), channel.split()
    for i in range(len(channel_words), 0, -1):
        prefix = _compact(channel_words[:i])
        if any(_compact(words[-j:]) == prefix for j in range(1, len(words) + 1)):
            rest = channel_words[i:]
            return " ".join([*words, *rest]) if rest else f"{container} Interface"
    return " ".join([*words, *channel_words])


def _relative_path(path: str, repo_name: str) -> str:
    """A node path relative to the repository, with forward slashes."""
    path = path.replace("\\", "/").strip("/")
    return path[len(repo_name) + 1 :] if repo_name and path.startswith(repo_name + "/") else path


def _get_element_props(
    batch_elements: list[dict[str, Any]],
    existing_elements: list[dict[str, Any]],
    identifier: str,
) -> dict[str, Any]:
    """Get properties for an element by identifier.

    Used to propagate graph properties to relationships for stability analysis.
    """
    for elem in batch_elements + existing_elements:
        if elem.get("identifier") == identifier:
            return elem.get("properties", {})
    return {}


class ElementDerivationBase(ABC):
    """
    Abstract base class for element derivation modules.

    Provides the common generate() flow shared by all element types.
    Subclasses must define:
    - ELEMENT_TYPE: The ArchiMate element type name
    - OUTBOUND_RULES: Relationships FROM this element type
    - INBOUND_RULES: Relationships TO this element type
    - filter_candidates(): Module-specific candidate filtering

    The generate() method handles:
    - Enrichment retrieval from graph
    - Candidate querying
    - Batching
    - LLM calls for element derivation
    - Element creation in ArchimateManager
    - Relationship derivation
    """

    # Subclasses MUST override these
    ELEMENT_TYPE: str
    OUTBOUND_RULES: list[RelationshipRule]
    INBOUND_RULES: list[RelationshipRule]

    # Confidence gate: elements below this threshold are not created

    def __init__(self) -> None:
        """Initialize the derivation class."""
        self.logger = logging.getLogger(self.__class__.__module__)

    @abstractmethod
    def filter_candidates(
        self,
        candidates: list[Candidate],
        enrichments: dict[str, dict[str, Any]],
        max_candidates: int,
        **kwargs: Any,
    ) -> list[Candidate]:
        """
        Filter candidates for this element type.

        Each module implements its own filtering strategy based on:
        - Pattern matching (include/exclude patterns from config)
        - Graph structure (community roots, PageRank)
        - Domain-specific heuristics

        Args:
            candidates: Raw candidates from graph query
            enrichments: Graph enrichment data (pagerank, community, kcore, etc.)
            max_candidates: Maximum candidates to return
            **kwargs: Additional module-specific parameters
                     (e.g., include_patterns, exclude_patterns for pattern-based modules)

        Returns:
            Filtered list of candidates, limited to max_candidates
        """
        ...

    def get_filter_kwargs(self, patterns: dict[str, set[str]]) -> dict[str, Any]:
        """
        Get additional kwargs for filter_candidates().

        Pattern-based modules override this to pass their patterns on.
        Graph-based modules can use the default (empty dict).

        Args:
            patterns: The step's include/exclude patterns (loaded by the service)

        Returns:
            Dict of kwargs to pass to filter_candidates()
        """
        return {}

    def _filter_existing_duplicates(
        self,
        candidates: list[Candidate],
        archimate_manager: ArchimateManager,
        threshold: float = 0.85,
    ) -> list[Candidate]:
        """
        Filter out candidates that already exist as elements.

        This pre-generation duplicate check saves LLM tokens by excluding
        candidates that match existing elements (exact or fuzzy).

        Args:
            candidates: Candidates to filter
            archimate_manager: For querying existing elements
            threshold: Fuzzy match threshold (default: 0.85)

        Returns:
            Filtered candidates with existing matches removed
        """
        try:
            existing = archimate_manager.get_elements(element_type=self.ELEMENT_TYPE, enabled_only=True)
        except Exception:
            # If we can't get existing elements, skip duplicate check
            return candidates

        if not existing:
            return candidates

        # Build normalized name lookup for existing elements
        existing_names: dict[str, str] = {}
        for elem in existing:
            norm = normalize_name(elem.name)
            existing_names[norm] = elem.identifier

        filtered = []
        for c in candidates:
            if not c.name:
                continue

            norm_name = normalize_name(c.name)

            # Check exact match
            if norm_name in existing_names:
                self.logger.debug(
                    "Skipping candidate %s (exact match with %s)",
                    c.name,
                    existing_names[norm_name],
                )
                continue

            # Check fuzzy match
            is_fuzzy_match = False
            for existing_norm in existing_names:
                if similarity_ratio(norm_name, existing_norm) >= threshold:
                    self.logger.debug(
                        "Skipping candidate %s (fuzzy match with existing)",
                        c.name,
                    )
                    is_fuzzy_match = True
                    break

            if not is_fuzzy_match:
                filtered.append(c)

        if len(candidates) != len(filtered):
            self.logger.info(
                "Pre-generation duplicate check: %d -> %d candidates for %s",
                len(candidates),
                len(filtered),
                self.ELEMENT_TYPE,
            )

        return filtered

    def _consolidate_near_duplicates(
        self,
        candidates: list[Candidate],
        threshold: float = 0.85,
        priority: tuple[str, ...] = (),
    ) -> list[Candidate]:
        """Merge near-duplicate candidates before sending to LLM.

        Groups candidates with similar normalized names and keeps only the
        highest-PageRank representative from each group. This prevents the
        LLM from seeing "rollback", "execute_rollback", and "perform_rollback"
        as three separate candidates.

        Uses the same normalize_name() and similarity_ratio() as the existing
        duplicate_elements refine step (270+ synonym mappings built in).

        Args:
            candidates: Filtered candidates (post graph filtering)
            threshold: Similarity threshold for grouping (default 0.85)
            priority: Graph labels whose candidates are kept first (``roles.name_priority``), then by PageRank

        Returns:
            Consolidated candidates with near-duplicates merged
        """
        if len(candidates) <= 1:
            return candidates

        # Normalize all names upfront (same-named files in different directories are told apart first)
        distinct = distinct_candidate_names(candidates)
        qualified = {c.node_id for c in candidates if distinct[c.node_id] != c.name}
        norms = [(c, normalize_name(distinct[c.node_id])) for c in candidates]

        # Union-Find grouping
        parent: dict[int, int] = {i: i for i in range(len(norms))}

        def find(x: int) -> int:
            while parent[x] != x:
                parent[x] = parent[parent[x]]
                x = parent[x]
            return x

        def union(a: int, b: int) -> None:
            ra, rb = find(a), find(b)
            if ra != rb:
                parent[ra] = rb

        for i in range(len(norms)):
            for j in range(i + 1, len(norms)):
                # Files told apart by their directory differ by definition, however alike the rest of the name is
                if norms[i][0].node_id in qualified and norms[j][0].node_id in qualified and norms[i][1] != norms[j][1]:
                    continue
                if norms[i][1] != norms[j][1] and differ_in_a_code(distinct[norms[i][0].node_id], distinct[norms[j][0].node_id]):
                    continue
                if similarity_ratio(norms[i][1], norms[j][1]) >= threshold:
                    union(i, j)

        # Group by root
        groups: dict[int, list[Candidate]] = {}
        for i, (c, _) in enumerate(norms):
            root = find(i)
            groups.setdefault(root, []).append(c)

        # From each group, keep the earliest priority label, then the highest pagerank (tiebreaker: alphabetical node_id)
        def rank(c: Candidate) -> int:
            return next((i for i, label in enumerate(priority) if label in c.labels), len(priority))

        result = []
        for group in groups.values():
            survivor = max(
                group,
                key=lambda c: (-rank(c), c.pagerank or 0, c.node_id),
            )
            result.append(survivor)
            if len(group) > 1:
                merged_names = [c.name for c in group if c is not survivor]
                self.logger.debug(
                    "Consolidated near-duplicates for %s: kept '%s', merged %s",
                    self.ELEMENT_TYPE,
                    survivor.name,
                    merged_names,
                )

        if len(result) < len(candidates):
            self.logger.info(
                "Near-duplicate consolidation: %d -> %d candidates for %s",
                len(candidates),
                len(result),
                self.ELEMENT_TYPE,
            )

        return result

    def generate(
        self,
        graph_manager: GraphManager,
        archimate_manager: ArchimateManager,
        llm_query_fn: Callable[..., Any],
        query: str,
        instruction: str,
        example: str,
        max_candidates: int,
        batch_size: int,
        existing_elements: list[dict[str, Any]],
        temperature: float | None = None,
        max_tokens: int | None = None,
        defer_relationships: bool = False,
        enrichments: dict[str, dict[str, Any]] | None = None,
        relationship_config: RelationshipLLMConfig | None = None,
        per_candidate: PerCandidateConfig | None = None,
        naming: NamingConfig | None = None,
        name_match_skip: set[tuple[str, str]] | None = None,
        patterns: dict[str, set[str]] | None = None,
        roles: RoleConfig | None = None,
        skip_when_directory_is: frozenset[str] | None = None,
        prompt: ElementPrompt | None = None,
        graph_filter: GraphFilter | None = None,
        skip_subtypes: bool = False,
        skip_nested: NestedFilter | None = None,
        deployable_units: UnitFilter | None = None,
        on_candidates: Callable[[list[str]], None] | None = None,
        source_text: Callable[[str], str | None] | None = None,
    ) -> GenerationResult:
        """
        Generate elements of this type.

        This is the common flow shared by all element modules:
        1. Get filter kwargs (patterns for pattern-based modules)
        2. Get enrichments from graph
        3. Query candidates
        4. Filter candidates (module-specific)
        5. Batch candidates
        6. For each batch: LLM call -> parse -> create elements -> derive relationships

        Args:
            graph_manager: GraphManager for querying graph nodes
            archimate_manager: ArchimateManager for creating elements
            llm_query_fn: Function to call LLM
            query: Cypher query to find candidates
            instruction: LLM instruction for derivation
            example: Example output for LLM
            max_candidates: Maximum candidates to process
            batch_size: Candidates per LLM batch
            existing_elements: Already-created elements for relationship derivation
            temperature: Optional LLM temperature override
            max_tokens: Optional LLM max_tokens override
            defer_relationships: If True, skip relationship derivation
            enrichments: The run's graph enrichment values by node id (read from the graph when None)
            relationship_config: Relationship config row settings for the LLM
                relationship pass (None skips that pass)
            per_candidate: Per-candidate naming mode from the element config
                (None uses batch mode)
            naming: Isolated naming step from the element config (None keeps the
                structure name)
            name_match_skip: (source type, target type) pairs the per-batch name matching
                never links (the relationship row's ``params.name_match_skip``)
            patterns: The step's include/exclude patterns from config (None: none)
            roles: Candidates classified into roles from the element config (None: every
                candidate takes the keep and naming path)
            skip_when_directory_is: Element types whose sources take a directory's candidates
                out: one structural source, one element (None: nothing left out this way)
            prompt: The texts of the batch element prompt from the element config (required
                when candidates are derived in batches)
            graph_filter: The step's k-core threshold from the element config (None: no
                k-core threshold)
            skip_subtypes: One element per contract: a candidate type that inherits from
                another candidate type of the repository is left out before any ranking or cut
            skip_nested: One module, one element: a selected directory holding nearly all of its
                nearest selected ancestor's files of a type is left out after the cut (None: none)
            deployable_units: Components at the deployable-unit level: with enough outermost
                units among the directory candidates, only those units stay, before the ranking
                and cut (None: the candidates stay)
            on_candidates: Called once with the node ids of the candidates the step decides
                about, after the structural filters and before any LLM call (the studio pulses them)
            source_text: Reads a file's text by its graph path (None when it cannot be read), for
                ``roles.registrations``; None reads no file

        Returns:
            GenerationResult with success status, counts, and any errors
        """
        result = GenerationResult(success=True)

        # Get filter kwargs (patterns for pattern-based modules, the step's graph threshold)
        filter_kwargs = self.get_filter_kwargs(patterns or {})
        if graph_filter is not None:
            filter_kwargs["graph_filter"] = graph_filter

        # Enrichments (the run's values when given) and candidates
        if enrichments is None:
            enrichments = get_enrichments_from_graph(graph_manager)

        try:
            candidates = query_candidates(graph_manager, query, enrichments)
        except Exception as e:
            return GenerationResult(
                success=False,
                errors=[f"Query failed for {self.ELEMENT_TYPE}: {e}"],
            )

        # A unit's source file that calls a registration is a candidate by structure (roles.registrations)
        registered = self._registered_files(roles, graph_manager, source_text) if roles is not None and roles.registrations and source_text is not None else {}

        if not candidates and not registered:
            self.logger.info("No candidates found for %s", self.ELEMENT_TYPE)
            return result

        # Track all queried candidates for threshold analysis
        result.candidates_queried = len(candidates)

        self.logger.info("Found %d candidates for %s", len(candidates), self.ELEMENT_TYPE)

        # One element per contract: a type that inherits from another candidate type of the
        # repository is represented by it and leaves the list before any ranking or cut
        if skip_subtypes:
            subtypes = self._subtypes_of_candidates(candidates, graph_manager)
            for c in candidates:
                if c.node_id in subtypes:
                    result.candidate_decisions.append(
                        CandidateDecision(
                            node_id=c.node_id,
                            name=c.name,
                            element_type=self.ELEMENT_TYPE,
                            pagerank=c.pagerank,
                            kcore_level=c.kcore_level,
                            in_degree=c.in_degree,
                            out_degree=c.out_degree,
                            confidence=c.properties.get("confidence"),
                            stage="duplicate_removed",
                            became_element=False,
                        )
                    )
            candidates = [c for c in candidates if c.node_id not in subtypes]

        # One structural source, one element: a candidate whose directory already is an element's
        # source is left out before the ranking and cut, so it takes no place (recorded as filtered out)
        eligible = candidates
        if skip_when_directory_is:
            represented = self._represented_by_elements(candidates, skip_when_directory_is, graph_manager, archimate_manager)
            eligible = [c for c in candidates if c.node_id not in represented]

        # Components at the deployable-unit level: with enough outermost units, the units are the candidates
        not_units: set[str] = set()
        if deployable_units is not None:
            units = self._outermost_units(eligible, deployable_units, graph_manager)
            if len(units) >= deployable_units.min_units:
                not_units = {c.node_id for c in eligible if c.node_id not in units}
                eligible = [c for c in eligible if c.node_id in units]

        # A candidate whose annotation shows what it is (per_candidate.decorators) is not judged by its
        # name: it passes the name filters and the cut
        marked: list[Candidate] = []
        if per_candidate is not None and per_candidate.decorators:
            marked_pattern = re.compile(per_candidate.decorators)
            marked = [c for c in eligible if any(marked_pattern.fullmatch(str(d)) for d in c.properties.get("decorators") or [])]
            marked_ids = {c.node_id for c in marked}
            eligible = [c for c in eligible if c.node_id not in marked_ids]
        # So is a candidate whose structure shows its role (roles.structural)
        if roles is not None and roles.structural:
            shown = [c for c in eligible if structural_role(c, roles.structural) is not None]
            shown_ids = {c.node_id for c in shown}
            marked += shown
            eligible = [c for c in eligible if c.node_id not in shown_ids]

        # Filter candidates (module-specific)
        filtered = marked + (self.filter_candidates(eligible, enrichments, max_candidates, **filter_kwargs) if eligible else [])
        filtered_ids = {c.node_id for c in filtered}

        # Candidates the filter's rules kept but the cap left out are told apart from filtered ones.
        # Only when the list reached the cap; the uncapped pass is structural (no LLM call) and changes nothing
        over_cap: set[str] = set()
        if eligible and len(filtered) - len(marked) >= max_candidates:
            uncapped = self.filter_candidates(eligible, enrichments, len(eligible), **filter_kwargs)
            over_cap = {c.node_id for c in uncapped if c.node_id not in filtered_ids}

        if not filtered and not registered:
            self.logger.info("No candidates passed filtering for %s", self.ELEMENT_TYPE)
            # Track rejected candidates
            for c in candidates:
                result.candidate_decisions.append(
                    CandidateDecision(
                        node_id=c.node_id,
                        name=c.name,
                        element_type=self.ELEMENT_TYPE,
                        pagerank=c.pagerank,
                        kcore_level=c.kcore_level,
                        in_degree=c.in_degree,
                        out_degree=c.out_degree,
                        confidence=c.properties.get("confidence"),
                        stage="not_a_unit" if c.node_id in not_units else "over_cap" if c.node_id in over_cap else "filtered_out",
                        became_element=False,
                    )
                )
            return result

        result.candidates_filtered = len(filtered)

        self.logger.info("Filtered to %d candidates for LLM (%s)", len(filtered), self.ELEMENT_TYPE)

        # Track candidates filtered out at this stage
        for c in candidates:
            if c.node_id not in filtered_ids:
                result.candidate_decisions.append(
                    CandidateDecision(
                        node_id=c.node_id,
                        name=c.name,
                        element_type=self.ELEMENT_TYPE,
                        pagerank=c.pagerank,
                        kcore_level=c.kcore_level,
                        in_degree=c.in_degree,
                        out_degree=c.out_degree,
                        confidence=c.properties.get("confidence"),
                        stage="not_a_unit" if c.node_id in not_units else "over_cap" if c.node_id in over_cap else "filtered_out",
                        became_element=False,
                    )
                )

        # One module, one element: a directory holding nearly all of its nearest selected
        # ancestor's files is represented by it; after the cut, so no place moves to the next candidate
        if skip_nested is not None:
            nested = self._nested_in_ancestors(filtered, skip_nested, graph_manager)
            for c in filtered:
                if c.node_id in nested:
                    result.candidate_decisions.append(
                        CandidateDecision(
                            node_id=c.node_id,
                            name=c.name,
                            element_type=self.ELEMENT_TYPE,
                            pagerank=c.pagerank,
                            kcore_level=c.kcore_level,
                            in_degree=c.in_degree,
                            out_degree=c.out_degree,
                            confidence=c.properties.get("confidence"),
                            stage="nested_removed",
                            became_element=False,
                        )
                    )
            filtered = [c for c in filtered if c.node_id not in nested]

        # Pre-generation duplicate check - filter out candidates matching existing elements
        pre_dedup_ids = {c.node_id for c in filtered}
        filtered = self._filter_existing_duplicates(filtered, archimate_manager)
        post_dedup_ids = {c.node_id for c in filtered}

        # Track candidates removed by deduplication
        for c in candidates:
            if c.node_id in pre_dedup_ids and c.node_id not in post_dedup_ids:
                result.candidate_decisions.append(
                    CandidateDecision(
                        node_id=c.node_id,
                        name=c.name,
                        element_type=self.ELEMENT_TYPE,
                        pagerank=c.pagerank,
                        kcore_level=c.kcore_level,
                        in_degree=c.in_degree,
                        out_degree=c.out_degree,
                        confidence=c.properties.get("confidence"),
                        stage="duplicate_removed",
                        became_element=False,
                    )
                )

        if not filtered and not registered:
            self.logger.info("All candidates matched existing elements for %s", self.ELEMENT_TYPE)
            return result

        # Consolidate near-duplicate candidate names before LLM
        consolidated = self._consolidate_near_duplicates(filtered, priority=roles.name_priority if roles is not None else ())
        kept_ids = {c.node_id for c in consolidated}
        for c in filtered:
            if c.node_id not in kept_ids:
                result.candidate_decisions.append(
                    CandidateDecision(
                        node_id=c.node_id,
                        name=c.name,
                        element_type=self.ELEMENT_TYPE,
                        pagerank=c.pagerank,
                        kcore_level=c.kcore_level,
                        in_degree=c.in_degree,
                        out_degree=c.out_degree,
                        confidence=c.properties.get("confidence"),
                        stage="duplicate_removed",
                        became_element=False,
                    )
                )
        filtered = consolidated

        # Names are unique within the type, decided by structure before any LLM call: a
        # candidate whose structure name repeats an earlier candidate's is left out, and an
        # LLM name never takes another candidate's structure name (see _apply_naming)
        repo_name = self._active_repo_name(graph_manager)
        structure_names: dict[str, str] = {}  # candidate id -> key of its structure name
        distinct = distinct_candidate_names(filtered)
        # Candidates with an earlier label of roles.name_priority claim first (a stable sort: the ranking within a label)
        priority = list(roles.name_priority) if roles is not None else []
        claim_order = sorted(filtered, key=lambda c: next((i for i, label in enumerate(priority) if label in c.labels), len(priority))) if priority else filtered
        for c in claim_order:
            key = _display_key(structure_element_name(c.node_id, distinct[c.node_id], repo_name))
            if key in structure_names.values():
                result.candidate_decisions.append(
                    CandidateDecision(
                        node_id=c.node_id,
                        name=c.name,
                        element_type=self.ELEMENT_TYPE,
                        pagerank=c.pagerank,
                        kcore_level=c.kcore_level,
                        in_degree=c.in_degree,
                        out_degree=c.out_degree,
                        confidence=c.properties.get("confidence"),
                        stage="duplicate_removed",
                        became_element=False,
                    )
                )
                continue
            structure_names[c.node_id] = key
        filtered = [c for c in filtered if c.node_id in structure_names]

        # Track candidates sent to LLM
        result.candidates_to_llm = len(filtered)
        if on_candidates is not None:
            # Registered files are candidates too, decided by structure (roles.registrations)
            shown = {c.node_id for c in filtered}
            on_candidates([c.node_id for c in filtered] + [node for node in sorted(registered) if node not in shown])

        llm_kwargs: dict[str, Any] = {}
        if temperature is not None:
            llm_kwargs["temperature"] = temperature
        if max_tokens is not None:
            llm_kwargs["max_tokens"] = max_tokens

        # Names given so far in this step: role elements first, then kept candidates
        taken: list[str] = []

        # Candidates the step classifies into roles leave the keep and naming path
        if roles is not None:
            # By label (classified, or given by structure) or by a structural role alone
            role_ids = {c.node_id for c in filtered if roles.labels.intersection(c.labels) or structural_role(c, roles.structural) is not None}
            role_candidates = [c for c in filtered if c.node_id in role_ids]
            filtered = [c for c in filtered if c.node_id not in role_ids]
            # A registered file is named after its services (the query may have found it too: it is not asked)
            if registered:
                filtered = [c for c in filtered if c.node_id not in registered]
                # Structure decides a registered file: no filter stage's decision for it stands (it is decided once, below)
                result.candidate_decisions = [d for d in result.candidate_decisions if d.node_id not in registered]
                synthesized = [
                    Candidate(node_id=node, name=", ".join(services), labels=["Graph", "File"], properties={"filePath": path, "registeredServices": services})
                    for node, (path, services) in sorted(registered.items())
                ]
                for c in synthesized:
                    enrich_candidate(c, enrichments)
                role_candidates = [c for c in role_candidates if c.node_id not in registered] + synthesized
            if role_candidates:
                self._process_roles(
                    role_candidates, roles, llm_query_fn, llm_kwargs, graph_manager, archimate_manager, repo_name, batch_size, result, taken, naming, structure_names
                )

        # Candidates whose annotation shows what they are are named, not judged; the others take the batch path
        if per_candidate is not None and per_candidate.decorators:
            pattern = re.compile(per_candidate.decorators)
            marked = [c for c in filtered if any(pattern.fullmatch(str(d)) for d in c.properties.get("decorators") or [])]
            if marked:
                self._process_per_candidate(
                    filtered=marked,
                    instruction=instruction,
                    rules=per_candidate.rules,
                    persona=per_candidate.persona,
                    llm_query_fn=llm_query_fn,
                    llm_kwargs=llm_kwargs,
                    archimate_manager=archimate_manager,
                    graph_manager=graph_manager,
                    existing_elements=existing_elements,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    defer_relationships=defer_relationships,
                    result=result,
                    repo_name=repo_name,
                    structure_names=structure_names,
                    taken=taken,
                    relationship_config=relationship_config,
                    naming=naming,
                    name_match_skip=name_match_skip,
                )
            marked_ids = {c.node_id for c in marked}
            filtered = [c for c in filtered if c.node_id not in marked_ids]
            per_candidate = None

        # Compute abstention strength signal from the filtered set.
        # Shared across batches so the LLM sees one consistent view.
        strength = compute_candidate_strength(filtered)

        # Batch and process
        batches = batch_candidates(filtered, batch_size)

        if per_candidate is not None and len(filtered) >= per_candidate.min_pool:
            self._process_per_candidate(
                filtered=filtered,
                instruction=instruction,
                rules=per_candidate.rules,
                persona=per_candidate.persona,
                llm_query_fn=llm_query_fn,
                llm_kwargs=llm_kwargs,
                archimate_manager=archimate_manager,
                graph_manager=graph_manager,
                existing_elements=existing_elements,
                temperature=temperature,
                max_tokens=max_tokens,
                defer_relationships=defer_relationships,
                result=result,
                repo_name=repo_name,
                structure_names=structure_names,
                taken=taken,
                relationship_config=relationship_config,
                naming=naming,
                name_match_skip=name_match_skip,
            )
        elif batches and prompt is None:
            result.success = False
            result.errors.append(f"{self.ELEMENT_TYPE}: params.prompt is missing (the texts of the batch element prompt)")
        else:
            for batch_num, batch in enumerate(batches, 1):
                self._process_batch(
                    batch_num=batch_num,
                    batch=batch,
                    instruction=instruction,
                    example=example,
                    llm_query_fn=llm_query_fn,
                    llm_kwargs=llm_kwargs,
                    strength=strength,
                    archimate_manager=archimate_manager,
                    graph_manager=graph_manager,
                    existing_elements=existing_elements,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    defer_relationships=defer_relationships,
                    result=result,
                    repo_name=repo_name,
                    structure_names=structure_names,
                    taken=taken,
                    element_prompt=cast(ElementPrompt, prompt),
                    relationship_config=relationship_config,
                    naming=naming,
                    name_match_skip=name_match_skip,
                )

        self.logger.info(
            "Created %d %s elements and %d relationships",
            result.elements_created,
            self.ELEMENT_TYPE,
            result.relationships_created,
        )
        return result

    def _process_roles(
        self,
        candidates: list[Candidate],
        roles: RoleConfig,
        llm_query_fn: Callable[..., Any],
        llm_kwargs: dict[str, Any],
        graph_manager: GraphManager,
        archimate_manager: ArchimateManager,
        repo_name: str,
        batch_size: int,
        result: GenerationResult,
        taken: list[str],
        naming: NamingConfig | None = None,
        structure_names: dict[str, str] | None = None,
    ) -> None:
        """Classify candidates into the configured roles and create one element per chosen role.

        Candidates are asked in batches of ``batch_size`` in id order; a candidate left out of
        an answer is asked again up to ``roles.missing_retries`` times. The element's identity
        and name come from the role; its source is the first member by id (for graph
        grounding) and ``sources`` lists every member. With ``element_per`` "candidate" each
        candidate with a role is its own element, named as written or by ``name_template``.
        """
        ordered = sorted(candidates, key=lambda c: c.node_id)
        reserved = self._reserved_names(graph_manager, naming.guards.reserved_labels) if naming is not None and naming.guards.reserved_labels else set()
        # Structure first: a candidate whose annotation or kind shows its role is not asked
        role_of: dict[str, str | None] = {c.node_id: role for c in ordered if (role := structural_role(c, roles.structural)) is not None}
        # A registration call shows its role too (roles.registrations)
        role_of.update({c.node_id: roles.registration_role for c in ordered if c.properties.get("registeredServices")})
        as_written = set(role_of) if roles.structural_as_written else set()
        asked = [c for c in ordered if c.node_id not in role_of]
        for start in range(0, len(asked), batch_size):
            pending = asked[start : start + batch_size]
            for _ in range(1 + roles.missing_retries):
                prompt = build_role_prompt(pending, roles.instruction, roles.names, show_path=roles.show_path)
                try:
                    content, error = extract_response_content(llm_query_fn(prompt, ROLE_SCHEMA, **llm_kwargs))
                except Exception as e:
                    content, error = "", str(e)
                if error:
                    self.logger.warning("Role classification failed for %s: %s", self.ELEMENT_TYPE, error)
                    continue
                role_of.update(parse_role_answer(content, {c.node_id for c in pending}, roles.names))
                pending = [c for c in pending if c.node_id not in role_of]
                if not pending:
                    break

        # The elements: (identifier, name, members, role key)
        containers: dict[str, str] = {}
        subjects: dict[str, str] = {}
        duplicates: set[str] = set()
        unit_of_element: dict[str, str] = {}  # element identifier -> its deployable unit (element_per "unit")
        structure_of_element: dict[str, str] = {}  # element identifier -> its name from structure (element_per "unit")
        container_of_element: dict[str, str] = {}  # element identifier -> its unit's container name (element_per "unit")
        outside: set[str] = set()  # candidates with a role that no unit with a container element includes
        if roles.element_per == "unit":
            # One element per (unit, role): the unit's container element names it, the candidates are its members
            chosen = [c for c in ordered if role_of.get(c.node_id) is not None]
            units_of = self._units_of(chosen, graph_manager)
            containers_of_units = [
                e
                for e in (archimate_manager.get_elements(element_type=roles.container_type) if roles.container_type else [])
                if str(e.properties.get("source") or "").startswith("unit::")
            ]
            container_names = {str(e.properties.get("source")): e.name for e in containers_of_units}
            # The container's name from structure (its naming call's fallback): what name matching may read (rule 6d)
            container_structure = {str(e.properties.get("source")): str(e.properties.get("structure_name") or e.name) for e in containers_of_units}
            groups: dict[tuple[str, str], list[Candidate]] = defaultdict(list)
            for c in chosen:
                units = [u for u in units_of.get(c.node_id, []) if u in container_names]
                if not units:
                    outside.add(c.node_id)
                for unit in units:
                    groups[(unit, role_of[c.node_id] or "")].append(c)
            # Roles the unit shows itself (roles.unit_roles): its listed files join that role's element, without a call
            for unit, key, node_id, path in self._unit_role_members(sorted(container_names), roles.unit_roles, graph_manager):
                if all(c.node_id != node_id for c in groups[(unit, key)]):
                    groups[(unit, key)].append(Candidate(node_id=node_id, name=path.rsplit("/", 1)[-1], labels=["Graph", "File"], properties={"filePath": path}))

            # roles.one_per_unit: a unit's roles merge into one group under its primary role (the most members; a tie
            # goes to the role first in roles.names, a fixed convention)
            roles_of_unit: dict[str, list[str]] = {}
            # The role each member was classified into (a merged interface keeps it per member)
            role_of_member: dict[tuple[str, str], str] = {}
            for (unit, key), group in groups.items():
                for c in group:
                    role_of_member.setdefault((unit, c.node_id), key)
            if roles.one_per_unit:
                order = list(roles.names)
                per_unit: dict[str, dict[str, list[Candidate]]] = defaultdict(dict)
                for (unit, key), group in groups.items():
                    if group:
                        per_unit[unit][key] = group
                groups = defaultdict(list)
                for unit, by_role in per_unit.items():
                    primary = min(by_role, key=lambda k: (-len(by_role[k]), order.index(k)))
                    merged: dict[str, Candidate] = {}
                    for key in sorted(by_role, key=order.index):
                        for c in by_role[key]:
                            merged.setdefault(c.node_id, c)
                    groups[(unit, primary)] = list(merged.values())
                    roles_of_unit[unit] = sorted(by_role, key=order.index)

            def unit_name(container: str, key: str) -> str:
                # The channel words merge into the container's words where they overlap; the name never equals the container's
                if roles.name_template.strip() == "{container} {role}":
                    return _merge_channel(container, roles.names[key])
                name = " ".join(_each_word_once(roles.name_template.format(container=container, subject="", role=roles.names[key])).split())
                return f"{name} Interface" if _display_key(name) == _display_key(container) else name

            planned = []
            seen = {_display_key(name) for name in taken}
            for (unit, key), group in sorted(groups.items()):
                group.sort(key=lambda c: c.node_id)
                name = unit_name(container_names[unit], key)
                if _display_key(name) in seen:
                    duplicates.update(c.node_id for c in group)
                    continue
                seen.add(_display_key(name))
                identifier = element_identifier(self.ELEMENT_TYPE, f"{unit}::{key}")
                unit_of_element[identifier] = unit
                structure_of_element[identifier] = unit_name(container_structure[unit], key)
                # Per element, not per candidate: a file that several units include is in each unit's group
                container_of_element[identifier] = container_names[unit]
                planned.append((identifier, name, group, key))
        elif roles.element_per == "candidate":
            chosen = [c for c in ordered if role_of.get(c.node_id) is not None]
            if roles.name_template:
                # The name from structure: container + subject + role name, each word once
                containers = self._containers_of(chosen, roles.container_type, graph_manager, archimate_manager, repo_name)
                subjects = {c.node_id: c.name if roles.subject_as_written.intersection(c.labels) else structure_element_name(c.node_id, c.name, repo_name) for c in chosen}

                def planned_name(c: Candidate) -> str:
                    if c.node_id in as_written:
                        return c.name
                    return _each_word_once(roles.name_template.format(container=containers[c.node_id], subject=subjects[c.node_id], role=roles.names[role_of[c.node_id] or ""]))

                names = {c.node_id: planned_name(c) for c in chosen}
                # Files with the same name in one container would get one name: those are told apart
                # by the directory that differs (the others keep their name)
                counts = Counter(_display_key(name) for name in names.values())
                distinct = distinct_candidate_names(chosen)
                for c in chosen:
                    if counts[_display_key(names[c.node_id])] > 1 and distinct[c.node_id] != c.name:
                        directory = distinct[c.node_id][: -len(c.name)].strip()
                        subjects[c.node_id] = f"{name_from_source(directory)} {subjects[c.node_id]}"
                        names[c.node_id] = planned_name(c)
                # Names that still repeat within the step take the repeat template (the realizer's name in it)
                if roles.repeat_template:
                    counts = Counter(_display_key(name) for name in names.values())
                    for c in chosen:
                        if counts[_display_key(names[c.node_id])] > 1 and c.node_id not in as_written:
                            role = roles.names[role_of[c.node_id] or ""]
                            names[c.node_id] = _each_word_once(roles.repeat_template.format(container=containers[c.node_id], subject=subjects[c.node_id], role=role))
            else:
                # Named as the candidate is (as written)
                names = {c.node_id: c.name for c in chosen}
            # Names are unique within the type: a candidate whose planned name repeats a name given
            # before (earlier in the step or to an earlier candidate) is left out, as structure names are
            seen = {_display_key(name) for name in taken}
            for c in chosen:
                key = _display_key(names[c.node_id])
                if key in seen:
                    duplicates.add(c.node_id)
                seen.add(key)
            sources = [c.node_id for c in candidates]
            planned = [
                (candidate_identifier(self.ELEMENT_TYPE, c.node_id, sources), names[c.node_id], [c], role_of[c.node_id] or "") for c in chosen if c.node_id not in duplicates
            ]
        else:
            members: dict[str, list[Candidate]] = {}
            for c in ordered:
                role = role_of.get(c.node_id)
                if role is not None:
                    members.setdefault(role, []).append(c)
            planned = [(element_identifier(self.ELEMENT_TYPE, f"role::{repo_name}::{key}"), name, members[key], key) for key, name in roles.names.items() if key in members]

        element_of: dict[str, str] = {}  # candidate id -> identifier of its element
        for identifier, name, group, key in planned:
            source = group[0]
            properties: dict[str, Any] = {
                "source": source.node_id,
                "role": key,
                "derived_at": current_timestamp(),
                "source_pagerank": source.pagerank,
                "source_louvain_community": source.louvain_community,
            }
            if roles.element_per == "role":
                properties["sources"] = [c.node_id for c in group]
            if roles.element_per == "unit":
                # Grounded in the unit; the endpoints, screens or jobs it bundles are a property, not elements
                properties["source"] = unit_of_element[identifier]
                properties["sources"] = [c.node_id for c in group]
                # A file that registers services is a member by those services, named as written (not after its file)
                properties["members"] = [
                    {"name": c.name, "source": c.node_id, "role": role_of_member.get((unit_of_element[identifier], c.node_id), key)}
                    | ({"as_written": True} if c.properties.get("registeredServices") else {})
                    for c in group
                ]
                properties["structure_name"] = structure_of_element[identifier]
                if roles.one_per_unit:
                    properties["roles"] = roles_of_unit.get(unit_of_element[identifier], [key])
            element_data: dict[str, Any] = {
                "identifier": identifier,
                "name": name,
                "element_type": self.ELEMENT_TYPE,
                "documentation": roles.documentation.format(
                    members=", ".join(c.name for c in group),
                    role=roles.names[key],
                    container=container_of_element.get(identifier, containers.get(source.node_id, "")),
                    subject=subjects.get(source.node_id, ""),
                ),
                "properties": properties,
            }
            # The step's naming call may rename a candidate's element (the usual uniqueness rules apply)
            if roles.naming_call and naming is not None and roles.element_per == "candidate" and source.node_id not in as_written:
                try:
                    self._apply_naming(element_data, source, naming, llm_query_fn, llm_kwargs, repo_name, taken, structure_names or {}, reserved)
                except Exception as e:
                    self.logger.warning("Naming failed for %s: %s", source.node_id, e)
            try:
                archimate_manager.add_element(
                    Element(
                        name=element_data["name"],
                        element_type=self.ELEMENT_TYPE,
                        identifier=element_data["identifier"],
                        documentation=element_data["documentation"],
                        properties=element_data["properties"],
                    )
                )
            except Exception as e:
                result.errors.append(f"Failed to create {self.ELEMENT_TYPE} element {element_data['identifier']}: {e}")
                continue
            result.elements_created += 1
            result.created_elements.append(element_data)
            taken.append(element_data["name"])
            for c in group:
                element_of[c.node_id] = element_data["identifier"]

        for c in ordered:
            answered = c.node_id in role_of
            result.candidate_decisions.append(
                CandidateDecision(
                    node_id=c.node_id,
                    name=c.name,
                    element_type=self.ELEMENT_TYPE,
                    pagerank=c.pagerank,
                    kcore_level=c.kcore_level,
                    in_degree=c.in_degree,
                    out_degree=c.out_degree,
                    confidence=c.properties.get("confidence"),
                    stage="created"
                    if c.node_id in element_of
                    else ("duplicate_removed" if c.node_id in duplicates else ("no_unit" if c.node_id in outside else ("llm_rejected" if answered else "llm_unanswered"))),
                    became_element=c.node_id in element_of,
                    element_id=element_of.get(c.node_id),
                )
            )

    def _units_of(self, candidates: list[Candidate], graph_manager: GraphManager) -> dict[str, list[str]]:
        """Per candidate id, the deployable units that include it: the candidate node itself, or its file."""
        if not candidates:
            return {}
        ids = sorted(c.node_id for c in candidates)
        paths = sorted({str(c.properties.get("filePath") or c.properties.get("path") or "").replace(chr(92), "/") for c in candidates} - {""})
        rows = graph_manager.query(
            "MATCH (u:Graph:DeployableUnit)-[:`Graph:INCLUDES`]->(m) WHERE m.id IN $ids OR m.filePath IN $paths RETURN u.id AS unit, m.id AS node, m.filePath AS path",
            {"ids": ids, "paths": paths},
        )
        by_node: dict[str, set[str]] = defaultdict(set)
        by_path: dict[str, set[str]] = defaultdict(set)
        for row in rows:
            if row.get("node"):
                by_node[row["node"]].add(row["unit"])
            if row.get("path"):
                by_path[str(row["path"]).replace(chr(92), "/")].add(row["unit"])
        found: dict[str, list[str]] = {}
        for c in candidates:
            path = str(c.properties.get("filePath") or c.properties.get("path") or "").replace(chr(92), "/")
            units = by_node.get(c.node_id) or by_path.get(path) or set()
            if units:
                found[c.node_id] = sorted(units)
        return found

    def _containers_of(
        self,
        candidates: list[Candidate],
        element_type: str,
        graph_manager: GraphManager,
        archimate_manager: ArchimateManager,
        repo_name: str,
    ) -> dict[str, str]:
        """Per candidate id, the name of the ``element_type`` element whose source directory holds it.

        The deepest such directory wins; a candidate that none holds gets its top-level module's
        name from structure ("" without a path). Structure only: directories and paths.
        """
        from deriva.modules.derivation.refine.normalization import strip_repo_prefix

        sources = {e.properties.get("source"): e.name for e in (archimate_manager.get_elements(element_type=element_type) if element_type else []) if e.properties.get("source")}
        rows = graph_manager.query("MATCH (d:Graph:Directory) WHERE d.id IN $ids RETURN d.id AS id, d.path AS path", {"ids": sorted(str(s) for s in sources)}) if sources else []
        directories = [(_relative_path(row["path"], repo_name), sources[row["id"]]) for row in rows if row.get("path") and row.get("id") in sources]
        containers: dict[str, str] = {}
        for c in candidates:
            # A candidate that is itself a component's source (a unit or module): that component holds it
            if c.node_id in sources:
                containers[c.node_id] = sources[c.node_id]
                continue
            path = _relative_path(c.properties.get("filePath") or c.properties.get("path") or "", repo_name)
            holders = [(len(directory), name) for directory, name in directories if path == directory or path.startswith(directory + "/")]
            if holders:
                containers[c.node_id] = max(holders)[1]
            elif path:
                module = name_from_source(path.split("/")[0])
                containers[c.node_id] = strip_repo_prefix(module, repo_name) if repo_name else module
            else:
                containers[c.node_id] = ""
        return containers

    def _represented_by_elements(
        self,
        candidates: list[Candidate],
        element_types: frozenset[str],
        graph_manager: GraphManager,
        archimate_manager: ArchimateManager,
    ) -> set[str]:
        """Ids of the candidates a directory represents when that directory is the source of an element of ``element_types``."""
        sources = {e.properties.get("source") for element_type in sorted(element_types) for e in archimate_manager.get_elements(element_type=element_type)}
        if not candidates or not sources:
            return set()
        rows = graph_manager.query(
            "MATCH (d:Graph:Directory)-[r]->(t) WHERE type(r) = 'Graph:REPRESENTS' AND t.id IN $ids RETURN d.id AS dir, t.id AS id",
            {"ids": [c.node_id for c in candidates]},
        )
        return {row["id"] for row in rows if row["dir"] in sources}

    def _subtypes_of_candidates(self, candidates: list[Candidate], graph_manager: GraphManager) -> set[str]:
        """Ids of the candidates that inherit from another candidate type defined in the repository.

        A placeholder for an unresolved or external base type never represents a candidate.
        """
        if len(candidates) < 2:
            return set()
        rows = graph_manager.query(
            "MATCH (a:Graph:TypeDefinition)-[r]->(b) WHERE type(r) = 'Graph:INHERITS' AND a.id IN $ids AND b.id IN $ids "
            "AND b.category <> 'external_reference' RETURN DISTINCT a.id AS id",
            {"ids": [c.node_id for c in candidates]},
        )
        return {row["id"] for row in rows}

    def _outermost_units(self, candidates: list[Candidate], units: UnitFilter, graph_manager: GraphManager) -> set[str]:
        """Ids of the directory candidates that directly hold a unit file and lie in no other such candidate."""
        ids = [c.node_id for c in candidates]
        if not ids:
            return set()
        rows = graph_manager.query(
            "MATCH (d:Graph:Directory)-[:`Graph:CONTAINS`]->(f:Graph:File) WHERE d.id IN $ids AND f.active = true AND toLower(f.fileName) IN $names RETURN DISTINCT d.id AS id",
            {"ids": ids, "names": sorted(units.file_names)},
        )
        found = {row["id"] for row in rows}
        paths = {c.node_id: str(c.properties.get("path") or "").replace(chr(92), "/").rstrip("/") for c in candidates if c.node_id in found}
        return {i for i, p in paths.items() if p and not any(o != p and p.startswith(o + "/") for o in paths.values() if o)}

    def _nested_in_ancestors(self, candidates: list[Candidate], nested: NestedFilter, graph_manager: GraphManager) -> set[str]:
        """Ids of the directory candidates that hold at least ``nested.min_share`` of their nearest kept ancestor's files.

        Files of ``nested.file_type`` are counted below each directory through containment, over
        any depth. Ancestors are decided top-down, so a left-out directory never represents another.
        """
        if len(candidates) < 2:
            return set()
        ids = [c.node_id for c in candidates]
        pairs = graph_manager.query(
            "MATCH TRAIL (a:Graph:Directory)-[:`Graph:CONTAINS`*]->(b:Graph:Directory) WHERE a.id IN $ids AND b.id IN $ids RETURN a.id AS a, b.id AS b",
            {"ids": ids},
        )
        ancestors: dict[str, set[str]] = {}
        for row in pairs:
            ancestors.setdefault(row["b"], set()).add(row["a"])
        if not ancestors:
            return set()
        rows = graph_manager.query(
            "MATCH TRAIL (d:Graph:Directory)-[:`Graph:CONTAINS`*]->(f:Graph:File) WHERE d.id IN $ids "
            "AND f.active = true AND f.fileType = $file_type RETURN d.id AS id, count(f) AS n",
            {"ids": ids, "file_type": nested.file_type},
        )
        files = {row["id"]: row["n"] for row in rows}
        left_out: set[str] = set()
        for node_id in sorted(ancestors, key=lambda d: len(ancestors[d])):
            kept = ancestors[node_id] - left_out
            if not kept:
                continue
            nearest = max(kept, key=lambda a: len(ancestors.get(a, ())))
            if files.get(nearest, 0) and files.get(node_id, 0) / files[nearest] >= nested.min_share:
                left_out.add(node_id)
        return left_out

    def _active_repo_name(self, graph_manager: GraphManager) -> str:
        """The active repository's name ("" when unknown), stripped from element names as a leading token."""
        try:
            rows = graph_manager.query("MATCH (r:Graph:Repository) WHERE r.active = true RETURN r.repository_name as name ORDER BY r.repository_name LIMIT 1")
            if rows and rows[0].get("name"):
                return rows[0]["name"]
        except Exception as e:
            self.logger.debug("Could not read active repository name: %s", e)
        return ""

    def _unit_role_members(self, units: list[str], unit_roles: tuple[tuple[str, str], ...], graph_manager: GraphManager) -> list[tuple[str, str, str, str]]:
        """(unit, role key, file node id, path) for the files a unit lists under a unit_roles property, in id order."""
        members: list[tuple[str, str, str, str]] = []
        for prop, key in unit_roles:
            if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", prop):
                continue
            rows = graph_manager.query(
                f"MATCH (u:Graph:DeployableUnit)-[:`Graph:INCLUDES`]->(f:Graph:File) WHERE u.id IN $units AND f.filePath IN u.{prop} "
                "RETURN u.id AS unit, f.id AS node, f.filePath AS path",
                {"units": units},
            )
            members += [(str(r["unit"]), key, str(r["node"]), str(r["path"])) for r in rows if r.get("unit") and r.get("node")]
        return sorted(members)

    def _registered_files(self, roles: RoleConfig, graph_manager: GraphManager, source_text: Callable[[str], str | None]) -> dict[str, tuple[str, list[str]]]:
        """File node id -> (path, services) for the units' source files that call a registration (roles.registrations)."""
        rows = graph_manager.query(
            "MATCH (u:Graph:DeployableUnit)-[:`Graph:INCLUDES`]->(f:Graph:File) WHERE f.active = true AND f.fileType = 'source' RETURN DISTINCT f.id AS node, f.filePath AS path"
        )
        files = sorted({(str(r["node"]), str(r["path"])) for r in rows if r.get("node") and r.get("path")})
        found = {node: (path, text) for node, path in files if (text := source_text(path)) and any(re.search(p, text) for p in roles.registrations)}
        if not found:
            return {}
        defined: dict[str, set[str]] = defaultdict(set)
        for r in graph_manager.query(
            "MATCH (m:Graph:Method) WHERE m.filePath IN $paths RETURN m.filePath AS path, m.methodName AS name", {"paths": sorted(path for path, _ in found.values())}
        ):
            if r.get("path") and r.get("name"):
                defined[str(r["path"])].add(str(r["name"]))
        registered = {}
        for node, (path, text) in found.items():
            if services := registered_services(text, roles.registrations, roles.excluded_services, defined[path]):
                registered[node] = (path, services)
        return registered

    def _apply_choice(
        self,
        element_data: dict[str, Any],
        candidate: Candidate,
        naming: NamingConfig,
        choices: list[str],
        llm_query_fn: Callable[..., Any],
        llm_kwargs: dict[str, Any],
        taken: list[str],
        structure_names: dict[str, str],
    ) -> None:
        """Name an element from its structural candidates (closed-set naming), in place.

        Candidates another element already took are passed over; one free candidate is the name
        without a call; several are chosen from by one call whose schema allows only them. An
        answer outside the set takes the first free candidate. The LLM never writes the name.
        """
        # Every candidate in order, a taken one included: what the name was chosen from (for review), and no call yet
        element_data["properties"]["name_candidates"] = list(choices)
        element_data["properties"]["name_choice"] = False
        blocked = {_display_key(n) for n in taken} | {key for node_id, key in structure_names.items() if node_id != candidate.node_id}
        free = [c for c in choices if _display_key(c) not in blocked]
        if not free:
            self.logger.warning("Every name candidate of %s is taken; the structure name stays", candidate.node_id)
            return
        sources = [str(s) for s in candidate.properties.get("nameSources") or []]
        if naming.source_order and len(sources) == len(choices):
            # Declared beats documented beats folder: the first free candidate by the closed source order, within a source
            # in extraction order (a stable sort; a source the order does not list comes last), with no call
            rank = {source: i for i, source in enumerate(naming.source_order)}
            source_of = dict(zip(choices, sources, strict=True))
            free = sorted(free, key=lambda c: rank.get(source_of[c], len(rank)))
            free = free[:1]
        name = free[0]
        if len(free) > 1:
            # The name depends on an LLM call (recorded for the origin split of the consistency report)
            element_data["properties"]["name_choice"] = True
            prompt = build_choice_prompt(naming_source(candidate), self.ELEMENT_TYPE, naming.choose_instruction, free)
            try:
                content, error = extract_response_content(llm_query_fn(prompt, choice_schema(free), **llm_kwargs))
                text = (content or "").strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
                answer = None if error else json.loads(text).get("name")
                if answer in free:
                    name = answer
                else:
                    self.logger.warning("Name choice for %s outside its candidates (%r); the first candidate stays", candidate.node_id, answer)
            except (ValueError, AttributeError) as e:
                self.logger.warning("Unusable name choice for %s: %s; the first candidate stays", candidate.node_id, e)
        if name != element_data["name"]:
            element_data["properties"]["structure_name"] = element_data["name"]
            element_data["name"] = name

    def _reserved_names(self, graph_manager: GraphManager, labels: tuple[str, ...]) -> set[str]:
        """Names a naming answer may not take: those of the active graph nodes with these labels (technologies, dependencies)."""
        names: set[str] = set()
        for label in labels:
            if not re.fullmatch(r"[A-Za-z]+", label):
                continue
            try:
                rows = graph_manager.query(f"MATCH (n:Graph:{label}) WHERE n.active = true RETURN properties(n) AS props")
            except Exception as e:
                self.logger.warning("Reserved names of %s unavailable: %s", label, e)
                continue
            for row in rows:
                props = row.get("props") or {}
                name = props.get("techName") or props.get("dependencyName") or props.get("name")
                if name:
                    names.add(str(name))
        return names

    def _apply_naming(
        self,
        element_data: dict[str, Any],
        candidate: Candidate,
        naming: NamingConfig,
        llm_query_fn: Callable[..., Any],
        llm_kwargs: dict[str, Any],
        repo_name: str,
        taken: list[str],
        structure_names: dict[str, str],
        reserved: set[str] | None = None,
    ) -> None:
        """Name an element with the isolated naming step, in place.

        The prompt holds only the candidate's structural description, the type
        and the configured convention, so the same source gets the same prompt in
        every run; ``naming.samples`` answers are combined by majority. Without a
        usable answer, when a sibling already has the name, or when the name is
        another candidate's structure name (``structure_names``: candidate id ->
        name key), the structure name stays: which candidates become elements never
        depends on an LLM name.
        """
        from deriva.modules.derivation.refine.normalization import strip_repo_prefix

        choices = [str(n) for n in (candidate.properties.get("nameCandidates") or []) if str(n).strip()]
        if naming.choose_instruction and choices:
            self._apply_choice(element_data, candidate, naming, choices, llm_query_fn, llm_kwargs, taken, structure_names)
            return
        source = naming_source(candidate)
        prompt = build_naming_prompt(source, self.ELEMENT_TYPE, naming.instruction)
        answers: list[str | None] = []
        for index in range(naming.samples):
            try:
                # Numbered samples have their own cache entries (a single call passes none)
                numbered = {"sample": index} if naming.samples > 1 else {}
                content, error = extract_response_content(llm_query_fn(prompt, NAMING_SCHEMA, **llm_kwargs, **numbered))
                if error:
                    continue
                text = content.strip().removeprefix("```json").removeprefix("```").removesuffix("```").strip()
                answers.append(json.loads(text).get("name"))
            except (ValueError, AttributeError) as e:
                self.logger.debug("Unusable naming answer for %s: %s", candidate.node_id, e)
        # A word the source writes as one word keeps its inner capitals (a proper name), others split where the source splits
        name = choose_name(answers, source_words(source))
        # No type-suffix stripping here: the configured convention governs suffixes,
        # and words like "Service" or "API" are often part of the right name
        if name and repo_name:
            name = strip_repo_prefix(name, repo_name)
        # Words the source spells with capitals keep its spelling, so casing never differs between runs
        if name:
            name = source_casing(name, candidate.name)
        # Structural guards (params.naming.guards): a technology's name falls back to structure, a generic one gets the product name
        if name:
            product = str(candidate.properties.get("manifestName") or repo_name or "")
            name = guard_name(
                name,
                structure_name=element_data["name"],
                kind=str(candidate.properties.get("unitKind") or ""),
                product=" ".join(w.capitalize() for w in re.findall(r"[A-Za-z0-9]+", product)),
                reserved=reserved or set(),
                guards=naming.guards,
            )
        blocked = {_display_key(n) for n in taken} | {key for node_id, key in structure_names.items() if node_id != candidate.node_id}
        if name and name != element_data["name"] and _display_key(name) not in blocked:
            element_data["properties"]["structure_name"] = element_data["name"]
            element_data["name"] = name

    def _process_batch(
        self,
        batch_num: int,
        batch: list[Candidate],
        instruction: str,
        example: str,
        llm_query_fn: Callable[..., Any],
        llm_kwargs: dict[str, Any],
        archimate_manager: ArchimateManager,
        graph_manager: GraphManager,
        existing_elements: list[dict[str, Any]],
        temperature: float | None,
        max_tokens: int | None,
        defer_relationships: bool,
        result: GenerationResult,
        repo_name: str,
        structure_names: dict[str, str],
        taken: list[str],
        element_prompt: ElementPrompt,
        strength: dict[str, Any] | None = None,
        relationship_config: RelationshipLLMConfig | None = None,
        naming: NamingConfig | None = None,
        name_match_skip: set[tuple[str, str]] | None = None,
    ) -> None:
        """
        Process a single batch of candidates.

        Handles LLM call, response parsing, element creation, and
        relationship derivation for one batch.

        Args:
            batch_num: Batch number (for error reporting)
            batch: List of candidates in this batch
            instruction: LLM instruction
            example: LLM example
            llm_query_fn: LLM query function
            llm_kwargs: Additional LLM parameters
            archimate_manager: For creating elements
            graph_manager: For relationship derivation
            existing_elements: For relationship derivation
            temperature: LLM temperature
            max_tokens: LLM max tokens
            defer_relationships: Skip relationship derivation if True
            result: GenerationResult to update with counts and errors
            relationship_config: Relationship config row settings (None skips the LLM pass)
        """
        # Build prompt
        prompt = build_derivation_prompt(
            candidates=batch,
            instruction=instruction,
            example=example,
            prompt=element_prompt,
            strength=strength,
        )

        # Call LLM
        try:
            response = llm_query_fn(prompt, DERIVATION_SCHEMA, **llm_kwargs)
            response_content, error = extract_response_content(response)
            if error:
                result.errors.append(f"LLM error in batch {batch_num} ({self.ELEMENT_TYPE}): {error}")
                return
        except Exception as e:
            result.errors.append(f"LLM error in batch {batch_num} ({self.ELEMENT_TYPE}): {e}")
            return

        # Parse response
        parse_result = parse_derivation_response(response_content)
        if not parse_result["success"]:
            result.errors.extend([f"{self.ELEMENT_TYPE} batch {batch_num}: {e}" for e in parse_result.get("errors", [])])
            return

        # Build enrichment lookup for this batch
        batch_enrichments = {
            c.node_id: {
                "pagerank": c.pagerank,
                "louvain_community": c.louvain_community,
            }
            for c in batch
        }

        # Create elements
        batch_elements: list[dict[str, Any]] = []
        created_by_source: dict[str, dict[str, Any]] = {}

        # Element names come from the candidates' own names (structure), not the LLM
        source_names = {c.node_id: c.name for c in batch}
        candidates_by_id = {c.node_id: c for c in batch}
        # The names a naming answer may not take, read once per batch (not per element)
        reserved = self._reserved_names(graph_manager, naming.guards.reserved_labels) if naming is not None and naming.guards.reserved_labels else set()
        for derived in parse_result.get("data", []):
            element_result = build_element(
                derived,
                self.ELEMENT_TYPE,
                batch_enrichments,
                repo_name=repo_name,
                source_names=source_names,
            )

            if not element_result["success"]:
                result.errors.extend(element_result.get("errors", []))
                continue

            element_data = element_result["data"]

            if naming is not None:
                self._apply_naming(
                    element_data,
                    candidates_by_id[element_data["properties"]["source"]],
                    naming,
                    llm_query_fn,
                    llm_kwargs,
                    repo_name,
                    taken,
                    structure_names,
                    reserved,
                )
            taken.append(element_data["name"])

            try:
                element = Element(
                    name=element_data["name"],
                    element_type=element_data["element_type"],
                    identifier=element_data["identifier"],
                    documentation=element_data.get("documentation"),
                    properties=element_data.get("properties", {}),
                )
                archimate_manager.add_element(element)
                result.elements_created += 1
                result.created_elements.append(element_data)
                batch_elements.append(element_data)

                # Track source node that became element
                source_id = derived.get("source")
                if source_id:
                    created_by_source[source_id] = element_data
            except Exception as e:
                result.errors.append(f"Failed to create {self.ELEMENT_TYPE} element {element_data.get('identifier', 'unknown')}: {e}")

        # Track candidate decisions for this batch
        for c in batch:
            created = created_by_source.get(c.node_id)
            if created is not None:
                # The element created from this candidate (its identifier comes from the
                # structure, not from the identifier the LLM proposed)
                element_id = created["identifier"]
                element_confidence = created.get("properties", {}).get("confidence")

                result.candidate_decisions.append(
                    CandidateDecision(
                        node_id=c.node_id,
                        name=c.name,
                        element_type=self.ELEMENT_TYPE,
                        pagerank=c.pagerank,
                        kcore_level=c.kcore_level,
                        in_degree=c.in_degree,
                        out_degree=c.out_degree,
                        confidence=c.properties.get("confidence"),
                        stage="created",
                        became_element=True,
                        element_id=element_id,
                        element_confidence=element_confidence,
                    )
                )
            else:
                # Candidate was sent to LLM but rejected
                result.candidate_decisions.append(
                    CandidateDecision(
                        node_id=c.node_id,
                        name=c.name,
                        element_type=self.ELEMENT_TYPE,
                        pagerank=c.pagerank,
                        kcore_level=c.kcore_level,
                        in_degree=c.in_degree,
                        out_degree=c.out_degree,
                        confidence=c.properties.get("confidence"),
                        stage="llm_rejected",
                        became_element=False,
                    )
                )

        # Derive relationships
        if batch_elements and existing_elements and not defer_relationships:
            self._derive_relationships(
                batch_elements=batch_elements,
                existing_elements=existing_elements,
                llm_query_fn=llm_query_fn,
                temperature=temperature,
                max_tokens=max_tokens,
                graph_manager=graph_manager,
                archimate_manager=archimate_manager,
                result=result,
                relationship_config=relationship_config,
                name_match_skip=name_match_skip,
            )

    def _process_per_candidate(
        self,
        filtered: list[Candidate],
        instruction: str,
        rules: str,
        persona: str,
        llm_query_fn: Callable[..., Any],
        llm_kwargs: dict[str, Any],
        archimate_manager: ArchimateManager,
        graph_manager: GraphManager,
        existing_elements: list[dict[str, Any]],
        temperature: float | None,
        max_tokens: int | None,
        defer_relationships: bool,
        result: GenerationResult,
        repo_name: str,
        structure_names: dict[str, str],
        taken: list[str],
        relationship_config: RelationshipLLMConfig | None = None,
        naming: NamingConfig | None = None,
        name_match_skip: set[tuple[str, str]] | None = None,
    ) -> None:
        """Derive elements one candidate per LLM call, then batch relationships.

        Each LLM call sees a single candidate and returns zero or one element.
        This isolates keep/name/doc decisions so one candidate cannot perturb
        the naming of another.
        """
        enrichments = {
            c.node_id: {
                "pagerank": c.pagerank,
                "louvain_community": c.louvain_community,
            }
            for c in filtered
        }

        created_elements: list[dict[str, Any]] = []
        created_by_source: dict[str, dict[str, Any]] = {}
        # Names already taken (``taken``) are checked after each call, never put in a prompt
        # (prompts depend on structure only, so one LLM drift cannot cascade)
        # The names a naming answer may not take, read once (not per candidate)
        reserved = self._reserved_names(graph_manager, naming.guards.reserved_labels) if naming is not None and naming.guards.reserved_labels else set()

        for cand in filtered:
            prompt = build_single_candidate_prompt(
                candidate=cand,
                instruction=instruction,
                rules=rules,
                persona=persona,
            )
            try:
                response = llm_query_fn(prompt, DERIVATION_SCHEMA, **llm_kwargs)
                response_content, error = extract_response_content(response)
                if error:
                    result.errors.append(f"LLM error ({self.ELEMENT_TYPE}/{cand.node_id}): {error}")
                    continue
            except Exception as e:
                result.errors.append(f"LLM error ({self.ELEMENT_TYPE}/{cand.node_id}): {e}")
                continue

            parse_result = parse_derivation_response(response_content)
            if not parse_result["success"]:
                result.errors.extend([f"{self.ELEMENT_TYPE}/{cand.node_id}: {e}" for e in parse_result.get("errors", [])])
                continue

            derived_list = parse_result.get("data", [])
            if not derived_list:
                continue

            # The prompt holds this one candidate, so the element is its element
            derived = {**derived_list[0], "source": cand.node_id}
            element_result = build_element(
                derived,
                self.ELEMENT_TYPE,
                enrichments,
                repo_name=repo_name,
                source_names={**{c.node_id: c.name for c in filtered}, cand.node_id: cand.name},
            )
            if not element_result["success"]:
                result.errors.extend(element_result.get("errors", []))
                continue

            element_data = element_result["data"]

            if naming is not None:
                self._apply_naming(
                    element_data,
                    cand,
                    naming,
                    llm_query_fn,
                    llm_kwargs,
                    repo_name,
                    taken,
                    structure_names,
                    reserved,
                )

            try:
                element = Element(
                    name=element_data["name"],
                    element_type=element_data["element_type"],
                    identifier=element_data["identifier"],
                    documentation=element_data.get("documentation"),
                    properties=element_data.get("properties", {}),
                )
                archimate_manager.add_element(element)
                result.elements_created += 1
                result.created_elements.append(element_data)
                created_elements.append(element_data)
                created_by_source[cand.node_id] = element_data
                taken.append(element_data["name"])
            except Exception as e:
                result.errors.append(f"Failed to create {self.ELEMENT_TYPE} element {element_data.get('identifier', 'unknown')}: {e}")

        for c in filtered:
            created = created_by_source.get(c.node_id)
            result.candidate_decisions.append(
                CandidateDecision(
                    node_id=c.node_id,
                    name=c.name,
                    element_type=self.ELEMENT_TYPE,
                    pagerank=c.pagerank,
                    kcore_level=c.kcore_level,
                    in_degree=c.in_degree,
                    out_degree=c.out_degree,
                    confidence=c.properties.get("confidence"),
                    stage="created" if created else "llm_rejected",
                    became_element=created is not None,
                    element_id=created["identifier"] if created else None,
                    element_confidence=created.get("properties", {}).get("confidence") if created else None,
                )
            )

        if created_elements and existing_elements and not defer_relationships:
            self._derive_relationships(
                batch_elements=created_elements,
                existing_elements=existing_elements,
                llm_query_fn=llm_query_fn,
                temperature=temperature,
                max_tokens=max_tokens,
                graph_manager=graph_manager,
                archimate_manager=archimate_manager,
                result=result,
                relationship_config=relationship_config,
                name_match_skip=name_match_skip,
            )

    def _derive_relationships(
        self,
        batch_elements: list[dict[str, Any]],
        existing_elements: list[dict[str, Any]],
        llm_query_fn: Callable[..., Any],
        temperature: float | None,
        max_tokens: int | None,
        graph_manager: GraphManager,
        archimate_manager: ArchimateManager,
        result: GenerationResult,
        relationship_config: RelationshipLLMConfig | None = None,
        name_match_skip: set[tuple[str, str]] | None = None,
    ) -> None:
        """
        Derive relationships for newly created elements.

        Args:
            batch_elements: Elements created in this batch
            existing_elements: All previously created elements
            llm_query_fn: LLM query function
            temperature: LLM temperature
            max_tokens: LLM max tokens
            graph_manager: For graph-based relationship derivation
            archimate_manager: For creating relationships
            result: GenerationResult to update
            relationship_config: Relationship config row settings (None skips the LLM pass)
            name_match_skip: (source type, target type) pairs the name matching never links
        """
        relationships = derive_batch_relationships(
            new_elements=batch_elements,
            existing_elements=existing_elements,
            element_type=self.ELEMENT_TYPE,
            outbound_rules=self.OUTBOUND_RULES,
            inbound_rules=self.INBOUND_RULES,
            llm_query_fn=llm_query_fn,
            temperature=temperature,
            max_tokens=max_tokens,
            graph_manager=graph_manager,
            llm_config=relationship_config,
            name_match_skip=name_match_skip,
        )

        for rel_data in relationships:
            try:
                # Propagate graph properties from source/target elements for stability analysis
                source_props = _get_element_props(batch_elements, existing_elements, rel_data["source"])
                target_props = _get_element_props(batch_elements, existing_elements, rel_data["target"])

                relationship = Relationship(
                    source=rel_data["source"],
                    target=rel_data["target"],
                    relationship_type=rel_data["relationship_type"],
                    properties={
                        "confidence": rel_data.get("confidence", 0.5),
                        "derived_from": rel_data.get("derived_from"),
                        "source_pagerank": source_props.get("source_pagerank"),
                        "source_kcore": source_props.get("source_kcore_level"),
                        "source_community": source_props.get("source_louvain_community"),
                        "target_pagerank": target_props.get("source_pagerank"),
                        "target_kcore": target_props.get("source_kcore_level"),
                        "target_community": target_props.get("source_louvain_community"),
                    },
                )
                archimate_manager.add_relationship(relationship)
                result.relationships_created += 1
                result.created_relationships.append(rel_data)
            except Exception as e:
                result.errors.append(f"Failed to create {self.ELEMENT_TYPE} relationship: {e}")


class PatternBasedDerivation(ElementDerivationBase):
    """
    Mixin for element modules that use pattern-based filtering.

    Most element modules (10 out of 13) use include/exclude patterns
    from the config database (loaded by the service). This mixin provides the
    default implementation of get_filter_kwargs() to pass those patterns on.

    Modules using this base class receive include_patterns and
    exclude_patterns as kwargs to their filter_candidates() method.

    Subclasses can override PATTERN_MATCH_DEFAULT to control the default
    return value when no patterns match (default is False).
    """

    # Override in subclass to change default behavior when no patterns match
    PATTERN_MATCH_DEFAULT: bool = False

    def matches_patterns(self, name: str, include_patterns: set[str], exclude_patterns: set[str]) -> bool:
        """
        Check if name matches include patterns and not exclude patterns.

        This is a common utility method that consolidates the pattern matching
        logic previously duplicated across all element modules.

        Args:
            name: The name to check
            include_patterns: Patterns that indicate a match
            exclude_patterns: Patterns that indicate exclusion

        Returns:
            True if name matches include patterns and not exclude patterns,
            otherwise returns PATTERN_MATCH_DEFAULT
        """
        if not name:
            return False

        name_lower = name.lower()

        # Check exclusion patterns first
        for pattern in exclude_patterns:
            if pattern in name_lower:
                return False

        # Check for include patterns
        for pattern in include_patterns:
            if pattern in name_lower:
                return True

        return self.PATTERN_MATCH_DEFAULT

    def get_filter_kwargs(self, patterns: dict[str, set[str]]) -> dict[str, Any]:
        """
        Pass the step's include/exclude patterns to filter_candidates().

        Args:
            patterns: Include/exclude patterns from config (empty when none are configured),
                and under ``labels`` the labels of the candidates they filter, when the step
                limits them (``params.pattern_labels``)

        Returns:
            Dict with include_patterns and exclude_patterns sets (and pattern_labels when set)
        """
        kwargs: dict[str, Any] = {
            "include_patterns": patterns.get("include", set()),
            "exclude_patterns": patterns.get("exclude", set()),
        }
        if "labels" in patterns:
            kwargs["pattern_labels"] = patterns["labels"]
        return kwargs


class HybridFilteringMixin:
    """
    Mixin providing graph-based filtering capabilities.

    Adds PageRank filtering, community root detection, and articulation point
    filtering. Use class constants to configure filtering behavior per module.

    Constants (override in subclass):
        MIN_PAGERANK: Minimum PageRank threshold (None = no filtering)
        USE_COMMUNITY_ROOTS: Prioritize community root nodes
        USE_ARTICULATION_POINTS: Include articulation points
        COMMUNITY_ROOT_RATIO: Ratio of candidates that should be community roots (0.0-1.0)
    """

    # Graph filtering constants - override in subclass as needed
    MIN_PAGERANK: float | None = None
    MIN_PAGERANK_PERCENTILE: float | None = None  # Scale-independent (e.g., 40.0 = top 60%)
    USE_COMMUNITY_ROOTS: bool = False
    USE_ARTICULATION_POINTS: bool = False
    COMMUNITY_ROOT_RATIO: float = 0.5  # 50% community roots when USE_COMMUNITY_ROOTS=True

    def apply_graph_filtering(
        self,
        candidates: list[Candidate],
        enrichments: dict[str, dict[str, Any]],
        max_candidates: int,
        graph_filter: GraphFilter | None = None,
    ) -> list[Candidate]:
        """
        Apply graph-based filtering to candidates.

        Filters by:
        1. Minimum PageRank threshold (if MIN_PAGERANK set)
        2. The step's k-core threshold (``graph_filter``, from its config)
        3. Community roots (if USE_COMMUNITY_ROOTS set)
        4. Articulation points (if USE_ARTICULATION_POINTS set)

        After filtering, ranks by PageRank and returns top N.

        Args:
            candidates: Pre-filtered candidates (e.g., after pattern matching)
            enrichments: Graph enrichment data
            max_candidates: Maximum candidates to return
            graph_filter: The step's k-core threshold and the labels it applies to (None: none)

        Returns:
            Filtered and ranked candidates
        """
        if not candidates:
            return []

        filtered = list(candidates)

        # Filter by minimum PageRank (absolute threshold)
        if self.MIN_PAGERANK is not None:
            filtered = [c for c in filtered if (c.pagerank or 0) >= self.MIN_PAGERANK]

        # Filter by percentile thresholds (scale-independent)
        # Only apply when percentile data is available (None means prep did not compute it)
        if self.MIN_PAGERANK_PERCENTILE is not None:
            filtered = [c for c in filtered if c.pagerank_percentile is None or c.pagerank_percentile >= self.MIN_PAGERANK_PERCENTILE]
        if graph_filter is not None:
            filtered = [
                c
                for c in filtered
                if (graph_filter.labels is not None and not graph_filter.labels.intersection(c.labels))
                or c.kcore_percentile is None
                or c.kcore_percentile >= graph_filter.min_kcore_percentile
            ]

        if not filtered:
            return []

        # Identify community roots and articulation points
        community_roots = set()
        articulation_points = set()

        if self.USE_COMMUNITY_ROOTS or self.USE_ARTICULATION_POINTS:
            for node_id, data in enrichments.items():
                if data.get("is_community_root"):
                    community_roots.add(node_id)
                if data.get("is_articulation_point"):
                    articulation_points.add(node_id)

        # Split into priority groups
        priority_candidates = []
        regular_candidates = []

        for c in filtered:
            is_priority = False
            if self.USE_COMMUNITY_ROOTS and c.node_id in community_roots:
                is_priority = True
            if self.USE_ARTICULATION_POINTS and c.node_id in articulation_points:
                is_priority = True

            if is_priority:
                priority_candidates.append(c)
            else:
                regular_candidates.append(c)

        # Sort each group by PageRank (descending), ties by node id: the cap below must never
        # depend on the result order of the candidate query
        priority_candidates.sort(key=lambda c: (-(c.pagerank or 0), c.node_id))
        regular_candidates.sort(key=lambda c: (-(c.pagerank or 0), c.node_id))

        # Combine with priority candidates first
        if self.USE_COMMUNITY_ROOTS and priority_candidates:
            # Take up to COMMUNITY_ROOT_RATIO of max_candidates from priority
            priority_limit = int(max_candidates * self.COMMUNITY_ROOT_RATIO)
            result = priority_candidates[:priority_limit]
            remaining = max_candidates - len(result)
            result.extend(regular_candidates[:remaining])
            return result[:max_candidates]

        # Default: combine and take top N by PageRank
        all_sorted = priority_candidates + regular_candidates
        return all_sorted[:max_candidates]


class HybridDerivation(PatternBasedDerivation, HybridFilteringMixin):
    """
    Base class combining pattern-based and graph-based filtering.

    All derivation modules should inherit from this class. It provides:
    - Pattern matching (include/exclude patterns from config)
    - Graph-based filtering (PageRank, community roots)
    - A unified filter_candidates() implementation

    Override class constants to customize filtering behavior:

        class ApplicationComponentDerivation(HybridDerivation):
            ELEMENT_TYPE = "ApplicationComponent"
            USE_COMMUNITY_ROOTS = True  # Prioritize community roots
            MIN_PAGERANK = 0.001  # Filter low-importance nodes
            COMMUNITY_ROOT_RATIO = 0.6  # 60% community roots

    The default filter_candidates() applies:
    1. Pattern matching (if patterns configured)
    2. Graph filtering (PageRank threshold, community roots)
    3. Final ranking by PageRank

    Subclasses can override filter_candidates() for custom logic, or call
    super().filter_candidates() and add additional filtering.
    """

    def filter_candidates(
        self,
        candidates: list[Candidate],
        enrichments: dict[str, dict[str, Any]],
        max_candidates: int,
        include_patterns: set[str] | None = None,
        exclude_patterns: set[str] | None = None,
        **kwargs: Any,
    ) -> list[Candidate]:
        """
        Filter candidates using both patterns and graph metrics.

        1. Apply pattern matching (include/exclude)
        2. Apply graph filtering (PageRank, community roots)
        3. Return top N by PageRank

        Args:
            candidates: Raw candidates from graph query
            enrichments: Graph enrichment data
            max_candidates: Maximum candidates to return
            include_patterns: Patterns that indicate inclusion
            exclude_patterns: Patterns that indicate exclusion
            **kwargs: Additional module-specific parameters; ``pattern_labels`` limits the
                patterns to candidates with one of those labels (others pass);
                ``graph_filter`` is the step's k-core threshold

        Returns:
            Filtered candidates, ranked by PageRank
        """
        if not candidates:
            return []

        include_patterns = include_patterns or set()
        exclude_patterns = exclude_patterns or set()
        pattern_labels: set[str] | None = kwargs.get("pattern_labels")
        graph_filter: GraphFilter | None = kwargs.get("graph_filter")

        # Step 1: Pattern matching (if patterns configured)
        if include_patterns or exclude_patterns:
            pattern_matched = [
                c
                for c in candidates
                if (pattern_labels is not None and not pattern_labels.intersection(c.labels)) or self.matches_patterns(c.name, include_patterns, exclude_patterns)
            ]
        else:
            # No patterns = include all (subject to graph filtering)
            pattern_matched = list(candidates)

        if not pattern_matched:
            return []

        # Step 2: Apply graph filtering
        filtered = self.apply_graph_filtering(pattern_matched, enrichments, max_candidates, graph_filter)

        return filtered


__all__ = [
    "ElementDerivationBase",
    "PatternBasedDerivation",
    "HybridFilteringMixin",
    "HybridDerivation",
]
