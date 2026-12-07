---
name: owui
description: Use Open WebUI from this machine with the `owui` command — this folder's project files, your connectors and Open WebUI's tools, workspace skills, tasks and knowledge search. Use it when a task needs files, tools or knowledge from Open WebUI, or to report progress on a task.
---

# owui

`owui` talks to the Open WebUI instance this machine belongs to, as the user who started this process. It works only in processes Open WebUI started, which have `OPEN_WEBUI_URL` and `OPEN_WEBUI_TOKEN` set.

## Files
- `owui files list`: the files and knowledge bases of the folder this runs in, plus this chat's attachments when run from a chat. `files list --folder <id>` lists another folder. `files list kb:<id>` lists a knowledge base.
- `owui files get <id>…`: saves files into the current directory under their own names.
- `owui files get <id> --text`: prints the text Open WebUI extracted from the file when it was uploaded.
- `owui files put <path>…`: uploads results to Open WebUI and prints their ids. Tell the user what you uploaded.

## Tools
- `owui tools list`: your connectors' tools and Open WebUI's built-in tools. `--server <id>` lists one connector under its own tool names.
- `owui tools call <name> --json '{"arg": "value"}'`: calls one and prints the result. Add `--server <id>` when the name came from `tools list --server`.

## Skills, tasks, knowledge
- `owui skills list`: the workspace skills you can use.
- `owui skills get <id>`: saves a workspace skill's files into `./skills/<id>/`, so its scripts can run.
- `owui tasks list` (`--mine`, `--status <id>`): this folder's tasks.
- `owui tasks get <id>`, `tasks update <id> --status <status>`, `tasks comment <id> "<text>"`: report progress on the task this work is for.
- `owui knowledge search "<query>"`: searches the folder's knowledge bases, or `--kb <id>`.

Run `owui <command> --help` for details. If a command says Open WebUI isn't connected, this process wasn't started by Open WebUI; say so instead of retrying.
