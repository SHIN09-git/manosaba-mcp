"""Local model catalog. Refreshing a subscription never starts a generation."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import tempfile
from pathlib import Path

from . import subscriptions as sub
from .config import Settings
from .provider import CHAT, GOOGLE, Service, registry, valid_model
from .store import Problem

SOURCES = {"agy": "Antigravity", "codex": "Codex"}
BUILTINS = {
    "agy": {"neon": list(sub.NEON_MODELS), "helium": list(sub.HELIUM_MODELS)},
    "codex": {"astra": ["medium"]},
}
LABELS = {"neon": "Gemini Neon", "helium": "Gemini Helium", "astra": "GPT-6.3 Astra"}


def cli_id(source, slug):
    if not isinstance(slug, str) or not re.fullmatch(sub.CLI_PATTERN, slug):
        return None
    if source == "codex":
        return "astra" if slug == sub.MODEL["astra"] else "codex:" + slug
    # Only individual models with a known subscription quota group can be metered.
    if not slug.startswith(("gemini-", "claude-")) or "orchestrator" in slug:
        return None
    return {"gemini-4-neon": "neon", "gemini-helium": "helium"}.get(slug, "agy:" + slug)


def parse_agy(text: str) -> dict:
    choices = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        model = line.split()[0]
        slug, _, tier = model.rpartition("-")
        key = cli_id("agy", slug)
        if key and tier in sub.NEON_EFFORTS:
            choices.setdefault(key, set()).add(tier)
    return {key: [k for k in sub.NEON_EFFORTS if k in tiers] for key, tiers in choices.items()}


def parse_codex(rows) -> dict:
    choices = {}
    for row in rows:
        if not isinstance(row, dict) or row.get("hidden"):
            continue
        key = cli_id("codex", row.get("model") or row.get("id"))
        if not key:
            continue
        levels = {
            x.get("reasoningEffort")
            for x in row.get("supportedReasoningEfforts") or []
            if isinstance(x, dict)
        }
        tiers = [k for k in sub.EFFORTS if k in levels]
        if tiers:
            choices[key] = tiers
    return choices


async def list_cli(source):
    engine = "astra" if source == "codex" else "neon"
    binary = sub.executable(engine)
    async with asyncio.timeout(28):
        with tempfile.TemporaryDirectory(
            prefix="tongxi-models-", ignore_cleanup_errors=True
        ) as tmp:
            if source == "codex":
                result = parse_codex(await sub._codex_rpc(binary, tmp, models=True))
            else:
                result = parse_agy(await sub._run([binary, "models"], tmp))
    if not result:
        raise Problem("没有读到支持的订阅模型。", 503)
    return result


def _clean_cli(source, models):
    if not isinstance(models, dict):
        return {}
    clean = {}
    for key, tiers in models.items():
        if key not in BUILTINS[source]:
            kind, _, slug = key.partition(":")
            if kind != source or cli_id(kind, slug) != key:
                continue
        allowed = sub.NEON_EFFORTS if source == "agy" else sub.EFFORTS
        if isinstance(tiers, list) and (filtered := [t for t in allowed if t in tiers]):
            clean[key] = filtered
    return clean


def _fingerprint(service):
    # Never put endpoint URLs or credentials in a model cache or browser response.
    data = (service.id, service.protocol, service.base, service.path, service.models_path)
    return hashlib.sha256(json.dumps(data).encode()).hexdigest()


def _cli_option(key, tiers):
    default = sub.default_effort(key)
    label = LABELS.get(key, sub.short_name(key))
    if key.startswith("agy:gemini-"):
        label = "Gemini " + label
    return {
        "id": key,
        "label": label,
        "tiers": tiers,
        "default": default if default in tiers else tiers[0],
    }


class ModelCatalog:
    def __init__(self, settings: Settings, *, demo=False):
        self.settings = settings
        self.path = settings.home / "model-catalog.json"
        self.demo = demo
        self.cli = {}
        self.remote = {}
        self.pending = {}
        if demo:
            return
        try:
            raw = json.loads(self.path.read_text("utf-8"))
            for source in SOURCES:
                models = _clean_cli(source, raw.get(source))
                if models:
                    self.cli[source] = models
            for key, values in raw.get("remote", {}).items():
                if re.fullmatch("[a-f0-9]{64}", key) and isinstance(values, list):
                    self.remote[key] = [v for v in values[:1500] if valid_model(v)]
        except (OSError, ValueError, TypeError, AttributeError):
            pass

    def _save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=self.path.parent, prefix=".models-", mode="w", encoding="utf-8", delete=False
        ) as f:
            temp = Path(f.name)
            json.dump({**self.cli, "remote": self.remote}, f)
        try:
            os.replace(temp, self.path)
        finally:
            with contextlib.suppress(OSError):
                temp.unlink(missing_ok=True)

    def _services(self, notices):
        if self.demo:
            return {}
        try:
            items = registry(self.settings)
        except Problem as exc:
            notices.append(str(exc))
            return {}
        result = {}
        for sid, item in items.items():
            if not isinstance(item, dict) or item.get("protocol") not in (CHAT, GOOGLE):
                continue
            try:
                result[sid] = Service.parse(sid, item)
            except Problem:
                notices.append("有一项文本 API 配置无效，已忽略。")
        return result

    def _api_models(self, service):
        extra = self.remote.get(_fingerprint(service), [])
        return dict.fromkeys([*service.models, *extra])

    def snapshot(self, notices=()):
        notices = list(notices)
        sources = []
        for key, label in SOURCES.items():
            choices = self.cli.get(key, BUILTINS[key])
            sources.append(
                {
                    "id": key,
                    "label": label,
                    "kind": "subscription",
                    "models": [_cli_option(engine, tiers) for engine, tiers in choices.items()],
                }
            )
        for sid, service in self._services(notices).items():
            sources.append(
                {
                    "id": "api:" + sid,
                    "label": service.label,
                    "kind": "api",
                    "can_list": bool(service.models_path),
                    "protocol": service.protocol,
                    "models": [
                        {"id": f"api:{sid}:{m}", "label": m, "tiers": []}
                        for m in self._api_models(service)
                    ],
                }
            )
        return {
            "sources": sources,
            "notices": notices,
            "cached": list(self.cli),
            "tiers": sub.EFFORTS,
        }

    async def refresh(self, service_id: str | None = None, *, transport=None):
        if self.demo:
            raise Problem("练习模式不访问订阅和外部接口。", 403)
        # Concurrent player tabs can share a refresh without blocking ongoing turns.
        task = self.pending.get(service_id)
        if task is None or task.done():
            task = asyncio.create_task(self._refresh(service_id, transport))
            self.pending[service_id] = task

            def finish(t):
                if self.pending.get(service_id) is t:
                    self.pending.pop(service_id, None)
                if not t.cancelled():
                    t.exception()

            task.add_done_callback(finish)
        return await asyncio.shield(task)

    async def close(self):
        tasks = list(self.pending.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _refresh(self, sid, transport):
        notices = []
        if sid is not None:
            service = self._services([]).get(sid)
            if not service:
                raise Problem("本机清单中没有这个文本服务。", 422)
            try:
                async with asyncio.timeout(20):
                    extra = await service.list_models(transport=transport)
            except TimeoutError:
                raise Problem("获取模型列表超时，保留现有列表。", 504) from None
            self.remote[_fingerprint(service)] = extra
        else:
            results = await asyncio.gather(*(list_cli(s) for s in SOURCES), return_exceptions=True)
            for source, models in zip(SOURCES, results, strict=True):
                if isinstance(models, BaseException) or not models:
                    notices.append(
                        SOURCES[source] + " 刷新失败，沿用已有选项。请检查客户端及登录。"
                    )
                else:
                    self.cli[source] = models
        try:
            self._save()
        except OSError:
            notices.append("目录保存失败，本次刷新仅在当前服务生效。")
        return self.snapshot(notices)

    def validate(self, data):
        """Resolve and freeze the exact model destinations before replacing an active session."""
        targets = {}
        prefs = data.prefs
        for engine in (prefs.primary, prefs.advisor):
            if not engine:
                continue
            if sub.is_api(engine):
                if self.demo or not data.confirm_api:
                    raise Problem("请单独确认 API 用量和可能产生的费用。", 422)
                _, sid, model = engine.split(":", 2)
                service = self._services([]).get(sid)
                if not service or model not in self._api_models(service):
                    raise Problem("API 服务或模型已变化，请刷新模型列表后重新选择。", 422)
                service.require_key()
                targets[engine] = service
            else:
                source = "agy" if sub.is_agy(engine) else "codex"
                options = self.cli.get(source, BUILTINS[source])
                if prefs.effort_for(engine) not in options.get(engine, ()):
                    raise Problem("订阅模型或档位不可用，请刷新模型列表后重新选择。", 422)
        return targets
