"""Automations (P3 lane J): scheduled and event-started runs for a bot or a project.

schedule.py  RFC 5545 rrule (python-dateutil), 5-field cron (orca's dialect), presets, zones
triggers.py  event rules (`on`): parse `--on` specs, match a ConnectorEvent
once.py      waits: start retry backoff, claimed / finished (tmp/orca/src/shared/automation-once.ts)
prompt.py    the text a run sends (event header, fenced quote, deadline line)
store.py     automations / automation_runs rows, guarded status moves, publishes
params.py    create / edit params -> an Automation (parsing happens in the daemon)
service.py   the scheduler, dispatch, bot and project runs, results, restart recovery
rpc.py       service "automations" and the automations.* handlers
"""
