# Third-party notices

pepo is inspired by stablyai/orca (https://github.com/stablyai/orca). Some files port orca's
tables, schemas or text closely; they cite the orca path and line they came from. Those parts are
covered by orca's license below.

The lists below name the files where the ported part is largest. They are not complete: many
more source files follow an orca rule and say so in a comment with the orca path and line
(`grep -rn "tmp/orca/" src/` finds them). orca's license below covers every such part, including
but not limited to the files listed.

## Dependencies

pepo's dependencies are not bundled or modified. They are installed from PyPI under their own
licenses (MIT, BSD, Apache-2.0 or PSF), with one exception to know about:
[pyte](https://github.com/selectel/pyte) 0.8.2, the terminal emulator behind terminal tabs, is
licensed under the GNU Lesser General Public License v3 (LGPL-3.0). pepo imports pyte and
subclasses its screen classes; it contains no copy of pyte's source, and you can replace the
installed pyte with another build of it.

## Files with parts ported from orca

Files with ported parts (contracts v1):

- src/pepo/contracts/status.py (state names, ranks, transitions, hook mapping, item groups)
- src/pepo/contracts/sql/001_init.sql (bot item, orchestration table design)
- src/pepo/contracts/models.py (record shapes)
- src/pepo/tui/i18n/en.json (item status and group words)

Files with ported parts (P1):

- src/pepo/git/naming.py (worktree-name-sanitization.ts, worktree-branch-name.ts,
  worktree-create-candidates.ts, worktree-logic.ts ensurePathWithinWorkspace)
- src/pepo/git/repo.py (git-default-base-ref.ts)
- src/pepo/git/worktree.py (worktree-add.ts --no-track and push.autoSetupRemote rules)
- src/pepo/workspace/hooks.py (hooks.ts, setup-hook-env-vars.ts, orca-yaml.ts,
  orca-yaml-file-limit.ts)
- src/pepo/workspace/service.py (worktree-display-name.ts)
- src/pepo/agents/blocked.py (runtime/agent-state-rules/blocked-text-layer.ts)
- src/pepo/agents/catalog.py (agent-launch/catalog/tui-agent-config.ts, startup/tui-agent-startup.ts)

Files with ported parts (P2):

- src/pepo/chat/adapter.py (claude/structured: turns/claude-result-outcome.ts,
  permissions/claude-prompt-registry.ts, permissions/claude-permission-presentation.ts,
  journal/claude-structured-prompt-replies.ts)
- src/pepo/bots/controller.py (bot-controller.ts, bot-new-record.ts, bot-home-workspace.ts)
- src/pepo/bots/home.py (bot-home.ts, bot-folder-name.ts, bot-soul.ts, bot-memory-lines.ts)
- src/pepo/bots/policy.py (bot-record-schemas.ts, bot-types.ts, bot-free-name.ts,
  connector-contract bot-askers.ts, bot-request-policy.ts)
- src/pepo/bots/preamble.py (bot-preamble.ts, quoted-text-fence.ts, bot-memory-lines.ts,
  bot-quiet-result.ts, mailbox/agent-status-rule.ts)
- src/pepo/bots/core_service.py (bot-chat-session.ts queueing, bot-request-policy.ts)
- src/pepo/bots/items.py (bot-items.ts, bot-item-groups.ts, bot-item-snooze.ts,
  bot-items-input.ts, bot-items-edits.ts, bot-items-writes.ts, bot-items-owner.ts,
  bot-items-tables.ts, bot-item-close-guard.ts)
- src/pepo/bots/items_ask.py (bot-item-ask.ts, bot-item-answer-lines.ts)
- src/pepo/bots/items_mail.py (bot-items-mail-text.ts, quoted-text-fence.ts, bot-quiet-result.ts,
  rpc/methods/bots-items-mail.ts)
- src/pepo/bots/items_errors.py (bot-items.ts error codes)
- src/pepo/bots/groups.py (bot-group-delivery.ts, bot-group-turn-reservation.ts,
  bot-group-mention-handoffs.ts, bot-group-stop.ts)
- src/pepo/bots/groups_context.py (bot-group.ts, bot-group-turn-body.ts,
  bot-group-mention-handoffs.ts, structured-agent-session-turn-reply.ts)
- src/pepo/contracts/items.py (bot-items.ts, bot-item-groups.ts)
- src/pepo/contracts/mentions.py (bot-group-mentions.ts, bot-group-mention-handoffs.ts)
- src/pepo/orchestration/service.py (mailbox/formatting/message-formatting.ts,
  mailbox/agent-status-rule.ts, db/tasks/task-start-claim.ts,
  db/dispatch-context/dispatch-completion.ts, db/messages/dispatch-outbound-coordinator-report.ts,
  bots/bot-mail-chat.ts)
- src/pepo/orchestration/text.py (workers/launch/worker-dispatch-preamble.ts,
  mailbox/formatting/message-formatting.ts, workers/turn-stops/worker-turn-stop-wording.ts)
- src/pepo/orchestration/naming.py (marine-creature-names-primary.ts,
  marine-creature-names-secondary.ts, worktree-name-suggestion.ts, retired-name-registry.ts)
- src/pepo/skills/library.py (cli/specs/skills.ts, skill-guide-get.ts,
  skill-install-providers.ts)
- src/pepo/skills/data/pepo-orchestration/SKILL.md, GUIDE.md, references/coordinator-loop.md
  (skills/orchestration/SKILL.md, skill-guides/orchestration.md,
  skill-guides/orchestration/references/coordinator-loop.md)
- src/pepo/skills/data/pepo-cli/SKILL.md, GUIDE.md (skills/orca-cli/SKILL.md,
  skill-guides/orca-cli.md)
- src/pepo/cli/bot_core.py, src/pepo/cli/bot_item.py, src/pepo/cli/orchestration/ (a package),
  src/pepo/cli/skills.py (command and flag specs: cli/specs/bot.ts, bot-items.ts,
  orchestration.ts, skills.ts; cli/bots/bot-items-format.ts, bot-item-ask-flags.ts)

Files with ported parts (lane H):

- src/pepo/agents/claude_trust.py (claude/configuration/claude-folder-trust-file.ts,
  claude-global-config-creation.ts, claude-global-config-lock.ts; filesystem/file-lock.ts,
  link-without-replacing.ts; agent-launch/trust/execution-host-workspace-trust.ts,
  agent-trust-write-deadline.ts; agent-launch/permissions/workspace-pretrust-scope.ts)

Files with ported parts (pty host):

- src/pepo/pty/hostwire.py, src/pepo/pty/host.py (native/orca-terminal-host: README.md
  pty-bridge-v1 frame layout and kinds; src/server.rs reconnect buffer that keeps the newest
  bytes, unacknowledged exits, controller claim; src/main.rs idle timeout)

Files with ported parts (packaging and first run):

- src/pepo/daemon/shell_path.py (startup/shell-environment/hydrate-shell-path.ts and
  shell-path-probe.ts: the `-ilc` probe between two markers, escape stripping, the probe's own
  session, the timeout; ipc/command-path/agent-detection-shell-path.ts)

Files with ported parts (contracts v2.3, P3):

- src/pepo/contracts/automations.py (automation-definition.ts, automation-bot-target.ts,
  automation-once.ts, automation-event-triggers.ts, history/automation-run.ts, precheck limits)
- src/pepo/contracts/connectors.py (external conversation seam rules, bot-owner-writes.ts asker
  line, bot-look-around.ts suggestion limits, canAskBot)
- src/pepo/contracts/models.py (LookAround presets and defaults, bot-look-around.ts)
- src/pepo/chat/tool_policy.py (bot-look-around-prompt.ts read-only rule)

Files with ported parts (P3 lane K):

- src/pepo/connectors/hub.py (external-conversations/external-conversation-bots.ts botChatFor and
  refusal rules; connector-cloud/connector-turn-events.ts turn ends kept until accepted;
  bots/bot-request-asker.ts woken-at place)
- src/pepo/connectors/prompt.py (shared/quoted-text-fence.ts fenceQuotedText, untrustedContent,
  inlineUntrusted)
- src/pepo/connectors/outbox.py (connector-cloud/connector-turn-outbox-file.ts owner-only file
  that keeps turn ends across a restart)
Files with ported parts (P3 lane J):

- src/pepo/automations/schedule.py (scheduling/automation-cron-field-parsing.ts,
  automation-cron-occurrence.ts, automation-schedule-parsing.ts, automation-schedule-occurrences.ts,
  automation-schedule-calendar.ts DST rules)
- src/pepo/automations/once.py (shared/automation-once.ts, nearly as-is)
- src/pepo/automations/prompt.py (main/automations/automation-event-prompt.ts,
  shared/quoted-text-fence.ts)
- src/pepo/automations/service.py (main/automations/automation-due-runs.ts,
  automation-trigger-runs.ts, bot-automation-launch.ts, bots/bot-run-results.ts copy,
  shared/bot-quiet-result.ts)
- src/pepo/automations/params.py, src/pepo/cli/automations.py (cli/specs/automations.ts flags
  and rules)
Files with ported parts (P3 lane L):

- src/pepo/connectors/telegram/api_types.py (telegram/telegram-api-types.ts error kinds and token
  redaction; telegram-bridge-delivery.ts permanent send failures)
- src/pepo/connectors/telegram/bot_api.py (telegram/telegram-bot-api.ts,
  telegram-http-transport.ts)
- src/pepo/connectors/telegram/format.py (telegram/telegram-format.ts)
- src/pepo/connectors/telegram/addressing.py (telegram/telegram-addressing.ts)
- src/pepo/connectors/telegram/recent_context.py (telegram/telegram-recent-context.ts)
- src/pepo/connectors/telegram/state.py (telegram/telegram-state-store.ts,
  telegram-state-codec.ts)
- src/pepo/connectors/telegram/router.py (telegram/telegram-router.ts)
- src/pepo/connectors/telegram/connector.py (telegram/telegram-poller.ts,
  telegram-bridge-delivery.ts, telegram-bridge-slots.ts seen reaction)
- tests/fakes/telegram.py (telegram/__tests__/fake-telegram-server.ts)
- tests/connectors_telegram/ (test cases from telegram-format.test.ts, telegram-router.test.ts,
  telegram-addressing.test.ts, telegram-poller.test.ts, telegram-bot-api.test.ts)
Files with ported parts (P3 lane M):

- src/pepo/connectors/github/asked_by.py (bots/bot-owner-writes.ts askedByLine, clippedAskedBy,
  withAskedBy)
- src/pepo/connectors/github/gh.py (github/api/gh-error-classification.ts and
  github/pull-requests/refresh/pr-refresh-error-classification.ts error and rate-limit rules)
- src/pepo/connectors/github/connector.py (automation-event-triggers.ts: the owner's own GitHub
  events do not start the bot)
Files with ported parts (P3 lane N):

- src/pepo/bots/templates/catalog.json (bot-template-catalog/coding.ts, releases.ts, support.ts,
  planning.ts, ops-personal.ts: the 24 templates' texts, schedules and events, nearly as-is)
- src/pepo/bots/templates/__init__.py (bot-templates.ts, bot-proposal.ts templateProposal,
  proposalIdentity, proposalSoul, bot-template-text.ts freeBotName)
- src/pepo/bots/access.py (bot-access-request.ts grantAccessRequest, accessRequestPerson,
  bot-access-request-watch.ts announcing each request once)
- src/pepo/bots/suggestions.py (bot-look-around-state.ts suggest, resolve, endRun, expired,
  lookHistory, SUGGEST_REFUSALS; bot-look-around.ts suggestionKey, linkCarriesCredential)
- src/pepo/bots/look_around.py (bot-look-around.ts presets, labels, patchLookAround,
  lookAroundIntervalMs; bot-look-around-schedule.ts lookAroundDueAt; bot-look-around-prompt.ts)
- src/pepo/bots/tidy_up.py (bot-memory-ops.ts, bot-memory-ops-reply.ts,
  bot-memory-tidy-up-ops-prompt.ts, bot-memory-tidy-up.ts tidyUpSlot and budgets,
  bot-memory-tidy-up-draft.ts tidyUpFileLines and tidyUpFileText, bot-memory-lines.ts,
  bot-memory-fences.ts, bot-memory-line-kinds.ts, bot-memory-ops-pilot.ts ownerTypedSegments)

Files with ported parts (Bots UI, contracts v2.6):

- src/pepo/chat/tool_policy.py (shared/agent-session/requests/tool-call-side-effects.ts gitReads,
  GIT_REFUSED and the rg and date rules of READ_PROGRAMS, nearly as-is)
- src/pepo/tui/i18n/en.d/bots_ui.json, new_bot.json, bots_home.json (renderer i18n en.json words:
  New bot, Bot templates, Blank bot, Comes with, Needs you, In progress, Your AI teammate)

Files with ported parts (P4, orca 19f0a42):

- src/pepo/workspace/board.py and src/pepo/contracts/rpc.py (workspace statuses and cleanup defaults)
- src/pepo/workspace/source.py and src/pepo/workspace/service.py (change ordering and branch prefix)
- src/pepo/workspace/review.py (check state groups and ordering)
- src/pepo/workspace/local.py (listener attribution and file actions)
- src/pepo/tui/i18n/en.d/{workspace,local,source,review}.json (action and status labels)

Files with ported parts (P4 gaps, contracts v2.11, orca 19f0a42):

- src/pepo/workspace/generators.py (the generator table, near-verbatim per agent:
  shared/source-control/ai/generation/commit-message-agent-spec.ts,
  commit-message-agent-specs-primary.ts, commit-message-agent-specs-secondary.ts; argument
  planning from commit-message-plan.ts and commit-message-prompt.ts planCustomCommand; model
  listing parsers from commit-message-model-parsers.ts, claude-model-list-probe.ts,
  omp-model-list-probe.ts, model-id-label.ts; output cleaning from
  commit-message-agent-output.ts, opencode-generation-output.ts, kimi-generation-output.ts,
  antigravity-generation-stream.ts; codex-model-list-discovery.ts)
- src/pepo/workspace/autorename.py (agent-hooks/first-work/first-work-branch-rename.ts,
  shared/source-control/ai/naming/branch-name-from-work.ts)
- src/pepo/workspace/sync.py (git/remotes/remote.ts, remote-rebase.ts,
  shared/git/remotes/git-remote-error.ts, mutations/git-conflict-operation.ts,
  shared/worktree/base-refs/local-base-branch-fast-forward.ts)
- src/pepo/workspace/encoding.py (git/source-control/diffs/git-diff-text-encoding.ts)
- src/pepo/workspace/review_extra.py (github/client/update/pr-file-viewed.ts,
  pr-comment-reaction.ts, resolve-review-thread.ts, lookup/pull-request-push-target.ts,
  lookup/rest-stack-metadata-validation.ts, merge/merge-pr.ts,
  pull-requests/stacks/github-pr-stack-async-merge.ts,
  shared/source-control/ai/generation/pull-request-generation.ts linked-issue rule)
- src/pepo/workspace/cleanup.py and src/pepo/workspace/board.py
  (shared/workspace-cleanup/workspace-cleanup-policy.ts, workspace-cleanup.ts,
  workspace-cleanup-run.ts)
- src/pepo/workspace/columns.py and src/pepo/workspace/linear_sync.py
  (shared/workspace/status/workspace-statuses.ts, workspace-status-defaults.ts,
  sidebar/workspace-board/projection/workspace-board-task-status-sync.ts)
- src/pepo/workspace/local_extra.py (ports/local-workspace-port-attribution.ts,
  workspace-port-path-index.ts)
- src/pepo/workspace/masking.py (shared/git/remotes/git-remote-error.ts credential patterns)
- src/pepo/tui/i18n/en.d/p4_*.json (sync, cleanup, board and pull request page labels)

Files with ported parts (P5 agent runtime, contracts v2.12, orca 19f0a42):

- src/pepo/agents/catalog.py (agent-launch/catalog/tui-agent-config.ts, tui-agent-display-names.ts,
  permissions/tui-agent-permissions.ts, tui-agent-permission-choice.ts, agent-permission-args.ts,
  copilot-launch-option-names.ts, startup/tui-agent-startup.ts, agent-resume-argv.ts,
  hermes-startup-query.ts, agent-status/process/minimax-code-non-interactive-command.ts)
- src/pepo/agents/acp_specs.py (main/acp/launch/acp-launch-registry.ts, acp-minimum-versions.ts and
  each main/<agent>/<agent>-acp-launch-spec.ts: command, arguments, environment, permission modes,
  minimum versions; agent-session-setup-commands.ts login commands)
- src/pepo/agents/hook_specs.py (agent-hook-listener/configuration/agent-hook-types.ts and each
  agent's hook events and config path: main/<agent>/hook-service.ts, hook-settings.ts;
  agent-hooks/installation/commands/posix-hook-command.ts guard)
- src/pepo/agents/hook_events.py (agent-hook-listener/providers/<agent>/<agent>-events.ts and
  compatible-lifecycle-events.ts: per-agent event rules)
- src/pepo/agents/hook_install.py (agent-hooks/installation/configuration/hooks-json-write.ts,
  hook-config-schema.ts, kimi/kimi-hook-config-toml.ts, muse/hook-settings.ts)
- src/pepo/agents/verdict.py (providers/claude/transcripts/claude-completed-turn.ts,
  claude-synthetic-message.ts, providers/codex/codex-turn-transcript.ts)
- src/pepo/agents/startup_prompt.py (startup/agent-prompt-injection.ts paste and submit timing)
- src/pepo/chat/codex_client.py, codex_items.py (permissions/codex-permission-policy.ts,
  codex/app-server/codex-app-server-handshake.ts, codex/structured/launch/
  codex-structured-launch-args.ts, threads/codex-structured-thread-open.ts,
  prompts/codex-structured-prompt-replies.ts)
- src/pepo/chat/acp_client.py (acp/protocol/acp-session-runtime.ts initialize and capabilities)

Files with ported parts (P5 data, contracts v2.13):

- src/pepo/usage/pricing.py (claude-usage/claude-model-pricing.ts,
  codex-usage/codex-model-pricing.ts, codex-usage/codex-usage-cost-estimate.ts: the price tables
  and the model name rules, close to verbatim)
- src/pepo/usage/records.py (claude-usage/transcript-record-parser.ts,
  claude-usage/claude-usage-dedupe-key.ts, codex-usage/codex-usage-record-parser.ts,
  codex-usage/codex-usage-token-delta.ts, opencode-usage/opencode-usage-row-parsing.ts,
  shared/agent-usage/rate-limits/claude-statusline-rate-limits.ts)
- src/pepo/usage/service.py (stats/collector.ts counters)
- src/pepo/usage/statusline.py (claude/hooks/statusline-script.ts, statusline-install.ts)
- src/pepo/accounts/profile.py (claude-accounts/profiles/setup/claude-profile-provisioning.ts
  runtime state list, claude-profile-state.ts shared keys and merge, claude-profile-settings.ts,
  claude-profile-history.ts, claude-profile-sharing.ts, runtime-auth/keychain.ts service name,
  sign-in/claude-account-folder.ts, codex/configuration/homes/codex-home-paths.ts,
  codex-accounts/credentials/codex-auth-identity.ts claim names)
- src/pepo/accounts/service.py (claude-accounts/selection/claude-account-selection.ts,
  sign-in/claude-account-registration.ts, lib/provider-accounts/account-switch-copy.ts wording)
- src/pepo/accounts/jsonfile.py (claude/configuration/claude-global-config-lock.ts)
- src/pepo/sessions/transcripts.py (ai-vault/scanners/claude/session-scanner-primary-parsers.ts
  title rules, ai-vault/parsing/session-scanner-text-normalization.ts hidden blocks)
- src/pepo/sessions/index.py (shared/ai-vault/search/ai-vault-search-query-operators.ts)
- src/pepo/mcp/dialects.py (mcp-servers/agent-configs/agent-mcp-config-locations.ts,
  shared/mcp/agent-mcp-config-entry.ts dialects and key lists)
- src/pepo/mcp/files.py (mcp-servers/agent-files/mcp-agent-file-text.ts,
  mcp-agent-file-ledger.ts, agent-configs/toml-mcp-server-removal.ts)
- src/pepo/tui/i18n/en.d/p5_data.json (settings pane wording: stats, accounts, mcp-servers,
  session-history)

Files with ported parts (round 2 agents and P4 leftovers, contracts v2.14, orca 19f0a42):

- src/pepo/agents/plugin_assets/ (orca's in-agent status plugins, nearly verbatim; the names are
  PEPO's and the events go to pepo's socket instead of orca's HTTP port):
  amp/pepo-agent-status.ts (main/amp/agent-status-plugin-source.ts),
  hermes/plugin.yaml and hermes/init.py.txt (main/hermes/hermes-managed-plugin-source.ts),
  opencode/pepo-opencode-status.js, opencode2/pepo-opencode2-status.js,
  mimo-code/pepo-mimocode-status.js (main/opencode/status-hooks/ and main/mimo/ plugin sources),
  pi/, omp/ and prime-agent/pepo-agent-status.ts
  (main/pi/managed-extensions/agent-status/agent-status-extension-source.ts)
- tools/orca-plugin-port/ (the tool that renders those sources out of an orca checkout)
- src/pepo/agents/hook_events_r2.py (shared/agent-hook-listener/providers/<agent>/ normalizers
  of amp, jcode, kiro, hermes, dsh, antigravity, opencode, pi and omp)
- src/pepo/agents/hook_install_r2.py (main/antigravity/hook-service.ts, hooks-json-bundle.ts,
  hook-command.ts, tui-state-settings.ts; main/amp/hook-service.ts; main/hermes/hook-service.ts,
  hermes-config-yaml.ts; main/dsh/hook-service.ts, dsh-home-patch.ts, hook-settings.ts;
  main/jcode/hook-service.ts, hook-config.ts; main/kiro/hook-service.ts, hook-settings.ts,
  standalone-hook-settings.ts; main/pi/managed-extensions/titlebar-extension-service.ts)
- src/pepo/agents/plugin_inject.py (main/opencode/status-hooks/hook-service.ts buildPtyEnv,
  main/mimo/hook-service.ts, main/pty/shell-startup/omp-shell-wrapper.ts)
- src/pepo/agents/teams.py, src/pepo/cli/teams_tmux.py
  (main/runtime/terminal/agent-teams/claude-agent-teams-service.ts,
  claude-agent-teams-tmux-dispatcher.ts, launch/claude-agent-teams-shim-env.ts,
  shared/agent-launch/startup/claude-agent-teams-tmux-compat.ts)
- src/pepo/agents/catalog.py resume and fork arguments
  (shared/agent-launch/startup/agent-resume-argv.ts)
- src/pepo/orchestration/backends/hooked.py (main/runtime/terminal/wait/terminal-delivery-hold.ts,
  terminal-delivery-refusal.ts, terminal/stop/terminal-turn-stop-request.ts,
  orchestration/mailbox/terminal-pointer/mailbox-pointer-submit.ts)
- src/pepo/orchestration/backends/agy_prompt.py, agy_holds.py
  (main/runtime/terminal/wait/antigravity-permission-prompt.ts, nearly as-is,
  antigravity-permission-prompt-context.ts, antigravity-mail-screen-guard.ts,
  main/runtime/orchestration/workers/approvals/antigravity-terminal-approval-holds.ts)
- src/pepo/agents/acp_instructions.py (main/acp/launch/acp-instructions.ts,
  acp-folder-context-file.ts, main/cursor/cursor-opening-rule.ts)
- src/pepo/agents/acp_preflight.py (main/acp/launch/acp-minimum-versions.ts, acp-cli-version.ts)
- src/pepo/agents/acp_models.py (main/acp/discovery/acp-model-catalog-probe.ts,
  acp-listing-session-models.ts, acp-listing-signed-out.ts)
- src/pepo/chat/acp_dialects.py (main/acp/acp-dialects/: grok-subagents.ts,
  grok-background-tasks.ts, droid-subagents.ts, opencode-child-sessions.ts,
  opencode-background-shells.ts, antigravity-quota-notice.ts, devin-rate-limit.ts,
  provider-reset-wait.ts, opencode-dialect.ts, gemini-dialect.ts, grok-dialect.ts)
- src/pepo/chat/acp_pool.py (main/acp/shared-server/acp-shared-server-key.ts,
  acp-shared-server-session-router.ts, acp-shared-server-lease.ts)
- src/pepo/chat/acp_client.py tool-free run (main/acp/acp-tool-free-run.ts)
- src/pepo/chat/codex_client.py read-only thread config
  (main/codex/structured/prompts/codex-structured-read-only.ts, nearly as-is)
- src/pepo/workspace/antigravity_stream.py
  (shared/text-generation/output/antigravity-generation-stream.ts, nearly as-is)
- src/pepo/workspace/mentions.py (renderer/src/components/pull-request-page/mentions/query.ts,
  options.ts, textarea.tsx, components/github/github-mention-option-filter.ts)
- src/pepo/workspace/columns.py status icons (shared/workspace/status/workspace-statuses.ts,
  workspace-status-defaults.ts) and src/pepo/tui/i18n/en.d/r2_agents_p4.json (the icon names of
  renderer/.../workspace-status-icon-options.ts)

Files with ported parts (P5 data round 2, contracts v2.15, orca 19f0a42):

- src/pepo/mcp/catalog.py (shared/mcp-servers/mcp-server-catalog.ts, shared/bots/bot-mcp-apps.ts:
  the list of well-known MCP servers, their names, addresses and one-line descriptions, copied
  as they are)
- src/pepo/sessions/sources.py (main/ai-vault/discovery/session-scanner-agent-sources.ts, the
  per-agent folders and walk rules; shared/ai-vault/contracts/ai-vault-types.ts agent labels;
  shared/ai-vault/resume/ai-vault-resume-command.ts)
- src/pepo/sessions/more_transcripts.py, src/pepo/sessions/sqlite_transcripts.py
  (main/ai-vault/scanners/*: the record formats of each agent's session files and stores)
- src/pepo/sessions/delete.py (main/ai-vault/deletion/session-delete-target.ts, session-delete.ts,
  session-delete-command.ts, shared/ai-vault/contracts/ai-vault-session-deletion.ts)
- src/pepo/sessions/subagents.py (main/ai-vault/scanners/claude/session-scanner-claude-subagents.ts)
- src/pepo/usage/polling.py, src/pepo/usage/credentials.py (main/rate-limits/providers/claude,
  codex and grok: request shapes, response mapping, credential file fields;
  main/rate-limits/service/service-types.ts polling intervals)
- src/pepo/accounts/providers.py, src/pepo/accounts/auto_switch.py (main/managed-data-accounts,
  main/claude-accounts/runtime-auth/environment.ts, main/providers/accounts/
  automatic-account-switch.ts, next-account-resolution.ts)
- src/pepo/mcp/bridge.py, src/pepo/mcp/local_scope.py (main/mcp-servers/agent-files/
  mcp-connect-bridge.ts, mcp-no-tools-server.ts, shared/mcp-servers/mcp-servers.ts)
- src/pepo/tui/i18n/en.d/r2_data.json (settings wording: usage polling, automatic account
  switching, sign-in rows, MCP catalog lines)

Files with ported parts (round 2 integration, contracts v2.15, orca 19f0a42):

- src/pepo/agents/hook_install_r2.py, the array editing for jcode (main/jcode/
  hook-command-array.ts, nearly as-is: scan, append and remove of one array element)
- src/pepo/agents/dsh_packages.py (main/dsh/dsh-hook-packages.ts: the profile check, its limits
  and its messages)
- src/pepo/usage/copilot.py (main/rate-limits/providers/copilot/copilot-fetcher.ts,
  copilot-cli-config.ts, copilot-usage-mapping.ts; shared/agent-usage/rate-limits/
  copilot-usage-buckets.ts)
- src/pepo/usage/polling.py, Claude's spend cap and extra usage (main/rate-limits/providers/
  claude/claude-usage-credits.ts)
- src/pepo/sessions/sources.py and more_transcripts.py, Cursor ACP chats (main/ai-vault/scanners/
  cursor/session-scanner-cursor-acp-sessions.ts, session-scanner-cursor-acp-meta.ts)
- src/pepo/orchestration/backends/agy_holds.py and approvals.py, the answer that is tried again
  (main/runtime/orchestration/workers/approvals/antigravity-terminal-approval-holds.ts
  reopenOrClose)
- src/pepo/orchestration/backends/hooked.py, reopening a worker in its conversation
  (main/runtime/rpc/methods/orchestration/worker/follow-up/worker-resume-session-capture.ts)

Files with ported parts (round 2 final check, contracts v2.15, orca 19f0a42):

- src/pepo/usage/polling.py, which providers may be asked (main/providers/accounts/
  provider-usage-policy.ts: the agent's own switch decides)
- src/pepo/accounts/jsonfile.py, the one earlier version kept beside an edited config file
  (main/filesystem/rolling-file-backup.ts, main/agent-hooks/installation/configuration/
  hooks-json-write.ts, main/mcp-servers/agent-configs/agent-config-file-write.ts: the rule,
  written again for Python)
- src/pepo/agents/hook_install_r2.py, editing Hermes' own `plugins:` section where it is
  (main/hermes/hermes-config-source-edits.ts, hermes-config-yaml.ts: the rule; the edit itself
  is pepo's, on PyYAML's node positions)

## stablyai/orca (commit 19f0a42)

```
MIT License

Copyright (c) 2026 Lovecast Inc.

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

## Textualize/textual (version 8.2.8)

`src/pepo/tui/driver.py` (`PepoDriver.run_input_thread`) is a near-verbatim copy of
`textual/drivers/linux_driver.py` `LinuxDriver.run_input_thread`, changed to use pepo's parser and
a shorter wait after ESC.

```
MIT License

Copyright (c) 2021 Will McGugan

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
