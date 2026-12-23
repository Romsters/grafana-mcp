# grafana-mcp

An MCP server that lets Claude (or any MCP client) query Grafana **with your own Grafana login**. You don't need a service account token or an API key.

On first use it opens a separate browser window. You log in as usual (SSO or password), and the server takes the Grafana session from that window and closes it. After that it renews the session by itself: it rotates the cookie while Claude is running, and catches up on the next use after a restart or break. If the session has fully expired, the login window simply opens again. You never copy a cookie.

- Python 3.9+, standard library only. Nothing to install.
- Read-only: no tool writes to Grafana.
- Needs a Chromium-based browser (Chrome, Brave, Edge or Chromium) for the login.

## Tools

| Tool | What it does |
|---|---|
| `list_datasources` | Lists datasources (uid, type, name), with an optional regex filter. |
| `prometheus_query` | Runs an instant PromQL/MetricsQL query (Prometheus, VictoriaMetrics, Mimir). |
| `prometheus_query_range` | Runs a range query. Labels shared by all series are printed once. With `changes_only`, a point is printed only when its value changes. |
| `logs_search` | Searches logs in a Quickwit or Elasticsearch datasource with a Lucene-style query. Lines come oldest first. |
| `grafana_api_get` | Runs a read-only `GET` on any `/api/...` path (dashboards, alert rules, search and so on). |
| `grafana_login` | Forces a new login. You rarely need it: the other tools log in when needed. |

Times accept unix seconds, RFC 3339, or relative values such as `now-1h`. All output times are UTC.

## Install

### Requirements

- macOS or Linux with Python 3.9 or newer (`python3 --version`). Windows isn't supported yet.
- Google Chrome, Brave, Microsoft Edge or Chromium, for the login window.
- A Grafana account you can log in to in a browser. You don't need any token or admin rights.

### 1. Clone the repo

```sh
git clone https://github.com/Romsters/grafana-mcp.git ~/.local/share/grafana-mcp
```

`~/.local/share` is the standard place for user-installed tools on macOS and Linux, and the commands below assume it. Any other folder works too: just use the same path in the `claude mcp add` command.

### 2. Register it with Claude Code

Replace the URL with your Grafana's address, as you see it in the browser:

```sh
claude mcp add grafana --scope user \
  -e GRAFANA_URL=https://grafana.example.com \
  -- python3 ~/.local/share/grafana-mcp/grafana_mcp.py
```

`--scope user` makes it available in all your projects. Check it with `claude mcp list`.

**Only using Claude Code in VS Code** (`zsh: command not found: claude`)? The extension bundles the CLI and shares its config, so you can run the same commands through it:

```sh
CLAUDE=$(ls -d ~/.vscode/extensions/anthropic.claude-code-*-darwin-arm64 | sort -V | tail -1)/resources/native-binary/claude
"$CLAUDE" mcp add grafana --scope user -e GRAFANA_URL=https://grafana.example.com -- python3 ~/.local/share/grafana-mcp/grafana_mcp.py
```

On an Intel Mac, use `darwin-x64` instead of `darwin-arm64`. To get a permanent `claude` command, install the CLI: `curl -fsSL https://claude.ai/install.sh | bash`.

`claude mcp list` may show `grafana` as *Not checked (folder not trusted)*. That only means the CLI skipped its check in that folder; the server still loads in Claude Code sessions.

### 3. Use it

Start a new Claude Code session and ask something like *"list the Grafana datasources"*.

The first time, a browser window opens on the Grafana login page. Log in as you normally would. The window closes by itself when you're done, and the question is answered. Later sessions reuse that login without asking.

If you'd rather log in before using it:

```sh
GRAFANA_URL=https://grafana.example.com python3 ~/.local/share/grafana-mcp/grafana_mcp.py login
```

### Multiple Grafanas

Register the server once per Grafana, each under its own name:

```sh
claude mcp add grafana-infra --scope user \
  -e GRAFANA_URL=https://grafana-a.example.com \
  -- python3 ~/.local/share/grafana-mcp/grafana_mcp.py

claude mcp add grafana-prod --scope user \
  -e GRAFANA_URL=https://grafana-b.example.com \
  -- python3 ~/.local/share/grafana-mcp/grafana_mcp.py
```

Each name gets its own set of tools, so Claude can tell the instances apart. Pick names that say which Grafana is which.

Each Grafana keeps its own session, stored under `~/.config/grafana-mcp/sessions/` by host name. They all share one login browser profile, so if they use the same SSO, logging in to the first one usually makes the others one click or automatic.

**Different SSO accounts.** If a Grafana needs a different account (for example a Google account in another organization), give it its own login profile with `GRAFANA_MCP_PROFILE`. Otherwise the shared profile signs you in with the wrong account, and you get errors like *"Access blocked: … can only be used within its organization"*:

```sh
claude mcp add grafana-other --scope user \
  -e GRAFANA_URL=https://grafana-c.example.com \
  -e GRAFANA_MCP_PROFILE=other \
  -- python3 ~/.local/share/grafana-mcp/grafana_mcp.py
```

### Other MCP clients

Any client that runs local (stdio) MCP servers works the same way. Use `python3` as the command, the path to `grafana_mcp.py` as its argument, and `GRAFANA_URL` as an environment variable. For example, in Claude Desktop's `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "grafana": {
      "command": "python3",
      "args": ["/Users/you/.local/share/grafana-mcp/grafana_mcp.py"],
      "env": { "GRAFANA_URL": "https://grafana.example.com" }
    }
  }
}
```

### Update

```sh
git -C ~/.local/share/grafana-mcp pull
```

Restart your Claude Code session to pick up the new version.

### Uninstall

```sh
claude mcp remove grafana --scope user
python3 ~/.local/share/grafana-mcp/grafana_mcp.py logout   # deletes the saved session
rm -rf ~/.config/grafana-mcp ~/.local/share/grafana-mcp
```

## Troubleshooting

Check the saved session:

```sh
GRAFANA_URL=https://grafana.example.com python3 ~/.local/share/grafana-mcp/grafana_mcp.py status
```

| Problem | Fix |
|---|---|
| `not logged in` or `session invalid` | Run the `login` command above, or just ask Claude again: it opens the login window. |
| The login window doesn't open | Make sure a Chromium-based browser is installed. If it's in an unusual place, set `GRAFANA_MCP_BROWSER` to its executable. |
| `no Grafana login within 300s` | You took longer than 5 minutes to log in. Try again, or raise `GRAFANA_MCP_LOGIN_TIMEOUT`. |
| Google says *"Couldn't sign you in. This browser or app may not be secure"* | Google sometimes blocks password sign-in in a browser started for automation. Quit the login window (⌘Q), sign in to Google once in that profile with normal Chrome: `open -na "Google Chrome" --args --user-data-dir="$HOME/.config/grafana-mcp/browser-profile" https://accounts.google.com` (add `-<name>` to the folder if you set `GRAFANA_MCP_PROFILE`). Quit it, then run `login` again. Later logins only need the account picker. |
| *"Access blocked: … can only be used within its organization"* | The login profile is signed in to a Google account from the wrong organization. Give that Grafana its own profile with `GRAFANA_MCP_PROFILE` (see [Multiple Grafanas](#multiple-grafanas)). |
| `GRAFANA_URL is not set` | Add `-e GRAFANA_URL=...` to the `claude mcp add` command (remove and add it again). |
| `HTTP 403` on a query | Your Grafana account doesn't have access to that datasource or API. |
| The tools don't show up in Claude | Run `claude mcp list`. If `grafana` isn't connected, run the `status` command to see the error. |

## How it works

1. **Login.** The server starts your browser with its own profile in `~/.config/grafana-mcp/browser-profile` and opens the Grafana login page. It reads the `grafana_session` cookie through the Chrome DevTools protocol, which can read HttpOnly cookies that page scripts can't. It checks the cookie against `/api/user`, then closes the window. Your everyday browser profile is never touched.
2. **Staying logged in.** Grafana replaces its session cookie about every 10 minutes. The server does the same thing the web page does: it calls `POST /api/user/auth-tokens/rotate` before the cookie expires, and again on any `401`. It stores the result in `~/.config/grafana-mcp/sessions/<grafana-host>.json`, which only you can read.
3. **When the session dies.** Grafana ends a session after a period without use (by default 7 days) and after a maximum lifetime (by default 30 days). When that happens, the next tool call opens the login window again. The browser profile usually still has your SSO sign-in, so this is often one click.

Because the server uses its own browser profile, its session is separate from your normal browser's. Neither logs the other out.

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `GRAFANA_URL` | none (required) | Base URL of your Grafana, for example `https://grafana.example.com` |
| `GRAFANA_MCP_DIR` | `~/.config/grafana-mcp` | Where the session and the browser profile are stored |
| `GRAFANA_MCP_PROFILE` | empty (shared profile) | Name of a separate login browser profile, for a Grafana that needs a different SSO account |
| `GRAFANA_MCP_BROWSER` | auto-detected | Path to a Chromium-based browser executable |
| `GRAFANA_MCP_LOGIN_TIMEOUT` | `300` | Seconds to wait for you to finish logging in |
| `GRAFANA_MCP_MAX_OUTPUT` | `60000` | Maximum characters returned per tool call |

## Security notes

- The session is **your** Grafana session, with all your permissions. Treat `~/.config/grafana-mcp/` like a password: it is created with `0700`/`0600` permissions and is in `.gitignore`.
- If your Grafana admins can give you a Viewer service account token, that is a narrower and revocable credential. Prefer it where you can get one.
- `python3 grafana_mcp.py logout` deletes the local session. To end the session on the server too, sign out of that device under your Grafana profile's sessions list.

## Development

```sh
python3 -m unittest discover -s tests
```

The tests run offline. They need no Grafana and no browser.
