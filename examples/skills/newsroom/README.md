# Newsroom Skill

This is a portable Agent Skill folder. For Codex, copy the entire folder to `.agents/skills/newsroom/` in a project or `~/.agents/skills/newsroom/` for user scope, then start a new agent session and explicitly request the `newsroom` skill. The skill contains no package or AI SDK dependency; its bundle reader and draft validator use only Python standard library. See the [Codex skill installation guidance](https://developers.openai.com/api/reference/cli#use-the-cli-from-a-coding-agent).

For another Agent, use that Agent's current installation instructions and report it as unverified until its own end-to-end run is recorded. Installing this skill does not grant network, login, publishing, or Content Intelligence storage access.

## Local tools

```powershell
python scripts/newsroom.py --bundle .\bundle_manifest.json --draft .\draft.json `
  --current-bundle .\current\bundle_manifest.json --output .\validation.json
```

`--require-approved` returns a non-zero exit code unless the draft is explicitly human-approved and still matches the current bundle. This command validates only; it has no publish operation.
