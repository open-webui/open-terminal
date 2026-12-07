"""`owui`: Open WebUI from this machine, through the tunnel Open WebUI opened (tunnel.py).

Every command is one request to a route Open WebUI already has, made as the user who started this process.
"""

import json
import os
from email.message import Message
from pathlib import Path

import click
import httpx


def client():
    url, token = os.environ.get("OPEN_WEBUI_URL"), os.environ.get("OPEN_WEBUI_TOKEN")
    if not url or not token:
        raise click.ClickException(
            "Open WebUI isn't connected to this process. Run it from a terminal Open WebUI started."
        )
    return httpx.Client(
        base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=None
    )


def check(response):
    if response.is_error:
        response.read()
        detail = None
        if "json" in response.headers.get("content-type", ""):
            detail = response.json().get("detail")
        raise click.ClickException(
            str(detail or f"Open WebUI answered {response.status_code}")
        )
    return response


def chat_files(c):
    """Files attached to the chat this process was started from; none outside a chat."""
    chat_id = os.environ.get("OPEN_WEBUI_CHAT_ID")
    if not chat_id:
        return []
    chat = check(c.get(f"/api/v1/chats/{chat_id}")).json().get("chat") or {}
    return [
        {"type": "file", "id": f["id"], "name": f.get("name", "")}
        for message in chat.get("history", {}).get("messages", {}).values()
        for f in message.get("files") or []
        if f.get("id") and f.get("type") in ("file", None)
    ]


def folder_files(c, folder_id):
    return (check(c.get(f"/api/v1/folders/{folder_id}")).json().get("data") or {}).get(
        "files", []
    )


@click.group()
def main():
    """Open WebUI from this machine."""


@main.group()
def files():
    """Project files, knowledge files and uploads."""


@files.command("list")
@click.argument("source", required=False)
@click.option("--folder", help="A folder id, instead of the one this runs in.")
def files_list(source, folder):
    """List the folder's files and this chat's, a folder's with --folder, or a knowledge base as kb:<id>."""
    with client() as c:
        if source and source.startswith("kb:"):
            response = check(c.get(f"/api/v1/knowledge/{source[3:]}/files")).json()
            for item in response["items"]:
                click.echo(f"{item['id']}  {item['filename']}")
            return
        items = [] if folder else chat_files(c)
        folder = folder or os.environ.get("OPEN_WEBUI_FOLDER_ID")
        if folder:
            items += folder_files(c, folder)
        if not items and not folder:
            raise click.ClickException(
                "No folder or chat files here. Pass --folder <id> or kb:<id>."
            )
        for item in {item["id"]: item for item in items}.values():
            prefix = "kb:" if item.get("type") == "collection" else ""
            click.echo(f"{prefix}{item['id']}  {item.get('name', '')}")


@files.command("get")
@click.argument("ids", nargs=-1, required=True)
@click.option(
    "--text",
    is_flag=True,
    help="Print the text Open WebUI extracted from the file at upload instead of saving it.",
)
def files_get(ids, text):
    """Save files here under their own names, or print the text Open WebUI extracted from them."""
    with client() as c:
        for file_id in ids:
            if text:
                response = check(c.get(f"/api/v1/files/{file_id}/data/content"))
                click.echo(response.json()["content"])
                continue
            with c.stream(
                "GET", f"/api/v1/files/{file_id}/content", params={"attachment": "true"}
            ) as r:
                check(r)
                header = Message()
                header["content-disposition"] = r.headers.get("content-disposition", "")
                name = Path(header.get_filename() or file_id).name
                with open(name, "wb") as f:
                    for chunk in r.iter_bytes():
                        f.write(chunk)
            click.echo(name)


@files.command("put")
@click.argument(
    "paths", nargs=-1, required=True, type=click.Path(exists=True, dir_okay=False)
)
def files_put(paths):
    """Upload files to Open WebUI and print their ids."""
    with client() as c:
        for path in paths:
            with open(path, "rb") as f:
                created = check(
                    c.post("/api/v1/files/", files={"file": (Path(path).name, f)})
                ).json()
            click.echo(f"{created['id']}  {created['filename']}")


@main.group()
def tools():
    """Your connectors and Open WebUI's built-in tools."""


def mcp(c, method, params=None, server=None):
    path = f"/api/v1/mcp/{server}" if server else "/api/v1/mcp"
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}}
    answer = check(c.post(path, json=body)).json()
    if "error" in answer:
        raise click.ClickException(answer["error"]["message"])
    return answer["result"]


@tools.command("list")
@click.option("--server", help="Only this connector, under its own tool names.")
def tools_list(server):
    """List the tools you can use."""
    with client() as c:
        for tool in mcp(c, "tools/list", server=server)["tools"]:
            summary = (tool.get("description") or "").strip().splitlines()
            click.echo(f"{tool['name']}  {summary[0] if summary else ''}")


@tools.command("call")
@click.argument("name")
@click.option(
    "--json", "arguments", default="{}", help="The tool's arguments as a JSON object."
)
@click.option("--server", help="The connector, when NAME is its own tool name.")
def tools_call(name, arguments, server):
    """Call a tool and print its result."""
    with client() as c:
        result = mcp(
            c,
            "tools/call",
            {"name": name, "arguments": json.loads(arguments)},
            server=server,
        )
    for item in result.get("content", []):
        click.echo(item.get("text") if item.get("type") == "text" else json.dumps(item))
    if result.get("isError"):
        raise SystemExit(1)


@main.group()
def skills():
    """Workspace skills."""


@skills.command("list")
def skills_list():
    """List the workspace skills you can use."""
    with client() as c:
        for skill in check(c.get("/api/v1/skills/")).json():
            click.echo(
                f"{skill['id']}  {skill['name']}  {skill.get('description') or ''}"
            )


@skills.command("get")
@click.argument("skill_id")
def skills_get(skill_id):
    """Save every file of a skill into ./skills/<id>/."""
    with client() as c:
        listing = check(c.get(f"/api/v1/skills/id/{skill_id}/files")).json()
        root = Path("skills") / skill_id
        for item in listing["files"]:
            target = root / item["path"]
            if root.resolve() not in target.resolve().parents:
                raise click.ClickException(
                    f"A skill file points outside the skill: {item['path']}"
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            params = {"path": item["path"], "version_id": listing["version_id"]}
            response = check(
                c.get(f"/api/v1/skills/id/{skill_id}/files/content", params=params)
            )
            target.write_bytes(response.content)
        click.echo(root)


@main.group()
def tasks():
    """Open WebUI tasks."""


@tasks.command("list")
@click.option("--mine", is_flag=True, help="Only tasks assigned to you.")
@click.option(
    "--status", "statuses", multiple=True, help="A status id; repeat for several."
)
def tasks_list(mine, statuses):
    """List the tasks in this folder, or all of yours outside a folder."""
    params = {"assigned_to_me": mine, "status": list(statuses)}
    if os.environ.get("OPEN_WEBUI_FOLDER_ID"):
        params["folder_id"] = os.environ["OPEN_WEBUI_FOLDER_ID"]
    with client() as c:
        for task in check(c.get("/api/v1/tasks/", params=params)).json()["items"]:
            click.echo(
                f"{task['id']}  [{task.get('status_id') or ''}]  {task['title']}"
            )


@tasks.command("get")
@click.argument("task_id")
def tasks_get(task_id):
    """Show a task."""
    with client() as c:
        task = check(c.get(f"/api/v1/tasks/id/{task_id}")).json()
    click.echo(json.dumps(task, indent=2))


@tasks.command("update")
@click.argument("task_id")
@click.option("--status")
@click.option("--priority")
@click.option("--title")
def tasks_update(task_id, **fields):
    """Change a task's status, priority or title."""
    changes = {key: value for key, value in fields.items() if value is not None}
    with client() as c:
        check(c.post(f"/api/v1/tasks/id/{task_id}/update", json=changes))


@tasks.command("comment")
@click.argument("task_id")
@click.argument("text")
def tasks_comment(task_id, text):
    """Comment on a task."""
    with client() as c:
        check(
            c.post(
                "/api/v1/comments/",
                json={"resource_type": "task", "resource_id": task_id, "content": text},
            )
        )


@main.group()
def knowledge():
    """Search knowledge."""


@knowledge.command("search")
@click.argument("query")
@click.option(
    "--kb",
    "collections",
    multiple=True,
    help="A knowledge base id; defaults to the folder's knowledge bases.",
)
def knowledge_search(query, collections):
    """Search knowledge bases and print the matching passages."""
    with client() as c:
        if not collections:
            folder = os.environ.get("OPEN_WEBUI_FOLDER_ID")
            if not folder:
                raise click.ClickException("Pass --kb <id>: this isn't in a folder.")
            collections = [
                item["id"]
                for item in folder_files(c, folder)
                if item.get("type") == "collection"
            ]
        found = check(
            c.post(
                "/api/v1/retrieval/query/collection",
                json={"collection_names": list(collections), "query": query},
            )
        ).json()
        for document, meta in zip(found["documents"][0], found["metadatas"][0]):
            click.echo(f"--- {meta.get('name') or meta.get('source', '')}\n{document}")


if __name__ == "__main__":
    main()
