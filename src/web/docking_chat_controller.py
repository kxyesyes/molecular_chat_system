"""Shared C admission on the existing chat receiver and runtime task owners.

No receiver, scheduler, scientific executor or approval is created here. An
attachment is private conversation bookkeeping, not a transferable capability.
The default remains disabled until trusted application assembly enables it.
"""
import asyncio
import hashlib
from copy import deepcopy
from dataclasses import dataclass, replace
import json
import logging
from uuid import uuid4

from src.system.model_lifecycle import finish_on_cancel
from .docking_batch_request import DockingReview, DockingStop, PreflightSelection, ReplacementBatch
from .docking_consent import DockingControlError, validate_docking_control
from .docking_coordinator import DockingRequestCoordinator, _owner_label
from .docking_request import OwnedDockingStructureEvidence, assess_docking_request_text


logger = logging.getLogger(__name__)


_PREFLIGHT_MESSAGES = {
    'source_verification_failed': (
        '实验结构文件已取得，但未通过受体校验，本次未启动对接。'
        '可以继续查看本次靶点检索结果，或选择另一份实验结构。'),
    'source_unknown_element': (
        '这份实验结构将部分原子的元素标为 X，无法可靠准备受体，本次未启动对接。'
        '请从该靶点的实验结构中选择元素标注完整的记录。'),
    'source_context_unsupported': (
        '实验结构文件已获取，但其中的结构语境暂不受当前核验流程支持；本次未启动对接。'
        '请尝试其他实验结构。'),
    'source_dns_restricted': (
        '结构文件下载已停止：官方结构网站的域名解析到了受限制的网络地址；本次未启动对接。'
        '请检查 DNS 或代理配置后重试。'),
    'source_preparation_unavailable': (
        '结构来源已通过认证，但无法获取并验证实验结构文件；本次未启动对接。'
        '请检查网络，或在分子对接页面选择已缓存且通过完整性检查的结构。'),
    'source_inspection_unavailable': (
        '实验结构文件已获取，但无法完成蛋白结构与口袋检查；本次未启动对接。'
        '请在分子对接页面选择另一条已验证的实验结构。'),
}


@dataclass
class _Attachment:
    owner: str
    root_id: str
    origin: str
    read_only: bool = False
    active: bool = True
    root: object = None
    work: object = None
    identity: tuple | None = None
    history_recorded: bool = False


class DockingChatController:
    def __init__(self, runtime, coordinator, *, enabled=False):
        from .decision_runtime import WebDecisionRuntime
        if (type(runtime) is not WebDecisionRuntime
                or type(coordinator) is not DockingRequestCoordinator
                or runtime.store is not coordinator._state):
            raise ValueError('docking_controller_unavailable')
        self.runtime, self.coordinator = runtime, coordinator
        self.enabled = enabled is True

    def busy(self, sender):
        attachment = getattr(sender, '_chat_docking', None)
        return bool(self.enabled and attachment is not None
            and attachment.work is not None and not attachment.work.done())

    async def accept_result(self, sender, result):
        """Called after an actual accepted chat result, never from model prose."""
        if not self.enabled or not self._live(sender):
            logger.info("chat docking source capture skipped enabled=%s live=%s",
                        self.enabled, self._live(sender))
            return False
        owner = sender.websocket.scope['agent_session_id']
        pointer = await finish_on_cancel(asyncio.to_thread(
            OwnedDockingStructureEvidence(self.runtime.store).capture, result, session_id=owner))
        sequence = result.get('tool_result_sequence') if type(result) is dict else None
        logger.info("chat docking source capture sequence_items=%s pointer=%s",
                    len(sequence) if type(sequence) is list else -1, pointer is not None)
        if not self._live(sender) or sender.websocket.scope.get('agent_session_id') != owner:
            return False
        if pointer is not None and pointer != getattr(sender, '_docking_structure', None):
            sender._ligand_preflight = None
        sender._docking_structure = pointer
        return pointer is not None

    def _live(self, sender, attachment=None):
        return (not self.runtime.closing and sender in self.runtime.sockets
            and sender._runtime is self.runtime and sender.receiver_attached and sender.writable
            and _owner_label(sender.websocket.scope.get('agent_session_id'))
            and (attachment is None or attachment.active
                and getattr(sender, '_chat_docking', None) is attachment
                and sender.websocket.scope.get('agent_session_id') == attachment.owner))

    def _retain(self, task):
        self.runtime.tasks.add(task)
        def finished(done):
            if not done.cancelled():
                done.exception()
            self.runtime.tasks.discard(done)
        task.add_done_callback(finished)
        return task

    async def _error(self, sender, code, *, rejected=False, settled_attachment=None,
                     message=None, source_unavailable=False, preflight_unavailable=False,
                     batch_clarification=False):
        owner = sender.websocket.scope.get('agent_session_id')
        def capture():
            if (not self._live(sender, settled_attachment)
                    or sender.websocket.scope.get('agent_session_id') != owner):
                return None
            event = {'type': 'error', 'code': code,
                'message': message or '对接请求不可用；未获得新的执行授权。'}
            if source_unavailable:
                event['docking_source_unavailable'] = True
            if preflight_unavailable:
                event['docking_preflight_unavailable'] = True
            if rejected:
                event['docking_request_rejected'] = True
            if batch_clarification:
                event['docking_batch_clarification'] = True
            if settled_attachment is not None:
                # This is a correlated failure receipt, not a scientific
                # result. Generic watch errors never carry a release marker;
                # uncertain physical/durable cleanup explicitly remains busy.
                root = settled_attachment.root
                settled = (self.coordinator._owned(settled_attachment.root_id, settled_attachment.owner) is None
                           if root is None else self._terminal_settled(root))
                event.update(docking_segment_complete=settled,
                    turn_id=settled_attachment.origin, trace_id=settled_attachment.root_id)
            return json.dumps(event, ensure_ascii=False, allow_nan=False)
        if self._live(sender, settled_attachment):
            await sender.send_text(None, capture=capture)

    def _launch(self, sender, attachment, operation):
        async def drive():
            try:
                replied = await operation
                if replied is not True and self._live(sender, attachment):
                    await self._show(sender, attachment)
            except asyncio.CancelledError:
                await self._close(attachment)
                raise
            except Exception as exc:
                logger.warning("chat docking operation failed error_type=%s",
                               type(exc).__name__)
                await self._close(attachment)
                if self._live(sender, attachment):
                    await self._error(sender, 'docking_unavailable', settled_attachment=attachment)
        runner = drive()
        try:
            attachment.work = self._retain(asyncio.create_task(runner))
        except BaseException:
            runner.close()
            operation.close()
            attachment.active = False
            raise

    async def accept_intake(self, sender, turn, envelope, request, history, *, previous, structure):
        """Take over a validated home turn without acknowledging or budgeting it twice."""
        from src.system.env import get_int_env
        from .decision_request import DecisionAdmissionError
        from .docking_batch_request import _checked_smiles, review_docking
        from .docking_preflight import _review_batch_form, review_inspection

        owner, query = envelope.session_id, envelope.query

        def check_owner():
            if turn.cancel_event.is_set():
                raise asyncio.CancelledError()
            if (not self.enabled or not self._live(sender) or sender.scope['agent_session_id'] != owner
                    or self.busy(sender) or getattr(sender, '_chat_docking', None) is not previous
                    or getattr(sender, '_ligand_preflight', None) is not None
                    or getattr(sender, '_docking_structure', None) != structure
                    or previous and previous.active and previous.root and not self._terminal_settled(previous.root)):
                raise DecisionAdmissionError('request_clarification_required',
                    question='对接上下文已变化，请核对当前请求。尚未提交对接任务。')

        check_owner()
        try:
            batch = await finish_on_cancel(asyncio.to_thread(request.bind, query, owner, envelope,
                self.runtime.references, structure, get_int_env('MEDCHAT_DOCKING_MAX_BATCH_LIGANDS', 100)))
        except ValueError as exc:
            raise DecisionAdmissionError('request_clarification_required',
                                         question=str(exc) + '尚未提交对接任务。') from None
        check_owner()
        budget = DockingReview(self.runtime.max_model_requests, used=turn.selection_model_requests)
        single = request.operation == 'single'
        if request.operation == 'inspect':
            policy = await review_inspection(self.runtime, query, batch, current=False, budget=budget)
        else:
            policy = await review_docking(self.runtime, query, _review_batch_form, batch,
                'require_all' if single else request.operation, current=False, budget=budget)
        check_owner()

        prepared_batch = None
        if policy in ('require_all', 'use_passed') and (single or batch.pdb):
            if not budget.reserve():
                raise DecisionAdmissionError('docking_proposal_budget_exhausted')
            if not single and policy == 'require_all':
                def validated_rows():
                    return [dict(ordinal=i, smiles=_checked_smiles(raw, i))
                            for i, raw in zip(batch.ordinals or range(1, len(batch.inputs) + 1), batch.inputs)]
                try:
                    rows = await finish_on_cancel(asyncio.to_thread(validated_rows))
                except ValueError as exc:
                    raise DecisionAdmissionError('request_clarification_required',
                                                 question=str(exc) + '尚未提交对接任务。') from None
                prepared_batch = dict(pdb_id=batch.pdb, ligands=rows)
        check_owner()
        turn.selection_model_requests = budget.used
        attachment = _Attachment(owner, turn.trace_id, turn.turn_id)
        sender._chat_docking = attachment
        if policy == 'require_all' and (single or prepared_batch):
            operation = self._begin(sender, attachment, query, history, structure,
                                    **({'batch': prepared_batch} if prepared_batch else {}))
        else:
            sender._ligand_preflight = batch
            operation = self._preflight(sender, attachment, query, history, structure, batch, policy)
        self._launch(sender, attachment, operation)

    async def handle(self, sender, payload, *, history=None, review_budget=None):
        """Consume only eligible C chat or strict C controls; preserve fallback."""
        if not self.enabled or type(payload) is not dict:
            return False
        kind = payload.get('type', 'chat')
        batch, clarification, preflight, ordinal_request = None, None, None, None
        control = kind in {'docking_watch', 'docking_refine'} if type(kind) is str else False
        if control:
            try:
                payload = validate_docking_control(payload)
            except DockingControlError:
                await self._error(sender, 'invalid_docking_control')
                return True
        else:
            query = payload.get('message')
            if kind != 'chat' or not isinstance(query, str) or payload.get('enable_tools', True) is not True:
                return False
            choice, supplied = None, False
            live = self._live(sender)
            owner = sender.websocket.scope.get('agent_session_id')
            current = getattr(sender, '_ligand_preflight', None)
            pending_row = pending_selection = None
            unselected_collections = payload.get('unselected_candidate_collections') is True
            if live and current and current.owner == owner:
                from .molecular_row_readback import pending_table_reply
                from .docking_batch_request import read_preflight_selection
                memory = getattr(sender, 'scientific_memory', None)
                pending_row = memory and pending_table_reply(memory[-1].get('row_read_pending'), owner)
                if not self.busy(sender):
                    if not pending_row and not payload.get('selection'):
                        pending_selection = current.pending_selection
                    current.pending_selection = None
                if pending_selection:
                    ordinal_request = pending_selection
                elif (self.runtime.full_web and not self.busy(sender)
                      and getattr(self.runtime.application, 'model', None) is not None):
                    # A pending row read is owned by the table reader. Otherwise
                    # ask about this whole message before looking for new inputs.
                    if pending_row:
                        return False
                    from .docking_preflight import LigandNote, SuppliedPolicy, review_current
                    review_budget = review_budget or DockingReview(self.runtime.max_model_requests)
                    offer = PreflightSelection((), '', 'auto', payload.get('reference'),
                                               unselected_collections or bool(payload.get('selection')))
                    choice = await review_current(self.runtime, query, current, offer, budget=review_budget)
                    if (not self._live(sender) or sender.websocket.scope['agent_session_id'] != owner
                            or getattr(sender, '_ligand_preflight', None) is not current):
                        return True
                    if choice == 'other':
                        return False
                    if choice == 'supplied':
                        supplied, choice = True, None
                    elif isinstance(choice, (SuppliedPolicy, LigandNote)):
                        supplied = True
                    else:
                        preflight = current
                else:
                    ordinal_request = read_preflight_selection(
                        query, current, payload.get('reference'), unselected_collections=unselected_collections)
                if ordinal_request:
                    preflight = current
            if live and not preflight and self.runtime.full_web:
                from .docking_batch_request import bind_batch_fields, linked_batch_fields
                from src.system.env import get_int_env
                try:
                    fields = linked_batch_fields(query)
                    if fields:
                        parsed = await asyncio.to_thread(bind_batch_fields, fields,
                            reference=payload.get('reference'), references=self.runtime.references,
                            session_id=sender.websocket.scope['agent_session_id'],
                            structure_context=getattr(sender, '_docking_structure', None),
                            max_ligands=get_int_env('MEDCHAT_DOCKING_MAX_BATCH_LIGANDS', 100))
                        batch = dict(pdb_id=parsed[0], ligands=parsed[1])
                except ValueError as exc:
                    clarification = str(exc)
                if (batch or clarification) and getattr(self.runtime.application, 'model', None) is None:
                    # Preserve row-specific input errors without inferring authorization offline.
                    if (not self._live(sender) or sender.websocket.scope['agent_session_id'] != owner
                            or getattr(sender, '_ligand_preflight', None) is not current):
                        return True
                    batch = None
                    clarification = (clarification or '') + '模型不可用，无法确认本次请求。尚未提交对接任务。'
            single = None
            if not preflight and not batch and clarification is None:
                assessment = assess_docking_request_text(query, enabled=True, enable_tools=True)
                if assessment['assessed']:
                    single = assessment
            has_cards = bool(payload.get('reference') or payload.get('selection') or unselected_collections)
            if (live and not preflight and not single and not batch and clarification is None
                    and getattr(self.runtime.application, 'model', None) is not None):
                from .docking_preflight import bind_supplied_list, read_turn
                from src.system.env import get_int_env
                try:
                    limit = get_int_env('MEDCHAT_DOCKING_MAX_BATCH_LIGANDS', 100)
                    if supplied:
                        preflight = bind_supplied_list(query, owner, current, limit, reviewed=True)
                    else:
                        preflight = read_turn(query, owner, current, limit, allow_followup=not has_cards)
                except ValueError as exc:
                    clarification = str(exc) + ('尚未提交对接任务。' if supplied else '')
            if supplied and not (preflight or batch or single or clarification):
                clarification = '新输入无法绑定，请完整提供本次配体和受体。尚未提交对接任务。'
            if preflight and preflight is current and not ordinal_request and pending_row:
                return False
            if (not single and not batch and clarification is None and not preflight
                    and has_cards and not payload.get('selection') and not pending_row and not ordinal_request
                    and current and current.owner == owner and current.rows and self.runtime.full_web
                    and getattr(self.runtime.application, 'model', None) is not None):
                # A visible collection permits source clarification only, never implicit batch reuse.
                ordinal_request = PreflightSelection((), '', 'auto', payload.get('reference'), unselected_collections)
                preflight = current
            if (not preflight and not batch and clarification is None and (payload.get('reference') is not None
                    or payload.get('selection') is not None
                    or not single)):
                return False
        if not self._live(sender):
            return True
        attachment = getattr(sender, '_chat_docking', None)
        if attachment is not None and attachment.work is not None and not attachment.work.done():
            root = attachment.root
            # The browser starts a bounded watch as soon as it receives the
            # initial live view. During this same attachment's begin phase,
            # that watch is a coalesced read, not a competing request. A
            # synthetic in-progress error would make the consent UI mark its
            # own poll as an unconfirmed failure.
            watch_task_id = (attachment.identity[0] if attachment.identity is not None
                             else getattr(root, 'task_id', None))
            if (kind == 'docking_watch' and attachment.active
                    and payload.get('task_id') == watch_task_id
                    and self._live(sender, attachment)):
                return True
            if (kind == 'docking_refine' and not attachment.read_only
                    and self._live(sender, attachment) and root is not None
                    and payload['request_id'] == attachment.root_id
                    and self.coordinator._owned(attachment.root_id, attachment.owner) is root
                    and root.task is not None and not root.task.done()):
                # The active root can reject a changed fixed input immediately.
                # Do not replace its retained operation or issue another model
                # capability; ordinary pending input still coalesces as BUSY.
                await self.coordinator.refine_text(root_id=attachment.root_id,
                    owner_session_id=attachment.owner, expected_revision=payload['revision'],
                    text=payload['message'])
                return True
            await self._error(sender, 'docking_in_progress', rejected=kind == 'chat')
            return True
        owner = sender.websocket.scope['agent_session_id']
        if kind == 'docking_watch':
            matches = [root for root in self.coordinator._roots.values()
                if root.owner == owner and root.task_id == payload['task_id']]
            if len(matches) != 1:
                # A refresh for the original attachment may arrive after its
                # root has been removed. Keep that owner-bound tombstone on
                # the correlated path so confirmed cleanup can publish a
                # terminal UNKNOWN view, while uncertain cleanup remains a
                # bounded non-success receipt instead of an unrelated control
                # error. Neither branch restores execution authority.
                if (attachment is not None and attachment.active
                        and attachment.identity is not None
                        and payload.get('task_id') == attachment.identity[0]
                        and self._live(sender, attachment)
                        and attachment.root is not None):
                    if await self._released_failure(sender, attachment):
                        return True
                    await self._error(sender, 'docking_unavailable', settled_attachment=attachment)
                    return True
                await self._error(sender, 'docking_unavailable')
                return True
            root = matches[0]
            if attachment is not None and attachment.active and attachment.root is not root:
                await self._error(sender, 'docking_request_active')
                return True
            if attachment is None or not attachment.active:
                attachment = _Attachment(owner, root.root_id, root.origin, read_only=True, root=root)
                attachment.identity = (root.task_id, root.preparation_id)
                sender._chat_docking = attachment
            self._launch(sender, attachment, self._refresh(attachment))
            return True
        if kind == 'docking_refine':
            if (attachment is None or not self._live(sender, attachment) or attachment.read_only
                    or attachment.root_id != payload['request_id']
                    or self.coordinator._owned(attachment.root_id, owner) is not attachment.root):
                await self._error(sender, 'docking_unavailable')
                return True
            self._launch(sender, attachment, self.coordinator.refine_text(
                root_id=attachment.root_id, owner_session_id=owner,
                expected_revision=payload['revision'], text=payload['message']))
            return True
        history = [] if history is None else history
        if (type(history) is not list or len(history) > 32
                or any(type(item) is not dict or set(item) != {'role', 'content'}
                    or type(item['role']) is not str or item['role'] not in {'user', 'assistant'}
                    or type(item['content']) is not str or len(item['content']) > 16384
                    for item in history)):
            await self._error(sender, 'docking_unavailable', rejected=True)
            return True
        history = [dict(item) for item in history]
        from .docking_preflight import (LigandNote, LigandPreflight, ReportReceptor, bind_ligand_note,
                                         choose_policy, receptor_ids)
        from src.agent.persistence.redaction import contains_secret_material
        from src.system.env import get_int_env

        previous = getattr(sender, '_ligand_preflight', None)
        previous = previous if previous and previous.owner == owner else None
        prior = previous.last_checked_report() if previous else None
        direct = bool(batch or single) and self.runtime.full_web
        offered = preflight
        if clarification is not None:
            offered = LigandPreflight(owner, '', (), input_error=clarification, previous_report=prior)
        elif direct:
            inputs = single['inputs'] if single else {}
            rows = (batch['ligands'] if batch else
                    [{'ordinal': 1, 'smiles': inputs['smiles']}] if 'smiles' in inputs else [])
            offered = LigandPreflight(owner, batch['pdb_id'] if batch else inputs.get('pdb_id', ''),
                tuple(row['smiles'] for row in rows), previous_report=prior,
                ordinals=tuple(row['ordinal'] for row in rows))
        if (direct and batch and previous and previous.rows and not previous.input_error
                and (previous.pdb, previous.inputs) == (offered.pdb, offered.inputs)
                and tuple((i, raw) for i, raw, _ in previous.rows) == tuple(zip(offered.ordinals, offered.inputs))):
            # A rephrased form request may use only the exact same ordered, owned preflight.
            preflight = offered = replace(offered, rows=previous.rows, previous_report=previous.previous_report)
        policy = None
        review_budget = review_budget or DockingReview(self.runtime.max_model_requests)
        if ordinal_request or isinstance(choice, ReplacementBatch):
            from .docking_batch_request import review_selection
            if isinstance(choice, ReplacementBatch):
                source, choice = choice, None
            elif (pending_selection and (pending_selection.reference != payload.get('reference')
                    or pending_selection.unselected_collections != unselected_collections)):
                source = 'changed'
            else:
                source = await review_selection(self.runtime, query, ordinal_request,
                                                pending=bool(pending_selection), budget=review_budget)
            if (not self._live(sender) or sender.websocket.scope['agent_session_id'] != owner
                    or getattr(sender, '_ligand_preflight', None) is not preflight):
                return True
            if isinstance(source, PreflightSelection):
                ordinal_request, source = source, source.source
            if source == 'other':
                return False
            if isinstance(source, DockingStop):
                policy = source
            elif isinstance(source, ReplacementBatch):
                from .docking_preflight import bind_replacement
                ordinal_request = preflight = offered = None
                try:
                    preflight = offered = bind_replacement(query, source, owner, previous,
                        get_int_env('MEDCHAT_DOCKING_MAX_BATCH_LIGANDS', 100))
                except ValueError as exc:
                    clarification = str(exc) + '尚未提交对接任务。'
            elif source in ('clarify', 'unavailable', 'cancel'):
                policy = source
                if not pending_selection and source == 'clarify':
                    policy = 'clarify_ordinals'
                elif not pending_selection:
                    ordinal_request = None
            else:
                ordinal_request = replace(ordinal_request, source=source)
                policy = 'select_ordinals'
        if policy is None and offered is not None and (clarification is None or (
                getattr(self.runtime.application, 'model', None) is not None
                and (self.runtime.full_web or not (payload.get('reference') or payload.get('selection'))))):
            # Cards disable implicit reuse, not review of a newly supplied list.
            # Even a list error may belong to an unrelated property question.
            if supplied and isinstance(choice, SuppliedPolicy):
                policy = choice.action
                if policy in ('require_all', 'use_passed') and not offered.input_error:
                    from .docking_preflight import _review_batch_form
                    from .docking_batch_request import review_docking
                    policy = await review_docking(self.runtime, query, _review_batch_form, offered,
                                                  policy, current=False, budget=review_budget)
            elif choice is not None:
                policy = choice
            elif contains_secret_material(query):
                policy = 'unavailable'
            else:
                policy = await choose_policy(self.runtime, query, offered, direct=direct,
                                             current=offered is previous, budget=review_budget)
            if (not self._live(sender) or sender.websocket.scope['agent_session_id'] != owner
                    or getattr(sender, '_ligand_preflight', None) is not current):
                return True
            if policy == 'other':
                return False
            if offered is previous and policy == 'clarify':
                # A single row shared with an existing property table has no
                # whole-batch authority. Leave its identity to the table reader.
                from .molecular_row_readback import has_row_reference
                memory = sender.scientific_memory
                if memory and memory[-1].get('batch_property_evidence') and has_row_reference(query):
                    review_budget.ambiguous_row = True
                    return False
            if isinstance(policy, PreflightSelection):
                ordinal_request, policy = policy, 'select_ordinals'
            elif policy == 'unavailable' and clarification is None and offered is not previous:
                preflight = LigandPreflight(owner, '', (), previous_report=prior,
                    input_error='上一条请求的配体清单尚未确认，请重新提供要检查的配体。')
            elif isinstance(policy, LigandNote):
                try:
                    preflight = bind_ligand_note(query, policy.ligands, policy.note, owner, previous,
                                                 get_int_env('MEDCHAT_DOCKING_MAX_BATCH_LIGANDS', 100))
                    # A visible collection is not a selection. Only the verbatim
                    # text list is available here, never a card's private fields.
                    if payload.get('selection'):
                        clarification = '请确认要预检所选卡片，还是消息中提供的配体清单。'
                        policy = 'clarify'
                    else:
                        # A quoted note only permits inspection, never a form.
                        clarification, policy = None, 'inspect'
                except ValueError as exc:
                    clarification, policy = clarification or str(exc), 'clarify'
            elif isinstance(policy, ReportReceptor):
                # Only an independently verified assignment can change the
                # installed receptor during a read. Reuse the original rows.
                if (offered is not previous or not previous or previous.pdb or not previous.rows
                        or previous.input_error or receptor_ids(query) != {policy.pdb}):
                    policy = 'report_mismatch'
                else:
                    preflight, policy = replace(previous, pdb=policy.pdb), 'explain'
            elif policy == 'previous_report':
                preflight, clarification = previous or offered, None
            elif direct and policy != 'require_all':
                if policy in {'explain', 'compare_history'}:
                    if (not previous or (offered.pdb, offered.inputs) != (previous.pdb, previous.inputs)
                            or offered.ordinals != (previous.ordinals or tuple(range(1, len(previous.inputs) + 1)))):
                        return False
                    preflight = previous
                else:
                    preflight = offered
                    if not preflight.inputs and policy in {'inspect', 'use_passed'}:
                        policy = 'clarify'
            if (policy == 'inspect' and clarification is None and preflight
                    and not preflight.input_error and not preflight.rows):
                from .docking_preflight import review_inspection
                policy = await review_inspection(self.runtime, query, preflight,
                                                 current=preflight is previous, budget=review_budget)
                if (not self._live(sender) or sender.websocket.scope['agent_session_id'] != owner
                        or getattr(sender, '_ligand_preflight', None) is not current):
                    return True
        if (attachment is not None and attachment.active and attachment.root is not None
                and not self._terminal_settled(attachment.root)):
            await self._error(sender, 'docking_request_active', rejected=True)
            return True
        if clarification is not None:
            sender._ligand_preflight = LigandPreflight(owner, '', (), input_error=clarification, previous_report=prior)
            await self._error(sender, 'docking_unavailable', rejected=True,
                              batch_clarification=True, message=clarification)
            return True
        if preflight:
            # Only a follow-up can supply a missing PDB to the installed batch.
            # A new list has already bound its own receptor phrase.
            if (not ordinal_request and not isinstance(policy, DockingStop)
                    and policy in ('inspect', 'require_all', 'use_passed') and not preflight.input_error
                    and preflight is getattr(sender, '_ligand_preflight', None)):
                pdbs = receptor_ids(query)
                if pdbs and pdbs != {preflight.pdb}:
                    if preflight.pdb or len(pdbs) != 1:
                        return False
                    preflight = replace(preflight, pdb=pdbs.pop())
        # A proposal consumes a request as well as a durable docking journal slot.
        if (policy in ('select_ordinals', 'require_all', 'use_passed')
                and not (ordinal_request and ordinal_request.needs_source)
                and not (preflight and preflight.input_error) and not review_budget.reserve()):
            await self._error(sender, 'docking_unavailable', rejected=True,
                              message='本轮模型请求预算不足，无法准备确认单。尚未提交对接任务。')
            return True
        structure = deepcopy(getattr(sender, '_docking_structure', None))
        attachment = _Attachment(owner, uuid4().hex, uuid4().hex)
        sender._chat_docking = attachment
        delivered = False
        def mark_delivered():
            nonlocal delivered
            delivered = True
        def accepted():
            if not self._live(sender, attachment):
                return None
            return json.dumps({'type': 'request_accepted', 'turn_id': attachment.origin,
                               'trace_id': attachment.root_id}, ensure_ascii=False, allow_nan=False)
        await sender.send_text(None, capture=accepted, on_sent=mark_delivered)
        if delivered and self._live(sender, attachment):
            if not preflight or policy != 'previous_report':
                sender._ligand_preflight = preflight
            operation = (self._preflight(sender, attachment, query, history, structure, preflight, policy, ordinal_request)
                         if preflight else self._begin(sender, attachment, query, history, structure,
                             **({'batch': batch} if batch else {})))
            self._launch(sender, attachment, operation)
        return True

    async def _preflight(self, sender, attachment, query, history, structure, preflight, policy, ordinal_request=None):
        from .docking_preflight import check_ligands, receptor_ids

        def live():
            return self._live(sender, attachment) and (policy == 'previous_report'
                or sender._ligand_preflight is preflight)

        if not live():
            return True
        text = None
        if isinstance(policy, DockingStop):
            if policy.route == 'clarify' and ordinal_request and ordinal_request.original_request:
                preflight.pending_selection = ordinal_request
            text = (policy.reply or '无法核实本轮答复，未继续准备确认单。') + '\n尚未提交对接任务。'
        elif policy == 'report_mismatch':
            text = '无法将这次指定的受体或配体清单与记录对应。请核对受体编号、配体和顺序。尚未提交对接任务。'
        elif policy == 'clarify_ordinals':
            text = '请核对完整的候选编号、顺序和清单来源，再说明是否需要生成对接确认单。尚未提交对接任务。'
        elif ordinal_request and policy == 'cancel':
            text = '已取消这次清单选择。尚未提交对接任务。'
        elif ordinal_request and policy in ('clarify', 'unavailable'):
            preflight.pending_selection = ordinal_request
            text = ('暂时无法确认清单来源，请重试。' if policy == 'unavailable'
                    else '请确认是否允许按原编号和顺序准备确认单。') + '尚未提交对接任务。'
        elif ordinal_request:
            from src.system.env import get_int_env
            try:
                selected = await asyncio.to_thread(ordinal_request.resolve, preflight, self.runtime.references,
                    structure, get_int_env('MEDCHAT_DOCKING_MAX_BATCH_LIGANDS', 100))
            except ValueError as exc:
                text = str(exc)
            else:
                if not live():
                    return True
                if selected is None:
                    preflight.pending_selection = replace(ordinal_request, original_request=query)
                    text = '这些编号指预检清单，还是生成卡片？'
                else:
                    batch, prepared = selected
                    await self._begin(sender, attachment, query, history, structure, batch=batch,
                                      prepared=prepared, original_request=ordinal_request.original_request)
                    return False
        elif policy == 'previous_report':
            # A history question can quote an entire older ligand list.
            # Read the saved batch without installing this turn's parsed inputs.
            current = getattr(sender, '_ligand_preflight', None)
            report = current.previous_report if current and current.owner == attachment.owner else None
            pdbs = receptor_ids(query)
            if report is None:
                text = '当前会话没有上一批已完成的预检记录。'
            elif pdbs and pdbs != {report.pdb}:
                text = '上一批没有所问受体的预检记录。'
            else:
                text = f'上一批已完成的预检记录：\n受体 {report.pdb or "未指定"}\n{report.text}'
        elif policy == 'unavailable':
            text = '未能确认本次请求的意思，请重试。尚未提交对接任务。'
        elif preflight.input_error:
            text = '本批清单尚未完成预检。' + preflight.input_error
        elif policy not in ('inspect', 'explain', 'compare_history', 'require_all', 'use_passed'):
            text = '请说明要预检哪些配体、解释哪项结果，或是否允许跳过未通过的配体。尚未提交对接任务。'
        elif policy in {'explain', 'compare_history'} and not preflight.rows:
            text = '当前会话还没有这批配体的预检记录。可以先检查这批配体。'
        elif not preflight.pdb and not preflight.rows and policy in ('require_all', 'use_passed'):
            text = '请补充这批配体使用的受体 PDB 编号。尚未提交对接任务。'
        else:
            if not preflight.rows:
                await check_ligands(preflight, live)
            if not live():
                return True
            passed = [(i, result) for i, _, result in preflight.rows if result['ok']]
            may_prepare = (policy == 'use_passed' or
                           policy == 'require_all' and len(passed) == len(preflight.rows))
            if passed and may_prepare and preflight.pdb:
                batch = dict(pdb_id=preflight.pdb, ligands=[
                    dict(ordinal=i, smiles=r['canonical_smiles']) for i, r in passed])
                await self._begin(sender, attachment, query, history, structure, batch=batch,
                                  prepared={i: r for i, r in passed}, skipped=preflight.skipped())
                return False
            text = preflight.report()
            if policy == 'compare_history':
                text += '\n当前记录只能说明本批的检查结果，缺少可核对的上次制备条件。'
            elif passed and may_prepare and not preflight.pdb:
                text += '\n请补充这批配体使用的受体 PDB 编号。'
            elif policy == 'require_all' and len(passed) < len(preflight.rows):
                text += '\n整批已暂停。'
            text += '\n尚未提交对接任务。'

        def finish_report():
            # The next chat may arrive before this task returns from send_text.
            # The runtime retains the task until it exits.
            attachment.work = None

        failed = policy in ('unavailable', 'report_mismatch') or isinstance(policy, DockingStop) and not policy.reply
        for frame in (dict(type='agent_result', display_answer=text), dict(type='complete', content=text)):
            frame.update(status='failed' if failed else 'completed',
                         trace_id=attachment.root_id, turn_id=attachment.origin)
            await sender.send_text(None, capture=lambda: json.dumps(frame, ensure_ascii=False) if live() else None,
                                   on_sent=finish_report if frame['type'] == 'complete' else None)
        return True

    async def _begin(self, sender, attachment, query, history, structure, *, batch=None, prepared=None,
                     skipped=None, original_request=None):
        refresh = getattr(self.runtime.application, '_refresh_llm_config_from_env', None)
        if refresh is not None:
            await refresh()
        if not self._live(sender, attachment):
            return
        metadata = {'chat_docking': True}
        if batch is not None:
            metadata['batch_request_sha256'] = hashlib.sha256(query.encode('utf-8')).hexdigest()
            from .docking_request import ReviewedBatch
            batch = ReviewedBatch.capture(attachment.owner, query, batch, skipped or (),
                                          original_request=original_request)
        await finish_on_cancel(asyncio.to_thread(self.runtime.store.start_run,
            dict(trace_id=attachment.root_id, session_id=attachment.owner,
                 status='running', metadata=metadata), exclusive=True))
        if not self._live(sender, attachment):
            return
        beginning = self._retain(asyncio.create_task(self.coordinator.begin(
            root_id=attachment.root_id, owner_session_id=attachment.owner,
            origin_turn_id=attachment.origin, query=query, history=history,
            descriptors=[], enable_tools=True, mode=self.runtime.wire_mode, structure_context=structure,
            **({'batch': batch} if batch else {}), **({'prepared': prepared, 'skipped': skipped} if prepared else {}))))
        try:
            # begin captures and installs its root before its first suspension.
            await asyncio.sleep(0)
            attachment.root = self.coordinator._owned(attachment.root_id, attachment.owner)
            if attachment.root is not None:
                attachment.identity = (attachment.root.task_id, attachment.root.preparation_id)
            if attachment.root is not None and self._live(sender, attachment):
                await sender.send_docking_view(self.coordinator, root_id=attachment.root_id)
            await finish_on_cancel(beginning)
        finally:
            if not self._live(sender, attachment):
                await self._close(attachment)

    async def _refresh(self, attachment):
        await self.coordinator.status(root_id=attachment.root_id, owner_session_id=attachment.owner)

    async def _show(self, sender, attachment):
        if not self._live(sender, attachment) or attachment.root is None:
            logger.warning("chat docking view unavailable root_present=%s",
                           attachment.root is not None)
            await self._error(sender, 'docking_unavailable', settled_attachment=attachment)
            return
        if self.coordinator._owned(attachment.root_id, attachment.owner) is not attachment.root:
            root = attachment.root
            reason = getattr(root, 'reason', None)
            logger.warning("chat docking root no longer owned closed=%s phase=%s reason=%s close_state=%s",
                           getattr(root, 'closed', None), getattr(root, 'phase', None),
                           reason, getattr(root, 'close_state', None))
            if reason == 'source_unavailable':
                await self._error(sender, 'docking_unavailable', settled_attachment=attachment,
                    message='已检索到结构，但其来源或实验结构身份未通过对接认证；本次未启动对接。请在分子对接页面重新选择并确认结构。',
                    source_unavailable=True)
                return
            if reason in _PREFLIGHT_MESSAGES:
                await self._error(sender, 'docking_unavailable', settled_attachment=attachment,
                    message=_PREFLIGHT_MESSAGES[reason], preflight_unavailable=True)
                return
            if not await self._released_failure(sender, attachment):
                await self._error(sender, 'docking_unavailable', settled_attachment=attachment)
            return
        root = attachment.root
        # Another connection may own a physical status read after this
        # attachment's refresh. That temporary owner is not a publication
        # failure; leave the root intact for the next explicit watch.
        if (root.phase == 'RESULT_PENDING' and not attachment.read_only
                and (root.task is None or root.task.done())):
            from .docking_publication import publish_docking_result
            await publish_docking_result(self.coordinator,
                root_id=attachment.root_id, owner_session_id=attachment.owner)
        if not self._live(sender, attachment):
            return
        publication = root.publication
        receipt = await sender.send_docking_view(self.coordinator, root_id=attachment.root_id)
        if (receipt.delivery == 'delivered' and self._live(sender, attachment)
                and not attachment.read_only and not attachment.history_recorded
                and publication is not None and root.publication is publication
                and publication.outcome is not None and publication.outcome.status == 'SUCCEEDED'
                and publication.candidate is not None and root.phase == 'SUCCEEDED'):
            # A bounded fact/reference, never model memory, nonce, an approval,
            # or a durable lookup from which execution could be reconstructed.
            previous = getattr(sender, '_docking_history', ())
            sender._docking_history = (*previous[-15:], dict(outcome='SUCCEEDED',
                root_id=root.root_id, task_id=root.task_id,
                completion_digest=publication.candidate.completion_digest))
            attachment.history_recorded = True

    async def _released_failure(self, sender, attachment):
        # A confirmed close releases the coordinator's heavy root. Only the
        # original attachment may emit its non-success cleanup receipt; no
        # preview, result, persisted lookup or reconstructed authority is used.
        root = attachment.root
        statuses = {'UNAVAILABLE': 'UNKNOWN', 'UNKNOWN': 'UNKNOWN', 'FAILED': 'FAILED',
                    'CLOSED': 'CANCELLED', 'CANCELLED': 'CANCELLED', 'TIMED_OUT': 'TIMED_OUT'}
        revision = root.accepted_revision if root is not None else None
        def current():
            return (self._live(sender, attachment) and root is not None and root.closed
                and root.root_id not in self.coordinator._roots and root.phase in statuses
                and root.close_state in {'confirmed', 'not_acquired'}
                and root.publication is None and (root.task is None or root.task.done())
                and not root.preparation_owners and root.owner == attachment.owner
                and root.root_id == attachment.root_id and root.origin == attachment.origin
                and (root.task_id, root.preparation_id) == attachment.identity
                and root.accepted_revision == revision)
        if (not current() or type(sender._docking_generation) is not int
                or not 0 <= sender._docking_generation < 2**53 - 1):
            return False
        sequence = sender._docking_generation + 1
        status = statuses[root.phase]
        event = dict(type='docking_event', schema='DockingView@1',
            request_id=root.root_id, root_trace_id=root.root_id, task_id=root.task_id,
            preparation_id=root.preparation_id, origin_turn_id=root.origin,
            revision=root.accepted_revision, sequence=sequence, send_generation=sequence,
            phase='terminal', segment_complete=True, terminal=True, view_status=status,
            task_status='unavailable', cleanup_status='settled', reason_code='status_' + status.lower(),
            persistence_pending=False, missing_fields=[], preview=None, result=None)
        async def capture(binding):
            if not current():
                raise ValueError('docking_view_unavailable')
            return json.dumps(event, ensure_ascii=False, allow_nan=False)
        receipt = await sender._send_docking_operation(None, capture=capture,
            identity=dict(root_id=root.root_id, task_id=root.task_id, turn_id=root.origin,
                          revision=root.accepted_revision, sequence=sequence))
        return receipt.delivery == 'delivered'

    @staticmethod
    def _terminal_settled(root):
        from .docking_coordinator import _pending_preparation
        if root.task is not None and not root.task.done() or _pending_preparation(root):
            return False
        execution = root.input_context._execution if root.input_context is not None else None
        if execution is not None and (not execution.settled or execution.pending):
            return False
        if root.publication is not None:
            state = root.publication
            if state.outcome is None or state.task is not None and not state.task.done():
                return False
            if state.outcome.status == 'SUCCEEDED':
                return state.task is not None
            # A failed publication does not become success, but its confirmed
            # suppression/cleanup may release admission for a new explicit chat.
            return (root.closed and root.close_state == 'confirmed'
                and state.reconciliation in {'not_needed', 'confirmed'}
                and (state.task is not None or state.started is False
                     and state.receipt is None and state.candidate is None))
        return root.closed and root.close_state in {'confirmed', 'not_acquired'}

    async def _close(self, attachment):
        root = attachment.root
        if root is not None and not attachment.read_only:
            await self.coordinator._close_owned_root(root)

    async def disconnect(self, sender):
        attachment = getattr(sender, '_chat_docking', None)
        sender._docking_structure = None
        sender._ligand_preflight = None
        sender._docking_history = ()
        if attachment is None or not attachment.active:
            return
        attachment.active = False
        # Keep physical work in the existing runtime until actual drain. A
        # read-only reconnect does not gain cancellation authority over its root.
        self._retain(asyncio.create_task(self._close(attachment)))
