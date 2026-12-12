---
description: Review current git diff with AI analysis
argument-hint: "[file]"
allowed-tools: [bash]
max-chars: 12000
---

Review the following code changes:

## Changes
!`git diff HEAD -- {{$1 or "."}}`

## Staged Changes
!`git diff --cached -- {{$1 or "."}}`

Please review these changes for:
1. **Correctness** - Any bugs or logic errors?
2. **Style** - Consistent with surrounding code?
3. **Security** - Any potential vulnerabilities?
4. **Performance** - Any obvious inefficiencies?

Provide specific, actionable feedback.
