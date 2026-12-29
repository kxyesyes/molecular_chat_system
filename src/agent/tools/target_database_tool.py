#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Agent wrapper for target database search."""

from typing import Any, Dict
import json
import logging
import re
import threading
from src.target_identifiers import MAX_TARGET_LOOKUPS, canonical_target_identifier, target_mentions
from src.target_search.exact_pdb import parse_gene_structure_lookup, requested_pdb_id, target_text_without_pdb

from .base_tool import BaseMolecularTool
from .target_observation import resolution_preview, target_planning_data

logger = logging.getLogger(__name__)


def _record_keyword(row):
    for key in ('gene_symbol', 'target_gene', 'uniprot_id', 'target_name', 'protein_name'):
        if row.get(key):
            value = str(row[key]).strip()
            return canonical_target_identifier(value) or value
    return None


def ranked_target_shortlist(source, rows):
    """Keep the first record for each distinct search key in predictor order."""
    if (source.tool_name != 'reverse_target_predictor' or not source.success
            or not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows)
            or source.data != rows):
        return rows
    selected = {}
    for row in rows:
        key = _record_keyword(row)
        if key:
            selected.setdefault(key, row)
        if len(selected) == MAX_TARGET_LOOKUPS:
            break
    return list(selected.values())


# Only explicitly labelled accessions (or a complete short lookup command)
# are separated from prose. Never truncate an unknown identifier to a valid
# prefix, or treat arbitrary words in a protein name as a target identifier.
_ACCESSION = r"(?:[OPQ][0-9][A-Z0-9]{3}[0-9]|[A-NR-Z][0-9](?:[A-Z][A-Z0-9]{2}[0-9]){1,2})"
_ACCESSION_END = r"(?=$|[\s、，,;；。)）\]}]|\.(?:\s|$))"
_LABELLED_ACCESSION = re.compile(
    rf"(?<![A-Za-z0-9_-])UniProt(?:\s+(?:ID|accession))?\s*[:：=]?\s*"
    rf"({_ACCESSION}){_ACCESSION_END}", re.I,
)
_ACCESSION_LABEL = re.compile(r"(?<![A-Za-z0-9_-])UniProt(?![A-Za-z0-9_-])", re.I)
_QUALIFIED_LOOKUP = re.compile(
    r"不(?:要|是|查)|勿|别|而非|而是|排除|改(?:为|用)|换成|\b(?:not|except|exclude|instead|without)\b", re.I,
)
_ACCESSION_JOIN = re.compile(r"\s*(?:和|及|与|、|[,，]|\band\b|\bor\b)\s*", re.I)
_NEXT_ACCESSION = re.compile(rf"({_ACCESSION}){_ACCESSION_END}", re.I)
_ACCESSION_LOOKUP = re.compile(
    rf"(?:请\s*)?(?:搜索|查找|查询|search|find|lookup)\s*[:：]?\s*"
    rf"({_ACCESSION})[。.!！]?", re.I,
)
# A deliberately bounded identity grammar, not a vocabulary of protein names.
# Unknown explicit names are compared literally to service gene evidence.
_NAMED_ACCESSION = re.compile(
    rf"([^\W\d][\w-]*)\s*(?:[(（]\s*{_LABELLED_ACCESSION.pattern}\s*[)）]"
    rf"|[;；,，]\s*{_LABELLED_ACCESSION.pattern})", re.I,
)
_ACCESSION_ITEM = rf"(?:{_NAMED_ACCESSION.pattern}|{_LABELLED_ACCESSION.pattern}|{_ACCESSION})"
_EXPLICIT_ACCESSION_QUERY = re.compile(
    rf"\s*(?:(?:find|search|lookup|compare)\s+|(?:请\s*)?(?:查找|搜索(?:靶点数据库)?|查询|比较)\s*[:：]?\s*)?"
    rf"(?:(?:人(?:源|类)?|小鼠(?:源)?)\s*)?(?:丁酰胆碱酯酶\s+)?{_ACCESSION_ITEM}"
    rf"(?:{_ACCESSION_JOIN.pattern}{_ACCESSION_ITEM})*"
    r"\s*(?:(?:for\s+)?(?:experimental\s+)?structures|(?:的蛋白(?:信息|功能)和(?:已解析的)?实验结构|的实验结构|的结构)"
    r"|[，,。]\s*列出(?:可用于对接的)?实验结构(?:编号与配体信息|，说明物种、结构编号和共晶配体信息)?"
    r"|的实验结构\s+列出结构信息和配体)?"
    r"(?:[，,]\s*列出\s*PDB\s*编号(?:及|和|与)结构方法)?"
    r"\s*[。.！!]?\s*", re.I,
)

# Full evidence and model input have distinct limits. Leave envelope headroom
# below the 64 KiB tool boundary while reserving half the 24 KiB model budget
# for protocol and requirements. Structure details are not sent to the model.
_TARGET_EVIDENCE_BUDGET = 48 * 1024
_TARGET_PARTIAL_EVIDENCE_BUDGET = 24 * 1024
_TARGET_OBSERVATION_BUDGET = 12 * 1024


def _verified_record(row, accession):
    return (isinstance(row, dict) and isinstance(accession, str) and re.fullmatch(_ACCESSION, accession)
            and row.get('uniprot_id') == accession and row.get('source') == 'UniProt'
            and row.get('source_record_id') == accession
            and row.get('source_url') == f'https://www.uniprot.org/uniprotkb/{accession}/entry'
            and not row.get('target_stale') and not row.get('stale'))


class TargetDatabaseTool(BaseMolecularTool):
    """Search local target records by gene, protein name, UniProt ID, or upstream target records."""

    def __init__(self):
        super().__init__(
            name="target_database_search",
            description=(
                "Search the local target database by gene symbol, protein name, "
                "UniProt ID, disease keyword, or reverse-target evidence records."
            ),
        )
        self._service = None
        self._species_services = {}
        self._service_lock = threading.RLock()

    def _get_service(self, organism=None):
        """Lazy-load TargetSearchService."""
        with self._service_lock:
            if organism and organism != 'Homo sapiens':
                if organism not in self._species_services:
                    from src.target_search.service import TargetSearchService
                    self._species_services[organism] = TargetSearchService(organism=organism)
                return self._species_services[organism]
            if self._service is None:
                try:
                    from src.target_search.service import TargetSearchService

                    self._service = TargetSearchService()
                    logger.info("TargetSearchService loaded")
                except Exception:
                    logger.error("Failed to load TargetSearchService")
                    raise
            return self._service

    def close(self) -> None:
        with self._service_lock:
            service = self._service
            self._service = None
            species_services = list(self._species_services.values())
            self._species_services.clear()
        if service is not None:
            close = getattr(service, "close", None)
            if callable(close):
                close()
        for service in species_services:
            service.close()

    def should_use(self, query: str) -> bool:
        query_lower = query.lower()
        keywords = [
            "pde",
            "egfr",
            "kras",
            "braf",
            "uniprot",
            "alphafold",
            "pdb",
            "structure",
            "protein",
            "target database",
            "target search",
            "docking",
            "结构",
            "蛋白",
            "基因",
            "靶点",
            "晶体结构",
            "靶点数据库",
        ]
        return any(keyword in query_lower for keyword in keywords)

    def execute(self, query: Any) -> Dict[str, Any]:
        result = self._create_base_result(query)
        include_function = isinstance(query, dict) and query.get('include_function') is True
        include_structures = not isinstance(query, dict) or query.get('include_structures', True)
        expected_genes = query.get('expected_genes') if isinstance(query, dict) else None
        resolution_limit = query.get('resolution_limit') if isinstance(query, dict) else None
        organism = query.get('organism') if isinstance(query, dict) else None
        if organism not in (None, 'Homo sapiens', 'Mus musculus'):
            result.update(status='invalid_input', message='Unsupported target organism.',
                          error={'code': 'validation_error', 'message': 'Unsupported target organism.'})
            return result
        if isinstance(query, dict) and 'query' in query:
            query = query['query']
        query = parse_gene_structure_lookup(query) or query
        if isinstance(query, dict) and 'pdb_id' in query and 'organism' in query:
            species = query['organism']
            if species not in ('Homo sapiens', 'Mus musculus') or (organism and organism != species):
                result.update(status='invalid_input', message='Please clarify the target organism.',
                              error={'code': 'validation_error', 'message': 'Invalid or conflicting target organism.'})
                return result
            organism = species
        try:
            pdb_id = requested_pdb_id(query)
        except ValueError:
            result.update(status="invalid_input", message="Please provide one unambiguous PDB identifier.",
                error={"code": "validation_error", "message": "Invalid or ambiguous PDB constraint."})
            return result
        target_query = target_text_without_pdb(query) if pdb_id is not None else query
        search_queries = self._search_queries(target_query)
        if expected_genes is not None and (
                not isinstance(expected_genes, dict) or expected_genes.keys() - set(search_queries)
                or not all(isinstance(v, str) and v for v in expected_genes.values())):
            result.update(status='invalid_input', message='Invalid target bindings.',
                          error={'code': 'validation_error', 'message': 'Invalid target bindings.'})
            return result
        if len(search_queries) > MAX_TARGET_LOOKUPS:
            message = f"每次最多查询 {MAX_TARGET_LOOKUPS} 个不同靶点，请缩小范围后重试。"
            result.update(status="invalid_input", message=message,
                          error={"code": "validation_error", "message": message})
            return result
        named_comparison = (isinstance(query, (list, tuple)) and len(query) > 1
                            and all(canonical_target_identifier(item) for item in query))
        # Preserve names when prose was reduced to accession lookup keys, but
        # leave unconstrained name/family and multi-target searches unchanged.
        named_targets = target_mentions(target_query) if type(target_query) is str and (
            pdb_id is not None or (search_queries and all(
                re.fullmatch(_ACCESSION, keyword, re.I) for keyword in search_queries
            ))
        ) else ()
        if pdb_id and isinstance(target_query, dict) and target_query.get('gene_symbol'):
            symbol = target_query['gene_symbol']
            named_targets = (canonical_target_identifier(symbol) or symbol.strip().upper(),)
        accession_names = {}
        if (type(target_query) is str and _ACCESSION_LABEL.search(target_query)
                and search_queries and all(re.fullmatch(_ACCESSION, keyword, re.I) for keyword in search_queries)):
            pair_text = re.sub(r"^\s*(?:请\s*)?(?:查找|搜索(?:靶点数据库)?|查询|比较)\s*[:：]?\s*", "", target_query)
            pair_text = re.sub(r"^\s*(?:人(?:源|类)?|小鼠(?:源)?)\s*", "", pair_text)
            pairs = list(_NAMED_ACCESSION.finditer(pair_text))
            for pair in pairs:
                name = canonical_target_identifier(pair[1]) or pair[1].upper()
                accession_names[(pair[2] or pair[3]).upper()] = name
            if (not _EXPLICIT_ACCESSION_QUERY.fullmatch(target_query)
                    or (pairs and (len(pairs) != len(accession_names)
                        or set(accession_names) != set(search_queries)
                        or not set(named_targets).issubset(accession_names.values())))):
                result.update(status="invalid_input", message="Please clarify explicit target name and accession pairs.",
                    error={"code": "validation_error", "message": "Ambiguous target name and accession identifiers."})
                return result
        if pdb_id is None and len(named_targets) > 1 and not accession_names:
            result.update(status="invalid_input", message="Please clarify one target name for the accession lookup.",
                error={"code": "validation_error", "message": "Ambiguous target name and accession identifiers."})
            return result
        if pdb_id is not None and type(target_query) is str and not _ACCESSION_LABEL.search(target_query):
            from src.agent.contracts.target_request import analyze_target_request
            request = analyze_target_request(target_query)
            if request.targets and not request.needs_clarification:
                search_queries = list(request.targets)
        if pdb_id is not None and (len(search_queries) != 1 or len(named_targets) > 1):
            result.update(status="invalid_input", message="An exact PDB lookup requires one target.",
                error={"code": "validation_error", "message": "Ambiguous exact PDB target."})
            return result
        if not search_queries:
            result["message"] = "No target search keyword was found."
            result["reasoning"] = (
                "Target database search requires a target name, gene symbol, "
                "UniProt ID, or reverse-target evidence records."
            )
            return result

        logger.info("Target database search queries: %s", search_queries)
        accession_queries = all(re.fullmatch(_ACCESSION, key) for key in search_queries)
        batch_functions = include_function and len(search_queries) > 1 and (accession_queries or named_comparison)
        # An accession stays bound in a mixed list and in an exact PDB request.
        # Unstructured legacy prose keeps its own qualification checks.
        structured = isinstance(query, (list, tuple, dict))
        bound_accessions = {key for key in search_queries if structured and re.fullmatch(_ACCESSION, key)}

        try:
            service = self._get_service(organism) if organism == 'Mus musculus' else self._get_service()
            targets: list[Any] = []
            seen_target_ids = set()
            searched: list[str] = []
            lookup_path: list[str] = []
            evidence: list[dict[str, Any]] = []
            service_statuses: list[str] = []
            service_retryabilities: list[bool] = []
            accession_functions = []
            result["warnings"] = []
            for search_query in search_queries:
                try:
                    search_result = service.search_targets(search_query,
                        **({"pdb_id": pdb_id} if pdb_id is not None else {}),
                        **({'include_function': True} if include_function else {}))
                except Exception:
                    if not batch_functions:
                        raise
                    search_result = {"status": "unavailable", "results": []}
                searched.append(search_query)
                service_results = search_result.get("results", [])
                if batch_functions:
                    status = search_result.get('status', 'resolved' if service_results else 'not_found')
                    accession = search_query
                    if named_comparison:
                        # A name is not an accession. Do not publish a numbered
                        # table unless every slot has its own verified identity.
                        row = service_results[0] if len(service_results) == 1 else None
                        accession = row.get('uniprot_id') if isinstance(row, dict) else None
                        if (not isinstance(accession, str) or not re.fullmatch(_ACCESSION, accession)
                                or canonical_target_identifier(row.get('gene_symbol')) != search_query
                                or any(item['accession'] == accession for item in accession_functions)):
                            result.update(status='unavailable', message='无法核实本批靶点与 UniProt 记录的对应关系。',
                                          error={'code': 'provider_error', 'message': 'Unverified protein identity.'})
                            return result
                    if service_results:
                        row = service_results[0]
                        if (len(service_results) != 1 or not _verified_record(row, accession)
                                or status not in {'resolved', 'partial'}):
                            status, service_results = 'unverified', []
                        elif not isinstance(row.get('function'), str) or not row['function'].strip():
                            status = 'missing_annotation'
                        else:
                            status = 'annotated'
                    elif status not in {'not_found', 'unavailable', 'ambiguous'}:
                        status = 'unavailable'
                    accession_functions.append({'accession': accession, 'status': status})
                elif search_query in bound_accessions and service_results and (
                        len(service_results) != 1 or not isinstance(service_results[0], dict)
                        or service_results[0].get('uniprot_id') != search_query):
                    # Do not attach another record's annotations or structures to
                    # a server-bound slot. Function batches report this per row above.
                    result.update(status='unavailable', message='Unable to verify the requested UniProt accession.',
                                  quality={'retryable': False},
                                  error={'code': 'provider_error', 'message': 'UniProt accession mismatch.'})
                    return result
                if organism is not None and any(
                        not isinstance(target, dict) or target.get('organism') != organism
                        for target in service_results):
                    result.update(status='invalid_input', message='Target organism did not match the request.',
                        error={'code': 'validation_error', 'message': 'Target organism mismatch.'})
                    return result
                # A labelled accession is a lookup key, not permission to drop
                # a named target. Bind both against authoritative gene evidence.
                expected_name = accession_names.get(search_query) or (named_targets[0] if named_targets else None)
                if expected_genes and search_query in expected_genes:
                    if expected_name and expected_name != expected_genes[search_query]:
                        result.update(status='invalid_input', message='Conflicting target names.',
                                      error={'code': 'validation_error', 'message': 'Conflicting target names.'})
                        return result
                    expected_name = expected_genes[search_query]
                if expected_name and any(
                    not isinstance(target, dict) or
                    (canonical_target_identifier(target.get("gene_symbol")) or
                        str(target.get("gene_symbol") or "").strip().upper()) != expected_name or
                    (search_query in accession_names and
                        str(target.get("uniprot_id") or "").strip().upper() != search_query)
                    for target in service_results
                ):
                    result.update(status="invalid_input", message="Target name and accession do not agree.",
                        error={"code": "validation_error", "message": "返回记录与靶点名称或编号不符，请核对后重试。"})
                    return result
                service_status = search_result.get("status")
                if not isinstance(service_status, str):
                    service_status = "resolved" if service_results else "not_found"
                service_statuses.append(service_status)
                if isinstance(search_result.get("retryable"), bool):
                    service_retryabilities.append(search_result["retryable"])
                for service_evidence in search_result.get("evidence", []):
                    normalized_evidence = self._service_evidence(service_evidence)
                    if (
                        normalized_evidence is not None
                        and normalized_evidence not in evidence
                    ):
                        evidence.append(normalized_evidence)
                for warning in search_result.get("warnings", []):
                    if isinstance(warning, str) and warning not in result.setdefault(
                        "warnings", []
                    ):
                        result["warnings"].append(warning)
                for step in search_result.get("lookup_path", []):
                    if isinstance(step, str) and step not in lookup_path:
                        lookup_path.append(step)
                for target in service_results:
                    if isinstance(target, dict):
                        target = {**target, "source_query": search_query}
                        target_id = target.get("target_id", target.get("id"))
                        if target_id not in (None, ""):
                            if target_id in seen_target_ids:
                                continue
                            seen_target_ids.add(target_id)
                        recommended_structures = [
                            dict(structure)
                            for structure in target.get("recommended_structures", [])
                            if isinstance(structure, dict)
                        ]
                        if resolution_limit is not None and target_id in (None, ""):
                            # Authoritative accession lookups carry the full cached list inline.
                            if (target.get("structure_evidence_status") == "fresh"
                                    and target.get("structures_stale") is False
                                    and target.get("structure_count") == len(recommended_structures)
                                    and isinstance(target.get("recommended_structures"), list)):
                                target["searched_structure_count"] = len(recommended_structures)
                                recommended_structures, target["comparable_structure_count"] = resolution_preview(
                                    recommended_structures, resolution_limit)
                            else:
                                recommended_structures = []
                                result["warnings"].append("未取得完整结构列表，无法核对分辨率排序。")
                        if include_structures and target_id not in (None, ""):
                            try:
                                structure_payload = service.get_target_structures(
                                    int(target_id)
                                )
                                structures = structure_payload["structures"]
                                if not isinstance(structures, list):
                                    raise ValueError("Invalid structure list")
                                if resolution_limit is not None:
                                    target['searched_structure_count'] = len(structures)
                                    structures, target['comparable_structure_count'] = resolution_preview(structures, resolution_limit)
                                elif named_comparison and len(structures) > 20:
                                    # For an identity comparison retain an actual example of each
                                    # structure type, even when all predicted rows follow the PDBs.
                                    examples = {}
                                    for structure in structures:
                                        if isinstance(structure, dict):
                                            examples.setdefault(structure.get("structure_type"), structure)
                                    structures = list(examples.values())
                                    result["warnings"].append(
                                        f"{target.get('gene_symbol', search_query)} 共 {len(structure_payload['structures'])} "
                                        "条结构记录，比较结果中每种结构类型展示一条。")
                                elif len(structures) > 20:
                                    result.setdefault("warnings", []).append("structure_list_truncated")
                                recommended_structures = [
                                    dict(structure)
                                    for structure in structures[:20]
                                    if isinstance(structure, dict)
                                ]
                            except Exception:
                                if resolution_limit is not None:
                                    recommended_structures = []
                                    result["warnings"].append("读取结构列表失败，无法核对分辨率排序。")
                                else:
                                    result.setdefault("warnings", []).append(
                                        f"Could not load structures for target {target_id}.")
                        target["recommended_structures"] = self._guard_structure_freshness(
                            target,
                            recommended_structures,
                            result.setdefault("warnings", []),
                        )
                        for provenance in self._target_evidence(target):
                            if provenance not in evidence:
                                evidence.append(provenance)
                    targets.append(target)

            result["lookup_path"] = lookup_path
            result["evidence"] = evidence
            result["quality"] = {
                "status": "complete",
                "service_statuses": service_statuses,
            }
            if batch_functions:
                result['quality']['accession_functions'] = accession_functions

            if not targets and not batch_functions:
                if any(status == "ambiguous" for status in service_statuses):
                    result["status"] = "ambiguous"
                    result["quality"]["status"] = "partial"
                    result["message"] = "Target search requires clarification."
                    result["error"] = {
                        "code": "validation_error",
                        "message": result["message"],
                    }
                    result["formatted"] = (
                        "## Target database search results\n\n"
                        f"Query keywords: `{', '.join(searched)}`\n\n"
                        "The authoritative lookup was ambiguous. Please provide a "
                        "gene symbol, UniProt accession, or organism to clarify the target."
                    )
                    return result
                if any(
                    status in {"unavailable", "partial"}
                    for status in service_statuses
                ):
                    result["status"] = "unavailable"
                    result["quality"]["status"] = "partial"
                    result["quality"]["retryable"] = (
                        any(service_retryabilities)
                        if service_retryabilities
                        else True
                    )
                    result["message"] = "Target search is temporarily unavailable."
                    result["error"] = {
                        "code": "provider_error",
                        "message": result["message"],
                    }
                    result["formatted"] = (
                        "## Target database search results\n\n"
                        f"Query keywords: `{', '.join(searched)}`\n\n"
                        "The authoritative lookup could not be completed because a "
                        "provider is unavailable. This is not a conclusive zero-match result."
                    )
                    return result
                result["success"] = True
                result["status"] = "not_found"
                result["message"] = "No matching targets found"
                authoritative_checked = any(
                    step in {"UniProt", "RCSB_PDB", "AlphaFold", "authoritative"}
                    for step in lookup_path
                )
                no_match_text = (
                    "No matching target was found in the local database or the "
                    "authoritative sources checked."
                    if authoritative_checked
                    else "No matching target records were found in the local database."
                )
                result["formatted"] = (
                    "## Target database search results\n\n"
                    f"Query keywords: `{', '.join(searched)}`\n\n"
                    f"{no_match_text}"
                )
                return result

            partial = any(
                status in {"ambiguous", "unavailable", "partial", "not_found"}
                for status in service_statuses
            ) or any(
                isinstance(target, dict) and bool(target.get("stale"))
                for target in targets
            ) or ("structure_list_truncated" in result["warnings"]
                  and not canonical_target_identifier(query)) or (
                resolution_limit is not None and any('searched_structure_count' not in t for t in targets))
            if isinstance(query, str) and re.search(r'分辨率|\bresolution\b', query, re.I):
                if any(structure.get('structure_type') == 'experimental' and structure.get('resolution') is None
                       for target in targets if isinstance(target, dict)
                       for structure in target.get('recommended_structures', [])):
                    partial = True
                    result['warnings'].append('structure_resolution_missing')
            if include_function and not batch_functions and any(
                    not isinstance(row.get('function'), str) or not row['function'].strip()
                    for row in targets if isinstance(row, dict)):
                partial = True
                result['warnings'].append('function_annotation_missing')
                # A verified record can lack an annotation. Use the same typed
                # limitation as a batch without promoting the lookup to success.
                if len(targets) == 1 and service_statuses == ['resolved']:
                    row = targets[0]
                    accession = row.get('uniprot_id')
                    if (_verified_record(row, accession)
                            and (not row.get('gene_symbol') or not canonical_target_identifier(search_queries[0])
                                 or canonical_target_identifier(row['gene_symbol']) == search_queries[0])):
                        result['quality']['accession_functions'] = [
                            dict(accession=accession, status='missing_annotation')]
            if batch_functions and any(item['status'] != 'annotated' for item in accession_functions):
                partial = True
            if partial:
                result["status"] = "partial"
                result["quality"]["status"] = "partial"
                warning = "partial_authoritative_results"
                if warning not in result["warnings"]:
                    result["warnings"].append(warning)
            else:
                result["status"] = "resolved"

            lines = [
                "## Target database search results",
                "",
                f"Query keywords: `{', '.join(searched)}`",
                f"Matched targets: {len(targets)}",
                "",
            ]

            for index, target in enumerate(targets, 1):
                if not isinstance(target, dict):
                    lines.append(f"### {index}. {target}")
                    lines.append("")
                    continue
                gene = target.get("gene_symbol", "N/A")
                protein = target.get("protein_name", "N/A")
                uniprot = target.get("uniprot_id", "N/A")
                organism = target.get("organism", "N/A")
                struct_count = target.get("structure_count", 0)
                structure_evidence_status = target.get("structure_evidence_status")
                structures_unavailable = structure_evidence_status == "unavailable"
                has_exp = (
                    "unknown"
                    if structures_unavailable
                    else "yes"
                    if target.get("has_experimental_structure")
                    else "no"
                )
                has_af = (
                    "unknown"
                    if structures_unavailable
                    else "yes"
                    if target.get("has_alphafold_structure")
                    else "no"
                )
                match_reason = target.get("match_reason", "")
                recommended_structures = target.get("recommended_structures", [])

                lines.append(f"### {index}. {gene} ({protein})")
                lines.append(f"- UniProt: {uniprot}")
                lines.append(f"- Organism: {organism}")
                lines.append(
                    f"- Structure count: {'unknown' if structures_unavailable else struct_count}"
                )
                if structure_evidence_status:
                    lines.append(
                        f"- Structure evidence: {structure_evidence_status}"
                    )
                lines.append(
                    f"- Experimental structure: {has_exp} | AlphaFold: {has_af}"
                )
                lines.append(f"- Match source: {match_reason}")
                if recommended_structures:
                    lines.append("- Structure examples:" if named_comparison else "- Recommended structures:")
                    for structure in recommended_structures:
                        structure_id = structure.get("structure_id", "N/A")
                        source = structure.get("source", "N/A")
                        recommendation = structure.get(
                            "recommendation_level", "unrated"
                        )
                        lines.append(
                            f"  - {structure_id} ({source}; {recommendation})"
                        )
                        ligands = structure.get("ligand_ids")
                        if isinstance(ligands, list) and all(isinstance(value, str) for value in ligands):
                            ligand_text = ", ".join(ligands) if ligands else "none recorded"
                        else:
                            ligand_text = "unavailable"
                        lines.append(f"    Ligand IDs: {ligand_text}; pocket role not verified.")
                elif structures_unavailable:
                    lines.append("- Recommended structures: unavailable")
                else:
                    lines.append("- Recommended structures: none recorded")
                lines.append("")

            # Preserve the matched rows as evidence, but never advertise a
            # partial or stale authoritative lookup as a complete success.
            result["success"] = not partial
            result["data"] = targets
            result["formatted"] = "\n".join(lines)
            result["message"] = (
                f"Found {len(targets)} matching targets; results are partial."
                if partial
                else f"Found {len(targets)} matching targets"
            )

        except Exception:
            logger.error("Target database search failed")
            result["message"] = "Target search is temporarily unavailable."
            result["status"] = "unavailable"
            result["quality"] = {"status": "partial", "service_statuses": []}
            result["error"] = {
                "code": "provider_error",
                "message": result["message"],
            }

        return self._bound_observation(result)

    @staticmethod
    def _bound_observation(result: dict[str, Any]) -> dict[str, Any]:
        """Keep large family lookups usable without claiming completeness.

        Broad queries can legitimately return many target rows and structure
        previews. If the serialized producer envelope is too large for the
        decision boundary, retain target identities without structure previews,
        mark the result partial, and explain the projection.
        A later exact-subtype lookup can retrieve the full evidence set.
        """
        def size(value: dict[str, Any]) -> int:
            return len(json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8"))

        planning = {key: value for key, value in result.items()
                    if key not in {'formatted', 'evidence'}}
        planning['data'] = target_planning_data(result.get('data'))
        # Compatibility normalization retains an additional raw diagnostic
        # snapshot for failures/partial results. Reserve that space before
        # normalization rather than turning valid partial evidence invalid.
        evidence_budget = (_TARGET_EVIDENCE_BUDGET if result.get('success') is True
                           else _TARGET_PARTIAL_EVIDENCE_BUDGET)
        if (size(result) <= evidence_budget
                and size(planning) <= _TARGET_OBSERVATION_BUDGET):
            return result

        targets = result.get("data")
        if not isinstance(targets, list):
            targets = []

        def bounded_text(value: Any) -> Any:
            if isinstance(value, str) and len(value) > 256:
                return value[:253] + "..."
            return value

        compacted: list[dict[str, Any]] = []
        for target in targets[:5]:
            if not isinstance(target, dict):
                continue
            compacted.append({
                field: bounded_text(target[field])
                for field in (
                    "gene_symbol", "target_name", "protein_name", "uniprot_id",
                    "organism", "source", "source_record_id", "match_reason",
                )
                if field in target
            })

        result["data"] = compacted
        result["formatted"] = (
            "## Target database search results\n\n"
            f"Query keywords: `{', '.join(str(result.get('query', '')).splitlines())}`\n\n"
            f"Matched targets: {len(compacted)}\n\n"
            "The family lookup returned a bounded partial view. One compact "
            "target summary is shown per target; structure details are omitted. "
            "Specify an exact subtype "
            "for the complete structure evidence."
        )
        warnings = result.setdefault("warnings", [])
        if "target_search_output_bounded" not in warnings:
            warnings.append("target_search_output_bounded")
        quality = result.setdefault("quality", {})
        quality["status"] = "partial"
        quality["bounded_output"] = True
        quality["matched_target_count"] = len(targets)
        quality["truncated_target_count"] = max(0, len(targets) - len(compacted))
        quality["requires_exact_subtype"] = len(targets) > len(compacted)
        quality["structure_preview_limit"] = 0
        quality["target_text_limit"] = 256
        source_ids = {
            target.get("source_record_id")
            for target in compacted
            if target.get("source_record_id")
        }
        evidence = result.get("evidence")
        if isinstance(evidence, list):
            selected = [entry for entry in evidence
                        if isinstance(entry, dict) and entry.get("id") in source_ids]
            result["evidence"] = (selected or evidence)[:len(compacted)]
            quality["evidence_preview_limit"] = 1
        result["success"] = False
        result["status"] = "partial"
        result["message"] = (
            f"Found {len(compacted)} matching targets; results are partial "
            "because the family lookup exceeded the response boundary."
        )

        return result

    @staticmethod
    def _guard_structure_freshness(
        target: dict[str, Any],
        structures: list[dict[str, Any]],
        warnings: list[str],
    ) -> list[dict[str, Any]]:
        """Keep stale structures visible as evidence, never as docking inputs."""
        target_structures_stale = target.get("structures_stale") is True
        for structure in structures:
            if not (target_structures_stale or structure.get("stale") is True):
                continue
            structure["docking_recommended"] = False
            structure["suitable_for_direct_docking"] = False
            warning = "stale_structure_excluded_from_docking"
            if warning not in warnings:
                warnings.append(warning)
        return structures

    @staticmethod
    def _service_evidence(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict) or not isinstance(value.get("source"), str):
            return None
        allowed_fields = (
            "source",
            "id",
            "source_record_id",
            "url",
            "retrieved_at",
            "expires_at",
            "stale",
            "status",
        )
        return {
            field: value[field]
            for field in allowed_fields
            if field in value
            and (
                value[field] is None
                or isinstance(value[field], (str, bool, int, float))
            )
        }

    @staticmethod
    def _target_evidence(target: dict[str, Any]) -> list[dict[str, Any]]:
        evidence: list[dict[str, Any]] = []
        source = target.get("source")
        record_id = target.get("source_record_id")
        if isinstance(source, str) and isinstance(record_id, str):
            evidence.append(
                {
                    "source": source,
                    "id": record_id,
                    "url": target.get("source_url"),
                    "retrieved_at": target.get("target_retrieved_at", target.get("retrieved_at")),
                    "expires_at": target.get("target_expires_at", target.get("expires_at")),
                    "stale": bool(target.get("target_stale", target.get("stale"))),
                }
            )
        for structure in target.get("recommended_structures") or []:
            if not isinstance(structure, dict):
                continue
            structure_source = structure.get("source")
            structure_id = structure.get("structure_id")
            if not isinstance(structure_source, str) or not isinstance(
                structure_id, str
            ):
                continue
            evidence.append(
                {
                    "source": structure_source,
                    "id": structure_id,
                    "url": structure.get("source_url"),
                    "retrieved_at": structure.get(
                        "retrieved_at", target.get("structures_retrieved_at")
                    ),
                    "expires_at": structure.get(
                        "expires_at", target.get("structures_expires_at")
                    ),
                    "stale": bool(
                        structure.get(
                            "stale",
                            target.get("structures_stale", target.get("stale")),
                        )
                    ),
                }
            )
        return evidence

    def _search_queries(self, query: Any) -> list[str]:
        queries: list[str] = []

        def add(value: Any) -> None:
            if value is None:
                return
            text = str(value).strip()
            text = canonical_target_identifier(text) or text
            if text and text not in queries:
                queries.append(text)

        def collect(value: Any) -> None:
            if isinstance(value, str):
                labelled = list(_LABELLED_ACCESSION.finditer(value))
                if (len(labelled) != len(_ACCESSION_LABEL.findall(value))
                        or _QUALIFIED_LOOKUP.search(value)
                        or (labelled and re.search(
                            r"(?:和|及|与|、|/|\band\b|\bor\b)\s*$",
                            value[:labelled[0].start()], re.I))):
                    add(value)
                    return
                accessions = []
                accession_spans = set()
                for match in labelled:
                    accessions.append(match[1])
                    accession_spans.add(match.span(1))
                    position = match.end()
                    while join := _ACCESSION_JOIN.match(value, position):
                        position = join.end()
                        if _ACCESSION_LABEL.match(value, position):
                            break  # The outer loop handles the next label.
                        following = _NEXT_ACCESSION.match(value, position)
                        if following:
                            accessions.append(following[1])
                            accession_spans.add(following.span(1))
                            position = following.end()
                        else:
                            # Unknown list members (including Chinese names)
                            # and dangling joins must not silently disappear.
                            add(value)
                            return
                short_lookup = _ACCESSION_LOOKUP.fullmatch(value.strip())
                if short_lookup:
                    add(short_lookup[1].upper())
                    return
                if accessions:
                    # Check occurrences, not only valid token values: an
                    # accession embedded in a malformed token must also be
                    # accounted for, even if it repeats an extracted value.
                    all_mentions = {match.span() for match in re.finditer(_ACCESSION, value, re.I)}
                    if all_mentions != accession_spans:
                        add(value)
                        return
                    for accession in accessions:
                        add(accession.upper())
                    return
                add(value)
                return
            if isinstance(value, dict):
                add(_record_keyword(value))
                return
            if isinstance(value, (list, tuple)):
                for item in value:
                    collect(item)

        collect(query)
        return queries
