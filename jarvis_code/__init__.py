"""JARVIS Code: a project is led by rules, the thinking is done by free models in OpenCode.

The orchestrator itself uses no model (docs/RFC-JARVIS-Code.md): it keeps the queue in SQLite, gives every attempt
its own git worktree, runs the executor through a background OpenCode server and accepts only what its own gates
passed. Standard library only, like icg/.
"""
