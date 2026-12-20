"""Per-run status plugins for the OpenCode and Pi families (contracts v2.14, docs/10-p5.html
section 4). These agents have no hook commands; they load plugins, and orca reports their status
from a plugin of its own that runs inside the agent. pepo ships the same plugins
(pepo/agents/plugin_assets, ported by tools/orca-plugin-port) and hands them to the agent for one
start, writing nothing into the agent's own folders:

- OpenCode, OpenCode 2 and MiMo Code read one extra config folder named by a variable
  (OPENCODE_CONFIG_DIR, MIMOCODE_CONFIG_DIR). pepo points it at a folder under $PEPO_HOME that
  holds the plugin. When the person already uses that variable, pepo's folder mirrors theirs with
  links, so their settings and plugins still load, and their folder is not written to. This is
  orca's overlay (tmp/orca/src/main/opencode/status-hooks/hook-service.ts:113-158 buildPtyEnv and
  :236-292 mirrorUserConfig; main/mimo/hook-service.ts:38-121).
- Pi and OMP take `--extension <file>`. orca starts OMP that way
  (main/pty/shell-startup/omp-shell-wrapper.ts:64-69); for Pi it writes the file into
  ~/.pi/agent/extensions instead, which pepo does not do unasked.

Difference from orca: without the variable set, orca writes the OpenCode plugin into the person's
own ~/.config/opencode/plugins at every start (hook-service.ts:125-133). pepo's rule is that a
hook rides on the start when the agent has a way to take it (pepo.agents.hook_specs), so it uses
the overlay for every start.

A failure here never refuses a start: the agent then runs without the plugin and its row shows no
state.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import os
import shutil
from pathlib import Path

from pepo.contracts.paths import PepoPaths

from .hook_install_r2 import asset_text
from .hook_specs import HookSpec

log = logging.getLogger("pepo.agents")

MANIFEST = ".pepo-overlay-manifest.json"  # opencode-overlay-manifest.ts
PLUGIN_ONLY = "config"  # mimo/hook-service.ts:26 PLUGIN_ONLY_CONFIG_DIR
OVERLAYS = "config-overlays"  # mimo/hook-service.ts:27
TUI_AGENTS = ("opencode", "opencode2")  # hook-service.ts:63-68,318-324 installsTuiPlugin


def plugins_root(paths: PepoPaths, agent: str) -> Path:
    return paths.home / "agent-plugins" / agent


def _safe_name(source: str) -> str:
    """overlay-dir-names.ts:6-12 (sourceOverlayDirName)."""
    return hashlib.sha256(f"source:{source}".encode()).hexdigest()[:32]


def _real_dir(path: Path) -> bool:
    """A folder pepo owns must stay a real folder: a link in its place would send pepo's writes
    and its cleanup somewhere else (hook-service.ts:140-146)."""
    path.mkdir(parents=True, exist_ok=True)
    return path.is_dir() and not path.is_symlink()


def _write(path: Path, text: str) -> None:
    """Replace the file itself, never follow a link into the person's folder
    (opencode-plugin-atomic-write.ts:97-100 writeOverlayOpenCodePluginAtomically). Unchanged
    bytes are left alone: OpenCode 2 reloads a plugin whose mtime moved."""
    if not path.is_symlink():
        with contextlib.suppress(OSError):
            if path.read_text() == text:
                return
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def _remove(path: Path) -> None:
    if path.is_symlink() or path.is_file():
        path.unlink(missing_ok=True)
    elif path.is_dir():
        shutil.rmtree(path, ignore_errors=True)


def tui_dir_name(plugin_file: str) -> str:
    """opencode-tui-plugin-install.ts:16-18."""
    return plugin_file.removesuffix(".js") + "-tui"


def tui_source(source: str, directory: str) -> tuple[str, bool]:
    """(the TUI copy of the plugin, whether it must be registered in tui.json).
    opencode-tui-plugin-install.ts:45-58: OpenCode 1.x's TUI loader rejects a default export that
    also has server(), so its copy exports the TUI parts only and is registered by hand; OpenCode
    2 loads a plugins subfolder's tui.js by itself."""
    derived = (
        'const PEPO_STATUS_AGENT = "opencode";' in source
        and "async function setupLegacyOpenCodeTui(" in source
    )
    if not derived:
        return source, False
    plugin_id = json.dumps(directory.removesuffix("-tui"))
    head = source.replace("\nexport default ", "\nconst pepoServerPlugin = ", 1)
    return (
        f"{head}\nconst {{ server: _pepoServerOnly, ...pepoTuiPlugin }} = pepoServerPlugin;\n"
        f"export default {{ id: {plugin_id}, setup: setupOpenCode2Status, ...pepoTuiPlugin,"
        f" tui: setupLegacyOpenCodeTui }};\n",
        True,
    )


def _register_tui(overlay: Path, entry: Path, source_dir: Path | None) -> None:
    """opencode-tui-config-registration.ts:19-79: OpenCode 1.x loads a TUI plugin only when
    tui.json names it. In the overlay the file is pepo's copy of the person's, with their relative
    plugin paths made absolute. A tui.json with comments or anything pepo cannot read is left out:
    the server plugin still reports."""
    plugin = entry.as_uri()
    name = next((n for n in ("tui.jsonc", "tui.json") if (overlay / n).exists()), "tui.json")
    path = overlay / name
    try:
        raw = path.read_text(encoding="utf-8-sig") if path.exists() else "{}"
        config = json.loads(raw)
    except (OSError, ValueError):
        return
    if not isinstance(config, dict):
        return
    listed = config.get("plugin", [])
    if not isinstance(listed, list):
        return
    base = source_dir or overlay

    def rebase(item: object) -> object:
        if isinstance(item, str) and item.startswith(("./", "../")):
            return (base / item).resolve().as_uri()
        return item

    rebased = [rebase(item) for item in listed]
    if plugin not in rebased:
        rebased.append(plugin)
    _write(path, json.dumps({**config, "plugin": rebased}, indent=2) + "\n")


def _mirror(source: Path, overlay: Path, own_names: set[str]) -> None:
    """hook-service.ts:236-292 (mirrorUserConfig): link each entry of the person's folder into
    pepo's, except `plugins`, which stays a real folder so pepo's plugin can sit next to theirs.
    What the last start mirrored and is gone from their folder is removed; files the agent wrote
    into the overlay itself are kept."""
    manifest_path = overlay / MANIFEST
    try:
        previous = json.loads(manifest_path.read_text())
    except (OSError, ValueError):
        previous = {}
    for name in previous.get("top", []):
        if name not in own_names and name != "plugins":
            _remove(overlay / name)
    for name in previous.get("plugins", []):
        if name not in own_names:
            _remove(overlay / "plugins" / name)
    top: list[str] = []
    plugins: list[str] = []
    for entry in sorted(source.iterdir(), key=lambda p: p.name):
        if entry.name == MANIFEST:
            continue
        if entry.name == "plugins" and entry.is_dir():
            if not _real_dir(overlay / "plugins"):
                raise OSError("the overlay's plugins folder is not a real folder")
            for plugin in sorted(entry.resolve().iterdir(), key=lambda p: p.name):
                if plugin.name in own_names:
                    continue  # never mirror pepo's own names over pepo's files
                target = overlay / "plugins" / plugin.name
                _remove(target)
                os.symlink(plugin, target)
                plugins.append(plugin.name)
            continue
        target = overlay / entry.name
        _remove(target)
        os.symlink(entry, target)
        top.append(entry.name)
    manifest_path.write_text(json.dumps({"top": top, "plugins": plugins, "source": str(source)}))


def opencode_overlay(spec: HookSpec, paths: PepoPaths, existing: str | None) -> dict[str, str]:
    """The variable that makes one start of an OpenCode-family agent load pepo's plugin."""
    assert spec.plugin and spec.config_dir_env
    plugin_file = spec.plugin.rsplit("/", 1)[-1]
    source = asset_text(spec.plugin)
    root = plugins_root(paths, spec.agent)
    existing = (existing or "").strip() or None
    overlay = root / OVERLAYS / _safe_name(existing) if existing else root / PLUGIN_ONLY
    if existing and Path(existing).resolve().is_relative_to(root.resolve()):
        # a start from inside a pepo terminal: the variable already names pepo's own folder
        overlay, existing = Path(existing), None
    if not _real_dir(root) or not _real_dir(overlay):
        raise OSError("pepo's plugin folder is not a real folder")
    own = {plugin_file, MANIFEST}
    tui = spec.agent in TUI_AGENTS
    if tui:
        own.add(tui_dir_name(plugin_file))
    source_dir = Path(existing) if existing else None
    if source_dir is not None and source_dir.is_dir():
        _mirror(source_dir, overlay, own)
    plugins = overlay / "plugins"
    if not _real_dir(plugins):
        raise OSError("the overlay's plugins folder is not a real folder")
    if tui:
        # the TUI copy first: the server file's load-time check decides whether to stand down
        directory = tui_dir_name(plugin_file)
        text, register = tui_source(source, directory)
        if not _real_dir(plugins / directory):
            raise OSError("the overlay's TUI plugin folder is not a real folder")
        _write(plugins / directory / "tui.js", text)
        if register:
            _register_tui(overlay, plugins / directory / "tui.js", source_dir)
    _write(plugins / plugin_file, source)
    return {spec.config_dir_env: str(overlay)}


def pi_extension(spec: HookSpec, paths: PepoPaths) -> list[str]:
    """`--extension <pepo's file>` for one start of Pi or OMP."""
    assert spec.plugin
    root = plugins_root(paths, spec.agent)
    if not _real_dir(root):
        raise OSError("pepo's plugin folder is not a real folder")
    path = root / spec.plugin.rsplit("/", 1)[-1]
    _write(path, asset_text(spec.plugin))
    return ["--extension", str(path)]


def prepare(
    spec: HookSpec, paths: PepoPaths, env: dict[str, str]
) -> tuple[dict[str, str], list[str]]:
    """(variables to add, words to add after the command) for one terminal start. ({}, []) for an
    agent with no per-run plugin, and when the plugin cannot be put in place."""
    if spec.mode != "per-run" or not spec.plugin:
        return {}, []
    try:
        if spec.style == "opencode-overlay":
            key = spec.config_dir_env or ""
            return opencode_overlay(spec, paths, env.get(key) or os.environ.get(key)), []
        if spec.style == "pi-extension":
            return {}, pi_extension(spec, paths)
    except Exception:
        log.exception("could not hand %s its status plugin: starting it without", spec.agent)
    return {}, []


def has_plugin(args: list[str]) -> bool:
    """The person's own Arguments already name pepo's extension (a copied command line)."""
    return any("agent-plugins" in a and a.endswith("pepo-agent-status.ts") for a in args)
