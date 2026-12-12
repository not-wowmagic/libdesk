# Internal documents

This folder holds project-process material — campaign prompts and the campaign log (`internal/SCALE-SEED-CAMPAIGN-PROMPT.md`, `internal/UPGRADE-CAMPAIGN-PROMPT.md`) — that is not needed to run or deploy the web app.
It does not hold app code, seed code or data, tests, `check.py`, scripts, CI configuration, or deployment configuration; those stay at the repository root or in their existing folders.
Warning: this folder is still public on GitHub, exactly like the rest of this public repository — moving a file here hides nothing.
The only ways to truly remove material are deleting it from the tree (it remains in git history) or rewriting history / making the repository private; both require the repository owner's explicit decision.
Nothing here is an app requirement: never import, serve, or depend on anything in this folder at runtime.
