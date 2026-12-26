"""生产轮次与加工任务的站内同事务写口（由 ``bizhub_erp.ledger_apply.apply`` 统一调度）。

承载两类原子动作：
1. ``production_upsert`` / ``production_cancel_plan`` / ``production_confirm_stage``：生产轮次与加工任务按来源键幂等新建、按行键合并阶段明细、作废计划及确认倒回阶段，同一事务写时间线说明并挂私有原件。
2. ``production_growth_daily``：多阶段生产日报与车间计划的站内同事务组合动作（工位归属核对、唯一在产轮次与计划激活、轮次号顺延、阶段先后与同日冲突校验、完工消计划、时间线说明与私有附件挂接）；``preview=True`` 真跑完校验与保存钩子后由 ``ledger_apply`` 整体回滚。
"""

from __future__ import annotations

from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
import hashlib
import json
import re
import unicodedata
from typing import Any

import frappe

from bizhub_erp.business_rule_errors import BusinessRuleRejected
from bizhub_erp.production_config import (
	is_active_status, is_discarded_status, is_planned_status, normalize_attention_config, production_profile, status_roles,
)
from bizhub_erp.production_rules import (
	HUMAN_CONFIRMED_REWORK_PREFIX, checked_run_stage_names, growth_actual_run_filters, growth_plan_expired,
	growth_plan_expiry_cutoff, repeat_stage_outcome, route_order_violations, stage_rules, starts_new_run,
)

PRODUCTION_DOCTYPES = ("Production Run", "Processing Task")
PRODUCTION_OPS = (
	"production_upsert",
	"production_cancel_plan",
	"production_confirm_stage",
	"production_growth_daily",
	"production_processing_tasks",
)
_NUMERIC_PRODUCTION_FIELDS = frozenset({
	"human_confirmed", "voided", "crystal_weight_g", "seed_quantity", "target_thickness_mm",
})
_PLAN_FIELDS = [
	"name", "modified", "docstatus", "status", "workstation", "crystal_system", "run_no",
	"start_date", "planned_start_date", "plan_source_message", "bizhub_source_key",
	"expected_lift_date", "forecast_basis", "planned_stage", "planned_lift_date", "lift_plan_source_message",
]


class _RuleError(Exception):
	def __init__(self, code: str, detail: str = "", *, risk_code: str | None = None) -> None:
		super().__init__(f"{code}:{detail}" if detail else code)
		self.code = code
		self.detail = detail
		self.risk_code = risk_code


def _key_fingerprint(content: Any) -> str:
	return hashlib.sha256(
		json.dumps(content, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
	).hexdigest()[:16]


def _parse_day(value: Any) -> date | None:
	if not value:
		return None
	if isinstance(value, date):
		return value
	try:
		return date.fromisoformat(str(value)[:10])
	except (TypeError, ValueError):
		return None


def _same_prod_value(key: str, current: Any, desired: Any) -> bool:
	if key in _NUMERIC_PRODUCTION_FIELDS:
		return float(current or 0) == float(desired or 0)
	return str(current or "") == str(desired or "")


def _apply_patch_to_doc(doc, values: dict[str, Any]) -> bool:
	changed = False
	for key, value in values.items():
		if key == "stages":
			continue
		if not _same_prod_value(key, doc.get(key), value):
			doc.set(key, value)
			changed = True
	if "stages" in values:
		by_key = {row.get("bizhub_line_key"): row for row in (doc.get("stages") or ()) if row.get("bizhub_line_key")}
		seen = set()
		for incoming in values["stages"] or ():
			line_key = incoming.get("bizhub_line_key")
			if not line_key or line_key in seen:
				frappe.throw("同一轮的阶段来源行键不能为空或重复")
			seen.add(line_key)
			existing_row = by_key.get(line_key)
			if existing_row is None:
				doc.append("stages", dict(incoming))
				changed = True
			else:
				for field, val in incoming.items():
					if not _same_prod_value(field, existing_row.get(field), val):
						existing_row.set(field, val)
						changed = True
	return changed


def _doc_matches_patch(doc, values: dict[str, Any]) -> bool:
	for key, value in values.items():
		if key == "stages":
			continue
		if not _same_prod_value(key, doc.get(key), value):
			return False
	if "stages" in values:
		by_key = {row.get("bizhub_line_key"): row for row in (doc.get("stages") or ()) if row.get("bizhub_line_key")}
		seen = set()
		for incoming in values["stages"] or ():
			line_key = incoming.get("bizhub_line_key")
			if not line_key or line_key in seen:
				frappe.throw("同一轮的阶段来源行键不能为空或重复")
			seen.add(line_key)
			existing_row = by_key.get(line_key)
			if existing_row is None:
				return False
			if any(not _same_prod_value(field, existing_row.get(field), val) for field, val in incoming.items()):
				return False
	return True


def _evidence_complete(doctype: str, name: str, action: dict[str, Any], files: dict[str, Any]) -> bool:
	from bizhub_erp.ledger_apply import _has_attachment, _refs, _timeline_note

	note = str(action.get("note") or (action.get("doc") or action.get("values") or {}).get("remarks") or "").strip()
	if note and not _timeline_note(doctype, name, note, execute=False):
		return False
	for ref in _refs(action, files):
		if not _has_attachment(doctype, name, files[ref]):
			return False
	return True


def _write_evidence(doctype: str, name: str, action: dict[str, Any], files: dict[str, Any], *,
                    preview: bool, note_override: str | None = None) -> tuple[bool, list[str]]:
	from bizhub_erp.ledger_apply import _attach, _has_attachment, _refs, _timeline_note

	changed = False
	made_files: list[str] = []
	refs = _refs(action, files)
	missing = [ref for ref in refs if not _has_attachment(doctype, name, files[ref])]
	if missing:
		changed = True
		if not preview:
			made_files = _attach(doctype, name, missing, files)
	note = str(
		note_override if note_override is not None
		else (action.get("note") or (action.get("doc") or action.get("values") or {}).get("remarks") or "")
	).strip()
	if note and not _timeline_note(doctype, name, note, execute=not preview):
		changed = True
	return changed, made_files


def pending(action: dict[str, Any], files: dict[str, Any]) -> tuple[bool, str | None]:
	"""Return ``(already_done, existing_name)`` for ``ledger_apply._pending_actions``."""
	op = action.get("op")
	if op in {"production_growth_daily", "production_processing_tasks"}:
		# 生产日报与加工任务组合动作统一在执行器锁内判断幂等并返回完整结构化结果。
		return False, None
	if op == "production_upsert":
		doctype = action.get("doctype")
		if doctype not in PRODUCTION_DOCTYPES:
			frappe.throw("无效的生产单据类型")
		mode = action.get("mode") or ("ensure" if "doc" in action else "set")
		if mode == "ensure":
			doc_values = action.get("doc") or {}
			key = str(doc_values.get("bizhub_source_key") or "").strip()
			if not key:
				frappe.throw("要建的生产单必须带来源键")
			name = frappe.db.get_value(doctype, {"bizhub_source_key": key}, "name")
			if not name:
				return False, None
			doc = frappe.get_doc(doctype, name)
			patch = action.get("values") or {}
			if patch and not _doc_matches_patch(doc, patch):
				return False, name
			if int(doc.docstatus or 0) != 2 and not _evidence_complete(doctype, name, action, files):
				return False, name
			return True, name
		name = action.get("name")
		if not name or not frappe.db.exists(doctype, name):
			return False, None
		doc = frappe.get_doc(doctype, name)
		key = doc.get("bizhub_source_key")
		if action.get("bizhub_source_key", key) != key:
			frappe.throw("生产单号与来源键不一致，请重新预览")
		patch = action.get("values") or {}
		if not _doc_matches_patch(doc, patch):
			return False, name
		if int(doc.docstatus or 0) != 2 and not _evidence_complete(doctype, name, action, files):
			return False, name
		return True, name
	if op == "production_cancel_plan":
		name = action.get("name")
		if not name and action.get("ref"):
			name = frappe.db.get_value("Production Run", {"bizhub_source_key": action["ref"]}, "name")
		if not name or not frappe.db.exists("Production Run", name):
			return False, None
		return int(frappe.db.get_value("Production Run", name, "docstatus") or 0) == 2, name
	if op == "production_confirm_stage":
		name = action.get("name")
		if not name or not frappe.db.exists("Production Run", name):
			return False, None
		doc = frappe.get_doc("Production Run", name)
		stage_row = action.get("stage_row")
		row = next((item for item in (doc.get("stages") or ()) if item.name == stage_row and not item.get("voided")), None)
		if row is None or int(row.get("human_confirmed") or 0) != 1:
			return False, name
		note = f"{action.get('actor') or ''} 确认阶段 {stage_row}：{action.get('basis') or ''}".strip()
		return _evidence_complete("Production Run", name, {**action, "note": note}, files), name
	frappe.throw("无效的生产写入动作 " + str(op))


def _run_upsert(action: dict[str, Any], files: dict[str, Any], *, preview: bool,
                created: dict[str, str], changed: list[str], attached: list[str],
                production_docs: list[dict[str, Any]]) -> bool:
	doctype = action.get("doctype")
	if doctype not in PRODUCTION_DOCTYPES:
		frappe.throw("无效的生产单据类型")
	mode = action.get("mode") or ("ensure" if "doc" in action else "set")
	patch = dict(action.get("values") or {})
	did_change = False
	inserted = False
	if mode == "ensure":
		values = dict(action.get("doc") or {})
		key = str(values.get("bizhub_source_key") or "").strip()
		if not key:
			frappe.throw("要建的生产单必须带来源键")
		ref = action.get("ref") or key
		existing_name = frappe.db.get_value(doctype, {"bizhub_source_key": key}, "name", for_update=True)
		if existing_name:
			doc = frappe.get_doc(doctype, existing_name, for_update=True)
		else:
			doc = frappe.get_doc({"doctype": doctype, **values})
			if action.get("today"):
				doc.flags.bizhub_today = action["today"]
			_apply_patch_to_doc(doc, patch)
			doc.insert()
			inserted = True
			did_change = True
	elif mode == "set":
		ref = action.get("ref")
		name = action.get("name")
		if not name or not frappe.db.exists(doctype, name):
			frappe.throw(f"找不到生产单据 {doctype} {name}")
		doc = frappe.get_doc(doctype, name, for_update=True)
		key = doc.get("bizhub_source_key")
		if action.get("bizhub_source_key", key) != key:
			frappe.throw("生产单号与来源键不一致，请重新预览")
	else:
		frappe.throw("无效的生产写入动作")

	if not inserted and patch and not _doc_matches_patch(doc, patch):
		if int(doc.docstatus or 0) != 0:
			frappe.throw("生产单已提交或作废，请重新预览")
		expected = action.get("expected_modified")
		if expected and str(doc.modified) != str(expected):
			frappe.throw("这张生产单已变化，请重新预览")
		if action.get("today"):
			doc.flags.bizhub_today = action["today"]
		_apply_patch_to_doc(doc, patch)
		doc.save()
		changed.append(doc.name)
		did_change = True

	reported_name = (key if (preview and inserted) else doc.name)
	if ref:
		created[ref] = reported_name
	ev_changed = False
	if int(doc.docstatus or 0) != 2:
		ev_changed, new_files = _write_evidence(doctype, doc.name, action, files, preview=preview)
		attached.extend(new_files)
		if ev_changed:
			did_change = True
		production_docs.append({
			"doctype": doctype,
			"name": reported_name,
			"key": str(doc.get("bizhub_source_key") or ""),
			"inserted": inserted,
			"updated": not inserted and doc.name in changed,
			"linked": ev_changed,
		})
	return did_change


def _run_cancel_plan(action: dict[str, Any], *, preview: bool, created: dict[str, str],
                     cancelled: list[str]) -> bool:
	from bizhub_erp.production_runs import _cancel_plan

	prof = production_profile()
	name = action.get("name") or (created.get(action["ref"]) if action.get("ref") else None)
	if action.get("ref") and name in (None, action["ref"]):
		name = frappe.db.get_value("Production Run", {"bizhub_source_key": action["ref"]}, "name", for_update=True)
	if not name or not frappe.db.exists("Production Run", name):
		if preview:
			return True
		frappe.throw("计划已变化，请重新预览")
	doc = frappe.get_doc("Production Run", name, for_update=True)
	if not is_planned_status(doc.status, profile=prof):
		frappe.throw("计划已变化，请重新预览")
	status = int(doc.docstatus or 0)
	reason = str(action.get("reason") or "").strip()
	if status == 2:
		return False
	if status == 0 and action.get("modified") and str(doc.modified) != str(action["modified"]):
		frappe.throw("计划已变化，请重新预览")
	if status == 1 and str(doc.remarks or "") != reason:
		frappe.throw("计划已变化，请重新预览")
	if status == 0:
		_cancel_plan(doc, reason)
	else:
		doc.flags.ignore_permissions = True
		doc.cancel()
		doc.add_comment("Comment", reason)
	cancelled.append(doc.name)
	return True


def _run_confirm_stage(action: dict[str, Any], files: dict[str, Any], *, preview: bool,
                       changed: list[str], attached: list[str],
                       production_docs: list[dict[str, Any]]) -> tuple[bool, dict[str, Any]]:
	name = action.get("name")
	stage_row = action.get("stage_row")
	actor = str(action.get("actor") or "").strip()
	basis = str(action.get("basis") or "").strip()
	if not name or not frappe.db.exists("Production Run", name):
		return False, {"error": f"growth_stage_row_missing:{stage_row}", "code": "growth_stage_row_missing"}
	doc = frappe.get_doc("Production Run", name, for_update=True)
	row = next((item for item in (doc.get("stages") or ()) if item.name == stage_row and not item.get("voided")), None)
	if row is None:
		return False, {"error": f"growth_stage_row_missing:{stage_row}", "code": "growth_stage_row_missing"}
	target = {
		"production_run": doc.name,
		"stage_row": stage_row,
		"stage": row.stage,
		"stage_date": str(row.stage_date),
	}
	pack = frappe.conf.get("bizhub_profile_pack") or {}
	prof = production_profile()
	rules = stage_rules(pack, doc.crystal_system, profile=prof)
	comparison = [
		{"id": other.name, "stage": other.stage, "notes": other.get("remarks"),
		 "date": _parse_day(other.stage_date)}
		for other in (doc.get("stages") or ())
		if other.name != stage_row and not other.get("voided") and _parse_day(other.stage_date) is not None
	]
	row_day = _parse_day(row.stage_date)
	if int(row.get("human_confirmed") or 0) != 1 and (
		row_day is None or not route_order_violations(rules, comparison, stage=row.stage, event_date=row_day)
	):
		return False, {
			"error": f"growth_timeline_conflict_no_longer_active:{stage_row}",
			"code": "growth_timeline_conflict_no_longer_active",
		}
	did_change = False
	if int(row.get("human_confirmed") or 0) != 1:
		row.human_confirmed = 1
		doc.save()
		changed.append(doc.name)
		did_change = True
	note = f"{actor} 确认阶段 {stage_row}：{basis}"
	ev_changed, new_files = _write_evidence("Production Run", doc.name, action, files, preview=preview, note_override=note)
	attached.extend(new_files)
	if ev_changed:
		did_change = True
	if row.get("source_message"):
		production_docs.append({
			"doctype": "Production Run",
			"name": doc.name,
			"key": str(doc.get("bizhub_source_key") or ""),
			"messages": [int(row.source_message)] if str(row.source_message).isdecimal() else [],
		})
	return did_change, {"target": target, "changed": did_change}


def _current_workstation_runs(workstations: list[str], *, today: date, prof: dict, fields=None) -> list[dict[str, Any]]:
	if not workstations:
		return []
	roles = status_roles(profile=prof)
	return frappe.get_all(
		"Production Run",
		filters={
			"workstation": ["in", workstations],
			"docstatus": ["<", 2],
			"status": ["not in", sorted(roles["not_actual"])],
			"start_date": ["<=", today.isoformat()],
			**growth_actual_run_filters(profile=prof),
		},
		fields=fields or ["name", "workstation", "start_date", "end_date", "status", "run_no", "crystal_system"],
		order_by="start_date desc, creation desc, name desc",
		page_length=0,
	)


def _active_workstation_systems(attn_cfg: dict) -> dict[str, str]:
	systems_map = attn_cfg.get("workstationSystems") or {}
	rows = frappe.get_all(
		"Workstation",
		filters={"disabled": 0},
		fields=["name", "workstation_name", "workstation_type"],
		page_length=0,
	)
	out: dict[str, str] = {}
	for row in rows:
		label = str(row.get("workstation_name") or row.get("name") or "")
		if not label.isdecimal():
			continue
		system = systems_map.get(row.get("workstation_type")) if systems_map else ""
		out[str(int(label))] = system
	return out


def _run_batch_number(run_no: Any, prefix: str) -> int | None:
	text = str(run_no or "").strip()
	if not text:
		return None
	if prefix:
		match = re.fullmatch(rf"{re.escape(prefix)}([1-9][0-9]*)", text, re.IGNORECASE)
		return int(match.group(1)) if match else None
	return int(text) if text.isdecimal() and int(text) > 0 else None


def _next_run_no(workstation: str, system: str, *, pack: dict, prof: dict) -> str:
	roles = status_roles(profile=prof)
	prefixes = (((pack.get("production") or {}).get("liftOutput") or {}).get("crystalPrefixes")) or {}
	systems = ((pack.get("production") or {}).get("crystalSystems")) or {}
	if systems and system not in prefixes:
		return ""
	prefix = str(prefixes.get(system) or "")
	rows = frappe.get_all(
		"Production Run",
		filters={
			"workstation": workstation,
			"crystal_system": system,
			"status": ["not in", sorted(roles["not_actual"])],
			"docstatus": ["<", 2],
			**growth_actual_run_filters(profile=prof),
		},
		fields=["run_no"],
		page_length=0,
	)
	if not rows:
		return f"{prefix}1"
	numbers = [num for row in rows if (num := _run_batch_number(row.get("run_no"), prefix)) is not None]
	return f"{prefix}{max(numbers) + 1}" if numbers else ""


def _nearest_active_plan(*, workstation: str, system: str, stage: str, day: date,
                         complete_stage: str, plan_status: str, plan_expiry_days: int, plan_horizon_days: int,
                         earliest: date | None = None, linked_source: str | None = None) -> dict[str, Any] | None:
	first = max(day - timedelta(days=plan_expiry_days), earliest) if earliest else day - timedelta(days=plan_expiry_days)
	last = day + timedelta(days=plan_horizon_days)
	filters: list[list[Any]] = [
		["workstation", "=", workstation],
		["crystal_system", "=", system],
		["status", "=", plan_status],
		["docstatus", "<", 2 if linked_source else 1],
		["planned_stage", "=" if stage == complete_stage else "!=", complete_stage],
		["planned_start_date", ">=", first.isoformat()],
		["planned_start_date", "<=", last.isoformat()],
	]
	if linked_source:
		filters.append(["plan_source_message", "=", str(linked_source)])
	rows = frappe.get_all(
		"Production Run",
		filters=filters,
		fields=["name", "modified", "planned_start_date", "plan_source_message"],
		page_length=0,
	)
	distances: dict[int, list[dict[str, Any]]] = defaultdict(list)
	for row in rows:
		plan_day = _parse_day(row.get("planned_start_date"))
		if plan_day is not None:
			distances[abs((plan_day - day).days)].append(row)
	if not distances:
		return None
	nearest = distances[min(distances)]
	if len(nearest) != 1:
		raise _RuleError("production_run_unresolved", workstation, risk_code="reference_ambiguous")
	return nearest[0]


def _source_run(*, workstation: str, system: str, incoming: list[dict[str, Any]], source_ref: str,
                rules, day: date, pack: dict, prof: dict) -> tuple[str, str, dict[str, Any] | None, bool]:
	roles = status_roles(profile=prof)
	plan_status = next(iter(roles["planned"]))
	active_status = roles["active_value"]
	stop_status = roles["stop_value"]
	complete_stage = ((pack.get("productionPages") or {}).get("growth") or {}).get("liftStage") or prof["stages"]["complete"]
	cycle_start = rules.stages[0] if rules.stages else prof["stages"]["start"]

	parent_rows = frappe.get_all(
		"Production Run Stage",
		filters={"parenttype": "Production Run", "source_message": str(source_ref)},
		pluck="parent",
		page_length=0,
	)
	if parent_rows:
		candidates = set(frappe.get_all(
			"Production Run",
			filters={
				"name": ["in", sorted(set(parent_rows))],
				"workstation": workstation,
				"crystal_system": system,
				"docstatus": ["<", 2],
				"status": ["not in", sorted(roles["discarded"])],
			},
			pluck="name",
			page_length=0,
		))
		if candidates:
			return (next(iter(candidates)), "", None, False) if len(candidates) == 1 else ("", "", None, False)

	if incoming[0]["stage"] == cycle_start:
		active = frappe.get_all(
			"Production Run",
			filters={
				"workstation": workstation,
				"status": ["in", [plan_status, active_status]],
				"docstatus": ["<", 2],
			},
			fields=["name", "run_no", "status", "crystal_system", "planned_stage", "start_date"],
			page_length=0,
		)
		same_day = [
			run for run in active
			if run["status"] == active_status
			and run["crystal_system"] == system
			and str(run.get("start_date") or "")[:10] == day.isoformat()
		]
		if len(active) == 1 and same_day:
			return same_day[0]["name"], "", None, False
		if len(active) > 1 or (active and not (
			active[0]["status"] == plan_status
			and active[0]["crystal_system"] == system
			and (active[0].get("planned_stage") in (None, "", cycle_start))
		)):
			return "", "", None, False
		run_no = _next_run_no(workstation, system, pack=pack, prof=prof)
		if not run_no:
			return "", "", None, False
		return (active[0]["name"], run_no, None, False) if active else ("", run_no, None, True)

	runs = [
		run for run in _current_workstation_runs([workstation], today=day, prof=prof)
		if run["crystal_system"] == system
	]
	eligible = [run for run in runs if run["status"] == active_status]
	if runs and runs[0] not in eligible and (
		(incoming[0]["stage"] == complete_stage and runs[0]["status"] == stop_status)
		or (runs[0].get("end_date") and day.isoformat() <= str(runs[0]["end_date"])[:10])
	):
		eligible.append(runs[0])
	if len(eligible) == 1 and eligible[0] is runs[0]:
		return runs[0]["name"], "", runs[0], False
	return "", "", runs[0] if runs else {}, False


def _furnace_rejection_payload(*, furnace: Any, system: str, day: date, checks: list[dict[str, Any]],
                               prof: dict, recent: dict[str, Any] | None = None,
                               unresolved: bool = False) -> dict[str, Any]:
	if recent is None:
		recent = next(
			(run for run in _current_workstation_runs([str(furnace)], today=day, prof=prof)
			 if run["crystal_system"] == system),
			{},
		)
	context = {
		key: (str(recent.get(key))[:10] if key in ("start_date", "end_date") else recent.get(key))
		for key in ("status", "start_date", "end_date")
		if recent and recent.get(key)
	}
	return {"furnace_rejection": checks, "recent_run": context, "unresolved": unresolved}


def _unselected_furnace_checks(furnace: Any, incoming: list[dict[str, Any]], recent: dict[str, Any] | None,
                               prior_doc, *, rules, prof: dict) -> list[dict[str, Any]]:
	station_unit = prof["terms"]["station_unit"]
	run_label = ((frappe.conf.get("bizhub_profile_pack") or {}).get("production") or {}).get("runLabel") or "生产轮次"
	checks = []
	for row in incoming:
		check = {
			"rule": "production_run_required",
			"furnace_no": furnace,
			"stage": row["stage"],
			"date": row["stage_date"],
			"reason": f"请为 {furnace} {station_unit}指定{run_label}",
		}
		if prior_doc is not None:
			try:
				prior_dict = prior_doc.as_dict()
				checked_run_stage_names(
					rules,
					{**recent, "stages": [*(prior_dict.get("stages") or []), row]},
					prior_dict,
					profile=prof,
				)
			except ValueError as error:
				check.update(rule="owner_lifecycle_conflict", reason=str(error))
		checks.append(check)
	return checks


def _write_plan_action(action: dict[str, Any], files: dict[str, Any], *, preview: bool,
                       created: dict[str, str], changed: list[str], cancelled: list[str],
                       attached: list[str], production_docs: list[dict[str, Any]]) -> tuple[bool, dict[str, Any]]:
	from bizhub_erp.native_attention import settings_for
	from bizhub_erp.production_runs import _cancel_plan

	pack = frappe.conf.get("bizhub_profile_pack") or {}
	prof = production_profile()
	roles = status_roles(profile=prof)
	plan_status = next(iter(roles["planned"]))
	active_or_stopped = {roles["active_value"], roles["stop_value"]}
	start_stage = prof["stages"]["start"]
	complete_stage = ((pack.get("productionPages") or {}).get("growth") or {}).get("liftStage") or prof["stages"]["complete"]
	plan_prefix = (prof.get("keys") or {}).get("plan_run_no_prefix") or "计划-"
	plan_basis = (prof.get("keys") or {}).get("plan_basis_prefix") or "微信计划 + 来源消息 "
	thresholds = (((pack.get("production") or {}).get("growthBoard") or {}).get("thresholds")) or {}
	plan_horizon_days = int(thresholds.get("planHorizonDays") or 7)
	attn_cfg = normalize_attention_config(settings_for("growth"), profile=prof)

	today = _parse_day(action.get("today")) or date.fromisoformat(frappe.utils.nowdate())
	plan_day = _parse_day(action.get("plan_date"))
	kind = str(action.get("worksheet_kind") or "").strip()
	source = str(action.get("source_ref") or "").strip()
	confirmed_correction = bool(action.get("confirmed_correction"))
	entries = list(action.get("plan_entries") or ())
	expiry_cutoff = None

	if kind == "tomorrow_plan":
		if plan_day is None:
			raise _RuleError("growth_daily_log_missing_date_or_stage", "计划缺计划日")
		if not today <= plan_day <= today + timedelta(days=plan_horizon_days):
			expiry_cutoff = growth_plan_expiry_cutoff(today, thresholds)
			if not confirmed_correction or not growth_plan_expired(plan_day, cutoff=expiry_cutoff, has_actual=False):
				return False, {"context_only": True}
			entries = []
	elif not confirmed_correction:
		return False, {"context_only": True}

	wanted = {(str(row["workstation"]), str(row["system"]), str(row["stage"])): row for row in entries}
	stations = _active_workstation_systems(attn_cfg)
	if attn_cfg.get("workstationSystems"):
		unknown = sorted(station for station, system, _ in wanted if stations.get(station) != system)
	else:
		unknown = sorted(station for station, _, _ in wanted if station not in stations)
	if unknown:
		raise _RuleError("production_workstation_mismatch", "、".join(unknown), risk_code="reference_ambiguous")

	names = list(stations) if source else sorted({key[0] for key in wanted})
	if not names:
		return False, {"context_only": True}

	rows = frappe.get_all(
		"Production Run",
		filters={"workstation": ["in", names], "plan_source_message": ["is", "set"]},
		fields=_PLAN_FIELDS,
		order_by="name asc",
		page_length=0,
	)
	by_station: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
	for run in rows:
		by_station[str(run["workstation"]), str(run["crystal_system"])].append(run)
	for key, plans in by_station.items():
		if source and any(row.get("plan_source_message") == source and row.get("planned_stage") != complete_stage for row in plans):
			wanted.setdefault((*key, start_stage), None)

	did_change = False
	references: list[str] = []
	change_count = 0

	for (station, system, stage), entry in sorted(wanted.items()):
		if stage != start_stage:
			continue
		plans = [run for run in by_station[station, system] if run.get("planned_stage") != complete_stage]
		origin = str(entry["source"] if entry else source)
		latest = max((int(run["plan_source_message"]) for run in plans if str(run.get("plan_source_message") or "").isdecimal()), default=0)
		if origin.isdecimal() and int(origin) < latest:
			continue
		linked = next((run for run in plans if str(run.get("plan_source_message") or "") == origin), None)
		if linked and (linked["status"] != plan_status or int(linked["docstatus"] or 0) >= (1 if entry else 2)):
			continue
		active = [
			run for run in plans
			if run["status"] == plan_status and int(run["docstatus"] or 0) == 0 and (run == linked or not linked)
		]
		if entry and not linked:
			matching = [run for run in active if str(run.get("planned_start_date") or "")[:10] == entry["day"]]
			active = matching or active
		if len(active) > 1:
			raise _RuleError(
				"production_run_unresolved",
				f"这个工位的{start_stage}计划不唯一 {station}",
				risk_code="reference_ambiguous",
			)
		if entry is None:
			if linked and (expiry_cutoff is None or growth_plan_expired(
				linked.get("planned_start_date"), cutoff=expiry_cutoff, has_actual=False,
			)):
				reason = (
					f"超过站点配置的{start_stage}计划保留期，未记录实际工序"
					if expiry_cutoff is not None else f"微信计划已撤回，来源消息 {origin}"
				)
				frappe.db.get_value("Workstation", station, "name", for_update=True)
				doc = frappe.get_doc("Production Run", linked["name"], for_update=True)
				if int(doc.docstatus or 0) == 0:
					_cancel_plan(doc, reason)
					cancelled.append(doc.name)
					references.append(doc.name)
					change_count += 1
					did_change = True
			continue

		values = {
			"planned_start_date": entry["day"],
			"forecast_basis": plan_basis + origin,
			"plan_source_message": origin,
			"planned_stage": stage,
		}
		note = (plan_basis + origin) if origin else ""
		frappe.db.get_value("Workstation", station, "name", for_update=True)
		if active:
			target_row = active[0]
			if source or any(str(target_row.get(field) or "") != str(val) for field, val in values.items()):
				doc = frappe.get_doc("Production Run", target_row["name"], for_update=True)
				row_changed = _apply_patch_to_doc(doc, values)
				if row_changed:
					doc.flags.bizhub_today = today.isoformat()
					doc.save()
					changed.append(doc.name)
					did_change = True
				ev_changed, new_files = _write_evidence(
					"Production Run", doc.name, action, files, preview=preview, note_override=note,
				)
				attached.extend(new_files)
				if ev_changed:
					did_change = True
				if row_changed or ev_changed:
					change_count += 1
					references.append(doc.name)
					production_docs.append({
						"doctype": "Production Run", "name": doc.name, "key": str(doc.bizhub_source_key or ""),
					})
		else:
			key = "bizhub:production-plan:" + _key_fingerprint([origin, system, station])
			doc = frappe.get_doc({
				"doctype": "Production Run",
				**values,
				"bizhub_source_key": key,
				"run_no": plan_prefix + origin,
				"status": plan_status,
				"workstation": station,
				"crystal_system": system,
			})
			doc.flags.bizhub_today = today.isoformat()
			doc.insert()
			did_change = True
			change_count += 1
			reported = key if preview else doc.name
			created[key] = reported
			references.append(reported)
			_, new_files = _write_evidence(
				"Production Run", doc.name, action, files, preview=preview, note_override=note,
			)
			attached.extend(new_files)
			production_docs.append({"doctype": "Production Run", "name": reported, "key": key})

	lift_keys = {key for key in wanted if key[2] == complete_stage}
	lift_names = names if source else sorted({key[0] for key in lift_keys})
	runs = _current_workstation_runs(lift_names, today=today, prof=prof, fields=_PLAN_FIELDS) if lift_names else []
	heads: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
	for run in runs:
		key = (str(run["workstation"]), str(run["crystal_system"]), complete_stage)
		if key not in lift_keys and not (
			source and run["status"] in active_or_stopped
			and str(run.get("lift_plan_source_message") or "") == source
		):
			continue
		if not heads[key] or str(heads[key][0].get("start_date")) == str(run.get("start_date")):
			heads[key].append(run)
	for key, candidates in sorted(heads.items()):
		entry = wanted.get(key)
		if not any(run["status"] in active_or_stopped for run in candidates):
			continue
		if len(candidates) != 1:
			if source == "" and entry:
				continue
			raise _RuleError(
				"production_run_unresolved",
				f"{complete_stage}计划对应的当前轮次不唯一 {key[0]}",
				risk_code="reference_ambiguous",
			)
		run = candidates[0]
		if entry:
			prior = str(run.get("lift_plan_source_message") or "")
			if prior.isdecimal() and str(entry["source"]).isdecimal() and int(prior) > int(entry["source"]):
				continue
			values = {"planned_lift_date": entry["day"], "lift_plan_source_message": str(entry["source"])}
		else:
			if expiry_cutoff is not None and not growth_plan_expired(
				run.get("planned_lift_date"), cutoff=expiry_cutoff, has_actual=False,
			):
				continue
			values = {"planned_lift_date": None, "lift_plan_source_message": None}
		if (source and entry) or any(str(run.get(field) or "") != str(val or "") for field, val in values.items()):
			origin = str(entry["source"] if entry else source)
			note = (plan_basis + origin) if origin else ""
			doc = frappe.get_doc("Production Run", run["name"], for_update=True)
			row_changed = _apply_patch_to_doc(doc, values)
			if row_changed:
				doc.flags.bizhub_today = today.isoformat()
				doc.save()
				changed.append(doc.name)
				did_change = True
			ev_changed, new_files = _write_evidence(
				"Production Run", doc.name, action, files, preview=preview, note_override=note,
			)
			attached.extend(new_files)
			if ev_changed:
				did_change = True
			if row_changed or ev_changed:
				change_count += 1
				references.append(doc.name)
				production_docs.append({
					"doctype": "Production Run", "name": doc.name, "key": str(doc.bizhub_source_key or ""),
				})

	if not did_change or not change_count:
		return False, {"context_only": True}
	return True, {"created": change_count, "documents": references, "plan_write": True}


def _write_today_work_action(action: dict[str, Any], files: dict[str, Any], *, preview: bool,
                             created: dict[str, str], changed: list[str], cancelled: list[str],
                             attached: list[str], production_docs: list[dict[str, Any]]) -> tuple[bool, dict[str, Any]]:
	from bizhub_erp.native_attention import settings_for
	from bizhub_erp.production_attention import _station_system
	from bizhub_erp.production_runs import _cancel_plan

	pack = frappe.conf.get("bizhub_profile_pack") or {}
	prof = production_profile()
	roles = status_roles(profile=prof)
	plan_status = next(iter(roles["planned"]))
	active_status = roles["active_value"]
	closed_statuses = roles["closed"]
	station_unit = prof["terms"]["station_unit"]
	run_label = ((pack.get("production") or {}).get("runLabel")) or "生产轮次"
	complete_stage = ((pack.get("productionPages") or {}).get("growth") or {}).get("liftStage") or prof["stages"]["complete"]
	start_stage = prof["stages"]["start"]
	thresholds = (((pack.get("production") or {}).get("growthBoard") or {}).get("thresholds")) or {}
	plan_horizon_days = int(thresholds.get("planHorizonDays") or 7)
	plan_expiry_days = int(thresholds.get("planExpiryDays") or 7)
	prefixes = (((pack.get("production") or {}).get("liftOutput") or {}).get("crystalPrefixes")) or {}
	attn_cfg = normalize_attention_config(settings_for("growth"), profile=prof)

	day = _parse_day(action.get("business_date"))
	rows_input = action.get("rows") or []
	if day is None or not rows_input:
		raise _RuleError("growth_daily_log_missing_date_or_stage", "日报缺业务日或阶段")
	today = _parse_day(action.get("today")) or date.fromisoformat(frappe.utils.nowdate())
	system = str(action.get("crystal_system") or "").strip()
	system_cfg = (((pack.get("production") or {}).get("crystalSystems")) or {}).get(system) or {}
	rules = stage_rules(pack, system, profile=prof)
	targets = action.get("run_targets") or {}
	if not isinstance(targets, dict):
		raise _RuleError("production_run_target_invalid", f"{run_label}选择格式错误")
	furnace_scope = action.get("furnace_scope")
	rework = action.get("confirmed_rework")
	allow_violations = bool(action.get("allow_review_timeline_violations"))
	confirmed_correction = bool(action.get("confirmed_correction"))
	source_ref = str(action.get("source_ref") or "").strip()
	source_text = str(action.get("source_text") or f"msg:{source_ref}").strip()
	actor = str(action.get("actor") or "").strip()
	reason_text = str(action.get("reason") or "依据日报记录生产阶段").strip()

	rows_by_furnace: dict[int, list[dict[str, Any]]] = defaultdict(list)
	for entry in rows_input:
		furnace_no = int(entry["furnace_no"])
		stage = str(entry["stage"])
		row_key = _key_fingerprint([source_text, entry["source_row"], furnace_no])
		rows_by_furnace[furnace_no].append({
			"bizhub_line_key": row_key,
			"source_message": source_ref,
			"source_kind": actor,
			"stage": stage,
			"stage_date": day.isoformat(),
			"source_digest": _key_fingerprint([stage, day.isoformat()]),
		})

	savepoint = f"bizhub_growth_daily_{frappe.generate_hash(length=10)}"
	frappe.db.savepoint(savepoint)
	violations: list[dict[str, Any]] = []
	unresolved: list[dict[str, Any]] = []
	references: list[str] = []
	version_parts: list[Any] = []
	planned_writes: list[dict[str, Any]] = []
	changes = 0
	identical = 0
	did_change = False
	rework_row = None
	current_furnace: Any = None
	current_incoming: list[dict[str, Any]] = []
	recent: dict[str, Any] | None = None

	try:
		for furnace, incoming in rows_by_furnace.items():
			current_furnace = furnace
			current_incoming = incoming
			recent = None
			workstation = str(furnace)
			target = targets.get(workstation) or {}
			if not isinstance(target, dict):
				raise _RuleError("production_run_target_invalid", workstation)
			run_no = str(target.get("run_no") or "").strip()
			selected = str(target.get("name") or "").strip()
			if not run_no and not selected:
				selected, run_no, recent, opens = _source_run(
					workstation=workstation, system=system, incoming=incoming,
					source_ref=source_ref, rules=rules, day=day, pack=pack, prof=prof,
				)
				if opens:
					target = {**target, "new": True}
				elif not selected:
					if furnace_scope:
						prior_doc = (
							frappe.get_doc("Production Run", recent["name"])
							if recent and recent.get("status") in closed_statuses else None
						)
						checks = _unselected_furnace_checks(
							furnace, incoming, recent, prior_doc, rules=rules, prof=prof,
						)
						frappe.db.rollback(save_point=savepoint)
						return False, _furnace_rejection_payload(
							furnace=furnace, system=system, day=day, checks=checks, prof=prof, recent=recent,
							unresolved=all(check["rule"] == "production_run_required" for check in checks),
						)
					unresolved.extend({
						"rule": "production_run_required",
						"furnace_no": furnace,
						"stage": row["stage"],
						"date": day.isoformat(),
						"reason": f"请为 {furnace} {station_unit}指定{run_label}",
					} for row in incoming)
					continue

			candidate_filters: dict[str, Any] = {
				"workstation": workstation,
				"crystal_system": system,
				"docstatus": ["<", 2],
				"status": ["not in", sorted(roles["discarded"])],
				**growth_actual_run_filters(profile=prof),
			}
			if selected:
				candidate_filters["name"] = selected
			else:
				candidate_filters["run_no"] = run_no
			candidates = frappe.get_all(
				"Production Run", filters=candidate_filters, fields=["name", "run_no", "start_date"], page_length=0,
			)
			if len(candidates) > 1 or (selected and not candidates):
				raise _RuleError("production_run_unresolved", selected or run_no, risk_code="reference_ambiguous")
			existing = frappe.get_doc("Production Run", candidates[0]["name"], for_update=True) if candidates else None
			run_size = str(target.get("run_size") or "")
			if existing and existing.status != plan_status and run_no and str(existing.run_no or "") != run_no:
				raise _RuleError("production_run_mismatch", run_no)
			if not existing and target.get("new") is True:
				planned = _nearest_active_plan(
					workstation=workstation, system=system, stage=start_stage, day=day,
					complete_stage=complete_stage, plan_status=plan_status,
					plan_expiry_days=plan_expiry_days, plan_horizon_days=plan_horizon_days,
				)
				if planned:
					existing = frappe.get_doc("Production Run", planned["name"], for_update=True)

			opening_plan = bool(existing and existing.status == plan_status)
			rework_furnace = bool(rework and workstation == str(rework.get("furnace_no")))
			if rework_furnace and (not existing or opening_plan or day.isoformat() != str(rework.get("date"))):
				raise _RuleError("growth_rework_run_mismatch", f"重做须写入原有同一{run_label}",
				                 risk_code="owner_lifecycle_conflict")
			if opening_plan and not run_no:
				raise _RuleError("production_run_required", f"请为 {workstation} {station_unit}填写实际轮次号",
				                 risk_code="reference_ambiguous")
			if opening_plan:
				run_size = run_size or str(existing.get("run_size") or "")

			if not existing or opening_plan:
				if not opening_plan and target.get("new") is not True:
					raise _RuleError("production_run_missing", run_no, risk_code="reference_ambiguous")
				station_row = frappe.db.get_value(
					"Workstation", workstation, ["name", "workstation_type", "disabled"],
					as_dict=True, for_update=True,
				)
				if not station_row or station_row.get("name") != workstation:
					raise _RuleError("production_workstation_mismatch", workstation)
				plan_by_size = system_cfg.get("planDaysBySize") or {}
				if plan_by_size and not run_size and station_row.get("workstation_type"):
					if not attn_cfg.get("workstationSystems") or _station_system(workstation, day, attn_cfg) == system:
						wt = str(station_row.get("workstation_type") or "")
						matched_sizes = [size for size in plan_by_size if size and size in wt]
						if len(matched_sizes) == 1:
							run_size = matched_sizes[0]
				recent_rows = frappe.get_all(
					"Production Run",
					filters={
						"workstation": workstation,
						"crystal_system": system,
						"status": ["not in", sorted(roles["not_actual"])],
						"docstatus": ["<", 2],
						**growth_actual_run_filters(profile=prof),
					},
					fields=["name"],
					order_by="start_date desc, creation desc, name desc",
					limit_page_length=1,
				)
				if recent_rows:
					prior_doc = frappe.get_doc("Production Run", recent_rows[0]["name"])
					previous_stages = [row for row in (prior_doc.get("stages") or ()) if not row.get("voided") and row.get("stage_date")]
					if previous_stages:
						last_row = max(previous_stages, key=lambda row: (str(row.get("stage_date"))[:10], int(row.get("idx") or 0)))
						last_day = _parse_day(last_row.get("stage_date"))
						if last_day and not starts_new_run(rules, last_row.get("stage"), last_day, incoming[0]["stage"], day):
							blocked = {
								"furnace_no": furnace,
								"crystal_type": system,
								"stage": incoming[0]["stage"],
								"date": day.isoformat(),
								"run_id": prior_doc.name,
								"reason": f"{furnace} {station_unit}的 {run_no} 轮尚无可确认的开轮依据",
							}
							frappe.db.rollback(save_point=savepoint)
							if furnace_scope:
								return False, _furnace_rejection_payload(
									furnace=furnace, system=system, day=day, checks=[blocked], prof=prof,
								)
							return False, {"blocked_cycle": blocked}

			old_rows = {
				row.bizhub_line_key: row.as_dict()
				for row in ((existing.get("stages") if existing else None) or ())
				if row.get("bizhub_line_key")
			}
			edits: list[dict[str, Any]] = []
			identical_before = identical
			for row in incoming:
				key = row["bizhub_line_key"]
				before = old_rows.get(key)
				confirmed_redo = bool(rework_furnace and row["stage"] == rework.get("stage"))
				if confirmed_redo:
					row["remarks"] = f"{HUMAN_CONFIRMED_REWORK_PREFIX}{rework['actor']}] {rework['basis']}"
					row["source_digest"] = _key_fingerprint([row["stage"], row["stage_date"], row["remarks"]])
					rework_row = (existing.name, row)
				if before and not before.get("voided") and before.get("source_digest") == row["source_digest"]:
					identical += 1
					continue
				if before and (before.get("human_confirmed") or before.get("voided")) and not confirmed_correction:
					raise _RuleError("manual_correction_conflict", key, risk_code="owner_lifecycle_conflict")
				comparison = [
					{
						"id": other.get("name"),
						"stage": other["stage"],
						"date": _parse_day(other["stage_date"]),
						"notes": other.get("remarks"),
					}
					for other_key, other in old_rows.items()
					if other_key != key and not other.get("voided") and _parse_day(other.get("stage_date")) is not None
				]
				if not before and any(other["stage"] == row["stage"] and other["date"] == day for other in comparison):
					if furnace_scope:
						identical += 1
					continue
				row_violations = route_order_violations(rules, comparison, stage=row["stage"], event_date=day)
				if confirmed_redo:
					prior_ids = {str(item) for item in (rework.get("prior_rows") or ())}
					if not any(v["rule"] == "R2_stage_order" and str(v.get("conflict_event_id")) in prior_ids for v in row_violations):
						raise _RuleError("growth_rework_conflict_changed", f"原工序冲突已变，请重新核对{run_label}",
						                 risk_code="owner_lifecycle_conflict")
					row_violations = [
						v for v in row_violations
						if v["rule"] != "R2_stage_order" or str(v.get("conflict_event_id")) not in prior_ids
					]
				else:
					repeat = repeat_stage_outcome(
						rules, [(event["stage"], event["date"]) for item_ev in (comparison,) for event in item_ev], row["stage"], day,
					)
					if repeat and repeat["kind"] == "next":
						row["stage"] = repeat["step"]
				violations.extend({**v, "furnace_no": furnace, "stage": row["stage"], "date": day.isoformat()}
				                  for v in row_violations)
				if confirmed_correction:
					row.update(human_confirmed=1, voided=0)
				edits.append(row)
				old_rows[key] = row

			if furnace_scope and violations and not allow_violations:
				frappe.db.rollback(save_point=savepoint)
				return False, _furnace_rejection_payload(
					furnace=furnace, system=system, day=day, checks=violations, prof=prof, recent=recent,
				)

			if existing and not edits and identical == identical_before:
				references.append(existing.name)
				continue

			doc_key = (
				str(existing.bizhub_source_key)
				if existing else "bizhub:production-run:" + _key_fingerprint([system, workstation, run_no])
			)
			existing_before_modified = str(existing.modified) if existing else ""
			activation: dict[str, Any] = {}
			if opening_plan:
				activation = {
					"start_date": day.isoformat(),
					"run_no": run_no,
					"run_size": run_size,
					"status": active_status,
					"expected_lift_date": None,
					"forecast_basis": None,
				}
			elif (
				existing and not rework_furnace
				and _run_batch_number(existing.get("run_no"), str(prefixes.get(system) or "")) is None
				and (real_no := _next_run_no(workstation, system, pack=pack, prof=prof))
			):
				activation = {"run_no": real_no}

			plan_to_cancel = None
			if any(row["stage"] == complete_stage for row in incoming):
				started = _parse_day(activation.get("start_date") or (existing.start_date if existing else day.isoformat()))
				linked_lift_src = str(existing.get("lift_plan_source_message") or "") if existing else None
				planned_lift = _nearest_active_plan(
					workstation=workstation, system=system, stage=complete_stage, day=day,
					complete_stage=complete_stage, plan_status=plan_status,
					plan_expiry_days=plan_expiry_days, plan_horizon_days=plan_horizon_days,
					earliest=started, linked_source=linked_lift_src or None,
				)
				if planned_lift:
					activation["planned_lift_date"] = planned_lift["planned_start_date"]
					activation["lift_plan_source_message"] = planned_lift["plan_source_message"]
					plan_to_cancel = (
						planned_lift["name"],
						str(planned_lift["modified"]),
						f"已执行：{day.isoformat()} 已记录实际{complete_stage}，计划随正式轮次保留",
					)

			if opening_plan and edits:
				active_terms = [r for r in old_rows.values() if not r.get("voided") and r.get("stage") in rules.end_stages]
				if active_terms:
					raise _RuleError("production_new_run_unconfirmed", workstation, risk_code="owner_lifecycle_conflict")

			version_parts.append({
				"existing": existing.name if existing else None,
				"modified": existing_before_modified,
				"doc_key": doc_key,
				"activation": activation,
				"edits": edits,
				"cancel": plan_to_cancel,
			})
			planned_writes.append({
				"furnace": furnace,
				"incoming": incoming,
				"workstation": workstation,
				"existing": existing,
				"run_no": run_no,
				"run_size": run_size,
				"doc_key": doc_key,
				"activation": activation,
				"edits": edits,
				"plan_to_cancel": plan_to_cancel,
			})

		if rework and rework_row is None:
			raise _RuleError("growth_rework_target_missing", "当前日报找不到已确认重做的工序",
			                 risk_code="owner_lifecycle_conflict")
		if violations and not allow_violations:
			frappe.db.rollback(save_point=savepoint)
			return False, {"violations": violations, "unresolved": unresolved}
		if not planned_writes:
			frappe.db.rollback(save_point=savepoint)
			return False, {
				"created": 0,
				"duplicate_skips": identical,
				"documents": references,
				"violations": violations,
				"unresolved": unresolved,
			}

		note = f"{source_text}：{reason_text}"
		saved_items: list[tuple[dict[str, Any], Any]] = []
		for item in planned_writes:
			current_furnace = item["furnace"]
			current_incoming = item["incoming"]
			existing = item["existing"]
			edits = item["edits"]
			activation = item["activation"]
			if edits or activation or not existing:
				if existing:
					doc = existing
					doc.flags.bizhub_today = today.isoformat()
					_apply_patch_to_doc(doc, {**activation, **({"stages": edits} if edits else {})})
					doc.save()
					changed.append(doc.name)
				else:
					frappe.db.get_value("Workstation", item["workstation"], "name", for_update=True)
					doc = frappe.get_doc({
						"doctype": "Production Run",
						"workstation": item["workstation"],
						"crystal_system": system,
						"run_no": item["run_no"],
						"start_date": day.isoformat(),
						"run_size": item["run_size"],
						"status": active_status,
						"bizhub_source_key": item["doc_key"],
						**activation,
						"stages": edits,
					})
					doc.flags.bizhub_today = today.isoformat()
					doc.insert()
				did_change = True
				changes += len(edits)
				if item["plan_to_cancel"]:
					plan_doc = frappe.get_doc("Production Run", item["plan_to_cancel"][0], for_update=True)
					if int(plan_doc.docstatus or 0) == 0:
						_cancel_plan(plan_doc, item["plan_to_cancel"][2])
						cancelled.append(plan_doc.name)
			else:
				doc = existing
			saved_items.append((item, doc))

		for item, doc in saved_items:
			existing = item["existing"]
			reported_name = (existing.name if existing else item["doc_key"]) if preview else doc.name
			created[f"run{item['furnace']}"] = reported_name
			references.append(reported_name)
			ev_changed, new_files = _write_evidence(
				"Production Run", doc.name, action, files, preview=preview, note_override=note,
			)
			attached.extend(new_files)
			if ev_changed:
				did_change = True
			production_docs.append({
				"doctype": "Production Run",
				"name": reported_name,
				"key": item["doc_key"],
			})

		if rework_row is not None and not preview:
			run_name, expected = rework_row
			reloaded = frappe.get_doc("Production Run", run_name)
			if not any(
				not row.get("voided")
				and all(row.get(field) == expected[field] for field in (
					"bizhub_line_key", "stage", "stage_date", "remarks", "source_digest",
				))
				for row in (reloaded.get("stages") or ())
			):
				raise _RuleError("growth_rework_readback_failed", run_name)

		return did_change, {
			"created": changes if did_change else 0,
			"linked": int(bool(furnace_scope and not changes and did_change)),
			"furnace_plan_version": _key_fingerprint(version_parts) if furnace_scope and preview else None,
			"documents": references,
			"duplicate_skips": identical,
			"violations": violations,
			"unresolved": unresolved,
		}
	except (_RuleError, BusinessRuleRejected) as error:
		frappe.db.rollback(save_point=savepoint)
		created.clear()
		changed.clear()
		cancelled.clear()
		production_docs.clear()
		risk_code = getattr(error, "risk_code", None)
		code = getattr(error, "code", None)
		if isinstance(error, _RuleError) and code in {
			"production_run_target_invalid", "production_run_mismatch", "production_workstation_mismatch",
		}:
			risk_code = "owner_lifecycle_conflict"
		if rows_by_furnace and furnace_scope and (risk_code or isinstance(error, BusinessRuleRejected)):
			check = {
				"furnace_no": current_furnace,
				"stage": "、".join(dict.fromkeys(row["stage"] for row in current_incoming)),
				"date": day.isoformat(),
				"reason": str(error),
				"rule": code or "owner_lifecycle_conflict",
			}
			return False, _furnace_rejection_payload(
				furnace=current_furnace, system=system, day=day, checks=[check], prof=prof,
				recent=recent, unresolved=risk_code == "reference_ambiguous",
			)
		if isinstance(error, BusinessRuleRejected):
			raise
		return False, {
			"error": str(error),
			"code": code or "production_rule_rejected",
			"risk_code": risk_code,
		}


def run(action: dict[str, Any], files: dict[str, Any], *, preview: bool,
        created: dict[str, str], changed: list[str], cancelled: list[str],
        attached: list[str], production_docs: list[dict[str, Any]]) -> tuple[bool, dict[str, Any] | None]:
	op = action.get("op")
	if op == "production_upsert":
		return _run_upsert(
			action, files, preview=preview, created=created, changed=changed,
			attached=attached, production_docs=production_docs,
		), None
	if op == "production_cancel_plan":
		return _run_cancel_plan(action, preview=preview, created=created, cancelled=cancelled), None
	if op == "production_confirm_stage":
		return _run_confirm_stage(
			action, files, preview=preview, changed=changed, attached=attached, production_docs=production_docs,
		)
	if op == "production_growth_daily":
		sp = f"bizhub_growth_op_{frappe.generate_hash(length=10)}"
		frappe.db.savepoint(sp)
		try:
			if str(action.get("worksheet_kind") or "").strip() != "today_work":
				return _write_plan_action(
					action, files, preview=preview, created=created, changed=changed,
					cancelled=cancelled, attached=attached, production_docs=production_docs,
				)
			return _write_today_work_action(
				action, files, preview=preview, created=created, changed=changed,
				cancelled=cancelled, attached=attached, production_docs=production_docs,
			)
		except _RuleError as error:
			frappe.db.rollback(save_point=sp)
			created.clear()
			changed.clear()
			cancelled.clear()
			production_docs.clear()
			return False, {
				"error": str(error),
				"code": error.code,
				"risk_code": error.risk_code,
			}
	if op == "production_processing_tasks":
		return _run_processing_tasks(
			action, files, preview=preview, created=created, changed=changed,
			attached=attached, production_docs=production_docs,
		)
	frappe.throw("无效的生产写入动作 " + str(op))


_SPEC_ATTR_SUFFIX_RE = re.compile(
	r"(?:成品|正品|合格|良品|次品|不良|崩边|缺角|废品|废片|报废|特殊膜色|已镀膜|未镀膜|去镀膜|镀膜|抛光片|白光片)+"
)
_THICKNESS_ONLY_RES = (
	re.compile(r"^(\d+(?:\.\d+)?)个?厚$"),
	re.compile(r"^(?:仅|只)?(?:切)?厚度?[=:：]?(\d+(?:\.\d+)?)(?:毫米|mm)?$", re.IGNORECASE),
	re.compile(r"^(?:待定\*待定)?\*(\d+(?:\.\d+)?)$"),
)
_MIXED_SPEC_ITEM_RE = re.compile(
	r"(?P<spec>(?:\d+(?:\.\d+)?(?:[×xX*]\d+(?:\.\d+)?){2})|\d+(?:\.\d+)?)(?:/|[:：])(?P<count>[1-9]\d*)块"
)
_MIXED_SPEC_RESIDUAL_RE = re.compile(r"(?:切片?|加工|领料|要求|规格|目标|为|做|[,，、;；+及和与])*")


def _canon_dec_token(token: str) -> str:
	try:
		val = Decimal(token).normalize()
		text = format(val, "f")
		return text.rstrip("0").rstrip(".") if "." in text else text
	except (InvalidOperation, ValueError):
		return token


def _canon_spec_syntax(value: Any) -> str:
	text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
	text = re.sub(r"\s+", "", text)
	text = re.sub(r"[×xX*]", "*", text)
	axis_match = re.fullmatch(r"(\d+(?:\.\d+)?)[*,，](\d+(?:\.\d+)?)[*,，](\d+(?:\.\d+)?)(.*)", text)
	if axis_match:
		parts = list(axis_match.groups()[:3])
		suffix = axis_match.group(4)
		if suffix:
			norm_suffix = re.sub(r"[()（）\[\]【】_\-+/、,，;；:：]", "", suffix)
			if not _SPEC_ATTR_SUFFIX_RE.fullmatch(norm_suffix):
				return text
	elif text.count(".") == 3:
		dot4 = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)\.(\d+)(.*)", text)
		if dot4 is None:
			return text
		parts = [dot4.group(1), dot4.group(2), f"{dot4.group(3)}.{dot4.group(4)}"]
		suffix = dot4.group(5)
		if suffix:
			norm_suffix = re.sub(r"[()（）\[\]【】_\-+/、,，;；:：]", "", suffix)
			if not _SPEC_ATTR_SUFFIX_RE.fullmatch(norm_suffix):
				return text
	elif text.count(".") == 2:
		dot3 = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)(.*)", text)
		if dot3 is None:
			return text
		parts = list(dot3.groups()[:3])
		suffix = dot3.group(4)
		if suffix:
			norm_suffix = re.sub(r"[()（）\[\]【】_\-+/、,，;；:：]", "", suffix)
			if not _SPEC_ATTR_SUFFIX_RE.fullmatch(norm_suffix):
				return text
	else:
		return text
	if len(parts) != 3 or not all(re.fullmatch(r"\d+(?:\.\d+)?", item) for item in parts):
		return text
	return "*".join(_canon_dec_token(item) for item in parts)


def _spec_family_key(value: Any, family_wordings: dict[str, str]) -> str | None:
	text = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
	text = re.sub(r"[\s_\-]+", "", text).replace("×", "*")
	text = re.sub(r"规格$", "", text)
	return family_wordings.get(text)


def _specs_match(reported: Any, target: Any, spec_rules: dict[str, Any]) -> bool:
	rep_key = _canon_spec_syntax(reported)
	tgt_key = _canon_spec_syntax(target)
	if not rep_key or not tgt_key:
		return False
	aliases = spec_rules.get("alias_to_canonical") or {}
	family_by_spec = spec_rules.get("family_key_by_spec") or {}
	family_wordings = spec_rules.get("family_wordings") or {}
	rep_spec = aliases.get(rep_key, rep_key)
	tgt_spec = aliases.get(tgt_key, tgt_key)
	if rep_spec == tgt_spec:
		return True
	rep_fam = _spec_family_key(rep_key, family_wordings) or family_by_spec.get(rep_spec)
	tgt_fam = _spec_family_key(tgt_key, family_wordings) or family_by_spec.get(tgt_spec)
	return bool(rep_fam and rep_fam == tgt_fam and rep_fam in set(family_wordings.values()))


def _req_shape(value: Any) -> tuple[str, Decimal | None]:
	compact = re.sub(r"\s+", "", _canon_spec_syntax(value))
	raw_compact = re.sub(r"\s+", "", str(value or ""))
	matches = list(_MIXED_SPEC_ITEM_RE.finditer(raw_compact))
	is_mixed = compact in {"混合规格", "多规格"}
	if not is_mixed and len(matches) >= 2:
		residual = "".join(
			raw_compact[s:e]
			for s, e in zip((0, *(m.end() for m in matches)), (*(m.start() for m in matches), len(raw_compact)))
		)
		is_mixed = bool(_MIXED_SPEC_RESIDUAL_RE.fullmatch(residual))
	if is_mixed:
		return "mixed_specs", None
	for pattern in _THICKNESS_ONLY_RES:
		if m := pattern.fullmatch(compact):
			return "thickness_only", Decimal(m.group(1))
	return "spec", None


def _target_conflicts(reported: Any, target: Any, spec_rules: dict[str, Any]) -> bool:
	if not reported or not target or _specs_match(reported, target, spec_rules):
		return False
	shape, thickness = _req_shape(target)
	if shape == "mixed_specs":
		return False
	rep_shape, rep_thickness = _req_shape(reported)
	if shape == "thickness_only" or rep_shape == "thickness_only":
		aliases = spec_rules.get("alias_to_canonical") or {}

		def third_axis(val: Any) -> Decimal | None:
			key = _canon_spec_syntax(val)
			axes = str(aliases.get(key, key)).split("*")
			try:
				return Decimal(axes[2]) if len(axes) == 3 else None
			except (InvalidOperation, ValueError):
				return None

		left = thickness if shape == "thickness_only" else third_axis(target)
		right = rep_thickness if rep_shape == "thickness_only" else third_axis(reported)
		return left != right
	return True


def _canon_batch_crystal(value: Any) -> str:
	text = unicodedata.normalize("NFKC", str(value or "")).strip().upper()
	text = re.sub(r"[\s#＃]+", "", text)
	text = re.sub(r"[－﹣–—−_]", "-", text)
	return text


def _find_unique_pickup(
	company: str, in_process_wh: str, crystal: str, day_iso: str, *, pickup_prefix: str,
) -> str | None:
	"""这块晶体到报送当天为止唯一的一张领料单；没领过或领过不止一次都不猜，返回空。

	为什么不再看出片单判断“领料用没用完”：晶体还在不在加工由调用方先核过（当天出片的，当天工序照收），
	这里再按出片单排除，会把同一天既报工序又报出片的整条丢掉（#4761）。
	"""
	from bizhub_erp.stock_batch_rules import batch_label

	if not in_process_wh or not crystal:
		return None
	se = frappe.qb.DocType("Stock Entry")
	sed = frappe.qb.DocType("Stock Entry Detail")
	rows = (
		frappe.qb.from_(se).join(sed).on(sed.parent == se.name)
		.select(se.name, se.bizhub_source, se.bizhub_source_key, sed.batch_no, sed.item_code)
		.where(
			(se.company == company) & (se.docstatus == 1) & (se.posting_date <= day_iso)
			& (sed.t_warehouse == in_process_wh) & (sed.s_warehouse.isnotnull()) & (sed.s_warehouse != "")
			& (sed.batch_no.like(f"%{crystal}%"))
		)
		.run(as_dict=True)
	)
	pickups = {
		row.name for row in rows
		if str(row.bizhub_source or "").startswith(pickup_prefix)
		# 来源栏要和来源键对得上（和库存写入同一套摘要）；整库搬迁来的单据照认。
		and str(row.bizhub_source_key or "").startswith((
			f"bos:inventory:move:{_key_fingerprint({'source': row.bizhub_source})}:", "opening:",
		))
		and _canon_batch_crystal(batch_label(row.batch_no, row.item_code).partition("@")[0]) == crystal
	}
	return next(iter(pickups)) if len(pickups) == 1 else None


def _check_task_pickup(
	company: str, in_process_wh: str, *, pickup: str | None, crystal: str, day_iso: str, expected_batch: str | None,
) -> tuple[str, Any, Any]:
	from bizhub_erp.stock_batch_rules import batch_label

	if not pickup:
		prior = frappe.get_all(
			"Processing Task",
			filters=[
				["bizhub_source_key", "like", "opening:processing_tasks:%"],
				["docstatus", "<", 2], ["voided", "=", 0], ["business_date", "<=", day_iso],
			],
			fields=["name", "batch", "remarks"],
		)
		remarks = dict.fromkeys(
			row.remarks for row in prior
			if _canon_batch_crystal(batch_label(row.batch).partition("@")[0]) == crystal and row.remarks
		)
		detail = "；".join([f"请为 {crystal} 指定领料凭证", *remarks])
		raise _RuleError("processing_pickup_required", detail, risk_code="formal_relation_ambiguous")
	if not frappe.db.exists("Stock Entry", pickup):
		raise _RuleError("processing_pickup_mismatch", f"{pickup} / {crystal}", risk_code="reference_ambiguous")
	stock = frappe.get_doc("Stock Entry", pickup, for_update=True)
	items: dict[str, Any] = {}
	for row in (stock.get("items") or ()):
		label = batch_label(row.get("batch_no"), row.get("item_code"))
		if (
			_canon_batch_crystal(label.partition("@")[0]) == crystal
			and row.get("t_warehouse") == in_process_wh
			and row.get("s_warehouse")
		):
			items[label] = row
	if (
		int(stock.docstatus or 0) != 1
		or stock.company != company
		or str(stock.posting_date)[:10] > day_iso
		or len(items) != 1
		or (expected_batch and expected_batch not in {next(iter(items)), next(iter(items.values())).get("batch_no")})
	):
		raise _RuleError("processing_pickup_mismatch", f"{pickup} / {crystal}", risk_code="reference_ambiguous")
	label, item = next(iter(items.items()))
	return label, item, stock


def _same_source_migrated_task(
	*, source_detail: str, line: dict[str, Any], claimed: set[str], spec_rules: dict[str, Any],
):
	from bizhub_erp.stock_batch_rules import batch_label

	if not str(source_detail or "").startswith("message:"):
		return None
	rows = frappe.get_all(
		"Processing Task",
		filters=[["source_detail", "=", source_detail], ["operation", "=", line["operation"]]],
		fields=["name", "batch", "spec"],
	)
	crystal = _canon_batch_crystal(line.get("crystal_id"))
	matches = [
		row for row in rows
		if row.name not in claimed
		and _canon_batch_crystal(batch_label(row.batch).partition("@")[0]) == crystal
		and not _target_conflicts(line.get("spec"), row.spec, spec_rules)
	]
	return frappe.get_doc("Processing Task", matches[0].name, for_update=True) if len(matches) == 1 else None


def _run_processing_tasks(
	action: dict[str, Any], files: dict[str, Any], *, preview: bool,
	created: dict[str, str], changed: list[str], attached: list[str],
	production_docs: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any]]:
	company = str(action.get("company") or "").strip()
	in_process_wh = str(action.get("in_process_warehouse") or "").strip()
	day_iso = str(action.get("business_date") or "")[:10]
	source_text = str(action.get("source_text") or "").strip()
	reason = str(action.get("reason") or "").strip()
	confirmed_correction = bool(action.get("confirmed_correction"))
	header_operator = action.get("header_operator")
	source_kind = action.get("source_kind")
	source_detail = str(action.get("source_detail") or "")
	pickup_prefix = str(action.get("pickup_source_prefix") or "processing_pickup:")
	spec_rules = action.get("spec_rules") or {}
	skipped: list[dict[str, Any]] = list(action.get("initial_skipped") or ())

	def skip(line: dict[str, Any], err: _RuleError) -> None:
		skipped.append({
			"crystal_id": line.get("crystal_id"),
			"operation": line.get("operation"),
			"spec": line.get("spec"),
			"reason": err.code,
			"detail": err.detail,
			"note": f"工序信息对不上，按所有者规则跳过：{err.detail or err.code}",
		})

	lines = action.get("lines") or ()
	if not lines:
		return False, {
			"created": 0, "context_only": True, "reason": "工序信息对不上，按所有者规则跳过",
			"skipped_details": skipped,
		}

	unchanged = 0
	inserted_names: list[str] = []
	updated_names: list[str] = []
	linked_names: list[str] = []
	doc_names: list[str] = []
	claimed: set[str] = set()
	inferred_pickups: dict[str, str | None] = {}
	did_change = False

	for line in lines:
		raw_crystal = line.get("crystal_id")
		crystal = _canon_batch_crystal(raw_crystal) if raw_crystal else ""
		pickup = line.get("pickup_stock_entry")
		key = str(line.get("bizhub_source_key") or "").strip()
		if not key:
			frappe.throw("要建的加工任务必须带来源键")
		existing_name = frappe.db.get_value("Processing Task", {"bizhub_source_key": key}, "name", for_update=True)
		prior = frappe.get_doc("Processing Task", existing_name, for_update=True) if existing_name else None
		if prior is None and crystal:
			prior = _same_source_migrated_task(
				source_detail=source_detail, line=line, claimed=claimed, spec_rules=spec_rules,
			)
		if prior is not None:
			claimed.add(prior.name)

		values: dict[str, Any] = {
			"business_date": day_iso,
			"batch": line.get("batch_no"),
			"spec": line.get("spec"),
			"requirement_kind": line.get("requirement_kind"),
			"target_thickness_mm": line.get("target_thickness_mm"),
			"operation": line["operation"],
			"pickup_stock_entry": pickup,
			"operator": line.get("operator") or header_operator,
			"source_kind": source_kind,
			"source_detail": source_detail,
			"seed_quantity": line.get("seed_quantity"),
			"seed_quantity_confirmed_date": line.get("seed_quantity_confirmed_date"),
			"remarks": line.get("notes"),
		}
		remarks = str(values["remarks"] or "").strip()
		if prior is not None:
			pickup = pickup or prior.get("pickup_stock_entry")
		if crystal:
			spec = line.get("spec") if line.get("requirement_kind") == "exact_spec" else None
			inferred = not pickup
			if inferred:
				if crystal not in inferred_pickups:
					inferred_pickups[crystal] = _find_unique_pickup(
						company, in_process_wh, crystal, day_iso, pickup_prefix=pickup_prefix,
					)
				pickup = inferred_pickups[crystal]
			try:
				_, detail_row, stock_doc = _check_task_pickup(
					company, in_process_wh, pickup=pickup, crystal=crystal, day_iso=day_iso,
					expected_batch=line.get("batch_no"),
				)
				target = detail_row.get("bizhub_pickup_target_spec") or stock_doc.get("bizhub_pickup_target_spec")
				if inferred and not target:
					prior_tasks = frappe.get_all(
						"Processing Task",
						filters=[
							["docstatus", "<", 2], ["voided", "=", 0],
							["pickup_stock_entry", "=", pickup], ["business_date", "<=", day_iso],
						],
						fields=["batch", "spec"],
						order_by="business_date desc, creation desc, name desc",
					)
					target = next(
						(row.spec for row in prior_tasks if row.batch == detail_row.get("batch_no") and row.spec),
						None,
					)
				if _target_conflicts(spec, target, spec_rules):
					raise _RuleError(
						"processing_pickup_spec_mismatch",
						f"{pickup} / {raw_crystal}：领料目标规格不符，报送规格 {spec}，领料目标 {target}",
						risk_code="formal_relation_ambiguous",
					)
			except _RuleError as err:
				if err.risk_code not in {"formal_relation_ambiguous", "reference_ambiguous"}:
					raise
				skip(line, err)
				continue
			values["batch"] = detail_row.get("batch_no")
		values["pickup_stock_entry"] = pickup

		note_text = ""
		row_inserted = False
		row_updated = False
		if prior is not None:
			values.pop("source_kind", None)
			values.pop("source_detail", None)
			if not confirmed_correction or not values["remarks"]:
				values.pop("remarks", None)
			changes = {
				field: val for field, val in values.items()
				if not _same_prod_value(field, prior.get(field), val)
			}
			if "spec" in changes and prior.get("spec") and changes["spec"] and _specs_match(
				changes["spec"], prior.get("spec"), spec_rules,
			):
				changes.pop("spec")
			if int(prior.get("voided") or 0) or int(prior.docstatus or 0) != 0 or (changes and not confirmed_correction):
				skip(line, _RuleError("manual_correction_conflict", prior.name))
				continue
			if not changes:
				unchanged += 1
			else:
				for field, val in changes.items():
					prior.set(field, val)
				prior.save()
				row_updated = True
				did_change = True
				changed.append(prior.name)
				updated_names.append(prior.name)
				if reason or remarks:
					note_text = f"{source_text}：{reason or remarks}"
			doc = prior
		else:
			doc = frappe.get_doc({"doctype": "Processing Task", **values, "bizhub_source_key": key})
			doc.insert()
			row_inserted = True
			did_change = True
			inserted_names.append(doc.name)
			if reason and reason != remarks:
				note_text = f"{source_text}：{reason}"

		created[key] = doc.name
		doc_names.append(doc.name)
		ev_changed = False
		if int(doc.docstatus or 0) != 2:
			ev_note = (
				(note_text or doc.get("remarks") or "")
				if prior is None
				else (note_text or (changes.get("remarks") if row_updated else "") or "")
			)
			ev_action = {"attachments": action.get("attachments"), "note": ev_note}
			ev_changed, new_files = _write_evidence(
				"Processing Task", doc.name, ev_action, files, preview=preview, note_override=ev_note,
			)
			if ev_changed:
				did_change = True
				linked_names.append(doc.name)
			attached.extend(new_files)
		production_docs.append({
			"doctype": "Processing Task",
			"name": doc.name,
			"key": key,
			"inserted": row_inserted,
			"linked": ev_changed,
		})

	if not doc_names:
		if not unchanged:
			return False, {
				"created": 0, "context_only": True, "reason": "工序信息对不上，按所有者规则跳过",
				"skipped_details": skipped,
			}
		return False, {
			"created": 0, "decision": "same_source", "documents": [],
			"duplicate_skips": unchanged, "skipped_details": skipped,
		}

	return did_change, {
		"created": len(inserted_names),
		"updated": len(updated_names),
		"linked": len(linked_names),
		"duplicate_skips": unchanged,
		**({"decision": "same_source"} if not did_change else {}),
		"documents": doc_names,
		"skipped_details": skipped,
	}
