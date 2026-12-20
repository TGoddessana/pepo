"""The well-known MCP servers "Add an MCP server" lists, as in orca.

The list is orca's (stablyai/orca @ 19f0a42, MIT; see THIRD_PARTY_NOTICES.md):
tmp/orca/src/shared/mcp-servers/mcp-server-catalog.ts:19-52 (GitHub, Linear and the order) and
tmp/orca/src/shared/bots/bot-mcp-apps.ts:107-311 (the vendors' own servers, each with the line
orca shows for it). Names, addresses and sign-in kinds are copied as they are; nothing is added.

- sign_in "browser": the server answers 401 and wants an OAuth sign-in. pepo signs in itself
  (pepo.mcp.oauth) and the server is delivered through `pepo mcp connect`.
- sign_in "none": no sign-in, or a token the person pastes (`headers`: Add opens the form with
  that header to fill in, as orca opens "Custom server" prefilled).
- variable: a blank in the address, filled when the server is added (a Datadog site, a
  self-managed GitLab host).
"""

from __future__ import annotations

from dataclasses import dataclass, field

CATEGORIES = ("coding", "chat", "monitoring", "docs", "more")


@dataclass(frozen=True)
class Variable:
    key: str
    label: str
    default: str
    choices: tuple[tuple[str, str, str], ...] = ()  # (name, place, value)
    placeholder: str = ""
    hint: str = ""


@dataclass(frozen=True)
class Entry:
    id: str
    name: str
    line: str
    url: str
    sign_in: str  # browser | none
    category: str
    variable: Variable | None = None
    headers: tuple[tuple[str, str], ...] = field(default_factory=tuple)

    def url_for(self, value: str | None = None) -> str:
        """botMcpAppUrl: the address with its blank filled by `value`, or by the default."""
        if self.variable is None:
            return self.url
        return self.url.replace("{" + self.variable.key + "}", value or self.variable.default)


def _app(id: str, name: str, line: str, url: str, sign_in: str, category: str, **kw) -> Entry:
    # the bots' finer categories (mail, sales, design) read as More (mcp-server-catalog.ts:36-38)
    return Entry(id, name, line, url, sign_in, category if category in CATEGORIES else "more", **kw)


_DATADOG = Variable(
    "site",
    "Datadog site",
    "datadoghq.com",
    choices=(
        ("US1", "US East", "datadoghq.com"),
        ("US3", "US West", "us3.datadoghq.com"),
        ("US5", "US Central", "us5.datadoghq.com"),
        ("EU", "Europe", "datadoghq.eu"),
        ("AP1", "Japan", "ap1.datadoghq.com"),
        ("AP2", "Australia", "ap2.datadoghq.com"),
        ("UK1", "United Kingdom", "uk1.datadoghq.com"),
    ),
)
_GITLAB = Variable(
    "host",
    "GitLab address (optional)",
    "gitlab.com",
    placeholder="gitlab.example.com",
    hint="For self-managed or Dedicated. Leave empty for GitLab.com.",
)
_INTERCOM = Variable(
    "site",
    "Intercom region",
    "intercom.com",
    choices=(("US", "United States", "intercom.com"), ("EU", "Europe", "eu.intercom.com")),
)

# orca's order: GitHub first, Linear before Atlassian, the rest as bot-mcp-apps.ts lists them
CATALOG: tuple[Entry, ...] = (
    Entry(
        "github",
        "GitHub",
        "Issues, pull requests and code search",
        "https://api.githubcopilot.com/mcp/",
        "none",
        "coding",
        headers=(("Authorization", "Bearer "),),
    ),
    _app("vercel", "Vercel", "Check deployments and read their logs", "https://mcp.vercel.com", "browser", "coding"),
    _app("sentry", "Sentry", "Look into errors and the events behind them", "https://mcp.sentry.dev/mcp", "browser", "monitoring"),
    _app("datadog", "Datadog", "Search logs, metrics and monitors", "https://mcp.{site}/v1/mcp", "browser", "monitoring", variable=_DATADOG),
    _app("posthog", "PostHog", "Query product analytics and feature flags", "https://mcp.posthog.com/mcp", "browser", "monitoring"),
    _app("cloudflare", "Cloudflare", "Manage Workers, DNS and the rest of an account", "https://mcp.cloudflare.com/mcp", "browser", "coding"),
    _app("supabase", "Supabase", "Query databases and manage projects", "https://mcp.supabase.com/mcp", "browser", "coding"),
    _app("neon", "Neon", "Run SQL and manage Postgres branches", "https://mcp.neon.tech/mcp", "browser", "coding"),
    _app("netlify", "Netlify", "Deploy sites and check their builds", "https://mcp.netlify.com/mcp", "browser", "coding"),
    _app("gitlab", "GitLab", "Read and update issues and merge requests", "https://{host}/api/v4/mcp", "browser", "coding", variable=_GITLAB),
    _app("context7", "Context7", "Current docs and examples for code libraries", "https://mcp.context7.com/mcp", "none", "coding"),
    Entry("linear", "Linear", "Read and update issues and projects", "https://mcp.linear.app/mcp", "browser", "docs"),
    _app("atlassian", "Atlassian", "Jira issues and Confluence pages", "https://mcp.atlassian.com/v2/mcp", "browser", "docs"),
    _app("notion", "Notion", "Search, read and edit pages", "https://mcp.notion.com/mcp", "browser", "docs"),
    _app("stripe", "Stripe", "Look up payments, customers and subscriptions", "https://mcp.stripe.com", "browser", "sales"),
    _app("clickup", "ClickUp", "Manage tasks, lists and docs", "https://mcp.clickup.com/mcp", "browser", "docs"),
    _app("airtable", "Airtable", "Query and edit bases, tables and records", "https://mcp.airtable.com/mcp", "browser", "docs"),
    _app("todoist", "Todoist", "Add, sort and complete tasks", "https://ai.todoist.net/mcp", "browser", "docs"),
    _app("zapier", "Zapier", "Run actions in the apps you set up in Zapier", "https://mcp.zapier.com/api/v1/connect", "browser", "docs"),
    _app("granola", "Granola", "Search meeting notes and transcripts", "https://mcp.granola.ai/mcp", "browser", "mail"),
    _app("intercom", "Intercom", "Search conversations, contacts and articles", "https://mcp.{site}/mcp", "browser", "sales", variable=_INTERCOM),
)  # fmt: skip
BY_ID = {entry.id: entry for entry in CATALOG}
