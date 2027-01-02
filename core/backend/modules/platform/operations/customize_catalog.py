"""定制目录：能改的每一项叫什么、落在哪张官方单哪一栏、改了会怎样（议题 #4834）。

目录只有一份，放通用扩展包的技能目录 ``skills/customize/catalog.json``：账本官方接口会把它连同“怎么定制”手册
一起列给连上来的外部 AI，页面和总管读的也是它。为什么只写一份：同一个开关的叫法、说明、后果在页面、规则地图、
总管说明里各写一遍，改一处就对不上。

这里只算“改前、改后、要存哪几步”，不写账：管理员点确认后由他自己的登录调账本官方保存接口
（前端 ``erpnext/write/official.ts``），权限、防互相覆盖、改动记录都是官方的。值班台和改账确认卡的改单口
仍然不许碰系统设置、菜单、助手，这条防线不动。
"""

from __future__ import annotations

import json
import re
from decimal import Decimal, InvalidOperation
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping, Sequence

CATALOG_PATH = Path(__file__).resolve().parents[4] / "erpnext_apps/bizhub_erp/skills/customize/catalog.json"
MAX_CHANGES = 6
_ON, _OFF = {"1", "true", "yes", "on", "开", "打开", "是"}, {"0", "false", "no", "off", "关", "关闭", "否"}
_ACTION_ZH = {"create": "加一个", "update": "改", "delete": "删掉"}


class CustomizeRefused(ValueError):
    """这项改不了，原因直接给人看。"""


@lru_cache(maxsize=1)
def customize_catalog() -> dict[str, Any]:
    return json.loads(CATALOG_PATH.read_text(encoding="utf-8"))


def setting_items() -> list[dict[str, Any]]:
    return customize_catalog()["settings"]


def _messages_hint() -> str:
    """给总管看的主动发消息说明：不列本站没有的种类，现值先调只读口，新加微信带去加一个人页。"""
    has_evening, has_attendance = False, True
    try:
        from .supervisor_policy import supervisor_policy

        policy = supervisor_policy()
        has_evening = policy.build_supervisor_daily_report is not None
        has_attendance = bool(
            policy.attendance_module_is_enabled
            and policy.build_morning_attendance_brief_result
            and policy.attendance_module_is_enabled()
        )
    except Exception:
        pass
    kinds = ["morning（早报）"]
    if has_evening:
        kinds.append("evening（晚报）")
    if has_attendance:
        kinds.append("attendance（考勤条）")
    kinds.extend(["issue（有新异常）", "outage（系统出故障）", "tax（税局登录链接，按公司分）", "mail（客户来信）"])
    return (
        "发不发、几点发、发给谁、已有收件人能不能微信问总管；"
        '查现值先调 erp_call_method("bizhub_erp.customize.read_messages")，以返回的 kinds 为准，没有的种类直说没有、不猜。'
        f"种类：{'、'.join(kinds)}及规则页提醒。"
        '写法：{"item":"messages","kind":"morning","enabled":true,"time":"08:30","to":["人名或我"]}，'
        '增减用 add_to/remove_to，按公司只发用 company+only_to；'
        '改已有收件人问答权用 {"item":"messages","person":"人名","can_ask":true|false}。'
        '新加微信收件人不出确认卡（须本人扫码、发配对码、平板改备注试发），调 open_erp_view("operations.wechat",\'{"person":"new"}\') 带去「加一个人」页'
    )


def catalog_hint() -> str:
    """给总管看的一行一项：键、中文名、能填什么。只能看的不列。
    装好时关着的插件也列：总管不知道有它，问生产就答没有、问报工就指去“录入”。"""
    from backend.modules.platform.message_operations.public import plugins

    shapes = {"check": "开或关", "yesno": "开或关", "percent": "百分数", "date": "日期"}
    lines = [f"- {item['key']}：{item['label']}（{shapes.get(item['type']) or '、'.join(item['options'].values())}）"
             for item in setting_items() if item.get("impact")]
    for item in customize_catalog()["records"]:
        lines.append(f"- {item['key']}：{item['label']}（一张单一条）。{item['note']}栏：")
        for name, spec in item["fields"].items():
            picks = "可多选 " + "、".join(spec["options"].values()) if spec.get("options") else shapes.get(spec.get("type"), "")
            usual = f"不写就是 {value_text(spec, spec['default'])}" if "default" in spec else "必填"
            lines.append(f"  - {name}＝{spec['label']}（{'；'.join(filter(None, (picks, spec.get('note'), usual)))}）")
        for sample in item.get("templates") or ():
            lines.append(f"  - 现成的：{sample['title']}，{sample['instructions']}给{value_text(item['fields']['roles'], sample['roles'])}")
    lines += [f"- {part['key']}：{part['label']}（{part['note']}）" for part in (
        customize_catalog()["menu"], customize_catalog()["rules"], customize_catalog()["vat"])]
    msg = customize_catalog()["messages"]
    lines.append(f"- {msg['key']}：{msg['label']}（{_messages_hint()}）")
    lines += [f"- 插件“{one['name']}”：装好时关着，不在这里改，用 show_setup_card 弹卡（connector 填 {one['key']}），"
              f"开没开卡上写着，请老板点“打开”。{one['gain']}" for one in plugins() if one.get("starts_off")]
    return "\n".join(lines)


def value_text(spec: Mapping[str, Any], raw: Any) -> str:
    """账本里存的值给人看的写法。"""

    if raw in (None, "", []):
        return "没设" if spec.get("type") else "空"
    kind = spec.get("type")
    if kind == "lines":  # 账本里可能带着排版标签，给人看的只留字
        from backend.modules.platform.message_operations.public import plain

        return plain(raw)
    if kind == "check":
        return "开" if int(raw) else "关"
    if kind == "yesno":
        return "开" if str(raw) == "Yes" else "关"
    if kind == "percent":
        return f"{Decimal(str(raw)).normalize():f}%"
    names = spec.get("options") if isinstance(spec.get("options"), Mapping) else {}
    if isinstance(raw, (list, tuple)):
        cells = (row.get(spec.get("row_field")) if isinstance(row, Mapping) else row for row in raw)
        return "、".join(str(names.get(str(cell), cell)) for cell in cells)
    return str(names.get(str(raw), raw))


def _setting_raw(item: Mapping[str, Any], value: Any) -> Any:
    text, kind = str(value if value is not None else "").strip(), item.get("type")
    if kind in {"check", "yesno"}:
        if text.lower() not in _ON | _OFF:
            raise CustomizeRefused(f"“{item['label']}”只能开或关")
        on = text.lower() in _ON
        return int(on) if kind == "check" else "Yes" if on else "No"
    if kind == "percent":
        try:
            number = Decimal(text.removesuffix("%"))
        except InvalidOperation:
            number = Decimal(-1)
        if not 0 <= number <= 100:
            raise CustomizeRefused(f"“{item['label']}”要填 0 到 100 之间的数")
        return float(number)
    if kind == "date":
        try:
            return date.fromisoformat(text).isoformat() if text else ""
        except ValueError:
            raise CustomizeRefused(f"“{item['label']}”要填日期，例如 2026-01-31") from None
    for raw, label in item["options"].items():
        if text in {raw, label}:
            return raw
    raise CustomizeRefused(f"“{item['label']}”只能选：{'、'.join(item['options'].values())}")


async def _allowed(erp: Any, doctype: str, name: str, action: str) -> None:
    grant = await erp.read_method_get("frappe.client.has_permission", doctype=doctype, docname=name, perm_type=action)
    if not grant or not grant.get("has_permission"):
        raise CustomizeRefused("您的账号没有改这一项的权限，请找系统管理员")


async def _current(erp: Any, doctype: str, name: str, label: str) -> dict[str, Any]:
    from .erpnext_client import LedgerError, LedgerUnavailable

    try:
        doc = await erp.read_method_get("frappe.client.get", doctype=doctype, name=name)
    except LedgerUnavailable:
        raise
    except LedgerError:
        raise CustomizeRefused(f"账本里没找到这一条：{label} {name}") from None
    if not isinstance(doc, dict) or not doc.get("modified"):
        raise CustomizeRefused(f"账本里没找到这一条：{label} {name}")
    return doc


async def plan_customize_card(erp: Any, changes: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """一串改动 → 卡上的标题、改前改后、后果，和确认后按顺序存的几步。``erp`` 必须是本人会话。"""

    if not changes or len(changes) > MAX_CHANGES:
        raise CustomizeRefused(f"一次改 1 到 {MAX_CHANGES} 项")
    settings = {item["key"]: item for item in setting_items()}
    records = {item["key"]: item for item in customize_catalog()["records"]}
    steps: list[dict[str, Any]] = []
    shown: list[dict[str, Any]] = []
    warnings: list[str] = []
    titles: list[str] = []
    singles: dict[str, dict[str, Any]] = {}
    for change in changes:
        key = str(change.get("item") or "").strip()
        if key in settings:
            item = settings[key]
            if not item.get("impact"):
                raise CustomizeRefused(f"“{item['label']}”在这里只能看，不能改")
            doctype, field = item["doctype"], item["field"]
            if doctype not in singles:
                await _allowed(erp, doctype, doctype, "write")
                # 同一张设置单里的几项并成一步：分两次存，第二次会被官方当成“别人刚改过”拦下。
                doc = await _current(erp, doctype, doctype, item["label"])
                singles[doctype] = {"doc": doc, "step": {"op": "update", "doctype": doctype, "name": doctype,
                                                         "modified": str(doc["modified"]), "values": {}, "before": {}}}
            doc, step = singles[doctype]["doc"], singles[doctype]["step"]
            raw, before = _setting_raw(item, change.get("value")), doc.get(field)
            if value_text(item, raw) == value_text(item, before):
                continue
            if step not in steps:
                steps.append(step)
            step["values"][field], step["before"][field] = raw, before
            shown.append({"field": key, "label": item["label"], "before": value_text(item, before), "after": value_text(item, raw)})
            warnings.append(item["impact"].get(str(raw)) or item["impact"].get("*") or "")
            titles.append(f"改“{item['label']}”")
        elif key == customize_catalog()["vat"]["key"]:
            item = customize_catalog()["vat"]
            enabled = bool(_setting_raw(item, change.get("value")))
            state = await erp.read_method_get("bizhub_erp.vat_split.configure")
            if state["enabled"] == enabled:
                continue
            if enabled and state["rate"] is None:
                raise CustomizeRefused("请先到定制的规则页选销售税率")
            steps.append({"op": "vat", "doctype": "Tax Rule", "name": state["company"], "modified": state["modified"],
                          "values": {"enabled": enabled, "rate": state["rate"]}, "before": state})
            shown.append({"field": key, "label": state["company"] + " · " + item["label"], "before": "关" if enabled else "开", "after": "开" if enabled else "关"})
            titles.append(item["label"])
            if enabled:
                warnings.append(f"销售 {state['rate']}%。库存、成本和收入不含税，欠款不变。供应商首次记单时确认。")
        elif key == customize_catalog()["menu"]["key"]:
            layer = "user" if change.get("scope") == "me" else "site"
            if layer not in singles:
                singles[layer] = {"step": await _menu_step(erp, layer)}
            step, row = singles[layer]["step"], _menu_change(singles[layer]["step"]["values"]["items"], change)
            if not row:
                continue
            if step not in steps:
                steps.append(step)
            where = f"左边菜单 · {'只您自己' if layer == 'user' else '全公司'}"
            shown.append({**row, "label": f"{where}：{row['label']}"})
            titles.append(f"改{where}")
        elif key == customize_catalog()["rules"]["key"]:
            if key not in singles:
                singles[key] = {"step": await _rules_step(erp)}
            step = singles[key]["step"]
            row = _rules_change(step["values"]["rules"], change)
            if not row:
                continue
            if step not in steps:
                steps.append(step)
            shown.append(row)
            titles.append(f"改{row['label']}")
        elif key == customize_catalog()["messages"]["key"]:
            if key not in singles:
                singles[key] = await _messages_bundle(erp)
            bundle = singles[key]
            rows, title = _messages_change(bundle, change)
            if not rows:
                continue
            if bundle["step"] not in steps:
                steps.append(bundle["step"])
            shown += rows
            warnings += bundle.pop("warnings", [])
            titles.append(title)
        elif key in records:
            added, rows, title = await _record_steps(erp, records[key], change)
            if added:
                steps += added
                shown += rows
                titles.append(title)
        else:
            raise CustomizeRefused(f"定制目录里没有“{key}”这一项")
    if not steps:
        raise CustomizeRefused("现在就是这样，没有要改的")
    return {"title": titles[0] if len(titles) == 1 else f"{titles[0]}等 {len(titles)} 项",
            "changes": shown, "warnings": [text for text in dict.fromkeys(warnings) if text], "steps": steps}


async def _menu_step(erp: Any, layer: str) -> dict[str, Any]:
    """左边菜单的一层（site 全公司、user 只我自己）现在的样子，和要整份存回去的一步。谁能动全公司的由官方判。"""
    from .erpnext_client import LedgerError, LedgerUnavailable
    from .view_catalog_router import load_view_catalog

    name = load_view_catalog()["menu"]["name"]
    try:
        state = await erp.read_method_get("frappe.desk.doctype.custom_sidebar.custom_sidebar.get_sidebar_layer", sidebar=name, layer=layer)
    except LedgerUnavailable:
        raise
    except LedgerError:
        raise CustomizeRefused("您的账号没有改全公司菜单的权限，只能改您自己看到的") from None
    return {"op": "menu", "doctype": "Custom Sidebar", "name": name, "modified": str(state["modified"] or ""),
            "values": {"layer": layer, "items": [dict(row) for row in state["items"]]}, "before": {"layer": layer, "items": state["items"]}}


def _menu_change(rows: list[dict[str, Any]], change: Mapping[str, Any]) -> dict[str, Any] | None:
    """在这份菜单上动一项：藏、显示、挪到谁前面或后面、加一页。回卡上那一行；本来就是这样回 None。"""
    from .view_catalog_router import load_view_catalog

    action, page = str(change.get("action") or ""), str(change.get("page") or "").strip()

    def find(label: str) -> int:
        at = next((index for index, row in enumerate(rows) if row["type"] == "Link" and row["label"] == label), None)
        if at is None:
            now = "、".join(row["label"] + ("（藏着）" if row.get("hidden") else "") for row in rows if row["type"] == "Link")
            raise CustomizeRefused(f"左边没有“{label}”，现在从上到下是：{now}")
        return at

    line = {"field": f"menu.{page}", "label": page}
    if action == "add" and not any(row["label"] == page for row in rows):
        # 能加的就是平时在各项页签里的那些页，和网页上“加一页”列的一样。
        views = {view["title"]: view for view in load_view_catalog()["views"]
                 if view["kind"] == "page" and (view.get("nav") or {}).get("section_catalog") and ((view["nav"].get("landing") or {}).get("rank") != 0)}
        if page not in views:
            raise CustomizeRefused(f"没有“{page}”这一页，能加的有：{'、'.join(views)}")
        last = max(index for index, row in enumerate(rows) if row["type"] == "Section Break")
        rows.insert(last, {"added": 1, "hidden": 0, "type": "Link", "link_type": "URL", "label": page, "icon": "file-text",
                           "url": f"/app{views[page]['route_path']}"})
        return {**line, "before": "不在左边", "after": "加到左边"}
    at = find(page)
    if action in {"hide", "show", "add"}:
        hide = action == "hide"
        if hide and rows[at].get("key") == "customize":
            raise CustomizeRefused("“定制”不能藏，藏了就没地方再打开它")
        if bool(rows[at].get("hidden")) == hide:
            return None
        rows[at]["hidden"] = int(hide)
        return {**line, "before": "显示", "after": "藏起来（只是不显示，谁能看没有变）"} if hide else {**line, "before": "藏着", "after": "显示"}
    beside = str(change.get("before") or change.get("after") or "").strip()
    if action != "move" or not beside or beside == page:
        raise CustomizeRefused("动作只能是 hide、show、add、move；move 要在 before 或 after 里写挪到哪一项前面或后面")
    find(beside)
    row, old = rows.pop(at), rows[at - 1]
    rows.insert(find(beside) + (0 if change.get("before") else 1), row)
    return {**line, "before": f"在“{old['label']}”后面" if old["type"] == "Link" else "在这一组最前面",
            "after": f"挪到“{beside}”{'前面' if change.get('before') else '后面'}"}


async def _rules_step(erp: Any) -> dict[str, Any]:
    """现在的规矩和要整份存回去的一步；只换规矩那一块，公司数据地图不经手（``bizhub_erp.customize``）。"""

    await _allowed(erp, "System Settings", "System Settings", "write")
    state = await erp.read_method_get("bizhub_erp.customize.read_rules")
    return {"op": "rules", "doctype": "System Settings", "name": "System Settings", "modified": state["modified"],
            "values": {"rules": list(state["rules"])}, "before": {"rules": state["rules"]}}


def _rules_change(lines: list[str], change: Mapping[str, Any]) -> dict[str, Any] | None:
    """加一条、停用、再用上、删掉。回卡上那一行；本来就是这样回 None。"""

    stopped = "（停用）"
    action, text = str(change.get("action") or ""), " ".join(str(change.get("text") or "").split())
    if not text or action not in {"add", "stop", "use", "delete"}:
        raise CustomizeRefused("规矩要写明 text，动作只能是 add、stop、use、delete")
    row = {"field": "rules", "label": "写给助手的规矩"}
    if action == "add":
        to = "、".join(str(name).strip() for name in change.get("to") or ())
        line = f"（只给{to}）{text}" if to else text
        if line in lines:
            return None
        lines.append(line)
        return {**row, "before": "没有这一条", "after": line}
    # 照抄时常漏掉行首的记号，所以整行和去掉记号的正文都认；两条都对得上就不猜。
    found = [at for at, line in enumerate(lines) if text in {line, line.removeprefix(stopped), line.rsplit("）", 1)[-1]}]
    if len(found) != 1:
        raise CustomizeRefused(f"规矩里{'有几条都是' if found else '没有'}“{text}”，现在有：{'；'.join(lines) or '还没有规矩'}")
    at, line = found[0], lines[found[0]]
    if action == "delete":
        del lines[at]
        return {**row, "before": line, "after": "删掉"}
    lines[at] = line.removeprefix(stopped) if action == "use" else stopped + line.removeprefix(stopped)
    return {**row, "before": line, "after": lines[at]} if lines[at] != line else None


async def _messages_bundle(erp: Any) -> dict[str, Any]:
    await _allowed(erp, "System Settings", "System Settings", "write")
    state = await erp.read_method_get("bizhub_erp.customize.read_messages")
    me = str(await erp.read_method_get("frappe.auth.get_logged_user") or "").strip()
    step = {"op": "messages", "doctype": "Notification", "name": "messages",
            "modified": json.dumps(state.get("modified") or {}, ensure_ascii=False, separators=(",", ":")), "values": {}, "before": {}}
    return {"state": state, "me": me, "step": step,
            "kinds": {k["key"]: dict(k) for k in state.get("kinds") or []}, "people": {p["user"]: dict(p) for p in state.get("people") or []}}


def _pick_one(token: Any, table: Mapping[str, str], label: str) -> str:
    raw = str(token or "").strip()
    if raw in table:
        return raw
    for hits in ([k for k, v in table.items() if v == raw], [k for k, v in table.items() if raw and (raw in v or raw in k)]):
        if len(hits) == 1:
            return hits[0]
    raise CustomizeRefused(f"{label}里{'有几个都匹配' if len(hits) > 1 else '找不到'}“{raw}”，现在有：{'、'.join(table.values()) or '空'}")


def _msg_bool(val: Any, label: str) -> bool:
    if isinstance(val, bool):
        return val
    t = str(val if val is not None else "").strip().lower()
    if t in _ON:
        return True
    if t in _OFF | {"停用", "停", "停止"}:
        return False
    raise CustomizeRefused(f"“{label}”只能开或关")


def _messages_change(bundle: dict[str, Any], change: Mapping[str, Any]) -> tuple[list[dict[str, Any]], str]:
    state, me, step, people, kinds = bundle["state"], bundle["me"], bundle["step"], bundle["people"], bundle["kinds"]
    companies = list(state.get("companies") or [])
    cids, pmap, cmap = [c["id"] for c in companies], {u: str(p.get("name") or u) for u, p in people.items()}, {c["id"]: str(c.get("name") or c["id"]) for c in companies}
    def person(tok: Any) -> str:
        if str(tok or "").strip() in {"我", "自己", "本人", "me", "ME"}:
            if me in people:
                return me
            raise CustomizeRefused("您的账号还没绑在收件人名单里，请先到「谁在收」里加上自己")
        return _pick_one(tok, pmap, "收件人")
    def fmt_to(rows: list[dict[str, Any]]) -> str:
        return "、".join(f"{pmap.get(r['user'], r['user'])}（{'、'.join(r['companies'])}）" if r.get("companies") and len(cids) > 1 else pmap.get(r["user"], r["user"]) for r in rows) or "还没选人"

    if change.get("person") and "can_ask" in change:
        u = person(change["person"])
        bef, aft = bool(people[u].get("can_ask")), _msg_bool(change["can_ask"], f"{pmap[u]}能不能问总管")
        if bef == aft:
            return [], ""
        people[u]["can_ask"] = aft
        vp, bp = step["values"].setdefault("people", []), step["before"].setdefault("people", [])
        vp[:] = [p for p in vp if p["user"] != u] + [{"user": u, "can_ask": aft}]
        if not any(p["user"] == u for p in bp):
            bp.append({"user": u, "can_ask": bef})
        if aft:
            # 微信里问总管共用同一个只读身份，打开的人能问到全公司所有的账，确认卡上必须明示。
            bundle.setdefault("warnings", []).append("打开后，他在微信里能问到公司所有的账。")
        return [{"field": f"messages.person.{u}.can_ask", "label": f"{pmap[u]} · 微信里问总管", "before": "能" if bef else "不能", "after": "能" if aft else "不能"}], f"改“{pmap[u]}”问答权限"

    kmap = {k: v["name"] for k, v in kinds.items()}
    key = _pick_one(change.get("kind"), kmap, "消息种类")
    spec = kinds[key]
    o_on, o_tm = bool(spec["enabled"]), str((spec.get("when") or {}).get("time") or "")
    o_to = [{"user": r["user"], "companies": list(r.get("companies") or [])} for r in spec.get("to") or []]
    n_on = _msg_bool(change["enabled"], f"{spec['name']}发不发") if "enabled" in change else o_on
    n_tm = str(change.get("time") or "").strip() if change.get("time") not in (None, "") else o_tm
    if n_tm != o_tm and (not o_tm or not re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", n_tm)):
        raise CustomizeRefused(f"“{spec['name']}”是有事才发的，不能改时间" if not o_tm else "时间要按 24 小时制写，例如 08:30 或 18:30")

    n_to = [{"user": r["user"], "companies": list(r["companies"])} for r in o_to]
    as_list = lambda v: v if isinstance(v, list) else [v]
    norm_c = lambda cs: [] if (not cs or (cids and set(cs) >= set(cids))) else list(dict.fromkeys(cs))
    if "company" in change and "only_to" in change:
        if not spec.get("by_company"):
            raise CustomizeRefused(f"“{spec['name']}”不分家，不能按公司分开设")
        cid, only = _pick_one(change["company"], cmap, "公司"), {person(t) for t in as_list(change["only_to"])}
        held = {r["user"]: set(r["companies"] or cids) for r in o_to}
        for u in list(held):
            if u not in only:
                held[u].discard(cid)
        for u in only:
            held.setdefault(u, set()).add(cid)
        n_to = [{"user": u, "companies": [] if set(cids) <= cs else [c for c in cids if c in cs]} for u, cs in held.items() if cs]
    elif "to" in change:
        n_to = [{"user": person(i.get("user") or i.get("name") if isinstance(i, Mapping) else i),
                 "companies": norm_c([_pick_one(c, cmap, "公司") for c in (i.get("companies") or [])] if isinstance(i, Mapping) and spec.get("by_company") else [])}
                for i in as_list(change["to"])]
    else:
        for i in as_list(change["add_to"]) if "add_to" in change else ():
            u = person(i.get("user") if isinstance(i, Mapping) else i)
            cs = [_pick_one(c, cmap, "公司") for c in (i.get("companies") or [])] if isinstance(i, Mapping) and spec.get("by_company") else []
            hit = next((r for r in n_to if r["user"] == u), None)
            if hit is None:
                n_to.append({"user": u, "companies": norm_c(cs)})
            else:
                hit["companies"] = norm_c([*hit["companies"], *cs]) if (cs and hit["companies"]) else []
            if "enabled" not in change and not o_on:
                n_on = True
        if "remove_to" in change:
            rms = {person(i.get("user") if isinstance(i, Mapping) else i) for i in as_list(change["remove_to"])}
            n_to = [r for r in n_to if r["user"] not in rms]

    rows, patch, prior = [], {"key": key}, {"key": key}
    for fld, lbl, ov, nv, f in (("enabled", "发不发", o_on, n_on, lambda x: "开" if x else "关"),
                                ("time", "时间", o_tm, n_tm, str), ("to", "发给谁", o_to, n_to, fmt_to)):
        if nv != ov:
            patch[fld], prior[fld] = nv, ov
            rows.append({"field": f"messages.{key}.{fld}", "label": f"{spec['name']} · {lbl}", "before": f(ov), "after": f(nv)})
    if not rows:
        return [], ""
    spec.update(enabled=n_on, to=n_to, **({"when": {"text": f"每天 {n_tm}", "time": n_tm}} if n_tm else {}))
    vk, bk = step["values"].setdefault("kinds", []), step["before"].setdefault("kinds", [])
    if ev := next((k for k in vk if k["key"] == key), None):
        ev.update(patch)
    else:
        vk.append(patch)
    if eb := next((k for k in bk if k["key"] == key), None):
        for f, v in prior.items():
            eb.setdefault(f, v)
    else:
        bk.append(prior)
    return rows, f"改“{spec['name']}”设置"


async def _stored(erp: Any, spec: Mapping[str, Any], value: Any) -> Any:
    """中文说法、原值都认，换成账本里存的样子；填的那张单不存在就列出能选的。"""

    if row_field := spec.get("row_field"):
        rows = value if isinstance(value, (list, tuple)) else re.split(r"[、,，]", str(value or ""))
        return [{row_field: _setting_raw(spec, row.get(row_field) if isinstance(row, Mapping) else row)} for row in rows if row]
    if spec.get("type") == "check":
        return _setting_raw(spec, value)
    text = value_text(spec, value) if value and spec.get("type") == "lines" else str(value or "").strip()
    if not text:
        raise CustomizeRefused(f"“{spec['label']}”不能空着")
    if spec.get("link") and text != spec.get("default"):
        names = [row["name"] for row in await erp.read_method_get("frappe.client.get_list", doctype=spec["link"], limit_page_length=100) or ()]
        if text not in names:
            raise CustomizeRefused(f"“{spec['label']}”没有“{text}”，现在有：{'、'.join(names) or '一个也没有'}")
    return text


async def _record_steps(erp: Any, item: Mapping[str, Any], change: Mapping[str, Any]):
    """“一张单一条”的定制（助手）：新建、改几栏、改名、删掉。只认目录里登记过的栏。"""

    action, name, doctype = str(change.get("action") or "update"), str(change.get("record") or "").strip(), item["doctype"]
    given, specs, title_field = change.get("fields") or {}, item["fields"], item["title_field"]
    if action not in _ACTION_ZH or not isinstance(given, Mapping):
        raise CustomizeRefused("动作只能是 create、update、delete，fields 要是一组栏位")
    if unknown := [field for field in given if field not in specs]:
        raise CustomizeRefused(f"{item['label']}没有这几栏：{'、'.join(unknown)}")
    if action == "create":
        given = {**{field: spec["default"] for field, spec in specs.items() if "default" in spec}, **given}
        if missing := [spec["label"] for field, spec in specs.items() if field not in given]:
            raise CustomizeRefused(f"加{item['label']}还差：{'、'.join(missing)}")
    elif not name:
        raise CustomizeRefused(f"要写明是哪一条{item['label']}")
    await _allowed(erp, doctype, "" if action == "create" else name, action if action != "update" else "write")
    doc = {} if action == "create" else await _current(erp, doctype, name, item["label"])

    def held(field: str) -> Any:
        row_field = specs[field].get("row_field")
        return [{row_field: row.get(row_field)} for row in doc.get(field) or ()] if row_field else doc.get(field)

    values = {field: await _stored(erp, specs[field], given[field]) for field in specs if field in given} if action != "delete" else {}
    if picked := {row["role"] for row in values.get("roles") or ()}:
        # 账本官方规定：不是系统管理员的，只存得进自己也在“谁能找它”里的助手。漏了自己就把默认那格补上，卡上看得见。
        mine = set(await erp.read_method_get("frappe.core.doctype.user.user.get_current_user_roles") or ())
        if "System Manager" not in mine and not picked & mine:
            values["roles"] = [*await _stored(erp, specs["roles"], specs["roles"]["default"]), *values["roles"]]
    if action == "update":
        values = {field: value for field, value in values.items() if value != held(field)}
        if not values:
            return [], [], ""
    before = {} if action == "create" else {field: held(field) for field in (values or specs)}
    shown = [{"field": f"{item['key']}.{field}", "label": specs[field]["label"], "before": value_text(specs[field], before.get(field)),
              "after": "删掉" if action == "delete" else value_text(specs[field], values[field])}
             for field in (before if action == "delete" else values)
             if (before[field] not in (None, "", []) if action == "delete" else action == "update" or values[field] != 1)]
    who = str(doc.get(title_field) or values.get(title_field) or name)
    step = {"op": action, "doctype": doctype, "name": name, "modified": str(doc.get("modified") or ""),
            "values": values, "before": before}
    steps = [step]
    if action == "update" and title_field in values:
        # 官方保存不改单号，改名走官方改名动作；先改名，别的栏再存到新名字上。
        steps.insert(0, {**step, "op": "rename", "values": {"name": values.pop(title_field)}, "before": {"name": name}})
        before.pop(title_field)
        step["name"] = steps[0]["values"]["name"]
        steps = steps if values else steps[:1]
    return steps, shown, f"{_ACTION_ZH[action]}{item['label']}“{who}”"


__all__ = ["CustomizeRefused", "catalog_hint", "customize_catalog", "plan_customize_card", "setting_items", "value_text"]
