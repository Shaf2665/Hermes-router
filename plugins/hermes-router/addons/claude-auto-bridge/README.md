# Claude Code supervisor preview

Run the supervisor from the directory you want Claude Code to use:

```sh
python plugins/hermes-router/addons/claude-auto-bridge/supervisor.py enable
python plugins/hermes-router/addons/claude-auto-bridge/supervisor.py launch
```

Use `status` to inspect the local setting. Use `disable` or `uninstall` to
remove the add-on's enable marker and stop accepting hook events. Exit any
open supervised Claude session normally to release its temporary settings.
The marker lives beside the bridge configuration and contains no credentials.

Use an official Claude Code build supporting `--session-id`, process-local
`--settings`, and exec-form StopFailure command hooks. Python 3.10 or later
is required. The preview runs only when explicitly launched. It registers a
hook for that process and uses the Claude Code settings already in effect.
Temporary settings and the event marker are removed when the launcher exits.

After an observed rate limit and normal child exit, the supervisor prints
the exact session UUID for review. Check whether the failed turn ran any
tools or left partial work. To continue manually, use the native Claude
resume command or the existing Hermes bridge's explicit `claude --resume`
flow. Review the selected upstream provider's independent API billing before
using the Hermes route.

The documented hook's rate-limit signal cannot reliably distinguish
subscription quota exhaustion from short-term throttling. Automatic provider
switching and automatic router startup are disabled in this preview.
