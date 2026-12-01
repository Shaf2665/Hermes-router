# Claude Code supervisor

This optional add-on starts a native Claude Code session and gives you its exact resume command after a rate-limit failure. It also checks whether a configured Hermes Claude route is reachable. Installing or upgrading the plugin leaves supervision off.

## Start a supervised session

Use Python 3.10+ and official Claude Code. CI exercises Claude Code 2.1.318 and the latest npm release on Windows, Linux and macOS. The CLI needs exec-form command hooks, `--session-id`, `--settings`, and `--resume`. In PowerShell you can use `py` for `python`. Replace the script path with the absolute path to your installed copy when working outside this checkout.

```sh
python plugins/hermes-router/addons/claude-auto-bridge/supervisor.py enable
python plugins/hermes-router/addons/claude-auto-bridge/supervisor.py launch
```

Run `launch` from the workspace you want Claude to use. It first checks that `claude auth status` reports the native `claude.ai` login. It inherits your native Claude configuration and permissions and withholds the Hermes application key. Only this process receives the temporary hook settings. Plain `claude` continues to use its normal settings.

On a matching rate-limit event the hook records an empty marker. After the original process exits, the supervisor prints `claude --resume <exact UUID>`. Inspect any partial edits or commands before running it from the same directory. Claude validates its own saved session. If the UUID is unavailable, inspect the native session picker. The supervisor never sends a prompt, reads a transcript, or terminates an interactive client to force a switch.

## Check a Hermes route

Save your URL and router model using the [bridge configuration](../../README.md). Supply the application key through `HERMES_ROUTER_API_KEY` or the interactive hidden prompt. Run one of these commands:

```sh
python plugins/hermes-router/addons/claude-auto-bridge/supervisor.py check-route
python plugins/hermes-router/addons/claude-auto-bridge/supervisor.py check-route --start-local
```

The first command reuses your configured router. A remote router requires HTTPS. For plaintext local connections use the literal URL `http://127.0.0.1:<port>` and a trusted local service. The second command can start the native, previously initialized Hermes installation containing this add-on. Startup uses that installation's entry point and file-backed settings, binds to loopback, and leaves the service running for other clients. Use the external service manager for a container, separate installation, or deployment requiring environment-injected settings. A marketplace-only plugin has no local router to start.

A public health check identifies an occupied port before credentials are sent. Authenticated bridge and Claude client-config requests then check the configured model ID, tool support and token capacities without inference. Exit status 2 indicates a configuration, authentication, or startup error. Exit status 3 means the authenticated route is available but paid continuation requires manual review. The add-on does not launch the paid client because the application-key endpoints cannot attest a provider-specific hard spending cap. Usage totals and estimated-cost admission do not establish that guarantee.

If another service occupies the port, verify the listener and the configured URL. For startup or TLS failures, use the router's own startup logs or service manager and retry. A concurrent startup holds `claude-supervisor.starting` beside the bridge config. After a launcher crash, verify there is no active startup before removing the empty lock directory.

## Disable or remove

Use `status` to inspect the setting. Both `disable` and `uninstall` remove the add-on marker beside the bridge config and invalidate that generation of supervised hooks. An open native session exits normally at your discretion. Temporary settings and hook markers are removed on normal exit. A force-killed launcher can leave its private temporary directory behind. Its native settings contain the hook command only. No add-on daemon, timer, router restart, or global hook registration is involved.

## Quota and billing

The interactive StopFailure hook reports a generic rate limit. The status line can show rolling subscription-window utilization independently of a particular failure. The Agent SDK documents a distinct credits-required rejection, but it belongs to the SDK event stream. These signals do not authorize a paid switch from this interactive supervisor. [Hooks](https://code.claude.com/docs/en/hooks#stopfailure) · [Status line](https://code.claude.com/docs/en/statusline) · [Agent SDK rate-limit events](https://code.claude.com/docs/en/agent-sdk/typescript#sdkratelimitevent)

Interactive Claude Code through Hermes requires an independently billed, eligible Claude provider. Monthly API credits bundled with a subscription exclude interactive Claude Code, including after native quota exhaustion. Separately initiated eligible API or Agent SDK tasks have their own billing rules. [Supported gateways](https://code.claude.com/docs/en/llm-gateway) · [Monthly API credit coverage](https://support.claude.com/en/articles/17154008-monthly-api-credits-for-max-and-team-plans)
