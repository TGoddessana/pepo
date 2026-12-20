"""Variables an agent start must not inherit (contracts v2.14, docs/10-p5.html section 6).

Every start builds a `dict[str, str]` of variables to set, and the child gets the daemon's own
environment under it. That cannot say "this variable must be absent": an API key in the shell that
started pepo, a `TERM_PROGRAM` that changes how Claude draws its team. So a launch environment may
carry one reserved entry, ENV_REMOVE, whose value lists variable names (joined with ":"). The
places that spawn honour it and never pass the entry itself on:

- terminals: pepo.pty.service.child_env
- Codex and ACP chats: pepo.chat.provider.full_env
- Claude chats: pepo.chat.adapter (the Agent SDK merges over the daemon's environment and cannot
  drop a key, so a removed variable is blanked there)

orca has the same list on its launch plans (`envToDelete`,
tmp/orca/src/main/runtime/terminal/launch/claude-agent-teams-shim-env.ts:24-28 and the
`scrubEnvironment` of its ACP launch specs).

    env = with_removed(env, ["ANTHROPIC_API_KEY"])      # ask for a variable to be left out
    final = apply_removed({**os.environ, **env})         # at the spawn
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

ENV_REMOVE = "PEPO_ENV_REMOVE"
_SEP = ":"


def removed_names(env: Mapping[str, str] | None) -> tuple[str, ...]:
    """The variable names `env` asks to be left out, in order, each once."""
    raw = (env or {}).get(ENV_REMOVE) or ""
    seen: dict[str, None] = {}
    for name in raw.split(_SEP):
        name = name.strip()
        if name and name != ENV_REMOVE:
            seen.setdefault(name)
    return tuple(seen)


def with_removed(env: Mapping[str, str] | None, names: Iterable[str]) -> dict[str, str]:
    """`env` asking for `names` to be left out as well. A name that `env` sets itself is no longer
    set: asking for a variable to be gone and giving it a value cannot both hold, and gone wins."""
    out = dict(env or {})
    names = [n for n in names if n and n != ENV_REMOVE]
    if not names:
        return out
    merged = dict.fromkeys([*removed_names(out), *names])
    for name in names:
        out.pop(name, None)
    out[ENV_REMOVE] = _SEP.join(merged)
    return out


def merge_env(base: Mapping[str, str] | None, more: Mapping[str, str] | None) -> dict[str, str]:
    """`more` over `base`, the later one winning: a variable `more` sets is set even when `base`
    asked for it to be gone, and a variable `more` asks to be gone is gone even when `base` sets
    it. The two remove lists become one."""
    out = dict(base or {})
    more = dict(more or {})
    gone_more = removed_names(more)
    kept = [n for n in removed_names(out) if n not in more]
    out.pop(ENV_REMOVE, None)
    for key, value in more.items():
        if key != ENV_REMOVE:
            out[key] = value
    return with_removed(out, [*kept, *gone_more])


def apply_removed(env: Mapping[str, str]) -> dict[str, str]:
    """The environment a child is spawned with: the named variables and the entry itself gone."""
    gone = set(removed_names(env))
    return {k: v for k, v in env.items() if k not in gone and k != ENV_REMOVE}


def blank_removed(env: Mapping[str, str]) -> dict[str, str]:
    """For a spawner that can only add to the inherited environment: each named variable set to
    the empty string, the entry itself gone."""
    out = {k: v for k, v in env.items() if k != ENV_REMOVE}
    for name in removed_names(env):
        out[name] = ""
    return out
