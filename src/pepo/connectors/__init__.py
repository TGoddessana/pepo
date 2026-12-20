"""Connectors (P3 lane K): the hub (service "connectors"), the outbox, the token store, and one
package per kind (pepo.connectors.<kind>, exposing `make(ctx) -> Connector`).

The shapes and rules are in pepo.contracts.connectors. Modules:
  tokens.py   TokenStore backends (macOS keychain through `security -i`, or a 0600 file)
  store.py    rows: connectors, external_threads, connector_cursors
  outbox.py   posts waiting to go out, one JSON file each, kept across restarts
  prompt.py   the turn prompt for a message from outside (who asked, where, fenced text)
  hub.py      ConnectorHub: starts connectors, the seam (deliver), turn ends, reply routing
  rpc.py      connectors.* handlers and setup()
  slack/      Slack over Socket Mode
"""
