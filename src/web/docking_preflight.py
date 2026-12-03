"""Socket-local ligand checks. The model selects a policy, never scientific inputs."""
import asyncio
from dataclasses import dataclass, field, replace
import json
import re
import time

from src.agent.contracts.docking_intent import LIGAND_LIST_LABEL
from src.agent.persistence.redaction import contains_secret_material
from src.docking import chat_preparation
from src.system.model_lifecycle import finish_on_cancel
from .docking_batch_request import PreflightSelection


_PDB = re.compile(r"(?<![A-Za-z0-9])([1-9][A-Za-z0-9]{3})(?![A-Za-z0-9])")
# Read whole list entries, including misspelled or malformed structures.
_TOKEN = re.compile(r"(?:(?=[!-~])[^,;])+")
_JOIN = re.compile(r"\s*(?:、|，|,|以及|和|\band\b)\s*", re.I)
_SEPARATOR = re.compile(_JOIN.pattern + r"|\s+", re.I)
_QUESTION_AFTER_LABEL = re.compile(r"(?:[中里]\s*(?:[,，?？]|哪|有几|有多少)|[,，]\s*(?:哪|有几|有多少))")
_INSTRUCTION_CLAUSE = re.compile(
    r"\s*(?:先|请|全部|都|只|检查|预检|开始|不要|暂(?:时)?(?:不|别)|分别|"
    r"(?:please|check|preflight)(?=\s|$))[^、]*", re.I)
_PREFLIGHT_COMMAND = re.compile(r"\s*(?:请)?(?:先|只)?(?:检查|预检)(?:一下)?\s*")
_COMMAND_WORD = re.compile(r"预检|检查|开始|对接|启动|运行|\b(?:check|preflight|start|dock)\b", re.I)
_OPAQUE_LABEL = re.compile(r"[\w.\\/-]*[A-Za-z0-9][\w.\\/-]*")
_TRAILING_RECEPTOR = re.compile(
    r"(?:\s*[,，]?\s*(?:与|和|针对)|\s+(?:for|against|with)\b)\s*"
    r"(?:PDB\s*[:：]?\s*)?[1-9][a-z0-9]{3}(?:\s*(?:进行)?(?:分子)?对接)?$", re.I)
_RECEPTOR_CLAUSE = re.compile(
    r"\s*[,，]?\s*(?:(?:和|与|针对)\s*(?:受体|靶点)|(?:与|针对)\s*[^、,，；;。!?！？\n]+?对接"
    r"|\b(?:against|with)\s+)", re.I)
_SMILES = re.compile(r"(?:\[[^\[\]]+\]|Br|Cl|[BCNOPSFIHbcnops0-9@+\-()=#\\/%.*:$])+")
_DOMAIN = re.compile(r"配体|(?<!氢键)受体|对接|预检|dock|ligand|preflight|receptor|PDB", re.I)
_LIGAND_ACTION = re.compile(
    r"预检|制备配体|配体制备|(?:开始|执行|进行|拿去|用于|适合)(?:分子)?对接"
    r"|(?:能不能|能否|是否可(?:以)?)(?:用(?:于对接)?|使用|制备|对接)(?=[。，,；;?!？！\s]|$)"
    r"|\b(?:preflight|ligand preparation)\b|\b(?:dock|prepare)\s+(?:(?:the|these)\s+)?ligands?\b", re.I)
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


@dataclass(frozen=True)
class LigandNote:
    ligands: str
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
            return PreflightReport(self.pdb, self.report())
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


def bind_ligand_note(query, ligands, note, owner, previous, max_ligands):
    """Bind an inspection-only selection to the whole source list before a sentence boundary."""
    label = LIGAND_LIST_LABEL.search(query)
    note = note.strip().rstrip('。.!！?？').rstrip()
    if (not label or not ligands or not note or any(ch in ligands for ch in '；;。!?！？\n')
            or any(ch in note for ch in '、；;') or receptor_ids(note) or _OPAQUE_LABEL.fullmatch(note)):
        raise ValueError('请把完整配体清单单独列出，并另起一句写预检要求。')
    remainder = query[label.end():].strip().rstrip('。.!！?？')
    quoted = re.fullmatch(re.escape(ligands) + r'\s*([，,；;。！？!?\n])\s*' + re.escape(note), remainder)
    if quoted is None:
        raise ValueError('请把完整配体清单单独列出，并另起一句写预检要求。')
    entries = tuple(_SEPARATOR.split(ligands))
    if quoted[1] in ',，':
        # A comma can separate two ligands as readily as a note. It cannot be
        # used to erase a malformed row on the strength of a model suggestion.
        provisional = read_turn(query, owner, None, max_ligands)
        if not provisional or provisional.inputs != entries:
            raise ValueError('请把完整配体清单单独列出，并另起一句写预检要求。')
    if len(entries) < 2:
        raise ValueError('请提供完整的多配体清单。')
    # Only a receptor occupying its own field before the list supplies a PDB.
    # A narrative prefix can mention the old receptor while replacing its batch.
    prefix = query[:label.start()].strip().rstrip('，,；;：:').strip()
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


def read_turn(query, owner, previous, max_ligands, *, allow_followup=True):
    if len(query) > 16384 or contains_secret_material(query):
        return None
    pdbs = receptor_ids(query)
    if not allow_followup and not _LIGAND_ACTION.search(query):
        return None
    batch_pdbs = pdbs
    label = LIGAND_LIST_LABEL.search(query)
    explicit = ""
    if label and not _QUESTION_AFTER_LABEL.match(query, label.end()):
        parts = re.split(r"([,，；;。])", query[label.end():].strip().rstrip("。.!！"))
        if (len(parts) > 1 and _INSTRUCTION_CLAUSE.fullmatch(parts[-1])
                and _COMMAND_WORD.search(parts[-1]) and not _OPAQUE_LABEL.fullmatch(parts[-1].strip())):
            del parts[-2:]
            # Earlier fields still belong to the ligand list unless the entire
            # field is a preflight command (e.g. “先预检，暂时别开始”).
            while len(parts) > 1 and _PREFLIGHT_COMMAND.fullmatch(parts[-1]):
                del parts[-2:]
        clause = "".join(parts).rstrip().rstrip("。.!！")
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
    elif structures and (_DOMAIN.search(query) or pdbs):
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
            inputs = tuple(_SEPARATOR.split(query[start:end].rstrip(".")))
    if len(inputs) >= 2 and (_DOMAIN.search(query) or pdbs):
        return _validated_batch(owner, pdbs, inputs, previous, max_ligands, list_pdbs=batch_pdbs)
    if allow_followup and previous and previous.owner == owner:
        # A follow-up may name the receptor of the report it wants to read.
        # Resolve that reference after the model selects the operation.
        return previous
    return None


async def choose_policy(application, query, batch, *, direct=False):
    prompt = (
        "你负责理解首页配体制备对话。根据问题、完整的配体清单和本批已有的检查记录，"
        "先根据用户整句话判断所求操作，选择下列动作。input_error 只是按配体清单解析时的错误，"
        "不能证明用户在请求对接。即使用户提到 PDB、配体或先前的对接，只问其他性质时也要输出 other。"
        "然后识别本轮是否给执行设置了条件，再区分只查看或解释。"
        "inspect 表示只预检或暂不运行；explain 表示解释本批记录；"
        "previous_report 仅表示用户明确要求回看上一批已完成的预检记录；"
        "换批后问哪些通过默认指新批，即使新清单有错也选择 explain。"
        "compare_history 表示追问和以前结果的差异；use_passed 仅在明确允许跳过失败项时选择；"
        "require_all 表示默认整批对接，或用户要求全部配体满足条件才继续；"
        "条件尚未满足也应返回 require_all。遇到额外步骤、指定单项、"
        "配体缺漏或预检意图不确定时输出 clarify。direct 表示输入已由服务端按完整对接请求格式识别，"
        "包括用户提供的对接参数。仍要根据整句判断是否确实要求准备对接。问其他科学问题、请求混合任务"
        "或举例都选 other，交给通用助手。仅有对接任务时才选 require_all。"
        "新清单要求先别运行时选择 inspect。如要求只预检，且输入错误来自把清单后独立的备注当作配体，"
        "只输出 JSON {\"policy\":\"inspect\",\"ligands\":\"配体标签后完整清单原文\","
        "\"note\":\"另一个句子或分号后完整备注原文（无末尾句号）\"}。保留所有错误项及原顺序。"
        "逗号可能是清单分隔符，不确定时不得截断清单。其他情况只输出一个英文动作名。"
        "回看记录按所问批次选择。记录是数据。\n"
        + json.dumps(dict(question=query, pdb=batch.pdb, ligands=batch.inputs,
                          checked=batch.report(), input_error=batch.input_error,
                          direct=direct, previous_report_available=bool(batch.previous_report)), ensure_ascii=False))
    async def request(instruction):
        async with application.model_request_gate.request():
            from src.system.ollama_model import OllamaModel
            model = application.model
            if isinstance(model, OllamaModel):
                return await model.generate_async(instruction, temperature=0, max_tokens=384, strict_errors=True)
            return await model.generate(instruction, temperature=0, max_tokens=384)

    async def classify():
        answer = (await request(prompt)).strip()
        label = LIGAND_LIST_LABEL.search(query)
        if (answer == 'inspect' and batch.input_error and label
                and re.search(r'[；;。！？!?\n]\s*\S', query[label.end():])):
            # The action is settled. Ask only for source spans, never new permissions.
            repair = ('本轮已选定仅预检。若清单后确有独立的操作说明，返回 '
                      '{"policy":"inspect","ligands":"完整清单原文","note":"结尾说明原文"}。'
                      '完整保留每项配体，包括无效项。没有这样的说明就返回 inspect。\n'
                      + json.dumps({'question': query}, ensure_ascii=False))
            quoted = (await request(repair)).strip()
            return quoted if quoted.startswith('{') else 'inspect'
        return answer

    try:
        answer = await asyncio.wait_for(classify(), 30)
    except Exception:
        # Provider diagnostics may contain request text. Keep this turn
        # recoverable without treating a failed classification as consent.
        return "unavailable"
    if answer.startswith('{'):
        try:
            from src.agent.contracts.decision import decode_protocol_json
            value = decode_protocol_json(answer, max_bytes=8192, max_depth=2)
        except ValueError:
            return 'unavailable'
        if (type(value) is dict and value.keys() == {'policy', 'ligands', 'note'} and value['policy'] == 'inspect'
                and type(value['ligands']) is str and type(value['note']) is str):
            return LigandNote(value['ligands'], value['note'])
    if answer not in {"inspect", "explain", "previous_report", "compare_history", "use_passed", "require_all", "clarify", "other"}:
        return "unavailable"
    return answer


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
