"""启动装配：按 ``backend/profiles/<id>.profile.json`` 列的模块，直接读各模块清单。

清单就是唯一登记处，这里不再生成总登记、不做摘要锁：发布版本由三个发布包的指纹核对。
"""

from __future__ import annotations

import importlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping


MANIFEST_DIRECTORY = "backend/architecture/formal_manifests"
_PROFILE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_WORKER_ROLE = "worker-role|backend/worker_main.py|"


class RuntimeRegistryError(RuntimeError):
    """Fail-closed startup error with a stable machine code."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def registered_business_facts(payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Registered business facts (``agent_context.business_facts[]``) of the enabled modules.

    ``module`` is the fact's business module (first of ``requires_modules``),
    ``declared_by`` the manifest that registers its reader. A fact whose
    ``requires_modules`` are not all enabled is not offered; one fact id or
    reader tool has one owner.
    """
    enabled = {str(module["module_id"]) for module in payload.get("modules", [])}
    facts: list[dict[str, Any]] = []
    owners: dict[str, str] = {}
    for module in payload.get("modules", []):
        module_id = str(module["module_id"])
        for fact in (module.get("agent_context") or {}).get("business_facts") or []:
            for key in (f"fact:{fact['fact_id']}", f"tool:{fact['tool']}"):
                if key in owners:
                    raise RuntimeRegistryError(
                        "business_fact_conflict", f"{key} is declared by both {owners[key]!r} and {module_id!r}"
                    )
                owners[key] = module_id
            if set(fact.get("requires_modules") or []) <= enabled:
                facts.append({**deepcopy(dict(fact)), "module": fact["requires_modules"][0], "declared_by": module_id})
    return facts


def _load_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeRegistryError("runtime_registry_file_invalid", f"cannot read {path}: {exc}") from exc


def _worker_jobs(modules: list[dict[str, Any]], profile_id: str) -> list[dict[str, str]]:
    """A worker role is a manifest ``surfaces.jobs`` entry bound to ``backend/worker_main.py``."""
    return [
        {"surface": "worker", "job_id": job["job_id"], "factory": job["entrypoint"], "module_id": module["module_id"]}
        for module in modules
        for job in (module.get("surfaces") or {}).get("jobs") or []
        if str(job.get("runtime_ref") or "") in {
            f"{_WORKER_ROLE}{job['job_id']}",
            f"{_WORKER_ROLE}{job['job_id']}|profile_scope={profile_id}",
        }
    ]


@dataclass(frozen=True)
class RuntimeRegistry:
    repo_root: Path
    payload: Mapping[str, Any]

    @classmethod
    def load(cls, profile_id: str | None, *, repo_root: Path | None = None) -> "RuntimeRegistry":
        if not isinstance(profile_id, str) or not _PROFILE_ID.fullmatch(profile_id):
            raise RuntimeRegistryError("runtime_profile_invalid", f"unsupported runtime Profile {profile_id!r}")
        root = (repo_root or Path(__file__).resolve().parents[2]).resolve()
        profile = _load_json(root / f"backend/profiles/{profile_id}.profile.json")
        modules = [
            _load_json(root / MANIFEST_DIRECTORY / f"{module_id}.runtime-module-manifest.v1.json")
            for module_id in profile["modules"]
        ]
        enabled = set(profile["modules"])
        missing = sorted({
            f"{module['module_id']} -> {dependency}"
            for module in modules
            for dependency in module.get("dependencies") or []
            if dependency not in enabled
        })
        if missing or len(enabled) != len(modules):
            raise RuntimeRegistryError("runtime_registry_conflict", f"missing dependencies or duplicate modules: {missing}")
        api_jobs = [{"surface": "api", **job} for job in profile["api_jobs"]]
        return cls(root, {
            "profile_id": profile_id,
            "modules": modules,
            "router_bindings": profile["router_bindings"],
            "startup_hooks": profile["startup_hooks"],
            "jobs": [*api_jobs, *_worker_jobs(modules, profile_id)],
        })

    def _surfaces(self, name: str) -> list[tuple[str, Mapping[str, Any]]]:
        return [
            (str(module["module_id"]), item)
            for module in self.payload["modules"]
            for item in (module.get("surfaces") or {}).get(name) or []
        ]

    def router_bindings(self) -> list[dict[str, Any]]:
        return deepcopy(self.payload["router_bindings"])

    def job_bindings(self, surface: str) -> list[dict[str, Any]]:
        return [deepcopy(item) for item in self.payload["jobs"] if item["surface"] == surface]

    def startup_hook_bindings(self) -> list[dict[str, Any]]:
        return deepcopy(self.payload["startup_hooks"])

    def routes(self) -> list[dict[str, Any]]:
        """Every declared route; ``effect`` is only written where the method does not tell read from write."""
        return [{**route, "module_id": module_id} for module_id, route in self._surfaces("routes")]

    def resolve_symbol(self, reference: str) -> Any:
        module_name, separator, symbol_name = str(reference).partition(":")
        if not separator or not module_name or not symbol_name:
            raise RuntimeRegistryError("runtime_symbol_invalid", f"invalid symbol reference {reference!r}")
        try:
            return getattr(importlib.import_module(module_name), symbol_name)
        except (ImportError, AttributeError) as exc:
            raise RuntimeRegistryError("runtime_symbol_unresolved", f"cannot resolve {reference!r}: {exc}") from exc

    def resolve_capability(self, capability: str, symbol: str) -> Any:
        """Resolve an explicitly exported provider from this enabled Profile only."""
        providers = [
            module for module in self.payload["modules"]
            if capability in (module.get("capabilities") or {}).get("provides", [])
        ]
        if len(providers) != 1:
            raise RuntimeRegistryError("capability_unavailable", f"unavailable capability: {capability}")
        module_name = str(providers[0]["package"]["public_api"]).partition(":")[0]
        module = importlib.import_module(module_name)
        if symbol not in getattr(module, "__all__", ()):
            raise RuntimeRegistryError("capability_unavailable", f"provider does not export {symbol}")
        if capability.endswith(".read") and symbol not in getattr(module, "__read_api__", ()):
            raise RuntimeRegistryError("capability_unavailable", f"{capability} does not export read symbol {symbol}")
        return self.resolve_symbol(f"{module_name}:{symbol}")

    def mcp_tool_declarations(self) -> dict[str, dict[str, Any]]:
        """Each enabled module's own ``surfaces.mcp_tools[]`` entry: write flag, duty desk."""
        return {str(tool["tool_id"]): deepcopy(dict(tool)) for _module, tool in self._surfaces("mcp_tools")}

    def module_mcp_tool_ids(self, module_id: str) -> tuple[str, ...]:
        """One module's declared MCP tool ids, as served by this Profile."""
        return tuple(str(tool["tool_id"]) for owner, tool in self._surfaces("mcp_tools") if owner == module_id)

    def duty_desk_sources(self) -> list[dict[str, Any]]:
        """Where each enabled module's duty-desk events come from (``surfaces.duty_desk_sources``)."""
        return [
            {"module_id": module_id, **deepcopy(dict(source))}
            for module_id, source in self._surfaces("duty_desk_sources")
        ]

    def duty_desk_event_kinds(self) -> dict[str, dict[str, Any]]:
        """event_kind -> its declared duty-desk attributes; one module per kind."""
        kinds: dict[str, dict[str, Any]] = {}
        for source in self.duty_desk_sources():
            for kind in source.get("event_kinds") or []:
                name = str(kind["event_kind"])
                if name in kinds:
                    raise RuntimeRegistryError(
                        "duty_desk_event_kind_conflict",
                        f"{name!r} is declared by both {kinds[name]['module_id']!r} and {source['module_id']!r}",
                    )
                kinds[name] = {**kind, "module_id": source["module_id"], "attention": bool(source.get("attention"))}
        return kinds

    def duty_desk_tools(self) -> dict[str, dict[str, Any]]:
        """Tools the enabled modules declare for the unattended duty desk (``surfaces.mcp_tools[].duty_desk``)."""
        return {
            tool_id: dict(tool["duty_desk"])
            for tool_id, tool in self.mcp_tool_declarations().items()
            if "duty_desk" in tool
        }

    def duty_desk_answer_routes(self) -> dict[str, dict[str, str]]:
        """event_kind -> the one tool that executes its recorded owner answers, plus its case-opening fact."""
        routes: dict[str, dict[str, str]] = {}
        for tool_id, declaration in self.duty_desk_tools().items():
            for answer in declaration.get("answers") or []:
                kind = str(answer["event_kind"])
                if kind in routes:
                    raise RuntimeRegistryError(
                        "duty_desk_answer_route_conflict",
                        f"{kind!r} is executed by both {routes[kind]['tool_id']!r} and {tool_id!r}",
                    )
                routes[kind] = {"tool_id": tool_id, "case_fact": str(answer.get("case_fact") or "")}
        return routes

    def business_facts(self) -> list[dict[str, Any]]:
        return registered_business_facts(self.payload)
