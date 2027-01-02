# Project skill pilot

[Assignment #29](https://github.com/Blecher191/workout_buddys/issues/29) · [Wiki](wiki/index.md) · [AGENTS.md](../AGENTS.md)

Pilot v1 adapts [Matt Pocock’s skills at 558baad362af1352fb24c7998d758ba15ed8d581](https://github.com/mattpocock/skills/tree/558baad362af1352fb24c7998d758ba15ed8d581/skills) under the [MIT license](../MATT-POCOCK-LICENSE.txt). GitHub reported the commit verified and the fetched Git revision matched. These are condensed project variants. Superpowers and existing roles remain in place. Use only by explicit invocation within an assigned task.

| Entry | Source under skills/ | Adaptation |
| --- | --- | --- |
| [Codex $grill-with-docs](../.agents/skills/grill-with-docs/SKILL.md) | engineering/grill-with-docs, productivity/grilling, engineering/domain-modeling | Inline interview and terminology guidance. No delegation or glossary writes. |
| [Codex $to-spec](../.agents/skills/to-spec/SKILL.md) | engineering/to-spec | Draft only. No tracker setup, publishing or labels. |
| [Codex $improve-codebase-architecture](../.agents/skills/improve-codebase-architecture/SKILL.md) | engineering/improve-codebase-architecture, engineering/codebase-design | One text assessment. No HTML, CDN, parallel agents or follow-on interview. |
| [Claude /tdd](../.claude/skills/tdd/SKILL.md) | engineering/tdd | Self-contained public behavior and fixture guidance. No external examples or review routing. |
| [Claude /diagnosing-bugs](../.claude/skills/diagnosing-bugs/SKILL.md) | engineering/diagnosing-bugs | Local synthetic reproduction. No trace collection, shell helper or production probes. |

No runtime dependencies. Codex policy files disable implicit invocation. Claude front matter disables model invocation. No installer or update mechanism. The [index and log pattern](https://gist.github.com/karpathy/442a6bf555914893e9891c11519de94f) informs the wiki structure only.

## Discovery and removal

From the actual repository checkout, inspect Codex’s skills list and Claude Code’s slash menu without submitting prompts. Confirm the project descriptions above. A parent workspace or separate cloud checkout may lack these files. CLI enumeration in the pilot worktree cannot establish discovery in an existing desktop or cloud conversation.

To withdraw before merge, close the draft and leave main unchanged. After adoption, revert the pilot through review or remove only the five linked skill directories and their policy files, updating this guide. Retain the license while any adaptations remain. Reopen the checkout and verify the entries disappear. No global settings need reverting.
