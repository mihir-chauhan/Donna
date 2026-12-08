# Claude Code skill and agents Donna's workflow uses

- `skills/ship-gate/`: the dev -> independent QA -> reviewer gate that
  `python -m donna deploy` requires before a change to Donna goes live.
- `agents/qa-tester.md`, `agents/ship-reviewer.md`: the two independent
  judges the gate spawns.

`./install.sh` offers to copy them into `~/.claude/` (it never overwrites
files you already have). By hand:

```bash
mkdir -p ~/.claude/skills ~/.claude/agents
cp -Rn claude/skills/ship-gate ~/.claude/skills/
cp -n claude/agents/*.md ~/.claude/agents/
```
