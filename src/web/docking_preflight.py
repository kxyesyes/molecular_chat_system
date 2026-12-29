"""Socket-local ligand checks. The model selects a policy, never scientific inputs."""
import asyncio
from dataclasses import dataclass, field, replace
import re
import time

from src.agent.contracts.docking_intent import LIGAND_LIST_LABEL
from src.agent.persistence.redaction import contains_secret_material
from src.docking import chat_preparation
from src.system.model_lifecycle import finish_on_cancel
from .docking_batch_request import PDB_TOKEN, STOP_GUIDE, PreflightSelection, review_docking, review_stop


_PDB = re.compile(PDB_TOKEN, re.I | re.ASCII)
# Read whole list entries, including misspelled or malformed structures.
_TOKEN = re.compile(r"(?:(?=[!-~])[^,;])+")
_JOIN = re.compile(r"\s*(?:、|，|,|以及|和|\band\b)\s*", re.I)
_SEPARATOR = re.compile(_JOIN.pattern + r"|\s+", re.I)
_OPAQUE_LABEL = re.compile(r"[\w.\\/-]*[A-Za-z0-9][\w.\\/-]*")
_TRAILING_RECEPTOR = re.compile(
    r"(?:\s*[,，]?\s*(?:与|和|针对)|\s+(?:for|against|with)\b)\s*"
    r"(?:PDB\s*[:：]?\s*)?[1-9][a-z0-9]{3}(?:\s*(?:进行)?(?:分子)?对接)?$", re.I)
_RECEPTOR_CLAUSE = re.compile(
    r"\s*[,，]?\s*(?:(?:和|与|针对)\s*(?:受体|靶点)|(?:与|针对)\s*[^、,，；;。!?！？\n]+?对接"
    r"|\b(?:against|with)\s+)", re.I)
_SMILES = re.compile(r"(?:\[[^\[\]]+\]|Br|Cl|[BCNOPSFIHbcnops0-9@+\-()=#\\/%.*:$])+")
_DOMAIN = re.compile(r"配体|(?<!氢键)受体|对接|预检|dock|ligand|preflight|receptor|PDB", re.I)
_STAGES = {
    "embedding": "未能生成初始三维构象",
    "force_field_parameters": "缺少所需的 MMFF94 力场参数",
    "optimization": "MMFF94 优化未在 200 步内返回收敛结果",
    "geometry": "优化后的三维坐标未通过几何检查",
    "structure_check": "优化后结构与输入结构未通过一致性检查",
    "sdf_readback": "导出的 SDF 读回后未通过结构或几何一致性检查",
    "LIGAND_INPUT_INVALID": "输入超出单个配体可接受的结构范围",
    "PREPARATION_TIMEOUT": "制备超时",
}


@dataclass(frozen=True)
class PreflightReport:
    pdb: str
    text: str
    inputs: tuple[str, ...]


@dataclass(frozen=True)
class LigandNote:
    ligands: str | None
    note: str


@dataclass
class LigandPreflight:
    owner: str
    pdb: str
    inputs: tuple
    # Entries contain original row numbers and private SDFs, never model output.
    rows: list = field(default_factory=list)
    input_error: str = ""
    previous_report: PreflightReport | None = None
    ordinals: tuple = ()
    pending_selection: PreflightSelection | None = None

    def last_checked_report(self):
        if self.rows:
            return PreflightReport(self.pdb, self.report(), tuple(raw for _, raw, _ in self.rows))
        return self.previous_report

    def skipped(self):
        return [dict(ordinal=i, reason=_STAGES.get(result.get("stage", result.get("code")),
                                                 "制备未完成，未取得更具体的原因"))
                for i, _, result in self.rows if not result["ok"]]

    def report(self):
        reasons = {r["ordinal"]: r["reason"] for r in self.skipped()}
        return "\n".join(f"候选 {i} · {raw} · " + (
            "通过" if result["ok"] else reasons[i])
            for i, raw, result in self.rows)


def receptor_ids(query):
    return {match.upper() for match in _PDB.findall(query)}


def _possible_note_field(field):
    # An opaque identifier, filename or structure must stay in the list,
    # even when the model includes it in a longer quoted instruction.
    text = field.strip()
    return bool(text and not _OPAQUE_LABEL.fullmatch(text)
                and all(token[0].isalpha() and not _SMILES.fullmatch(token[0])
                        for token in _TOKEN.finditer(text)))


def _may_have_note(query):
    """A second read can only help after two intact rows and an ambiguous boundary."""
    rows = 0
    for field in re.split(r'[,，；;。！？!?\n]', _labelled_fields(query)):
        entries = _SEPARATOR.split(field.strip())
        if not all(_SMILES.fullmatch(entry) for entry in entries):
            return rows >= 2 and _possible_note_field(field)
        rows += len(entries)
    return False


def _list_label(query):
    """Locate a field, retaining earlier row-like text even if a later label is valid."""
    labels = LIGAND_LIST_LABEL.finditer(query)
    first = next(labels, None)
    if not first:
        return None
    for later in labels:
        prefix = query[first.end():later.start()]
        sentence = re.split(r'[。！？!?\n]|\.(?=\s)', prefix, maxsplit=1)
        if (len(sentence) != 2 or first[0].rstrip().endswith((':', '：'))
                or len(sentence[0].split()) < 2 or _JOIN.search(sentence[0])
                or not all(word.isalpha() for word in sentence[0].split())
                or not _possible_note_field(sentence[0])):
            break
        first = later
    return first


def bind_ligand_note(query, ligands, note, owner, previous, max_ligands):
    """Pi can quote an instruction. The server owns every row before that suffix."""
    label = _list_label(query)
    note = note.strip().rstrip('。.!！?？').rstrip()
    invalid = '请把完整配体清单单独列出，并另起一句写预检要求。'
    if not label or not note or receptor_ids(note) or any(c in note for c in '、；;\r\n'):
        raise ValueError(invalid)
    if not all(_possible_note_field(field) for field in re.split('[，,]', note)):
        raise ValueError(invalid)
    remainder = query[label.end():].strip().rstrip('。.!！?？').rstrip()
    if not remainder.endswith(note):
        raise ValueError(invalid)
    prefix = remainder[:-len(note)].rstrip(' \t')
    if not prefix or prefix[-1] not in '，,；;。！？!?\n':
        raise ValueError(invalid)
    source = prefix[:-1].strip()
    if (not source or any(ch in source for ch in '；;。!?！？\n')
            or ligands is not None and ligands != source):
        raise ValueError(invalid)
    entries = tuple(_SEPARATOR.split(source))
    if len(entries) < 2:
        raise ValueError('请提供完整的多配体清单。')
    # Only a receptor occupying its own field before the list supplies a PDB.
    # A narrative prefix can mention the old receptor while replacing its batch.
    prefix = query[:label.start()].strip().rstrip('，,；;：:').strip()
    prefix = re.split(r'[，,。；;！？!?\n]', prefix)[-1].strip()
    receptor = re.fullmatch(r'(?:受体\s*[:：]?\s*)?(?:PDB\s*[:：]?\s*)?([1-9][A-Z0-9]{3})\s*(?:的)?',
                            prefix, re.I)
    list_pdbs = {receptor[1].upper()} if receptor else set()
    return _validated_batch(owner, receptor_ids(query), entries, previous, max_ligands, list_pdbs=list_pdbs)


def _validated_batch(owner, pdbs, inputs, previous, max_ligands, *, list_pdbs=None):
    if len(inputs) > max_ligands:
        raise ValueError(f"本次最多可预检 {max_ligands} 个配体。")
    if len(pdbs) > 1:
        raise ValueError("请为这批配体指定一个受体。")
    for ordinal, entry in enumerate(inputs, 1):
        if not _SMILES.fullmatch(entry):
            raise ValueError(f"第 {ordinal} 项不是完整的 SMILES，请核对后重新提交清单。")
    pdb = next(iter(pdbs if list_pdbs is None else list_pdbs), "")
    if previous and previous.owner == owner and (pdb, inputs) == (previous.pdb, previous.inputs):
        return replace(previous, ordinals=(), pending_selection=None, rows=[(i, raw, result)
                       for i, (_, raw, result) in enumerate(previous.rows, 1)])
    prior = previous.last_checked_report() if previous and previous.owner == owner else None
    return LigandPreflight(owner, pdb, inputs, previous_report=prior)


def _labelled_fields(query):
    """Find a data field. Mentioning ligands in prose is not a replacement list."""
    label = _list_label(query)
    if not label:
        return ''
    body = query[label.end():].strip().rstrip('。.!！')
    # A field delimiter, even before a badly formed row, is binding.
    if label[0][-1].isspace() or label[0].endswith((':', '：')) or '、' in body:
        return body
    # Keep unspaced structures, filenames, and identifiers after empty fields.
    if any(_OPAQUE_LABEL.fullmatch(part) or _SMILES.fullmatch(part) for part in _JOIN.split(body)):
        return body
    return ''


def quoted_list(query, fields, *, separator=_SEPARATOR):
    """Validate a contiguous, complete list copied from this user message."""
    invalid = '请重新提供完整的新配体清单，并核对本轮指定的受体。'
    source = fields.ligands
    if not source or source != source.strip() or query.count(source) != 1:
        raise ValueError(invalid)
    before, _, after = query.partition(source)
    # Reject a quotation beginning or ending inside a structure or a delimited list.
    for edge in (before[-1:], after[:1]):
        if edge and edge.isascii() and not edge.isspace() and edge not in ',;:!?."\'':
            raise ValueError(invalid)
    if before.rstrip().endswith('、') or after.lstrip().startswith('、'):
        raise ValueError(invalid)
    # A comma can separate instructions, but an adjoining opaque field is still a row.
    for side, last in ((before, True), (after, False)):
        adjacent = re.split(r'[,，;；。！？!?\n]|\.(?=\s|$)', side)
        if len(adjacent) > 1 and (not adjacent[-1].strip() if last else not adjacent[0].strip()):
            token = adjacent[-2 if last else 1].strip()
            if token and _OPAQUE_LABEL.fullmatch(token) and not _PDB.fullmatch(token):
                raise ValueError(invalid)
    pdbs = receptor_ids(query)
    if receptor_ids(source) or pdbs != ({fields.pdb.upper()} if fields.pdb else set()):
        raise ValueError(invalid)
    # Validate whole unquoted fields, not isolated words in the surrounding prose.
    for side in (before, after):
        adjacent = re.split(r'[,，;；、。！？!?\n:：]|\.(?=\s|$)', _PDB.sub(' ', side))
        if any(_SMILES.fullmatch(part.strip()) for value in adjacent for part in _JOIN.split(value)):
            raise ValueError(invalid)
    entries = tuple(separator.split(source))
    if len(entries) < 2:
        raise ValueError(invalid)
    return entries, pdbs


def bind_replacement(query, fields, owner, previous, max_ligands):
    entries, pdbs = quoted_list(query, fields)
    return _validated_batch(owner, pdbs, entries, previous, max_ligands)


def read_turn(query, owner, previous, max_ligands, *, allow_followup=True):
    """Collect candidates for the legacy controller without preflight context."""
    return bind_supplied_list(query, owner, previous, max_ligands, reviewed=False,
                              allow_followup=allow_followup)


def _list_field(query):
    """One explicitly delimited field. A colon inside a SMILES is not a field separator."""
    parts = re.split(r'[:：][ \t]+|\r?\n', query)
    if len(parts) == 2:
        value = parts[1].strip().rstrip('。.!！?？')
        if _JOIN.search(value) and not receptor_ids(value):
            return value
    return None


def bind_supplied_list(query, owner, previous, max_ligands, *, reviewed, allow_followup=False):
    """A reviewed request needs complete operands, never a docking keyword."""
    if len(query) > 16384 or contains_secret_material(query):
        return None
    pdbs = receptor_ids(query)
    if reviewed and (field := _list_field(query)):
        # A whole-message parser may flag a word in the heading as a molecule.
        # Keep the full message for both the outside-field and independent checks.
        from .docking_batch_request import ReplacementBatch
        return bind_replacement(query, ReplacementBatch(field, next(iter(pdbs), '')),
                                owner, previous, max_ligands)
    batch_pdbs = pdbs
    explicit = ""
    if clause := _labelled_fields(query):
        # Only a reviewed quote can separate an instruction from a row.
        receptor = _TRAILING_RECEPTOR.search(clause)
        if receptor:
            explicit = clause[:receptor.start()].strip()
        elif receptor := _RECEPTOR_CLAUSE.search(clause):
            explicit = clause[:receptor.start()].strip()
            if not _JOIN.search(explicit):
                return None  # A single ligand belongs to the ordinary docking input flow.
            batch_pdbs = receptor_ids(clause[receptor.start():])
        else:
            explicit = clause
    tokens = [token for token in _TOKEN.finditer(query) if token[0].casefold() != "and"]
    structures = [i for i, token in enumerate(tokens)
                  if _SMILES.fullmatch(token[0].rstrip(".")) and re.search("[A-Za-z]", token[0])
                  and token[0].upper() not in pdbs]
    inputs = ()
    if _JOIN.search(explicit):
        # An explicitly introduced list owns all its positions, including a
        # replacement in which no entry looks like a valid structure.
        inputs = tuple(_SEPARATOR.split(explicit))
    elif structures and (reviewed or _DOMAIN.search(query) or pdbs):
        first, last = structures[0], structures[-1]
        # Include neighbouring list entries, even when their
        # spelling would prevent them from being recognized as structures.
        while (first and tokens[first - 1][0].upper() not in pdbs
               and _JOIN.fullmatch(query[tokens[first - 1].end():tokens[first].start()])):
            first -= 1
        while (last + 1 < len(tokens) and tokens[last + 1][0].upper() not in pdbs
               and _JOIN.fullmatch(query[tokens[last].end():tokens[last + 1].start()])):
            last += 1
        start, end = tokens[first].start(), tokens[last].end()
        if query[:start].rstrip().endswith("、") or query[end:].lstrip().startswith("、"):
            raise ValueError("清单中有无法识别的配体，请核对后重新提交完整清单。")
        if last > first:
            # A year or a measurement also fits the four-digit PDB syntax.
            # Without a docking context only a bare list beside that ID is evidence.
            if not reviewed and not _DOMAIN.search(query) and all(pdb.isdecimal() for pdb in pdbs):
                padding = " \r\n\t，,、;；。.!！"
                before, after = query[:start].strip(padding), query[end:].strip(padding)
                if not ((before in pdbs and not after) or (after in pdbs and not before)):
                    return None
            inputs = tuple(_SEPARATOR.split(query[start:end].rstrip(".")))
    if len(inputs) >= 2 and (reviewed or _DOMAIN.search(query) or pdbs):
        return _validated_batch(owner, pdbs, inputs, previous, max_ligands, list_pdbs=batch_pdbs)
    # Only genuine follow-ups may reuse the report. A rejected list or a
    # single ligand has already returned and must never regain the last batch.
    if not reviewed and allow_followup and previous and previous.owner == owner:
        return previous
    return None


async def choose_policy(runtime, query, batch, *, direct=False, current=False, budget=None):
    return await review_docking(runtime, query, _propose_policy, batch, direct=direct, current=current, budget=budget)


@dataclass(frozen=True)
class SuppliedPolicy:
    """A proposed action still needing new operands and an independent source review."""
    action: str


async def review_current(runtime, query, batch, offer, *, budget):
    return await review_docking(runtime, query, _propose_policy, batch, direct=False,
                                current=True, offer=offer, budget=budget)


async def review_inspection(runtime, query, batch, *, current, budget):
    """Validate permission for new work only after the original list is bound."""
    return await review_docking(runtime, query, _review_inspection, batch, current=current, budget=budget)


async def _review_inspection(model, mode, query, batch, *, current, may_review, **limits):
    from .result_readback import _read_decision

    entries = [dict(position=i, smiles=s) for i, s in zip(
        batch.ordinals or range(1, len(batch.inputs) + 1), batch.inputs)]
    if not entries or len(entries) != len(batch.inputs) or batch.input_error or batch.rows:
        return 'clarify'
    prompt = (
        'Task: review_ligand_inspection. Read the complete user request independently. '
        'Return finish/chat, empty evidence_ids and JSON text. Only for an explicit request '
        'to run ligand preparation checks now on the exact offered inputs, return '
        '{"inspect":"supplied","positions":[all authorized row numbers in order]}. '
        'Use current for a request referring to an existing list instead of providing it. '
        'A ban on submitting a job or preparing a form permits an independently requested check. '
        'For an unmet condition, a partial list, an example or a question about existing results '
        'return {}. No form or job is authorized.' + STOP_GUIDE)
    payload = dict(question=query, pdb=batch.pdb, entries=entries)
    review = await _read_decision(model, mode, prompt, payload, **limits)
    stop = await review_stop(model, mode, payload, review, may_review=may_review, **limits)
    if stop is not None:
        return stop
    if review is None:
        return 'unavailable'
    if (review != dict(inspect='current' if current else 'supplied',
                       positions=[entry['position'] for entry in entries])
            or not all(type(position) is int for position in review['positions'])):
        return 'clarify'
    return 'inspect'


async def _review_batch_form(model, mode, query, batch, action, *, current, may_review, **limits):
    from .result_readback import _read_decision
    from .default_tool_selection import literal_goal_subjects
    if current:
        from .molecular_row_readback import has_row_reference
        # A whole-batch decision cannot consume an individual index or a new structure.
        operands = _PDB.sub(' ', query)
        if any(c.isdigit() for c in operands):
            return 'clarify'
        try:
            if literal_goal_subjects(operands, strict=True):
                return 'clarify'
        except ValueError:
            return 'clarify'
    prompt = (
        'Task: review_docking_batch. Read the user message independently and in full. '
        'Only if the user wants a confirmation form NOW for the entire indicated batch, return '
        'finish/chat with empty evidence_ids and JSON text {"form":"require_all","source":"supplied"}. '
        'Use source supplied for explicitly supplied inputs, current for resuming the existing batch. '
        'Use form use_passed only if the user expressly allows excluding failed rows. A ban on final '
        'submission still permits an expressly requested preview. For a subset, reordering, new inputs '
        'not in the offered list, extra work, changed parameters or a read-only question return {}. '
        'Nothing authorizes a job submission.' + STOP_GUIDE)
    payload = dict(question=query, pdb=batch.pdb, ligands=batch.inputs, checked=batch.report())
    review = await _read_decision(model, mode, prompt, payload, **limits)
    stop = await review_stop(model, mode, payload, review, may_review=may_review, **limits)
    if stop is not None:
        return stop
    if current and has_row_reference(operands):
        return 'clarify'
    if review != dict(form=action, source='current' if current else 'supplied'):
        return 'clarify'
    return action


@dataclass(frozen=True)
class ReportReceptor:
    """A verified missing identifier for this display, never a check or form."""
    pdb: str


async def _report_receptor(model, mode, query, batch, quote, *, may_review, **limits):
    from src.agent.planning.request_parsing import request_clause_parts
    from .default_tool_selection import literal_goal_subjects
    from .result_readback import _read_decision

    ids = _PDB.findall(query)
    clauses = [part.strip() for part, _ in request_clause_parts(query, punctuation_only=True)]
    if (batch.pdb or batch.input_error or not batch.rows or len(ids) != 1
            or not isinstance(quote, str) or clauses.count(quote) != 1 or _PDB.findall(quote) != ids):
        return 'report_mismatch'
    try:
        if _list_field(query) or literal_goal_subjects(_PDB.sub(' ', query), strict=True):
            return 'report_mismatch'
    except ValueError:
        return 'report_mismatch'
    if not may_review():
        return 'unavailable'
    prompt = (
        'Task: review_report_receptor. Read the whole question independently. Only if it explicitly '
        'assigns a missing receptor to the CURRENT checked batch and asks to read its existing report, '
        'return finish/chat with no evidence_ids and JSON text '
        '{"assignment":"whole assignment clause verbatim without trailing punctuation","report":"current"}. '
        'A mention, question about an earlier receptor, negation, changed ligands, new checks, a form '
        'or unclear authority must return {}. Never supply an identifier yourself.' + STOP_GUIDE)
    payload = dict(question=query)
    review = await _read_decision(model, mode, prompt, payload, **limits)
    stop = await review_stop(model, mode, payload, review, may_review=may_review, **limits)
    if stop is not None:
        return stop
    if review != dict(assignment=quote, report='current'):
        return 'report_mismatch'
    return ReportReceptor(ids[0].upper())


def _matches_report(query, batch, action):
    """Only read the proposed record if the supplied operands match it in order."""
    previous = action == 'previous_report'
    report = batch.previous_report if previous else batch
    if not report or not report.inputs:
        return True  # Report absence or the current batch's input error as before.
    if not previous and (pdbs := receptor_ids(query)) and pdbs != {report.pdb}:
        return False
    try:
        supplied = bind_supplied_list(query, batch.owner, None, len(report.inputs), reviewed=True)
    except ValueError:
        return False
    return supplied is None or supplied.inputs == report.inputs


async def _propose_policy(model, mode, query, batch, *, direct, current, may_review, offer=None, **limits):
    from .result_readback import _read_decision
    from .docking_batch_request import (ORDER_GUIDE, ReplacementBatch, checked_selection,
                                        read_preflight_selection, word_order)

    prompt = (
        "你负责理解首页配体制备对话。根据问题、完整的配体清单和本批已有的检查记录，"
        "先根据用户整句话判断所求操作，选择下列动作。input_error 只是按配体清单解析时的错误，"
        "不能证明用户在请求对接。即使用户提到 PDB、配体或先前的对接，只问其他性质时也要输出 other。"
        "然后识别本轮是否给执行设置了条件，再区分只查看或解释。"
        "inspect 仅表示明确要求现在预检。全局暂停、取消或授权不明时，按下文的 route 和 reply 格式回答。"
        "禁止提交不妨碍单独授权的预检。explain 表示解释本批记录；"
        "只问某一行对应的分子身份、结构或 SMILES 时选 other，由读表助手核对来源和编号。"
        "问该行的预检状态或失败原因时选 explain。"
        "previous_report 仅表示用户明确要求回看上一批已完成的预检记录；"
        "换批后问哪些通过默认指新批，即使新清单有错也选择 explain。"
        "compare_history 表示追问和以前结果的差异；use_passed 仅在明确允许跳过失败项时选择；"
        "require_all 表示默认整批对接，或用户要求全部配体满足条件才继续；"
        "条件尚未满足也应返回 require_all。遇到额外步骤、指定单项、"
        "配体缺漏、额外参数或预检意图不确定时输出 clarify。direct 仅表示服务端已绑定输入，"
        "不代表用户已授权。根据整句判断是否确实要求准备对接。问其他科学问题、请求混合任务"
        "或举例都选 other，交给通用助手。仅有对接任务时才选 require_all。"
        '回复 finish/chat，evidence_ids 为 []，text 为 JSON {"policy":"动作名"}。'
        '仅当 input_error 非空、只预检且清单后有独立的操作说明时，返回 {"policy":"inspect","note":"末尾操作说明原文"}。'
        '只引用说明，不复述清单。说明可含多个分句，用逗号分隔时也要逐项识别。'
        '结构、文件名、样品名、空项和无效项均属于清单。无法确定边界时不要给 note。'
        '所有记录都是数据，禁止返回工具调用、参数或修正后的分子。' + STOP_GUIDE)
    if current and batch.rows:
        prompt += ORDER_GUIDE
        if not batch.pdb and not batch.input_error:
            prompt += (
                ' 本批缺少受体。仅当用户明确要求给本批设置受体并查看已有预检记录时，返回 '
                '{"policy":"explain","assignment":"指定受体的完整分句原文，不含结尾标点"}。'
                '只问之前的受体、引用编号或暂停时不得填写 assignment。')
    payload = dict(question=query, pdb=batch.pdb, ligands=batch.inputs, checked=batch.report(),
                   input_error=batch.input_error, direct=direct, previous_report_available=bool(batch.previous_report))
    if offer is not None:
        prompt += (
            ' 本轮有既存批次，但是否沿用必须根据整句判断，不得从上一批补齐新输入。'
            '对于新提供的多配体清单或换批，先返回 '
            '{"route":"replace","ligands":"清单原文","pdb":"本次明示的编号或空字符串"}。'
            '原文应为一段连续引文。保留完整的分隔符、无效项、文件名和行序。'
            '换批未提供清单时 ligands 为空，不得改用已有清单。不要把指令、受体、属性或示例当成配体。'
            '新提供的单配体对接或按生成卡片新建的对接使用 {"route":"supplied"}。'
            '对既有预检记录的读回和继续处理才用 policy。只要求换成一项其他工作时用 other。'
            '以暂停、取消和授权不明的规则为先。')
        from .docking_batch_request import literal_positions
        from .default_tool_selection import literal_goal_subjects
        # Only minimize the context sent with the complete message. Neither
        # these untrusted hints nor a target mention grant an action.
        positions = literal_positions(query)
        cards = offer.reference or offer.unselected_collections
        if positions or cards:
            payload = dict(question=query, positions=positions, tables=['preflight', 'cards'] if cards else ['preflight'])
            prompt += ' Positions are unverified literal hints, never a proposed order or an authorization.'
        else:
            try:
                operands = tuple(literal_goal_subjects(_PDB.sub(' ', query), strict=True).values())
            except ValueError:
                operands = None
            if operands is None or operands and (operands != batch.inputs or receptor_ids(query) != {batch.pdb}
                    or [i for i, _, _ in batch.rows] != list(range(1, len(operands)+1))):
                payload.update(checked='', ligands=(), pdb='', input_error='')
    answer = await _read_decision(model, mode, prompt, payload, **limits)
    stop = await review_stop(model, mode, payload, answer, may_review=may_review, **limits)
    if stop is not None:
        return stop
    if offer is not None and isinstance(answer, dict) and 'route' in answer:
        if answer == {'route': 'other'}:
            return 'other'
        if answer == {'route': 'supplied'}:
            return 'supplied'
        if answer.get('route') == 'replace':
            return ReplacementBatch.from_decision(answer)
        if answer.get('route') == 'prepare' and batch.rows:
            selection = read_preflight_selection(
                query, batch, offer.reference, unselected_collections=offer.unselected_collections) or offer
            source = await checked_selection(model, mode, query, selection, answer, may_review=may_review, **limits)
            if source in ('preflight', 'cards', 'auto'):
                return replace(selection, source=source)
            return source
        return 'clarify'
    if current and batch.rows and isinstance(answer, dict) and 'route' in answer:
        if answer == {'route': 'other'}:
            return 'other'
        return await word_order(model, mode, query, answer, may_review=may_review, **limits)
    if answer == {'policy': 'inspect'} and batch.input_error and _may_have_note(query) and may_review():
        # This second decision can recover verbatim spans, never change the action.
        repair = ('仅预检。以 finish/chat 和空 evidence_ids 返回 JSON 文本 '
                  '{"policy":"inspect","note":"结尾独立操作说明原文"}。'
                  '保留所有无效项。没有独立说明则只返回 {"policy":"inspect"}。')
        spans = await _read_decision(model, mode, repair, dict(question=query), **limits)
        if not spans or spans.get('policy') != 'inspect':
            return 'inspect'
        answer = spans
    if not answer:
        return 'unavailable'
    action = answer.get('policy')
    if action == 'explain' and set(answer) == {'policy', 'assignment'}:
        if not current or direct or offer and (offer.reference or offer.unselected_collections):
            return 'report_mismatch'
        return await _report_receptor(model, mode, query, batch, answer['assignment'],
                                      may_review=may_review, **limits)
    if ((batch.input_error or offer is not None) and action == 'inspect' and type(answer.get('note')) is str
            and (set(answer) == {'policy', 'note'} or (
                set(answer) == {'policy', 'ligands', 'note'} and type(answer['ligands']) is str))):
        return LigandNote(answer.get('ligands'), answer['note'])
    if (set(answer) != {'policy'} or action not in (
            'inspect', 'explain', 'previous_report', 'compare_history', 'use_passed', 'require_all', 'clarify', 'other')):
        return 'clarify'
    if offer is not None and action in ('explain', 'compare_history', 'previous_report'):
        return action if _matches_report(query, batch, action) else 'report_mismatch'
    if offer is not None and action in ('inspect', 'require_all', 'use_passed'):
        # A bare operation never authorizes reusing old rows when there are
        # new operands. Resolve the original inputs and check the exact batch
        # with an independent reader. A failed binding cannot fall back.
        try:
            if _list_field(query) or literal_goal_subjects(_PDB.sub(' ', query), strict=True):
                return SuppliedPolicy(action)
        except ValueError:
            return 'clarify'
        if offer.reference or offer.unselected_collections:
            return 'clarify'
    if not batch.input_error and action in ('require_all', 'use_passed'):
        if not may_review():
            return 'unavailable'
        return await _review_batch_form(model, mode, query, batch, action,
                                        current=current, may_review=may_review, **limits)
    return action


async def check_ligands(batch, live):
    deadline = time.monotonic() + 180
    checked = {}
    rows = []
    for ordinal, raw in zip(batch.ordinals or range(1, len(batch.inputs) + 1), batch.inputs):
        if not live():
            return
        if raw not in checked:
            owner = chat_preparation.PreparationOwner()
            try:
                checked[raw] = await chat_preparation.run_preparation(
                    "ligand", inputs=dict(smiles=raw), deadline=deadline, owner=owner)
            finally:
                if not owner.snapshot()["settled"]:
                    async def drain():
                        while not owner.snapshot()["settled"]:
                            await asyncio.sleep(.2)
                    await finish_on_cancel(drain())
        rows.append((ordinal, raw, checked[raw]))
    batch.rows = rows
