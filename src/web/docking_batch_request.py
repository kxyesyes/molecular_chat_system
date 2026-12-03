"""Read a whole batch docking request before preparing any ligand."""

import re
import sqlite3
from dataclasses import dataclass, replace

from src.agent.contracts.docking_intent import LIGAND_LIST_LABEL
from src.molecular_design.chemistry import canonicalize_smiles
from src.web.docking_request import OwnedDockingStructureEvidence, assess_docking_request_text
from src.web.scientific_references import view_reference


_CHINESE = re.compile(
    r"(?:请(?:帮我)?\s*)?(?:把|将|用|使用)\s*(?P<body>[\s\S]+?)"
    r"\s*(?:进行|做)?(?:一次)?(?:分子)?对接"
    r"(?:[。，；,;]\s*使用共晶配体定义口袋)?[。.!！]?",
    re.IGNORECASE,
)
_ENGLISH = re.compile(
    r"(?:please\s+)?dock\s+(?P<body>[\s\S]+?)[.!]?", re.IGNORECASE | re.ASCII,
)
_TARGET_LINK = re.compile(
    r"(?:与|到|针对)|和(?=\s*(?:PDB|[1-9][a-z0-9]{3}\s*$|刚才|上次|之前|上述|当前))"
    r"|\s+(?:against|with|to)\s+", re.I,
)
_SEPARATOR = re.compile(r"\s*(?:、|，|,|和|以及|\band\b|\r?\n)\s*", re.I | re.ASCII)
_CANDIDATE = re.compile(r"(?:候选(?:分子)?|candidates?\b)\s*#?\s*", re.I | re.ASCII)
_PDB = re.compile(r"(?:PDB\s*[:：]?\s*)?([1-9][a-z0-9]{3})", re.I | re.ASCII)
_PREVIOUS = re.compile(
    r"(?:刚才|上次|之前|上述|当前|刚查到)(?:的)?(?:实验)?(?:受体|结构)"
    r"|(?:the\s+)?(?:previous|current|last)\s+receptor", re.I | re.ASCII,
)
_SMILES = re.compile(r"[A-Za-z0-9@+\-\[\]()=#\\/%.*:$]+", re.ASCII)
_MISSING_RECEPTOR = "请提供本批次使用的一个实验受体 PDB 编号。"

_PICK = re.compile(r"(?:请)?(?:只)?选(?:择)?\s*(?P<body>.+?)(?:[，,]?\s*(?:进行|做|拿去)?对接)?[。.!！]?")
_LIST_SOURCE = re.compile(r"(?:本批|这批|刚才)?(预检(?:清单|报告)?|生成(?:的)?卡片)(?:里|中|那份)?的?\s*")
_ORDINAL = re.compile(r"(?:" + _CANDIDATE.pattern + r"|第\s*)?([0-9]{1,4})\s*(?:项|个|号)?", re.I | re.ASCII)
_SOURCE_REPLY = re.compile(r"(?:用|选)?(预检|生成(?:卡片)?|卡片)(?:那份|那批|清单)?[。.!！]?")


@dataclass(frozen=True)
class PreflightSelection:
    ordinals: tuple
    pdb: str
    source: str
    reference: dict | None
    unselected_collections: bool

    def resolve(self, current, references, structure_context, max_ligands):
        """Return the ordered batch and reusable SDFs, or None to ask which list."""
        if self.source == "changed":
            raise ValueError("候选卡片选择已更改，请重新指定清单和编号。")
        if self.source == "auto" and (self.reference or self.unselected_collections):
            if self.reference and (references is None or not references.get(self.reference, session_id=current.owner)):
                raise ValueError("生成卡片引用已失效，请重新指定清单和编号。")
            return None
        if len(self.ordinals) > max_ligands:
            raise ValueError(f"本次批量对接最多支持 {max_ligands} 个配体，请缩短清单。")
        pdb = (_previous_pdb(structure_context, references, current.owner)
               if _PREVIOUS.fullmatch(self.pdb) else self.pdb or current.pdb)
        if not pdb:
            raise ValueError(_MISSING_RECEPTOR)
        if self.source == "cards":
            candidates = _confirmed_candidates(self.reference, references, current.owner)
            rows = _candidate_rows(self.ordinals, candidates)
            return dict(pdb_id=pdb, ligands=rows), {}
        if current.pdb and pdb != current.pdb:
            raise ValueError(f"本批预检使用受体 {current.pdb}，请核对受体和清单。")
        verified = {i: result for i, _, result in current.rows}
        prepared = {}
        for i in self.ordinals:
            if i not in verified:
                raise ValueError(f"本批预检清单中没有候选 {i}，请核对编号。")
            if i in prepared:
                raise ValueError(f"候选 {i} 重复，请核对编号。")
            if not verified[i]["ok"]:
                raise ValueError(f"候选 {i} 未通过本批预检，请重新选择。")
            prepared[i] = verified[i]
        rows = [dict(ordinal=i, smiles=result["canonical_smiles"]) for i, result in prepared.items()]
        return dict(pdb_id=pdb, ligands=rows), prepared


def read_preflight_selection(query, current, reference, *, unselected_collections=False):
    """Recognize an explicit numbered batch, or an answer about its source."""
    if len(query) > 16384 or not current.rows:
        return None
    text = query.strip()
    if current.pending_selection and (reply := _SOURCE_REPLY.fullmatch(text)):
        pending = current.pending_selection
        source = "preflight" if reply[1] == "预检" else "cards"
        if pending.reference != reference or pending.unselected_collections != unselected_collections:
            source = "changed"
        return replace(pending, source=source)
    match = _CHINESE.fullmatch(text) or _ENGLISH.fullmatch(text) or _PICK.fullmatch(text)
    if not match:
        return None
    parts = _TARGET_LINK.split(match["body"], maxsplit=1)
    receptor = parts[1].strip() if len(parts) == 2 else ""
    pdb = _PDB.fullmatch(receptor)
    if receptor and not pdb and not _PREVIOUS.fullmatch(receptor):
        return None
    body = re.sub(r"(?:分别|都|一起|拿去)\s*$", "", parts[0]).strip()
    label = _LIST_SOURCE.match(body)
    source = "auto"
    if label:
        source = "preflight" if label[1].startswith("预检") else "cards"
        body = body[label.end():]
    numbers = [_ORDINAL.fullmatch(item) for item in _SEPARATOR.split(body)]
    if len(numbers) < 2 or not all(numbers):
        return None
    return PreflightSelection(tuple(int(m[1]) for m in numbers), pdb[1].upper() if pdb else receptor,
                              source, reference, unselected_collections)


def _previous_pdb(structure_context, references, session_id):
    if not structure_context or references is None:
        raise ValueError(_MISSING_RECEPTOR)
    evidence = OwnedDockingStructureEvidence(references.store)
    try:
        _, observation = evidence._current(structure_context, session_id)
    except (ValueError, TypeError, KeyError, sqlite3.Error):
        raise ValueError(_MISSING_RECEPTOR) from None
    offered = [entry.get("structure_id") for target in observation["data"]
               for entry in target.get("recommended_structures", [])]
    if len(offered) != 1 or not re.fullmatch(r"[1-9][A-Z0-9]{3}", offered[0] or ""):
        raise ValueError(_MISSING_RECEPTOR)
    # The coordinator will authenticate this ID before preparation, just as
    # for an explicitly named PDB. Never select the first of multiple offers.
    return offered[0]


def _confirmed_candidates(reference, references, session_id):
    view = references.get(reference, session_id=session_id) if references is not None else None
    if not view:
        raise ValueError("请先选择当前会话中已确认的候选集合。")
    # Later collections can use cumulative card numbers in the original message
    # and local numbers when restored alone. A pointer cannot distinguish them.
    snapshot = references.store.get_scientific_report_snapshot(
        reference["trace_id"], session_id=session_id, references=[view_reference(view)])
    if not snapshot:
        raise ValueError("请重新选择已确认的候选集合，或直接填写配体 SMILES。")
    collections = snapshot["run"]["metadata"]["scientific_presentations"]
    generated = [entry for entry in snapshot["latest"].values()
                 if entry["tool_name"] == "llm_molecular_generator"
                 and entry["status"] in {"succeeded", "partial"}]
    if len(collections) != 1 or len(generated) != 1:
        raise ValueError("此轮包含多个候选集合，无法确定卡片编号。请按所需顺序填写配体 SMILES。")
    return view["ordered_candidates"]


def _candidate_rows(ordinals, candidates):
    rows = []
    for index, ordinal in enumerate(ordinals, 1):
        if not 1 <= ordinal <= len(candidates):
            raise ValueError(f"当前确认的集合中没有候选 {ordinal}，请核对第 {index} 项。")
        if any(row["ordinal"] == ordinal for row in rows):
            raise ValueError(f"第 {index} 项的候选 {ordinal} 重复，请核对清单。")
        item = candidates[ordinal - 1]["candidate"]["canonical_smiles"]
        rows.append(dict(ordinal=ordinal, smiles=_checked_smiles(item, index)))
    return rows


def _checked_smiles(item, index):
    if not _SMILES.fullmatch(item):
        raise ValueError(f"第 {index} 项不是完整的 SMILES，请核对后重新提交清单。")
    try:
        return canonicalize_smiles(item)
    except ValueError:
        raise ValueError(f"第 {index} 项的 SMILES 无效，请核对后重新提交清单。") from None


def parse_batch_request(query, *, reference, references, session_id, structure_context, max_ligands):
    """Return (PDB, ordered ligand rows), None for other actions, or a clarification."""
    if not isinstance(query, str) or len(query) > 16384:
        return None
    text = query.strip()
    match = _CHINESE.fullmatch(text) or _ENGLISH.fullmatch(text)
    if not match:
        return None
    parts = _TARGET_LINK.split(match["body"], maxsplit=1)
    ligand_text = re.sub(r"(?:分别|都|一起)\s*$", "", parts[0]).strip()
    items = _SEPARATOR.split(ligand_text)
    if len(items) < 2:
        return None
    if len(parts) == 1 and assess_docking_request_text(
            text, enabled=True, enable_tools=True)["assessed"]:
        return None
    if len(items) > max_ligands:
        raise ValueError(f"本次批量对接最多支持 {max_ligands} 个配体，请缩短清单。")

    receptor = parts[1].strip() if len(parts) == 2 else ""
    pdb = _PDB.fullmatch(receptor)
    if pdb:
        pdb_id = pdb[1].upper()
    elif _PREVIOUS.fullmatch(receptor):
        pdb_id = _previous_pdb(structure_context, references, session_id)
    else:
        raise ValueError(_MISSING_RECEPTOR)

    if _CANDIDATE.match(items[0]):
        candidates = _confirmed_candidates(reference, references, session_id)
        ordinals = []
        for index, item in enumerate(items, 1):
            number = _CANDIDATE.sub("", item, count=1) if _CANDIDATE.match(item) else item
            if not re.fullmatch(r"[0-9]{1,4}", number):
                raise ValueError(f"第 {index} 项需要填写完整的候选序号。")
            ordinals.append(int(number))
        return pdb_id, _candidate_rows(ordinals, candidates)

    rows = []
    for index, item in enumerate(items, 1):
        if label := LIGAND_LIST_LABEL.match(item):
            item = item[label.end():]
        rows.append({"ordinal": index, "smiles": _checked_smiles(item, index)})
    return pdb_id, rows
