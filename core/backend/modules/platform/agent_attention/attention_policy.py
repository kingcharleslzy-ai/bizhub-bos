"""Assemble the on-duty attention policy slots only from enabled Manifest modules.

This is a projection, not a second business rule.  The on-duty aggregation chain
(the work-queue projection and the attention-occurrence
state ledger) is platform code, so it must not hold static imports of
customer-owned symbols.  Each enabled module contributes its own readers,
builders and constants through the ``attention.policy.<module_id>`` capability;
the platform shell assembles exactly one provider per named slot and fails
closed otherwise.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any, Awaitable, Callable, Iterable, Iterator, Mapping


@dataclass(frozen=True)
class ModuleVocabulary:
    """One customer domain's attention vocabulary for an observation ``module``.

    The label, category and urgent keywords were previously hardcoded platform
    if/elif branches; each enabled module now owns the words of its own domain.
    """

    module: str
    label: str
    category: str = ""
    urgent_keywords: tuple[str, ...] = ()


@dataclass(frozen=True)
class AttentionRule:
    """One rule's catalog entry and delivery exception.

    The catalog words (``label_zh`` … ``close_hint_zh``) are the only Chinese
    name, display family and default delivery class of the rule; every client
    reads them from here (see ``attention_rule_catalog``).  Rules sharing a
    ``family_key`` inside one owner module fold into one display group.

    Each anomaly subject on a source document gets its own duty-desk round.
    ``round_cause`` names a shared cause instead (e.g. one wrong header date
    inverting every row): anomalies of rules declaring the same cause on the
    same source document share one round, so the owner answers it once.
    For numbered ERPNext ToDos the source document is the one the ToDo hangs
    on: the duty desk claims them as one task; each ToDo still opens and
    closes on its own.
    """

    label_zh: str = ""
    family_key: str = ""
    family_label_zh: str = ""
    subject_noun_zh: str = ""
    notification_class: str = ""
    close_hint_zh: str = ""
    native_kind: str = "异常"
    native_scopes: tuple[str, ...] = ()
    native_from: str = ""
    round_cause: str = ""
    duty_case_hint: str = ""
    duty_suggestions: tuple[str, ...] = ()
    duty_resolved: Callable[..., Awaitable[bool]] | None = None
    # 所有者对这类事项定过的“查不到就先挂着”的原话：值班台查不到时按它 finish shelved，不再逐件问所有者。
    duty_standing_hold: str = ""
    auto_close_progress_reminder: bool = False
    # 规则直接生成的关注最多等几天，到期没自己好就转成异常（所有者 12-31）；0 用统一的 ``watch_days``。等什么就是 ``close_hint_zh``。
    watch_days: int = 0


def rule_catalog(
    owner_module: str,
    rows: Iterable[tuple[str, ...]],
    behavior: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, AttentionRule]:
    """One module's catalog entries keyed by ``bizhub.<owner_module>.<type>.v1``.

    Each row is ``(type, label_zh, family_key, family_label_zh, subject_noun_zh,
    notification_class[, close_hint_zh])``; an empty family defaults to the rule
    itself.  ``behavior`` adds the rule's existing delivery fields.
    """

    rules: dict[str, AttentionRule] = {}
    for anomaly_type, label, family_key, family_label, noun, notification_class, *close in rows:
        rules[f"bizhub.{owner_module}.{anomaly_type}.v1"] = AttentionRule(
            label_zh=label,
            family_key=family_key or anomaly_type,
            family_label_zh=family_label or label,
            subject_noun_zh=noun,
            notification_class=notification_class,
            close_hint_zh=close[0] if close else "",
            **dict((behavior or {}).get(anomaly_type) or {}),
        )
    unknown = set(behavior or {}) - {key.split(".")[2] for key in rules}
    if unknown:
        raise ValueError(f"attention_rule_behavior_without_catalog:{sorted(unknown)}")
    if vague := sorted(key for key, rule in rules.items() if rule.native_kind == "关注" and not (rule.close_hint_zh or rule.duty_case_hint)):
        raise ValueError(f"attention_watch_rule_without_close_hint:{vague}")
    return rules


@dataclass(frozen=True)
class AttentionModule:
    """A module the platform does not know: its name, anomaly page and host views.

    ``presented_in`` lists the modules whose badge, anomaly list, history and
    dashboard card also show this module's anomalies (e.g. a sub-ledger shown
    inside its stock module).
    """

    module: str
    label: str
    route: str = ""
    presented_in: tuple[str, ...] = ()


@dataclass(frozen=True)
class NativeTodoProjection:
    fields: tuple[str, ...]
    classify: Callable[[Mapping[str, Any]], tuple[str, str]]


@dataclass(frozen=True)
class AttentionPolicyContribution:
    """What one enabled module offers to the on-duty attention chain."""

    module_id: str
    # Post-commit ToDo projection. A module or record type narrows the refresh.
    sync_attention_todos: Callable[..., Awaitable[None]] | None = None
    rules: Mapping[str, AttentionRule] = field(default_factory=dict)
    write_guard_types: frozenset[str] = frozenset()
    # 编号待办算哪一类（异常／关注／待审），只给不属于任何规则的待办写：键是待办编号的“范围:类型”或整个“范围”。
    # 规则自带的 ``native_kind`` 不在这里重复（见 ``assemble_native_todo_kinds``）。
    native_todo_kinds: Mapping[str, str] = field(default_factory=dict)
    native_todo_projections: Mapping[str, NativeTodoProjection] = field(default_factory=dict)
    module_vocabulary: tuple[ModuleVocabulary, ...] = ()
    mail_channel: Callable[[], Any] | None = None
    open_mail_review_rows: Callable[..., Awaitable[Any]] | None = None
    open_mail_review_statuses: Any = None
    # Optional: the mail Owner's disposition of one message's current review
    # round, ``(db, *, message_id, review_status, actor, notes) -> result`` with
    # ``skipped`` (read, nothing to write) or ``approved`` (apply as reviewed);
    # the unified work-item action entry calls it for every channel.
    settle_mail_review: Callable[..., Awaitable[Any]] | None = None
    # Optional: communication follow-ups are separate from data processing.
    # A message whose data is done but whose sender still waits for our reply
    # is one "要你处理" card (已回复 / 无需回复 / 交给值班台), never a data review.
    # ``communication_followups(db)`` lists them as ``{channel, source_id,
    # subject, sender, received_at, updated_at}`` — the same set every count
    # reads; ``close_communication_followup(db, *, channel, source_id, outcome,
    # actor, notes)`` has the channel Owner record the close (``outcome`` is
    # ``replied`` or ``not_needed``). Our own later reply still closes it there.
    communication_followups: Callable[..., Awaitable[Any]] | None = None
    close_communication_followup: Callable[..., Awaitable[Any]] | None = None
    # Optional: how the navigation badges read this Profile's modules.
    nav_badges: NavBadgePolicy | None = None
    # Optional: module -> existing domain read grant; one caller scope for
    # work items and company activity (``read_scope.allowed_read_modules``).
    read_module_permissions: Mapping[str, str] | None = None
    # Modules the platform does not know (name, anomaly page, host views).
    attention_modules: tuple[AttentionModule, ...] = ()
    # 原件没写价、付过没付过这类，值班台自己核清以后能不能直接记。不填就停给老板看过再记。
    # 为什么：客户认不出的单它补上客户，没写的价没人看过就记了（#4945）；规矩里写明了价怎么取的公司才填 True。
    desk_settles_price: bool | None = None


@dataclass(frozen=True)
class NavBadgePolicy:
    """The Profile's navigation vocabulary for the one badge counting rule.

    ``module_permissions`` maps each badge module to the read permission that
    may see it (undeclared modules are never shown).  ``groups`` are union
    badges counted once across their members. ``count_all_anomalies`` lists
    module badges that include open anomalies without push notifications.
    All identities and completeness come from the shared work queue projection.
    """

    module_permissions: Mapping[str, str]
    groups: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    count_all_anomalies: frozenset[str] = frozenset()


@dataclass
class AttentionPolicy:
    """Single-value contributions with platform defaults for unprovided slots."""

    rules: dict[str, AttentionRule] = field(default_factory=dict)
    write_guard_types: frozenset[str] = frozenset()
    sync_attention_todos: tuple[Callable[..., Awaitable[None]], ...] = ()
    mail_channel: Callable[[], Any] | None = None
    open_mail_review_rows: Callable[..., Awaitable[Any]] | None = None
    open_mail_review_statuses: Any = None
    settle_mail_review: Callable[..., Awaitable[Any]] | None = None
    communication_followups: Callable[..., Awaitable[Any]] | None = None
    close_communication_followup: Callable[..., Awaitable[Any]] | None = None
    nav_badges: NavBadgePolicy | None = None
    read_module_permissions: Mapping[str, str] | None = None
    module_vocabulary: dict[str, ModuleVocabulary] = field(default_factory=dict)
    desk_settles_price: bool | None = None


_MERGE_SLOTS = ("module_vocabulary", "rules", "write_guard_types", "sync_attention_todos")

# Single-value slots a module may legitimately leave unprovided.
_OPTIONAL_SLOTS = frozenset(
    {
        "nav_badges",
        "read_module_permissions",
        "mail_channel",
        "settle_mail_review",
        "communication_followups",
        "close_communication_followup",
        "desk_settles_price",
    }
)

_SINGLE_VALUE_SLOTS = tuple(
    slot.name for slot in fields(AttentionPolicy) if slot.name not in _MERGE_SLOTS
)


def _attention_contributions(registry: Any) -> Iterator[AttentionPolicyContribution]:
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"attention.policy.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(
            capability, "attention_policy_contribution"
        )()
        if (
            not isinstance(contribution, AttentionPolicyContribution)
            or contribution.module_id != module_id
        ):
            raise ValueError(f"attention_policy_provider_mismatch:{module_id}")
        yield contribution


def _merge_rules(contributions: Iterable[AttentionPolicyContribution]) -> dict[str, AttentionRule]:
    rules: dict[str, AttentionRule] = {}
    for contribution in contributions:
        for rule_id, declaration in contribution.rules.items():
            if rule_id in rules:
                raise ValueError(f"attention_rule_duplicate:{rule_id}")
            rules[rule_id] = declaration
    return rules


def assemble_attention_rules(registry: Any) -> dict[str, AttentionRule]:
    """Only the rule catalog, without requiring the single-value slots."""

    return _merge_rules(_attention_contributions(registry))


NATIVE_TODO_KINDS = ("异常", "关注", "待审")


def assemble_native_todo_kinds(registry: Any) -> dict[str, str]:
    """编号待办的分类（异常／关注／待审），唯一出处是各模块自己的关注登记：

    - 规则自带的 ``native_kind``，按规则所在模块和它登记的待办范围（``native_scopes``），键是“范围:类型”；
    - 各模块为不属于任何规则的待办声明的 ``native_todo_kinds``（“范围:类型”或整个“范围”）。

    没写的算“异常”，所以这里只收不是“异常”的。生成企业包时原样写进 ``todoKinds``，扩展包建待办时按它打自带标签，
    页面只读标签。两处说法不一致就报错，不挑一个。
    """

    kinds: dict[str, str] = {}

    def put(key: str, kind: str) -> None:
        if kind not in NATIVE_TODO_KINDS:
            raise ValueError(f"native_todo_kind_unknown:{key}:{kind}")
        if kinds.get(key, kind) != kind:
            raise ValueError(f"native_todo_kind_conflict:{key}")
        kinds[key] = kind

    for rule_id, rule in assemble_attention_rules(registry).items():
        if rule.native_kind == "异常":
            continue
        _, module, code, _ = rule_id.split(".")
        for scope in (module, *rule.native_scopes):
            put(f"{scope}:{code}", rule.native_kind)
    for contribution in _attention_contributions(registry):
        for key, kind in contribution.native_todo_kinds.items():
            put(key, kind)
    return dict(sorted(kinds.items()))


def native_todo_projections(registry: Any) -> dict[str, NativeTodoProjection]:
    return {scope: projection for contribution in _attention_contributions(registry)
            for scope, projection in contribution.native_todo_projections.items()}


def assemble_attention_modules(registry: Any) -> dict[str, AttentionModule]:
    """Only the registered modules, without requiring the single-value slots."""

    modules: dict[str, AttentionModule] = {}
    for contribution in _attention_contributions(registry):
        for entry in contribution.attention_modules:
            if entry.module in modules:
                raise ValueError(f"attention_module_duplicate:{entry.module}")
            modules[entry.module] = entry
    return modules


async def _no_mail_reviews(db: Any, **kwargs: Any) -> list:
    return []


# A customer contribution replaces these defaults; it never grants policy authority implicitly.
_PLATFORM_DEFAULTS = {
    "open_mail_review_rows": _no_mail_reviews,
    "open_mail_review_statuses": (),
    "read_module_permissions": {
        "wechat": "messages.review", "message_platform": "messages.review", "source_ingress": "messages.review",
        "platform": "messages.review", "office-sync": "messages.review", "system": "alerts.read", "ops": "operations.read", "procurement": "procurement.read",
    },
}


def assemble_attention_policy(registry: Any) -> AttentionPolicy:
    """Resolve attention-policy providers through this Registry, fail-closed."""

    policy = AttentionPolicy()
    vocabulary: dict[str, ModuleVocabulary] = {}
    contributions = list(_attention_contributions(registry))
    for contribution in contributions:
        for name in _SINGLE_VALUE_SLOTS:
            value = getattr(contribution, name)
            if value is None:
                continue
            if getattr(policy, name) is not None:
                raise ValueError(f"attention_policy_slot_duplicate:{name}")
            setattr(policy, name, value)
        for entry in contribution.module_vocabulary:
            if entry.module in vocabulary:
                raise ValueError(f"attention_policy_vocabulary_duplicate:{entry.module}")
            vocabulary[entry.module] = entry
    if any(module["module_id"] == "platform.agent_attention" for module in registry.payload.get("modules", [])):
        for name, default in _PLATFORM_DEFAULTS.items():
            if getattr(policy, name) is None:
                setattr(policy, name, default)
    for name in _SINGLE_VALUE_SLOTS:
        if name not in _OPTIONAL_SLOTS and getattr(policy, name) is None:
            raise ValueError(f"attention_policy_slot_missing:{name}")
    policy.rules = _merge_rules(contributions)
    policy.write_guard_types = frozenset(code for item in contributions for code in item.write_guard_types)
    policy.sync_attention_todos = tuple(contribution.sync_attention_todos for contribution in contributions
                                       if contribution.sync_attention_todos is not None)
    policy.module_vocabulary = vocabulary
    return policy


_ATTENTION_REGISTRY: Any = None
_ATTENTION_POLICY: AttentionPolicy | None = None
_ATTENTION_POLICY_REGISTRY: Any = None


def check_attention_registry_install(registry: Any) -> None:
    """Check the Host's fixed input without resolving customer providers."""

    if _ATTENTION_REGISTRY is not None and _ATTENTION_REGISTRY is not registry:
        raise RuntimeError("attention_registry_already_installed:restart instead of switching Hosts")


def install_attention_registry(registry: Any) -> None:
    """Publish the selected Host input; policies are assembled only when consumed."""

    global _ATTENTION_REGISTRY
    check_attention_registry_install(registry)
    _ATTENTION_REGISTRY = registry


def attention_runtime_registry() -> Any:
    """Read the Registry installed by the process Host, with no default fallback."""

    if _ATTENTION_REGISTRY is None:
        raise RuntimeError("attention_registry_not_installed:the process entrypoint must install the Agent Host")
    return _ATTENTION_REGISTRY


def attention_policy() -> AttentionPolicy:
    global _ATTENTION_POLICY, _ATTENTION_POLICY_REGISTRY
    registry = attention_runtime_registry()
    if _ATTENTION_POLICY is None or _ATTENTION_POLICY_REGISTRY is not registry:
        policy = assemble_attention_policy(registry)
        _ATTENTION_POLICY = policy
        _ATTENTION_POLICY_REGISTRY = registry
    return _ATTENTION_POLICY


async def sync_attention_todos(db: Any, *, module: str | None = None, record_type: str | None = None) -> None:
    """Refresh the registered ToDo projection after its source changes commit."""
    for sync in attention_policy().sync_attention_todos:
        await sync(db, module=module, record_type=record_type)


_ATTENTION_RULES: dict[str, AttentionRule] | None = None
_ATTENTION_RULES_REGISTRY: Any = None


def attention_rules() -> dict[str, AttentionRule]:
    """The installed rule catalog alone; usable where the on-duty slots are absent."""

    global _ATTENTION_RULES, _ATTENTION_RULES_REGISTRY
    registry = attention_runtime_registry()
    if _ATTENTION_RULES is None or _ATTENTION_RULES_REGISTRY is not registry:
        _ATTENTION_RULES = assemble_attention_rules(registry)
        _ATTENTION_RULES_REGISTRY = registry
    return _ATTENTION_RULES


_ATTENTION_MODULES: dict[str, AttentionModule] | None = None
_ATTENTION_MODULES_REGISTRY: Any = None


def attention_modules() -> dict[str, AttentionModule]:
    """The installed module registrations alone; usable where the on-duty slots are absent."""

    global _ATTENTION_MODULES, _ATTENTION_MODULES_REGISTRY
    registry = attention_runtime_registry()
    if _ATTENTION_MODULES is None or _ATTENTION_MODULES_REGISTRY is not registry:
        _ATTENTION_MODULES = assemble_attention_modules(registry)
        _ATTENTION_MODULES_REGISTRY = registry
    return _ATTENTION_MODULES


def require_mail_channel() -> Any:
    factory = attention_policy().mail_channel
    if factory is None:
        raise ValueError("本企业没有邮件功能")
    return factory()
