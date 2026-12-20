"""settings.get / settings.update: settings.json for the settings page (docs/08 section 9; the
orchestration switches of docs/07 section 5 are part of it)."""

from __future__ import annotations

from typing import Any

from pepo.contracts import rpc
from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.contracts.runtime import CallContext, rpc_method
from pepo.settings import read_settings, update_settings


@rpc_method("settings.get")
async def settings_get(cc: CallContext, p: rpc.Empty) -> Any:
    return read_settings(cc.daemon.paths)


@rpc_method("settings.update")
async def settings_update(cc: CallContext, p: rpc.SettingsUpdateParams) -> Any:
    if not cc.is_person:
        # an agent could otherwise give itself coordinator_approvals or full access
        raise RpcError(ErrorCode.REFUSED, "only a person in pepo's app can change settings")
    # A top-level None means "not given"; a nested object (notifications, onboarding) is replaced
    # whole, so its own None (notifications.sound = no sound) must stay in what is written.
    changes = {
        k: v for k, v in p.model_dump(exclude={"reset"}, mode="json").items() if v is not None
    }
    reset = [k for k in (p.reset or []) if k in rpc.Settings.model_fields and k != "from_env"]
    try:
        update_settings(cc.daemon.paths, changes, reset=reset)
    except (OSError, ValueError) as e:
        raise RpcError(ErrorCode.BAD_STATE, f"settings.json was not changed: {e}") from None
    settings = read_settings(cc.daemon.paths)
    changed = sorted({*changes, *reset})
    cc.daemon.publish(
        "settings.changed", rpc.SettingsChangedEvent(settings=settings, changed=changed)
    )
    return settings
