"""Hermes native registration; retain all built-in Feishu platform metadata."""

from __future__ import annotations

import inspect
from functools import partial
from importlib import import_module
from pathlib import Path
from types import ModuleType
from typing import Any, cast

NATIVE_HOOKS = {
    "on_session_start": "observe_start",
    "pre_api_request": "observe_start",
    "on_stream_delta": "observe_reasoning",
    "pre_tool_call": "observe_tool_start",
    "post_tool_call": "observe_tool_end",
    "post_api_request": "observe_usage",
    "post_llm_call": "observe_final",
    "on_session_end": "observe_end",
    "on_human_input_request": "observe_human_request",
    "on_human_input_resolved": "observe_human_resolved",
    "agent_loop_stopped": "observe_stop",
}
BUNDLED_FEISHU = "plugins.platforms.feishu.adapter"


def legacy_files(root: Path) -> list[Path]:
    paths = [*(root / "gateway").glob("run*.py"), *(root / "cron").glob("scheduler*.py")]
    paths.append(root / "plugins/platforms/feishu/adapter.py")
    return [path for path in paths if path.is_file() and "# HERMES_LARK_" in path.read_text()]


def feishu_module() -> ModuleType:
    try:
        return import_module(BUNDLED_FEISHU)
    except ModuleNotFoundError as error:
        if error.name not in {BUNDLED_FEISHU, "plugins.platforms.feishu"}:
            raise

    # Use the adapter already registered for this profile. Hermes assigns
    # separate module names when multiple profiles load the official plugin.
    from gateway.platform_registry import platform_registry  # type: ignore[import-not-found]

    entry = platform_registry.get("feishu")
    if entry is not None and entry.plugin_name == "feishu":
        module = inspect.getmodule(entry.adapter_factory)
        if module is not None:
            return module
    if entry is not None and entry.plugin_name == "hermes-lark-streaming":
        return cast(ModuleType, entry.adapter_factory._feishu)
    raise RuntimeError("Install and enable the official 'feishu' plugin for this Hermes profile.")


def check_host(*, discover: bool = False) -> ModuleType:
    from hermes_cli import plugins  # type: ignore[import-not-found]

    missing = set(NATIVE_HOOKS) - plugins.VALID_HOOKS
    if missing or not hasattr(plugins.PluginContext, "register_platform"):
        raise RuntimeError(f"Hermes native interfaces unavailable: {sorted(missing)}")
    # Registration can run on a deadline worker while the main thread imports
    # gateway.run. Importing it here would wait on the caller's import lock.
    root = Path(inspect.getfile(plugins)).resolve().parent.parent
    if discover:
        plugins.get_plugin_manager().discover_and_load()
    builtin = feishu_module()

    from .native_contract import adapter_contract_errors

    errors = adapter_contract_errors(builtin.FeishuAdapter, builtin)
    if errors:
        raise RuntimeError("Hermes adapter interfaces unavailable: " + "; ".join(errors))
    residue = legacy_files(root)
    if residue:
        raise RuntimeError("Legacy injection remains; use the saved old plugin to remove it first: "
                           + ", ".join(str(p) for p in residue))
    return builtin


def register(ctx: Any) -> None:
    builtin = check_host()
    from . import native_hooks
    from .native_adapter import make_streaming_adapter, standalone_send

    def register_platform(**kwargs: Any) -> Any:
        kwargs.update(
            adapter_factory=make_streaming_adapter(builtin),
            standalone_sender_fn=partial(standalone_send, builtin),
        )
        return ctx.register_platform(**kwargs)

    if builtin.__name__ == BUNDLED_FEISHU:
        class Registration:
            def __getattr__(self, name: str) -> Any:
                return getattr(ctx, name)

            def register_platform(self, **kwargs: Any) -> Any:
                return register_platform(**kwargs)

        builtin.register(Registration())
    else:
        # The official plugin already registered its tools. Reuse its platform
        # metadata without invoking that registration a second time.
        official = import_module(".register", builtin.__package__)
        register_platform(**official.platform_kwargs())
    for name, callback in NATIVE_HOOKS.items():
        ctx.register_hook(name, getattr(native_hooks, callback))
