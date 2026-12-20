"""Fake external services for P3 tests (contracts v2.3). Each runs on 127.0.0.1 with a random
port and is reached through the env vars of contracts.connectors (API_BASE_ENV, PEPO_GH_BIN).
Every fake has async start()/stop(), a way to push an inbound message, and a record of what the
bot posted, so lane tests and the merged e2e tests share them."""
