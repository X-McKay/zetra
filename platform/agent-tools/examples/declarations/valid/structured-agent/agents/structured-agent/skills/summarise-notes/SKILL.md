---
name: summarise-notes
description: How to turn the workspace's notes into a summary. Use when asked to summarise notes.
metadata:
  owner: dev@example.com
  version: 1.0.0
---

# Summarise notes

## Use this skill when

- The task asks for a summary of the notes in the workspace.

## Do not use this skill when

- The task asks for anything the notes do not hold.

## Procedure

1. Call `read_notes`.
2. Call `write_summary` with one line for each point the notes make.

## Safety constraints

- State only what the notes say.

## Completion criteria

- `write_summary` returned a path.
