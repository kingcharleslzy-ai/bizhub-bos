"""Hard production-stage rules. The site profile supplies the vocabulary."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from itertools import groupby

from .production_config import production_profile, status_roles


def growth_actual_run_filters(*, profile=None):
	prof = production_profile(override=profile)
	prefix = (prof.get("keys") or {}).get("sample_source_key_prefix") or ""
	return {"bizhub_source_key": ["not like", f"{prefix}%"]} if prefix else {}


def is_sales_remigration_receipt(receipt):
	"""The historical sales importer created a stock receipt to allow each shipment."""
	return (receipt.get("bizhub_source") or "").startswith("remigration:sales_orders:")


def is_growth_receipt(receipt):
	"""Accept formal production receipts and exclude transfer/opening stock."""
	return (receipt.get("purpose") == "Material Receipt"
	        and not is_sales_remigration_receipt(receipt)
	        and not any(marker in f":{receipt.get(field) or ''}:"
	                    for field in ("bizhub_source_key", "bizhub_source")
	                    for marker in (":opening:", ":production-opening:")))


def growth_inbound_date(run, submitted_dates, today):
	"""Resolve the business day from the run, falling back to submitted receipts."""
	historical = run.get("historical_inbound_date")
	if historical:
		day = _day(historical, "往期入库日")
		return day if day <= today else None
	return min((day for value in submitted_dates if (day := _day(value, "入库日")) <= today), default=None)


@dataclass(frozen=True)
class StageRules:
	stages: tuple[str, ...]
	end_stages: frozenset[str]
	terminal_followup: tuple[str, str] | None
	rework_pairs: frozenset[tuple[str, str]]
	same_day_swap_pairs: frozenset[frozenset[str]]
	repeat_seed_steps: tuple[str, ...]
	repeat_seed_within_days: int
	new_run_gap_days: int
	same_day_conflict_pairs: frozenset[frozenset[str]] = frozenset()
	strict_vocabulary: bool = True


def _names(value, label, *, allow_empty=False):
	if not isinstance(value, list) or (not value and not allow_empty):
		raise ValueError(f"{label}须配置成阶段列表")
	if any(not isinstance(name, str) or not name or name.strip() != name for name in value):
		raise ValueError(f"{label}有无效的阶段名")
	if len(set(value)) != len(value):
		raise ValueError(f"{label}有重复的阶段名")
	return tuple(value)


def _days(value, label):
	if type(value) is not int or value < 0:
		raise ValueError(f"{label}须为非负整数天数")
	return value


def _pairs(value, stages, label):
	if not isinstance(value, list):
		raise ValueError(f"{label}须配置成阶段对列表")
	pairs = set()
	for pair in value:
		names = _names(pair, label)
		if len(names) != 2 or not set(names) <= stages:
			raise ValueError(f"{label}每对须为词表内的两个不同阶段")
		pairs.add(names)
	return frozenset(pairs)


def stage_rules(profile_pack, crystal_system: str, *, profile=None) -> StageRules:
	production = profile_pack.get("production") if isinstance(profile_pack, Mapping) else None
	systems = production.get("crystalSystems") if isinstance(production, Mapping) else None
	if not systems:
		# Blank site without custom category vocabulary: use clean generic default stages.
		prof = production_profile(override=profile, profile_pack=profile_pack)
		stage_cfg = prof.get("stages") or {}
		default_stages = tuple(stage_cfg.get("defaultStages") or ("开工", "进行中", "完工", "中止"))
		default_ends = frozenset(stage_cfg.get("defaultEndStages") or ("完工", "中止"))
		stop_stage = stage_cfg.get("stop") or "中止"
		complete_stage = stage_cfg.get("complete") or "完工"
		return StageRules(
			stages=default_stages,
			end_stages=default_ends,
			terminal_followup=(stop_stage, complete_stage)
			if stop_stage != complete_stage and {stop_stage, complete_stage} <= default_ends else None,
			rework_pairs=frozenset(),
			same_day_swap_pairs=frozenset(),
			repeat_seed_steps=(),
			repeat_seed_within_days=0,
			new_run_gap_days=30,
			strict_vocabulary=False,
		)
	rules = systems.get(crystal_system) if isinstance(systems, Mapping) and isinstance(crystal_system, str) else None
	if not isinstance(rules, Mapping):
		raise ValueError(f"站点配置缺少品类 {crystal_system or '（未填）'} 的生产阶段词表")
	stages = _names(rules.get("stages"), "阶段词表")
	end_stages = frozenset(_names(rules.get("endStages"), "结束阶段"))
	board = rules.get("board") or {}
	stop, lift = board.get("stopStage"), board.get("liftStage")
	seed_steps = _names(rules.get("repeatSeedSteps", []), "重复阶段", allow_empty=True)
	known = set(stages)
	if not end_stages <= known or not set(seed_steps) <= known - end_stages:
		raise ValueError("结束阶段和重复阶段须在词表内，且两者不能重叠")
	prof = production_profile(override=profile, profile_pack=profile_pack)
	raw_conflict_pairs = rules.get("sameDayConflictPairs")
	if raw_conflict_pairs is None:
		raw_conflict_pairs = [
			pair for pair in ((prof.get("stages") or {}).get("sameDayConflictPairs") or [])
			if isinstance(pair, list) and set(pair) <= known
		]
	return StageRules(
		stages=stages,
		end_stages=end_stages,
		terminal_followup=(stop, lift) if stop != lift and {stop, lift} <= end_stages else None,
		rework_pairs=_pairs(rules.get("reworkPairs", []), known, "返工阶段对"),
		same_day_swap_pairs=frozenset(
			frozenset(pair) for pair in _pairs(rules.get("sameDaySwapPairs", []), known, "同日可对调阶段对")
		),
		repeat_seed_steps=seed_steps,
		repeat_seed_within_days=_days(production.get("repeatSeedWithinDays"), "重复阶段间隔"),
		new_run_gap_days=_days(production.get("newRunGapDays"), "新一轮间隔"),
		same_day_conflict_pairs=frozenset(
			frozenset(pair) for pair in _pairs(raw_conflict_pairs, known, "同日冲突阶段对")
		),
	)


def _day(value, label):
	if isinstance(value, datetime):
		return value.date()
	if isinstance(value, date):
		return value
	try:
		return date.fromisoformat(value)
	except (TypeError, ValueError):
		raise ValueError(f"{label}须为有效日期") from None


def growth_plan_expiry_cutoff(today, thresholds):
	days = thresholds.get("planExpiryDays")
	return today - timedelta(days=int(days)) if days is not None else None


def growth_plan_expired(plan_day, *, cutoff, has_actual):
	return bool(cutoff is not None and not has_actual and plan_day and _day(plan_day, "计划日") < cutoff)


def growth_station_state(observed, predicted, *, has_run, received, config, elapsed=None,
                         waiting=False, chemical_plan=False, lift_plan=False, conversion=False, failed=False,
                         profile=None):
	"""Return the display state, label and restart warning from the same handoff rules."""
	labels = production_profile(override=profile)["stationStates"]
	if failed:
		return "anomaly", labels["failed"], False
	if observed not in {config["stopStage"], config["liftStage"]}:
		if not observed and predicted in {config["stopStage"], config["liftStage"]}:
			return "pending", labels["pending_new"], False
		return ("growing", labels["running"], False) if observed or has_run else ("idle", labels["idle"], False)
	lifted = observed == config["liftStage"]
	if config["receiptHandoffOnly"]:
		if not lifted:
			return "growing", labels["running"], False
		return ("pending", labels["pending_new"], False) if received else ("turnover", labels["waiting_inbound"], False)
	late = elapsed is not None and elapsed > config["restartDays"]
	expired = elapsed is not None and elapsed > config["idleDays"]
	overdue = late and not waiting and not chemical_plan
	if conversion and not received:
		return "turnover", labels["pending_conversion"], False
	if lifted and received:
		return ("idle", labels["idle"], False) if expired else ("pending", labels["pending_new"], overdue)
	if waiting:
		return "turnover", labels["waiting_cohort"], False
	if lifted:
		if chemical_plan or (elapsed is not None and not late):
			return "turnover", labels["waiting_inbound"], False
		return ("idle", labels["idle"], False) if expired else ("pending", labels["pending_new"], overdue)
	if not expired or lift_plan:
		return "turnover", labels["waiting_complete_overdue"] if late else labels["waiting_complete"], late
	return "idle", labels["idle"], False


def growth_cohort_handoff(terminal, cohort_dates):
	waiting = any(day is None for day in cohort_dates)
	release = terminal if waiting else max([terminal, *cohort_dates])
	return waiting, release


def growth_workstation_plan_window(status, terminal, *, today, config, received, profile=None):
	roles = status_roles(profile=profile)
	is_completed = status in roles["completed"]
	if not terminal or config["receiptHandoffOnly"] or (is_completed and received):
		return None
	stage = config["startStage"] if is_completed else config["liftStage"]
	return stage, max(today, terminal + timedelta(days=1)), today + timedelta(days=config["planHorizonDays"])


def growth_workstation_cohort(run, terminal, *, today, config):
	if (not terminal or (today - terminal).days <= config["idleDays"] or config["receiptHandoffOnly"]
			or not run.get("start_date") or not run.get("workstation").isdecimal()):
		return []
	number = int(run.get("workstation"))
	radius = config["cohortRadius"]
	return [str(index) for index in range(max(1, number - radius), number + radius + 1) if index != number]


def growth_workstation_status(run, status, *, today, config=None, terminal=None, received=False,
							  has_plan=False, cohort_runs=(), profile=None):
	"""Project the native Workstation status from the latest actual run and its handoff facts."""
	if run is None:
		return "Off", "截至当天没有有效轮次"
	roles = status_roles(profile=profile)
	is_completed = status in roles["completed"]
	is_stop = status == roles["stop_value"]
	if is_stop:
		observed = config["stopStage"]
	elif is_completed:
		observed = config["liftStage"]
	else:
		observed = None
	elapsed = (today - terminal).days if terminal else None
	waiting = False
	if cohort_runs:
		heads = {}
		for other in cohort_runs:
			heads.setdefault(other.get("workstation"), other)
		start = _day(run.get("start_date"), "轮次开始日")
		dates = [
			_day(other.get("end_date"), "轮次结束日")
			if other.get("end_date") and other.get("status") in config["terminalStatuses"] else None
			for other in heads.values()
			if other.get("run_no") == run.get("run_no") and other.get("crystal_system") == run.get("crystal_system")
			and other.get("start_date")
			and abs((_day(other.get("start_date"), "轮次开始日") - start).days) <= config["cohortStartDays"]
		]
		waiting, release = growth_cohort_handoff(terminal, dates)
		elapsed = (today - release).days
	if not has_plan and is_stop and run.get("lift_plan_source_message"):
		window = growth_workstation_plan_window(status, terminal, today=today, config=config, received=received,
		                                        profile=profile)
		if window and run.get("planned_lift_date"):
			_, first, last = window
			has_plan = first <= _day(run.get("planned_lift_date"), "计划完工日") <= last
	state, label, _ = growth_station_state(
		observed, None, has_run=True, received=received, config=config, elapsed=elapsed, waiting=waiting,
		chemical_plan=has_plan and is_completed, lift_plan=has_plan and is_stop,
		conversion=run.get("run_no") in config["pendingConversions"].get(run.get("workstation"), ()),
		failed=status == config["failedStatus"],
		profile=profile,
	)
	return {"growing": "Production", "turnover": "Setup", "pending": "Idle", "idle": "Off", "anomaly": "Problem"}[state], label


def growth_timeline_order(rows, rules):
	"""Preserve the recorded order except for approved steps on the same day."""
	order = {stage: index for index, stage in enumerate(rules.stages)}
	ordered = sorted(rows, key=lambda row: (row.get("stage_date"), row.get("idx")))
	for _, group in groupby(ordered, key=lambda row: row.get("stage_date")):
		day = list(group)
		present = {row.get("stage") for row in day}
		swappable = set().union(*(pair for pair in rules.same_day_swap_pairs if pair <= present))
		steps = iter(sorted((row for row in day if row.get("stage") in swappable),
		                    key=lambda row: order[row.get("stage")]))
		yield from (next(steps) if row.get("stage") in swappable else row for row in day)


def growth_timeline_conflict(rows, rules):
	order = {stage: index for index, stage in enumerate(rules.stages)}
	previous, previous_order = None, None
	for row in growth_timeline_order(rows, rules):
		rank = order.get(row.get("stage"))
		if previous:
			pair = previous.get("stage"), row.get("stage")
			confirmed = "[human_confirmed_rework:" in (row.get("remarks") or "")
			if (confirmed or frozenset(pair) in rules.same_day_swap_pairs
			        or (pair in rules.rework_pairs and previous.get("stage_date") < row.get("stage_date"))):
				previous_order = rank
			elif rank is not None and previous_order is not None and rank < previous_order:
				return row
		if rank is not None:
			previous_order = rank
		previous = row
	return None


def _next_seed(step, day, latest, rules):
	"""Same-day reports, explicit later ordinals and long gaps go to preflight."""
	if latest is not None:
		previous_day, previous_ordinal = latest
		family = rules.repeat_seed_steps
		if (
			day > previous_day
			and (day - previous_day).days <= rules.repeat_seed_within_days
			and family.index(step) <= previous_ordinal
			and previous_ordinal + 1 < len(family)
		):
			return family[previous_ordinal + 1]
	return step


def checked_stage_names(rules, start_date, rows, *, previous_rows=(), previously_closed=False, end_date=None, frozen_history=False):
	"""Validate the final rows and normalize changed stage/date pairs. Keys are scoped to one run."""
	start = _day(start_date, "开始日") if start_date else None
	end = _day(end_date, "结束日") if end_date else None
	previous = {row.get("bizhub_line_key"): row for row in previous_rows}
	old_terminal = min((row for row in previous_rows if row.get("stage") in rules.end_stages),
	                   key=lambda row: _day(row.get("stage_date"), "原结束阶段日期"), default=None)
	names = {}
	dated_rows = []
	for row in rows:
		key, step = row.get("bizhub_line_key"), row.get("stage")
		if not isinstance(key, str) or not key.strip() or key in names:
			raise ValueError("同一轮的阶段来源行键不能为空或重复")
		if not isinstance(step, str) or not step.strip():
			raise ValueError("阶段名称不能为空")
		if rules.strict_vocabulary and step not in rules.stages:
			raise ValueError(f"阶段「{step or '未填'}」不在本品类词表里")
		day = _day(row.get("stage_date"), "阶段日期")
		if start and day < start and not frozen_history:
			raise ValueError(f"阶段「{step}」的日期不能早于开始日")
		names[key] = step
		dated_rows.append((day, row))

	dated_rows.sort(key=lambda item: item[0])
	terminal_rows = [row for _, row in dated_rows if row.get("stage") in rules.end_stages]
	terminal_order = [rules.stages.index(row.get("stage")) for row in terminal_rows]
	if not frozen_history and terminal_order != sorted(set(terminal_order)):
		raise ValueError("一轮的结束阶段须按词表顺序记录，每个阶段只记一次")

	# The first ending stage closes production, even when a later ending stage completes the run.
	closed_row = terminal_rows[0] if terminal_rows else old_terminal
	closed_step = closed_row.get("stage") if closed_row else None
	closed_day = _day(closed_row.get("stage_date"), "结束阶段日期") if closed_row else end
	passed_stop = False
	latest_seed = None
	previous_day_seed = None
	for day, row in dated_rows:
		key, step = row.get("bizhub_line_key"), row.get("stage")
		if step in rules.end_stages:
			if rules.terminal_followup and step == rules.terminal_followup[0]:
				passed_stop = True
			continue

		if not frozen_history and (passed_stop or (terminal_rows and day > closed_day) or (end and day > end)
			or (key not in previous and (old_terminal or previously_closed))):
			if not (closed_day and day > closed_day and (closed_step, step) in rules.rework_pairs):
				raise ValueError(f"一轮结束后不能再加阶段「{step}」")

		if not frozen_history and step in rules.repeat_seed_steps:
			if latest_seed and latest_seed[0] < day:
				previous_day_seed = latest_seed
			old = previous.get(key)
			if not old or old.get("stage") != step or _day(old.get("stage_date"), "原阶段日期") != day:
				step = _next_seed(step, day, previous_day_seed, rules)
				names[key] = step
			current_seed = (day, rules.repeat_seed_steps.index(step))
			if latest_seed is None or current_seed > latest_seed:
				latest_seed = current_seed
	return names


def checked_run_stage_names(rules, doc, previous=None, *, frozen_history=False, profile=None):
	"""Share the native save check with the read-only Owner preview."""
	prof = production_profile(override=profile)
	roles = status_roles(profile=prof)
	rows = [row for row in (doc.get("stages") or []) if not row.get("voided")]
	previous_rows = [row for row in (previous.get("stages") or []) if not row.get("voided")] if previous else []
	try:
		return checked_stage_names(
			rules, doc.get("start_date"), rows,
			previous_rows=previous_rows,
			previously_closed=bool(previous and (
				previous.get("status") in roles["closed"] or previous.get("end_date")
			)),
			end_date=doc.get("end_date"), frozen_history=frozen_history,
		)
	except ValueError as error:
		def stage_key(row):
			return row.get("bizhub_line_key"), row.get("stage"), str(row.get("stage_date"))

		previous_keys = {stage_key(row) for row in previous_rows}
		incoming = [row for row in rows if stage_key(row) not in previous_keys]
		stages = "、".join(dict.fromkeys(str(row.get("stage") or "未填") for row in (incoming or rows)))
		station = doc.get("workstation")
		station_unit = prof["terms"]["station_unit"]
		batch = f"{station}{station_unit}" if station else f"第{doc.get('run_no') or doc.get('name')}轮"
		raise ValueError(f"{batch}，工序：{stages or '未填'}。{error}") from error


def frozen_run_history(doc, *, profile=None):
	"""Only the original rows of a pre-2026 run may keep their frozen chronology."""
	keys = production_profile(override=profile)["keys"]
	source_prefix = keys.get("legacy_history_source_prefix") or ""
	line_prefix = keys.get("legacy_history_line_prefix") or ""
	if not source_prefix or not line_prefix:
		return False
	start = doc.get("start_date")
	rows = doc.get("stages") or ()
	days = [start, doc.get("end_date"), *(row.get("stage_date") for row in rows)]
	return (str(doc.get("bizhub_source_key") or "").startswith(source_prefix)
		and bool(start) and all(str(day)[:10] < "2026-01-01" for day in days if day)
		and all(str(row.get("bizhub_line_key") or "").startswith(line_prefix) for row in rows))


HUMAN_CONFIRMED_REWORK_PREFIX = "[human_confirmed_rework:"


def starts_new_run(rules: StageRules, previous_stage: str | None, previous_date: date | None,
                   stage: str | None, event_date: date | None) -> bool:
	"""Whether ``(stage, event_date)`` opens a new production run after ``(previous_stage, previous_date)``."""
	if not previous_stage or previous_date is None or not stage or event_date is None:
		return False
	if rules.terminal_followup == (previous_stage, stage):
		return False
	gap_days = (event_date - previous_date).days
	cycle_start = rules.stages[0] if rules.stages else None
	if stage == cycle_start:
		return previous_stage in rules.end_stages or gap_days > rules.new_run_gap_days
	if previous_stage in rules.end_stages and stage not in rules.end_stages and gap_days >= 0:
		return True
	return stage in rules.end_stages and gap_days > rules.new_run_gap_days


def repeat_stage_outcome(rules: StageRules, history, step: str, on: date) -> dict | None:
	"""Advance repeatable stage families within their configured window, or flag an oversized gap."""
	family = rules.repeat_seed_steps
	if not family or step not in family:
		return None
	earlier = [(name, day) for name, day in history if name in family and day < on]
	if not earlier:
		return None
	previous_step, previous_date = max(earlier, key=lambda item: (item[1], family.index(item[0])))
	latest = family.index(previous_step)
	gap = (on - previous_date).days
	if gap <= rules.repeat_seed_within_days and latest + 1 < len(family):
		return {"kind": "next", "step": family[latest + 1], "previous_step": previous_step,
		        "previous_date": previous_date, "gap_days": gap}
	return {"kind": "gap", "step": step, "previous_step": previous_step,
	        "previous_date": previous_date, "gap_days": gap}


def _steps_back_later(rules: StageRules, order: dict[str, int], previous: dict, item: dict) -> bool:
	prev_date, cur_date = previous.get("date"), item.get("date")
	prev_order, cur_order = order.get(previous.get("stage")), order.get(item.get("stage"))
	is_rework = bool(
		prev_date is not None and cur_date is not None and cur_date > prev_date
		and (previous.get("stage"), item.get("stage")) in rules.rework_pairs
	)
	return (
		prev_date is not None and cur_date is not None and cur_date > prev_date
		and prev_order is not None and cur_order is not None and cur_order < prev_order
		and not is_rework
	)


def _comparison_segments(rules: StageRules, items: list[dict]) -> list[list[dict]]:
	order = {name: idx for idx, name in enumerate(rules.stages)}
	cycle_start = rules.stages[0] if rules.stages else None
	segments: list[list[dict]] = []
	previous = None
	for item in items:
		prev_date = previous.get("date") if previous else None
		cur_date = item.get("date")
		if (
			not segments
			or starts_new_run(rules, previous.get("stage"), prev_date, item.get("stage"), cur_date)
			or _steps_back_later(rules, order, previous, item)
			or HUMAN_CONFIRMED_REWORK_PREFIX in str(item.get("notes") or "")
			or (item.get("stage") == cycle_start and prev_date is not None and cur_date is not None and cur_date > prev_date)
		):
			segments.append([item])
		else:
			segments[-1].append(item)
		previous = item
	return segments


def _select_comparison_events(rules: StageRules, rows: list[dict], *, stage: str, event_date: date) -> list[dict]:
	order = {name: idx for idx, name in enumerate(rules.stages)}
	grouped = _comparison_segments(rules, sorted(rows, key=lambda item: (item["date"], str(item.get("id") or ""))))
	if not grouped:
		return []
	candidate_index = 0
	for index, run in enumerate(grouped):
		start_date = run[0]["date"]
		next_start = grouped[index + 1][0]["date"] if index + 1 < len(grouped) else None
		if event_date < start_date:
			return run
		candidate_index = index
		if next_start is None or event_date < next_start:
			break
	candidate = [item for item in grouped[candidate_index] if item["date"] <= event_date]
	if not candidate:
		return []
	latest = candidate[-1]
	if starts_new_run(rules, latest["stage"], latest["date"], stage, event_date):
		return []
	if _steps_back_later(rules, order, latest, {"stage": stage, "date": event_date}):
		return [latest]
	return candidate


def route_order_violations(rules: StageRules, rows: list[dict], *, stage: str, event_date: date,
                           lenient_future: bool = False) -> list[dict]:
	"""Check R2 stage order, R3 date order, and R6 same-day conflict over one run's stage window."""
	comparison = _select_comparison_events(rules, rows, stage=stage, event_date=event_date)
	if not comparison:
		return []
	evidence = [
		{
			"id": item.get("id"),
			"stage": item["stage"],
			"date": str(item["date"]),
			"source": item.get("source"),
			"source_wechat_message_id": item.get("source_wechat_message_id"),
		}
		for item in comparison[-5:]
	]
	if all(item["date"] > event_date for item in comparison):
		first_future = comparison[0]
		if (stage in rules.end_stages and first_future["stage"] not in rules.end_stages) or lenient_future:
			return []
		return [{
			"rule": "R3_date_order",
			"reason": f"R3_date_order: 新{stage}({event_date}) 早于已有{first_future['stage']}({first_future['date']})",
			"existing": evidence,
			"conflict_event_id": first_future.get("id"),
		}]
	cycle_start = rules.stages[0] if rules.stages else None
	if stage == cycle_start and event_date > comparison[-1]["date"]:
		return []
	repeat = repeat_stage_outcome(rules, [(item["stage"], item["date"]) for item in comparison], stage, event_date)
	if repeat is not None:
		if repeat["kind"] == "next":
			return []
		return [{
			"rule": "R2_stage_order",
			"reason": (
				f"R2_stage_order: 新{stage} 距上次{repeat['previous_step']}({repeat['previous_date']}) "
				f"{repeat['gap_days']} 天"
			),
			"existing": evidence,
			"conflict_event_id": next(
				(item.get("id") for item in reversed(comparison) if item["stage"] == repeat["previous_step"]), None,
			),
		}]
	order = {name: idx for idx, name in enumerate(rules.stages)}
	cur_order = order.get(stage)
	for item in comparison:
		if item["date"] == event_date and frozenset({item["stage"], stage}) in rules.same_day_conflict_pairs:
			return [{
				"rule": "R6_same_day_conflict",
				"reason": f"R6_same_day_conflict: 同日同工位出现 {item['stage']}/{stage}，优先怀疑写错或识别错误",
				"existing": evidence,
				"conflict_event_id": item.get("id"),
			}]
		earlier_stage, earlier_date = item["stage"], item["date"]
		earlier_order = order.get(earlier_stage)
		if earlier_order is None or cur_order is None or earlier_date is None:
			continue
		if earlier_stage in rules.end_stages and stage not in rules.end_stages:
			continue
		if (event_date > earlier_date and (earlier_stage, stage) in rules.rework_pairs) or (
			frozenset({earlier_stage, stage}) in rules.same_day_swap_pairs
		):
			continue
		if event_date > earlier_date and cur_order < earlier_order:
			return [{
				"rule": "R2_stage_order",
				"reason": f"R2_stage_order: 新{stage}(order={cur_order}) < 已有{earlier_stage}(order={earlier_order})",
				"existing": evidence,
				"conflict_event_id": item.get("id"),
			}]
	return []
