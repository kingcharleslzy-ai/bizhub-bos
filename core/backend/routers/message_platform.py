from __future__ import annotations

from contextlib import asynccontextmanager, nullcontext, suppress
from datetime import date, datetime, timedelta
import hmac
import json
import math
from pathlib import Path
import time

from fastapi import APIRouter, Depends, HTTPException, Request
from starlette.datastructures import UploadFile
from backend.config import settings
from backend.modules.platform.operations.public import (
    LedgerError, LedgerUnavailable, LedgerStockShortage, MAX_REQUEST_BYTES, TableRejected, opening_import, opening_setup, refusal_text,
)
from backend.modules.platform.source_ingress.public import intake_as_person, intake_channel_status, message_store
from backend.modules.trade_core.public import digest_json
from backend.modules.inventory.public import native_stock_report
from backend.modules.finance_evidence.public import einvoice_intake, expense_claims, fund_statement_import, native_funds
from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.platform.agent_attention.public import get_business_history_session
from .auth import (
    authorize_management_permissions,
    current_authenticated_actor,
    require_auth,
    verified_session_client,
)
from ..schemas.message_platform import (
    MessagePlatformSummaryOut,
    NotificationSwitchSetIn,
    NotificationSwitchesOut,
    WorkItemActionIn,
    FeeEntryIn,
    TransferReconcileIn,
    ExpenseClaimIn,
    OpeningImportIn,
    ReceiptClaimIn,
)
from backend.modules.platform.message_operations.message_platform_service import (
    read_message_platform_summary,
)
from backend.modules.platform.message_operations.ai_patrol_push_switch import (
    SWITCH_KEYS,
    load_ai_patrol_push_state,
    set_connector_switch,
)

router = APIRouter(prefix="/api/message-platform", tags=["message-platform"])


@router.get("/summary", response_model=MessagePlatformSummaryOut)
async def get_summary():
    return await read_message_platform_summary()


_SWITCH_RESPONSE_KEYS = {
    "runtime_alert": "runtime_alert_enabled",
    "daily_brief": "daily_brief_push_enabled",
}


def _switches_payload(state: dict) -> dict:
    return {
        **{name: bool(state[key]) for name, key in _SWITCH_RESPONSE_KEYS.items()},
        "switches": {key: bool(state[key]) for key in SWITCH_KEYS if key in state},
        "external_connectors": dict(state.get("external_connectors") or {}),
        "updated_at": state.get("updated_at"),
        "updated_by": state.get("updated_by"),
    }


@router.get("/notification-switches", response_model=NotificationSwitchesOut)
async def get_notification_switches():
    return _switches_payload(load_ai_patrol_push_state())


@router.post("/notification-switches", response_model=NotificationSwitchesOut)
async def set_notification_switch_route(payload: NotificationSwitchSetIn):
    resolved_key = _SWITCH_RESPONSE_KEYS.get(payload.key, payload.key)
    try:
        state = set_connector_switch(
            key=resolved_key,
            enabled=payload.enabled,
            actor=current_authenticated_actor() or "management_user",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail="未登记的连接器开关") from exc
    return _switches_payload(state)


def _finance_own_card(claims, item_key: str) -> None:
    """财务只点派给他的单据卡片：派没派给他，由下面取卡片时用他本人的账号核。
    为什么在这里挡：读单出错、异常、值班台开关走同一个口子，那几样不核派给谁，是老板的事。"""
    if claims.get("role") == "finance" and not item_key.startswith(("review:wechat:", "review:erpnext:expense-claim:")):
        raise HTTPException(403, "这件事没派给你，请老板来办")


@router.post("/work-items/actions/preview")
async def preview_work_item_action_route(
    payload: WorkItemActionIn, db: AsyncSession = Depends(get_business_history_session), claims=Depends(require_auth),
):
    """待办处理预览（只读）：网页卡片、总监对话等所有渠道共用。"""

    _finance_own_card(claims, payload.item_key)
    from backend.modules.platform.agent_runtime.public import WorkItemActionError, preview_work_item_action

    try:
        with intake_as_person():
            return await preview_work_item_action(
                db, item_key=payload.item_key, action_id=payload.action_id, note=payload.note, edits=payload.edits,
            )
    except WorkItemActionError as exc:
        raise HTTPException(status_code=409 if exc.code.endswith(("not_open", "mismatch")) else 400,
                            detail={"code": exc.code, "message": exc.message}) from exc


@router.post("/work-items/actions/apply")
async def apply_work_item_action_route(
    payload: WorkItemActionIn, db: AsyncSession = Depends(get_business_history_session), claims=Depends(require_auth),
):
    """待办处理执行：带回预览指纹，写库由各类待办自己的 Owner 完成并回读。"""

    _finance_own_card(claims, payload.item_key)
    from backend.modules.platform.agent_runtime.public import WorkItemActionError, apply_work_item_action

    # 和网页“交给值班台”同一条规矩：现在没人接就不交，免得事情石沉大海。
    if settings.generic_runtime and payload.action_id in ("handoff", "rerun_hint") and (gap := await _duty_gap()):
        raise HTTPException(400, {"code": "duty_not_ready", "message": f"{gap}，现在交过去没人接，这件还在你手上"})
    try:
        with intake_as_person():
            return await apply_work_item_action(
                db, item_key=payload.item_key, action_id=payload.action_id, note=payload.note, edits=payload.edits,
                expected_preview_hash=payload.expected_preview_hash or "",
                actor=current_authenticated_actor() or "management_user", source="message_platform_web",
            )
    except WorkItemActionError as exc:
        raise HTTPException(status_code=409 if exc.code.endswith(("not_open", "mismatch")) else 400,
                            detail={"code": exc.code, "message": exc.message}) from exc
    except (ValueError, LookupError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=refusal_text(exc)) from exc


@asynccontextmanager
async def _personal(claims, *, read_only=False, allow_api_key=False):
    if not settings.generic_runtime:
        raise HTTPException(404, "本档案未启用通用收件")
    async with _own_ledger(claims, read_only=read_only, allow_api_key=allow_api_key) as erp:
        yield erp


@asynccontextmanager
async def _own_ledger(claims, *, read_only=False, allow_api_key=False):
    is_api_key = allow_api_key and claims.get("credential_kind") == "api_key"
    if claims.get("credential_kind") != "session" and not is_api_key:
        raise HTTPException(403, "请本人登录操作")
    try:
        if is_api_key and (_STATUS_DIR / "access.json").exists() and not _active_lease_verified():
            raise PermissionError("请先完成异地加密备份与恢复验通解锁正式账本")
        # 财务也能在这里办账（所有者定过收付款由老板和财务入账）；放他进哪几个写口子见 auth.py。
        erp = await verified_session_client(claims, read_only=read_only, allow_api_key=allow_api_key,
                                            allow_roles=frozenset({"admin", "finance"}))
        try:
            if not read_only or is_api_key:
                companies = await erp.read_method_get("frappe.client.get_list", doctype="Company",
                                                       fields='["name"]', limit_page_length=2)
                if not isinstance(companies, list) or len(companies) != 1 or companies[0].get("name") != settings.erpnext_company:
                    raise PermissionError("请先核实唯一获授权的收件公司")
            yield erp
        finally:
            await erp.close()
    except PermissionError as exc:
        raise HTTPException(403, str(exc)) from exc
    except (ValueError, LedgerStockShortage, message_store.OriginalMismatch) as exc:
        raise HTTPException(409, refusal_text(exc)) from exc
    except LedgerError as exc:
        raise HTTPException(403 if exc.status_code in (401, 403) else 409, refusal_text(exc)) from exc
    except (LedgerUnavailable, message_store.MessageStoreUnavailable, TimeoutError) as exc:
        raise HTTPException(503, "未取得完整回执，请用原请求号核查") from exc


@router.post("/submissions")
async def submit_originals(request: Request, claims=Depends(require_auth)):
    async with _personal(claims):
        length = request.headers.get("content-length", "")
        if not length.isdecimal() or int(length) > message_store.MAX_SUBMISSION_BYTES + 65536:
            raise HTTPException(413, "这一批太大了，合计不能超过 40 MB，请分两次投")
        async with request.form(max_files=message_store.MAX_ORIGINALS, max_fields=3, max_part_size=16384) as form:
            if (set(form) - {"request_id", "files", "note", "part"} or len(form.getlist("request_id")) != 1
                    or not str(form.get("part", "1")).isdecimal()):
                raise HTTPException(422, "请提供请求号和原件")
            files = form.getlist("files")
            if not all(isinstance(file, UploadFile) for file in files):
                raise HTTPException(422, "只收文件，不接收链接")
            return await message_store.submit_originals(
                sender=claims["erpnext_user"], request_id=str(form["request_id"]), note=str(form.get("note", "")),
                part=int(str(form.get("part", "1"))),
                files=[(file.filename or "", await file.read()) for file in files])


@router.post("/submissions/{request_id}/recall")
async def recall_submission(request_id: str, part: int = 1, claims=Depends(require_auth)):
    async with _personal(claims):
        return await message_store.submit_originals(sender=claims["erpnext_user"], request_id=request_id,
                                                    files=[], recall=True, part=part)


SHOWN_SUBMISSIONS = 3


@router.get("/submissions")
async def my_submissions(claims=Depends(require_auth)):
    """本人这一天里从网页、手机投的，新的在前：离开投单窗口再回来，首页和工作台照这份说。撤回的不列。"""
    from backend.modules.platform.message_operations.public import submission_results

    async with _personal(claims, read_only=True) as erp:
        user = claims["erpnext_user"]
        # 页面只摆最近几次，就只查这几次；多取一次只为知道还有没有更早的。
        rows = await message_store.recent_submissions(user, _business_now() - timedelta(days=1), SHOWN_SUBMISSIONS + 1)
        return {"items": await submission_results(erp, user, rows[:SHOWN_SUBMISSIONS]),
                "more": len(rows) > SHOWN_SUBMISSIONS}


@router.get("/submissions/{receipt}")
async def submission_detail(receipt: int, claims=Depends(require_auth)):
    """投的人看自己这一次读到哪、记成了什么。别人交的看不到。"""
    from backend.modules.platform.message_operations.public import submission_results

    async with _personal(claims, read_only=True) as erp:
        user = claims["erpnext_user"]
        # 网页投的收件由程序账号代建，投的人在账本里多半没有收件读权；是不是本人交的只认登记的交单人。
        row = await message_store.get_message(receipt, with_links=True)
        if not row or not row.source or row.source.get("channel") != "direct":
            row = await message_store.personal_message(erp, receipt)
        elif not message_store.submitted_by(row, user):
            row = None
        if not row or not row.source:
            raise PermissionError("这是别人交的原件，或者你没有权限看")
        # 一次投的多，分几批收（#5267）：给哪一批的编号都答这一次的全部。
        parts = await message_store.submission_parts(row) if row.source.get("channel") == "direct" else []
        return (await submission_results(erp, user, [parts or [row]]))[0]


@router.get("/stock/{report}")
async def stock(report: str, from_date: date, to_date: date, warehouse: str = "", item_code: str = "",
                claims=Depends(require_auth)):
    if report not in {"balance", "ledger"}:
        raise HTTPException(404, "未登记的库存报表")
    authorize_management_permissions(claims, "inventory.read")
    async with _personal(claims, read_only=True) as erp:
        return await native_stock_report(erp, company=settings.erpnext_company, ledger=report == "ledger",
                                         from_date=from_date, to_date=to_date, warehouse=warehouse, item_code=item_code)


def _business_now() -> datetime:
    from backend.modules.platform.operations.public import BUSINESS_TZ
    return datetime.now(BUSINESS_TZ).replace(tzinfo=None)


def _business_today() -> date:
    return _business_now().date()


@router.get("/figures")
async def five_figures(month: str, claims=Depends(require_auth)):
    """老板五数：各格独立状态，缺权、未开账、排队、读错都不写成 0。"""
    authorize_management_permissions(claims, "dashboard.read")
    async with _personal(claims, read_only=True) as erp:
        return await native_funds.five_figures(erp, company=settings.erpnext_company, month=month,
                                               today=_business_today(), stock_reader=native_stock_report)


@router.get("/figures/{figure}/lines")
async def figure_lines(figure: str, month: str, offset: int = 0, limit: int = 10, snapshot: str = "",
                       version: str = "", claims=Depends(require_auth)):
    if figure not in native_funds.FIGURES:
        raise HTTPException(404, "未登记的经营数字")
    authorize_management_permissions(claims, "dashboard.read")
    async with _personal(claims, read_only=True) as erp:
        return await native_funds.figure_lines(erp, company=settings.erpnext_company, figure=figure, month=month,
                                               today=_business_today(), offset=offset, limit=limit,
                                               snapshot=snapshot, version=version)


async def _funds(claims, payload, *, apply, plan, execute):
    authorize_management_permissions(claims, "sales.write", "procurement.write")
    async with _personal(claims) as erp:
        # 同机单写，确认前重读科目、流水和原单再比对预览。
        async with native_funds.funds_lock() if apply else nullcontext():
            preview, prepared = await plan(erp)
            proof = digest_json([claims["jti"], preview])
            if not apply:
                return {**preview, "preview_hash": proof}
            if not hmac.compare_digest(payload.expected_preview_hash or "", proof):
                raise HTTPException(409, detail={"message": "科目、流水或原单有变化，请重新确认", "current": preview})
            return await execute(erp, preview, prepared)


def _fee(payload: FeeEntryIn, claims, apply):
    async def plan(erp):
        preview = await native_funds.fee_entry_preview(
            erp, company=settings.erpnext_company, fee_account=payload.fee_account,
            bank_transaction=payload.bank_transaction, posting_date=payload.posting_date)
        return preview, None

    async def execute(erp, preview, _prepared):
        return await native_funds.fee_entry_apply(erp, preview)
    return _funds(claims, payload, apply=apply, plan=plan, execute=execute)


@router.post("/funds/fee/preview")
async def preview_fee(payload: FeeEntryIn, claims=Depends(require_auth)):
    return await _fee(payload, claims, False)


@router.post("/funds/fee/apply")
async def confirm_fee(payload: FeeEntryIn, claims=Depends(require_auth)):
    return await _fee(payload, claims, True)


def _transfer(payload: TransferReconcileIn, claims, apply):
    async def plan(erp):
        preview = await native_funds.transfer_preview(erp, company=settings.erpnext_company,
                                                      payment_entry=payload.payment_entry,
                                                      transactions=payload.bank_transactions)
        return preview, None

    async def execute(erp, preview, _prepared):
        return await native_funds.transfer_apply(erp, preview, user=claims["erpnext_user"])
    return _funds(claims, payload, apply=apply, plan=plan, execute=execute)


@router.post("/funds/transfer/preview")
async def preview_transfer(payload: TransferReconcileIn, claims=Depends(require_auth)):
    return await _transfer(payload, claims, False)


@router.post("/funds/transfer/apply")
async def confirm_transfer(payload: TransferReconcileIn, claims=Depends(require_auth)):
    return await _transfer(payload, claims, True)


# —— Wave 4 通用财税与开箱：数电票收件、资金明细导入、零期初确认、不装人事模块的费用报销（合议 6.1、6.4）。
# 全部本人账本会话，先预览、带预览摘要确认后才写；写入同机串行（沿用资金单写锁），确认前重读再比预览。


async def _form(request: Request, *, fields: set[str], max_files: int):
    length = request.headers.get("content-length", "")
    if not length.isdecimal() or int(length) > MAX_REQUEST_BYTES + 65536:
        raise HTTPException(413, "请提供长度明确的文件，整批不超过 12 MB")
    form = await request.form(max_files=max_files, max_fields=len(fields) + 1, max_part_size=16384)
    if set(form) - fields - {"files"}:
        raise HTTPException(422, "表单只收约定的栏位和文件")
    files = form.getlist("files")
    if not files or not all(isinstance(file, UploadFile) for file in files):
        raise HTTPException(422, "请上传文件")
    loaded = [(file.filename or "", await file.read()) for file in files]
    await form.close()
    return form, loaded


async def _confirm(claims, *, apply: bool, expected: str, plan, execute, lock: bool = True):
    """预览给摘要；确认时重算预览，对不上就请重新确认，对上了才执行。"""
    async with native_funds.funds_lock() if apply and lock else nullcontext():
        preview = await plan()
        proof = digest_json([claims["jti"], preview])
        if not apply:
            return {**preview, "preview_hash": proof}
        if not hmac.compare_digest(expected or "", proof):
            raise HTTPException(409, detail={"message": "账上或文件有变化，请重新确认", "current": preview})
        return await execute(preview)


# —— 数电票 ——

@router.post("/einvoice/preview")
async def einvoice_preview(request: Request, claims=Depends(require_auth)):
    """一批票据原件：按票归并、核账上现状、红票找原票、列候选；只读。"""
    authorize_management_permissions(claims, "sales.read", "procurement.read")
    async with _personal(claims, read_only=True) as erp:
        _, files = await _form(request, fields=set(), max_files=20)
        return await einvoice_intake.intake_preview(erp, company=settings.erpnext_company, files=files)


async def _attach(request: Request, claims, apply: bool):
    authorize_management_permissions(claims, "sales.write", "procurement.write")
    async with _personal(claims) as erp:
        form, files = await _form(request, fields={"vat_invoice", "expected_preview_hash"}, max_files=20)
        vat_invoice = str(form.get("vat_invoice") or "")

        async def plan():
            result = await einvoice_intake.intake_preview(erp, company=settings.erpnext_company, files=files)
            # 整批都得是这张已记税票的同票原件：夹带需补件、拒收或重复的文件整批不收，免得把没确认的材料挂上去。
            if (result["needs_supplement"] or result["duplicate_files"] or len(result["tickets"]) != 1
                    or result["tickets"][0].get("vat_invoice") != vat_invoice
                    or result["tickets"][0]["status"] != "recorded"):
                raise HTTPException(409, "这批文件不全是这张已记税票的同票原件，不能补挂")
            return {"vat_invoice": vat_invoice, "files": sorted(c["sha256"] for c in result["tickets"][0]["carriers"])}

        async def execute(preview):
            import hashlib

            approved = set(preview["files"])
            chosen = [(name, data) for name, data in files if hashlib.sha256(data).hexdigest() in approved]
            return await einvoice_intake.attach_carriers_apply(erp, vat_invoice=vat_invoice, files=chosen)
        return await _confirm(claims, apply=apply, expected=str(form.get("expected_preview_hash") or ""),
                              plan=plan, execute=execute)


@router.post("/einvoice/attach/preview")
async def einvoice_attach_preview(request: Request, claims=Depends(require_auth)):
    return await _attach(request, claims, False)


@router.post("/einvoice/attach/apply")
async def einvoice_attach_apply(request: Request, claims=Depends(require_auth)):
    return await _attach(request, claims, True)


@router.get("/einvoice/match")
async def einvoice_match(direction: str, claims=Depends(require_auth)):
    """有票无账、有账未配票、已全额分配；应收应付余额另列，不互相推断。"""
    authorize_management_permissions(claims, "sales.read", "procurement.read")
    async with _personal(claims, read_only=True) as erp:
        return await einvoice_intake.tax_match_status(erp, company=settings.erpnext_company, direction=direction)


# —— 资金明细 ——

async def _statement(request: Request, claims, apply: bool):
    authorize_management_permissions(claims, "sales.write", "procurement.write")
    async with _personal(claims) as erp:
        form, files = await _form(request, fields={"bank_account", "currency", "expected_preview_hash"}, max_files=1)
        name, content = files[0]

        async def plan():
            try:
                return await fund_statement_import.statement_preview(
                    erp, company=settings.erpnext_company, bank_account=str(form.get("bank_account") or ""),
                    currency=str(form.get("currency") or ""), file_name=name, content=content)
            except TableRejected as exc:
                raise HTTPException(422, str(exc)) from exc

        async def execute(preview):
            return await fund_statement_import.statement_apply(erp, preview, user=claims["erpnext_user"])
        return await _confirm(claims, apply=apply, expected=str(form.get("expected_preview_hash") or ""),
                              plan=plan, execute=execute)


@router.post("/funds/statement/preview")
async def statement_preview(request: Request, claims=Depends(require_auth)):
    return await _statement(request, claims, False)


@router.post("/funds/statement/apply")
async def statement_apply(request: Request, claims=Depends(require_auth)):
    return await _statement(request, claims, True)


@router.post("/funds/receipt-claim")
async def receipt_claim(payload: ReceiptClaimIn, claims=Depends(require_auth)):
    """回单声称的一笔对正式流水和付款单；``record_todo`` 为真时差额留原生待办，从不建款。"""
    authorize_management_permissions(claims, "sales.write" if payload.record_todo else "sales.read")
    async with _personal(claims, read_only=not payload.record_todo) as erp:
        return await fund_statement_import.receipt_claim_check(
            erp, company=settings.erpnext_company, bank_account=payload.bank_account, currency=payload.currency,
            reference=payload.reference, direction=payload.direction, amount=payload.amount,
            user=claims["erpnext_user"], record_todo=payload.record_todo)


# —— 开箱与期初 ——

_STATUS_DIR = Path("/run/bizhub")


def _offsite_verified() -> bool:
    """只认安装器只读挂载的独立恢复证明和有效租约，演练样本不能开通正式使用。"""
    try:
        backup = json.loads((_STATUS_DIR / "backup.json").read_bytes())
        access = json.loads((_STATUS_DIR / "access.json").read_bytes())
        if not isinstance(backup, dict) or not isinstance(access, dict):
            return False
        expires = access.get("expires")
        point = backup.get("recovery_point")
        return (backup.get("status") == "ok" and isinstance(point, str) and bool(point.strip())
                and backup.get("rehearsal") is False and backup.get("offsite_verified") is True
                and isinstance(expires, (int, float)) and math.isfinite(expires) and expires > time.time())
    except (OSError, ValueError, OverflowError):
        return False


def _active_lease_verified() -> bool:
    """核对当前宿主机正式访问租约有效（拒绝演练样本态，允许租约有效期内正常办理）。"""
    try:
        access = json.loads((_STATUS_DIR / "access.json").read_bytes())
        if not isinstance(access, dict) or access.get("synthetic") is True:
            return False
        expires = access.get("expires")
        return isinstance(expires, (int, float)) and not isinstance(expires, bool) and math.isfinite(expires) and expires > time.time()
    except (OSError, ValueError, OverflowError):
        return False


async def _duty_gap() -> str:
    """值班台现在为什么接不了活，空＝接得了。安装器将值班身份隔离在工种容器，网页服务没有它的钥匙，
    故障只看得到它每轮挂出来的探活摘要；开没开、填没填大模型钥匙、老板有没有按暂停按现在的算，不等它下一轮。"""
    from backend.modules.platform.agent_runtime.public import agent_model_routing, read_cloud_duty_status, read_duty_control

    if not settings.cloud_duty_desk_enabled:
        return "值班台没开"
    if settings.duty_desk_track != "acp_cli" and not agent_model_routing.model_ready("duty-desk"):
        return "大模型钥匙还没填，或者选的模型看不了图，值班台干不了活"
    status = read_cloud_duty_status()
    try:
        alive = 0 <= time.time() - datetime.fromisoformat(status["last_probe_at"]).timestamp() < 900
    except (KeyError, TypeError, ValueError, OverflowError, OSError):
        alive = False
    if not alive:
        return "值班台没在运行"
    paused = status.get("status") == "paused"
    with suppress(Exception):  # 开关只有老板读得到；读不到就照它上一轮挂出来的说
        paused = (await read_duty_control())["state"] == "paused"
    if paused:
        return "值班台暂停着"
    return f"值班台停下来了（{status.get('last_error') or '出了故障'}）" if status.get("consecutive_failures", 0) >= 3 else ""


@router.get("/handover")
async def handover_receivers(claims=Depends(require_auth)):
    """老板能把一件事交给谁：站点里的财务，和有自己账号的值班台（现在接不了活就带上原因）；``me`` 是收回来派给谁。
    交出、留话、收回由本人直接改账本自带的待办和评论，不经这里。一个都没有就回空，页面不出按钮。"""
    people: list[dict] = []
    if claims.get("role") != "admin" or claims.get("credential_kind") != "session":
        return {"me": "", "people": people}
    erp = await verified_session_client(claims, read_only=True)
    try:
        found = await erp.read_method_get("bizhub_erp.attention_board.receivers")
        owners, finance = found["owners"], found["finance"]
    except (LedgerError, LedgerUnavailable) as exc:
        raise HTTPException(503, "可以交给谁暂时没读到") from exc
    finally:
        await erp.close()
    # 待办不能派给系统管理员账号（账本不许），用它登录的就收回到第一个老板账号名下。
    names = [row["name"] for row in owners]
    me = claims["erpnext_user"] if claims["erpnext_user"] in names else next(iter(names), "")
    people += [{"user": row["name"], "label": row.get("full_name") or row["name"], "gap": ""} for row in finance if row["name"] not in names]
    if duty := settings.erpnext_duty_task_user.strip():
        people.append({"user": duty, "label": "值班台", "gap": await _duty_gap(), "duty": True})
    return {"me": me, "people": people if me else []}


async def _runtime_facts(sender: str) -> dict:
    """只有就绪渠道算已接通，进度页仅展示状态，不转发外部异常原文。"""
    ready, details = [], []
    if (settings.generic_runtime and settings.erpnext_company and settings.erpnext_site
            and message_store.verified_sender(sender) and "direct" in message_store.intake_sources()):
        try:
            await message_store.verify_ingress_user()
        except (PermissionError, LedgerError, LedgerUnavailable, TimeoutError, ValueError):
            details.append("直投身份未核实")
        else:
            ready.append("直投")
            details.append("直投已就绪")
    else:
        details.append("直投未启用")
    labels = {"ready": "已就绪", "disabled": "未配置或已停用", "connecting": "连接中", "error": "异常"}
    for row in intake_channel_status():
        if row["state"] == "ready":
            ready.append(row["label"])
        details.append(row["label"] + labels.get(row["state"], "待核实"))
    from backend.modules.platform.agent_runtime.public import agent_model_routing

    return {"model": agent_model_routing.model_ready("supervisor"),
            "duty": not await _duty_gap(), "backup": _offsite_verified(),
            "channels": ready, "channel_details": details}


@router.get("/opening/progress")
async def opening_progress(claims=Depends(require_auth)):
    authorize_management_permissions(claims, "dashboard.read")
    async with _personal(claims, read_only=True, allow_api_key=True) as erp:
        return await opening_setup.setup_progress(erp, company=settings.erpnext_company, today=_business_today(),
                                                  runtime=await _runtime_facts(claims["erpnext_user"]))


async def _zero_opening(request: Request, claims, apply: bool):
    authorize_management_permissions(claims, "sales.write", "procurement.write")
    body = await request.json()
    if not isinstance(body, dict) or set(body) - {"expected_preview_hash"}:
        raise HTTPException(422, "零期初确认只收预览摘要参数")
    company = settings.erpnext_company
    async with _personal(claims, read_only=not apply, allow_api_key=True) as erp:
        return await _confirm(
            claims,
            apply=apply,
            expected=str(body.get("expected_preview_hash") or ""),
            plan=lambda: opening_setup.zero_opening_preview(erp, company=company),
            execute=lambda preview: opening_setup.zero_opening_apply(erp, preview, user=str(claims["erpnext_user"])),
        )


@router.post("/opening/zero/preview")
async def zero_opening_preview(request: Request, claims=Depends(require_auth)):
    return await _zero_opening(request, claims, False)


@router.post("/opening/zero/apply")
async def zero_opening_apply(request: Request, claims=Depends(require_auth)):
    return await _zero_opening(request, claims, True)


# —— 老底子：库存、欠款、名单（#5068） ——

async def _opening_import(claims, *, kind: str, day: str, rows: list[dict], expected: str = "", apply: bool = False):
    about = {"company": settings.erpnext_company, "kind": kind, "day": date.fromisoformat(day or str(_business_today()))}
    async with _own_ledger(claims) as erp:
        return await _confirm(claims, apply=apply, expected=expected, plan=lambda: opening_import.plan(erp, **about, rows=rows),
                              execute=lambda preview: opening_import.apply(erp, preview, **about))


@router.post("/opening/import/preview")
async def opening_import_preview(request: Request, claims=Depends(require_auth)):
    """一张表或一张照片读成一行行，对着账本核一遍，还没录。"""
    from backend.modules.entry.public import PrefillRefused, read_list

    authorize_management_permissions(claims, "sales.write", "procurement.write")
    form, [(_name, content)] = await _form(request, fields={"kind", "day"}, max_files=1)
    kind = str(form.get("kind"))
    if kind not in opening_import.KINDS:
        raise HTTPException(422, "请先选录哪一样")
    try:
        rows = await read_list(opening_import.KINDS[kind], content=content, media_type=str(form.getlist("files")[0].content_type or ""))
    except PrefillRefused as exc:
        raise HTTPException(422, str(exc)) from exc
    return await _opening_import(claims, kind=kind, day=str(form.get("day") or ""), rows=rows)


@router.post("/opening/import/apply")
async def opening_import_apply(payload: OpeningImportIn, claims=Depends(require_auth)):
    authorize_management_permissions(claims, "sales.write", "procurement.write")
    return await _opening_import(claims, kind=payload.kind, day=payload.day, rows=payload.rows, expected=payload.expected_preview_hash, apply=True)


# —— 费用报销（不装人事模块） ——

async def _expense(payload: ExpenseClaimIn, claims, apply: bool):
    authorize_management_permissions(claims, "procurement.write")
    async with _personal(claims) as erp:
        request = expense_claims.request_from_payload(payload.model_dump())

        async def plan():
            return await expense_claims.expense_preview(erp, company=settings.erpnext_company, request=request,
                                                        today=_business_today())

        async def execute(preview):
            return await expense_claims.expense_apply(erp, preview, user=claims["erpnext_user"])
        return await _confirm(claims, apply=apply, expected=payload.expected_preview_hash or "", plan=plan,
                              execute=execute)


@router.post("/expense/preview")
async def expense_preview(payload: ExpenseClaimIn, claims=Depends(require_auth)):
    return await _expense(payload, claims, False)


@router.post("/expense/apply")
async def expense_apply(payload: ExpenseClaimIn, claims=Depends(require_auth)):
    return await _expense(payload, claims, True)
