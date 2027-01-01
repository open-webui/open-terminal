"""Git operations using the same filesystem identity as the terminal."""

import asyncio
import os
import re
import signal
import json
import sys
from urllib.parse import urlsplit

import httpx
from fastapi import HTTPException

from open_terminal.env import sanitized_environ
from open_terminal.utils import gitea, gitlab

# Hosts found to serve the Gitea or GitLab API, so later requests skip the probe.
HOSTS = {}
CLIENTS = {"gitea": gitea.Gitea, "forgejo": gitea.Gitea, "gitlab": gitlab.GitLab}
# Where each host makes an access token, with the scopes its client needs filled in where the host allows it.
TOKEN_PAGES = {
    "github": "/settings/tokens/new?scopes=repo,read:org,gist&description=Open%20Terminal",
    "gitlab": "/-/user_settings/personal_access_tokens?name=Open%20Terminal&scopes=api",
    "gitea": "/user/settings/applications",
    "forgejo": "/user/settings/applications",
}
# Browser sign-ins waiting for approval, by user and host.
LOGINS = {}
# How long a git or gh command, or the start of a sign-in, may take.
TIMEOUT = 60


def remote(url, bare=False):
    """The web host, base URL and path of a clone URL (or, with `bare`, a host name), or None."""
    url = url.strip()
    scp = re.fullmatch(r"[^/@:\s]+@([^/:\s]+):(.+)", url)
    if scp:
        url = f"ssh://{scp[1]}/{scp[2]}"
    elif bare and "://" not in url:
        url = f"https://{url}"
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https", "ssh") or not parts.hostname:
        return None
    # An SSH port is not the web port, so SSH remotes use HTTPS on the default port.
    host = parts.hostname if parts.scheme == "ssh" else parts.netloc.rpartition("@")[2]
    return host, f"{'https' if parts.scheme == 'ssh' else parts.scheme}://{host}", parts.path.strip("/").removesuffix(".git").split("/")


async def enterprise(base):
    """'github' when the host is GitHub Enterprise, otherwise None."""
    if urlsplit(base).hostname.endswith(".ghe.com"):
        return "github"
    async with httpx.AsyncClient(timeout=5) as client:
        try:
            response = await client.get(f"{base}/api/v3/meta")
            data = response.json()
        except (httpx.HTTPError, ValueError):
            return None
    # Only Enterprise Server reports its version here.
    return "github" if response.status_code == 200 and isinstance(data, dict) and "installed_version" in data else None


def stop(process):
    """Kill the process and everything it started."""
    if os.name != "nt":
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    elif process.returncode is None:
        process.kill()


class GitRepository:
    def __init__(self, fs, directory, cwd=None):
        self.fs = fs
        self.root = self.checked_path(fs.resolve_path(directory, cwd=cwd))

    def checked_path(self, path):
        try:
            self.fs._check_path(path)
            self.fs._check_path(os.path.realpath(path))
        except PermissionError as exc:
            raise HTTPException(403, "Access denied") from exc
        return os.path.realpath(path)

    def prepare(self, args, program="git"):
        """The command, environment and process options to run `program` as the terminal user."""
        env = {key: value for key, value in sanitized_environ().items() if not key.startswith("GIT_")}
        env.update(HOME=self.fs.home, GIT_TERMINAL_PROMPT="0", GIT_OPTIONAL_LOCKS="0", GH_PROMPT_DISABLED="1", LC_ALL="C")
        command = ["git", "-c", "core.quotePath=false", *args]
        if program == "gh":
            command = ["gh", *args]
        elif program == "line-stats":
            command = [sys.executable, "-P", "-m", "open_terminal.utils.git"]
        options = {}
        if self.fs.username:
            if hasattr(os, "getuid") and os.getuid() == 0:
                import pwd

                account = pwd.getpwnam(self.fs.username)
                options = {"user": account.pw_uid, "group": account.pw_gid, "extra_groups": []}
            else:
                command = ["sudo", "-H", "-n", "-u", self.fs.username, "--", *command]
        return command, env, options

    async def run(self, *args, check=True, program="git", input_data=None):
        command, env, options = self.prepare(args, program)
        try:
            process = await asyncio.create_subprocess_exec(
                *command, cwd=self.root, env=env, stdin=asyncio.subprocess.PIPE if input_data else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                start_new_session=os.name != "nt", **options,
            )
        except FileNotFoundError as exc:
            raise HTTPException(404, f"{program} or the directory is unavailable") from exc

        async def read(stream):
            data = bytearray()
            while chunk := await stream.read(65536):
                data.extend(chunk)
                if len(data) > 8 * 1024 * 1024:
                    raise HTTPException(413, "Git output exceeds the 8 MiB limit")
            return data.decode("utf-8", errors="replace")

        readers = [asyncio.create_task(read(process.stdout)), asyncio.create_task(read(process.stderr))]
        async def exchange():
            if input_data:
                process.stdin.write(input_data)
                await process.stdin.drain()
                process.stdin.close()
            output = await asyncio.gather(*readers)
            await process.wait()
            return output

        try:
            out, err = await asyncio.wait_for(exchange(), timeout=TIMEOUT)
            if check and process.returncode:
                raise HTTPException(400, err.strip() or out.strip() or "Git operation failed")
            return process.returncode, out, err
        except asyncio.TimeoutError as exc:
            raise HTTPException(408, f"Git operation exceeded the {TIMEOUT} second limit") from exc
        finally:
            stop(process)
            for task in readers:
                task.cancel()
            await asyncio.gather(*readers, return_exceptions=True)
            await asyncio.gather(process.stdout.read(), process.stderr.read())
            await process.wait()

    async def detect(self):
        code, output, error = await self.run("-c", "safe.bareRepository=explicit", "rev-parse", "--show-toplevel", check=False)
        if code:
            if "not a git repository" in error.lower() or "safe.bareRepository" in error or "must be run in a work tree" in error:
                return False
            raise HTTPException(400, error.strip() or "Git repository detection failed")
        self.root = self.checked_path(output.removesuffix("\n"))
        # Linked worktrees can keep their metadata outside the working directory.
        for flag in ("--absolute-git-dir", "--git-common-dir"):
            _, path, _ = await self.run("rev-parse", flag)
            self.checked_path(os.path.join(self.root, path.removesuffix("\n")))
        return True

    def file_path(self, path):
        if not path or os.path.isabs(path):
            raise HTTPException(400, "Expected a repository-relative file path")
        absolute = os.path.abspath(os.path.join(self.root, path))
        if os.path.commonpath([self.root, absolute]) != self.root:
            raise HTTPException(400, "File is outside the repository")
        self.checked_path(absolute)
        return path

    async def forge(self):
        """The GitHub, GitLab, Gitea or Forgejo host behind `origin`, or None."""
        if hasattr(self, "_forge"):
            return self._forge
        self._forge = None
        code, url, _ = await self.run("remote", "get-url", "origin", check=False)
        parsed = None if code else remote(url)
        if not parsed or len(parsed[2]) < 2 or not all(parsed[2]):
            return None
        host, base, path = parsed
        provider = await self.provider(host, base)
        # Only GitLab nests projects in groups.
        if provider and (len(path) == 2 or provider == "gitlab"):
            self._forge = {"provider": provider, "host": host, "base": base, "owner": "/".join(path[:-1]), "repo": path[-1]}
        return self._forge

    async def provider(self, host, base):
        """'github', 'gitlab', 'gitea' or 'forgejo' for the host, or None."""
        provider = (
            {"github.com": "github", "gitlab.com": "gitlab"}.get(urlsplit(base).hostname)
            or HOSTS.get(base) or await gitea.detect(base) or await gitlab.detect(base) or await enterprise(base)
        )
        if provider:
            HOSTS[base] = provider
        else:
            # An Enterprise host behind sign-in is still known to `gh` once it is signed in.
            try:
                code, _, _ = await self.run("auth", "status", "--hostname", host, program="gh", check=False)
                provider = "github" if code == 0 else None
            except HTTPException:
                provider = None
        return provider

    async def credential(self, operation, forge, **fields):
        """Run `git credential` for the host, so pushes and API calls share one login."""
        lines = [f"protocol={urlsplit(forge['base']).scheme}", f"host={forge['host']}", *(f"{key}={value}" for key, value in fields.items())]
        code, output, _ = await self.run("credential", operation, check=operation != "fill", input_data=("\n".join(lines) + "\n\n").encode())
        if operation == "fill":
            # With prompts disabled, a missing credential is a failed fill.
            return next((line[9:] for line in output.splitlines() if line.startswith("password=")), None) if code == 0 else None

    async def client(self, forge, token=None):
        """An API client for a GitLab, Gitea or Forgejo host, signed in with the given or saved token."""
        token = token or await self.credential("fill", forge)
        if not token:
            raise HTTPException(401, f"Connect to {forge['host']} first")
        return CLIENTS[forge["provider"]](forge, token)

    async def sign_in(self, host=""):
        """The host to sign in to: the one named, or else the one behind `origin`."""
        if host:
            _, _, error = await self.run("-c", "safe.bareRepository=explicit", "rev-parse", "--git-dir", check=False)
            if "safe.bareRepository" in error:
                raise HTTPException(400, "Git accounts are not available while the working directory is a bare repository. Choose another working directory first")
            parsed = remote(host, bare=True)
            provider = parsed and await self.provider(parsed[0], parsed[1])
            if not provider:
                raise HTTPException(400, f"{parsed[0] if parsed else host} is not a GitHub, GitLab, Gitea or Forgejo host")
            # No repository: API clients only use the host.
            return {"provider": provider, "host": parsed[0], "base": parsed[1], "owner": "", "repo": ""}
        if not await self.detect():
            raise HTTPException(400, "Not a Git repository")
        forge = await self.forge()
        if not forge:
            raise HTTPException(400, "The origin remote is not on GitHub, GitLab, Gitea or Forgejo")
        return forge

    async def hosts(self):
        """Hosts git has a sign-in for. `gh auth setup-git` and token sign-ins both leave a setting for the host."""
        _, output, _ = await self.run("config", "--global", "--get-regexp", r"^credential\..+\.(helper|username)$", check=False)
        hosts = []
        for line in output.splitlines():
            host = urlsplit(line.split(" ", 1)[0].removeprefix("credential.").rpartition(".")[0]).netloc
            # `gh auth setup-git` also sets up gists, which aren't a separate account.
            if host and not host.startswith("gist.") and host not in hosts:
                hosts.append(host)
        return hosts

    async def account(self, host="", wait=None):
        """Who is signed in to the host, how to sign in, and the browser sign-in still waiting for approval."""
        forge = await self.sign_in(host)
        info = {
            "provider": forge["provider"], "host": forge["host"], "base": forge["base"],
            "methods": ["token"], "token_url": forge["base"] + TOKEN_PAGES[forge["provider"]],
            "account": None, "login": None, "hosts": await self.hosts(),
        }
        if forge["provider"] == "github":
            try:
                code, _, _ = await self.run("--version", program="gh", check=False)
            except HTTPException:
                code = 1
            # Signing in to GitHub goes through `gh`.
            info["methods"] = [] if code else ["device", "token"]
        key = (self.fs.username, forge["host"])
        login = LOGINS.get(key)
        if login and wait:
            await asyncio.wait({login["task"]}, timeout=wait)
        if login and "error" in login:
            LOGINS.pop(key, None)
            return {**info, "login": {"error": login["error"]}}
        if login:
            return {**info, "login": {"code": login["code"], "url": login["url"]}}
        if forge["provider"] == "github":
            if info["methods"]:
                _, output, _ = await self.run("api", "user", "--jq", ".login", "--hostname", forge["host"], program="gh", check=False)
                info["account"] = output.strip() or None
            return info
        try:
            async with await self.client(forge) as client:
                return {**info, "account": await client.account()}
        except HTTPException:
            return info

    async def connect(self, host="", method="token", token=""):
        """Sign the terminal user in to the host: with an access token, or on GitHub with a one-time code."""
        forge = await self.sign_in(host)
        if method == "device":
            if forge["provider"] != "github":
                raise HTTPException(400, f"Sign in to {forge['host']} with an access token")
            await self.device_login(forge)
            return await self.account(host)
        if method != "token":
            raise HTTPException(400, "Unknown sign-in method")
        token = token.strip()
        if not token:
            raise HTTPException(400, "Enter an access token")
        if forge["provider"] == "github":
            try:
                await self.run("auth", "login", "--hostname", forge["host"], "--git-protocol", "https", "--with-token", program="gh", input_data=f"{token}\n".encode())
            except HTTPException as exc:
                # gh follows the reason with a command to run, which the form can't use.
                raise HTTPException(400, exc.detail.splitlines()[0]) from exc
            await self.run("auth", "setup-git", "--hostname", forge["host"], program="gh")
            return await self.account(host)
        async with await self.client(forge, token) as client:
            try:
                account = await client.account()
            except HTTPException as exc:
                raise HTTPException(400, f"{forge['host']} rejected the token") from exc
        _, helpers, _ = await self.run("config", "--get-all", "credential.helper", check=False)
        if not helpers.strip():
            await self.run("config", "--global", "credential.helper", "store")
        await self.credential("approve", forge, username=account, password=token)
        await self.run("config", "--global", f"credential.{forge['base']}.username", account)
        return await self.account(host)

    async def device_login(self, forge):
        """Start `gh auth login --web` and keep it running until the code is approved or expires."""
        key = (self.fs.username, forge["host"])
        login = LOGINS.get(key)
        if login and "error" not in login:
            return
        command, env, options = self.prepare(("auth", "login", "--hostname", forge["host"], "--git-protocol", "https", "--web"), "gh")
        try:
            process = await asyncio.create_subprocess_exec(
                *command, cwd=self.root, env={**env, "NO_COLOR": "1"}, stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT, start_new_session=os.name != "nt", **options,
            )
        except FileNotFoundError as exc:
            raise HTTPException(404, "gh is unavailable") from exc
        output = ""

        async def read_code():
            nonlocal output
            while line := await process.stdout.readline():
                output += line.decode("utf-8", errors="replace")
                code = re.search(r"one-time code(?::\s*|\s*\()([A-Z0-9]{4}-[A-Z0-9]{4})", output, re.I)
                url = re.search(r"web browser:\s+(\S+)", output)
                if code and url:
                    return code[1], url[1]
            return None

        try:
            found = await asyncio.wait_for(read_code(), timeout=TIMEOUT)
        except asyncio.TimeoutError:
            found = None
        if not found:
            stop(process)
            await process.wait()
            raise HTTPException(400, output.strip() or f"gh could not start signing in to {forge['host']}")
        login = {"code": found[0], "url": found[1], "process": process}
        login["task"] = asyncio.create_task(self.finish_login(key, login, forge))
        LOGINS[key] = login

    async def finish_login(self, key, login, forge):
        process = login["process"]
        output = (await process.stdout.read()).decode("utf-8", errors="replace").strip()
        await process.wait()
        error = None
        if process.returncode:
            # gh ends with the reason it stopped, such as an expired code.
            error = output.splitlines()[-1] if output else f"gh exited with code {process.returncode}"
        else:
            try:
                await self.run("auth", "setup-git", "--hostname", forge["host"], program="gh")
            except HTTPException as exc:
                error = exc.detail
        # Signing out while waiting removes the sign-in.
        if LOGINS.get(key) is not login:
            return
        if error:
            login["error"] = error
        else:
            LOGINS.pop(key)

    async def disconnect(self, host=""):
        forge = await self.sign_in(host)
        login = LOGINS.pop((self.fs.username, forge["host"]), None)
        if login:
            stop(login["process"])
            return {"message": ""}
        if forge["provider"] == "github":
            await self.run("auth", "logout", "--hostname", forge["host"], program="gh")
        else:
            await self.credential("reject", forge)
            await self.run("config", "--global", "--unset-all", f"credential.{forge['base']}.username", check=False)
        return {"message": ""}

    async def identity(self):
        """The name and email commits are made under. Until both are saved, the GitHub account's suggestion fills the gaps."""
        values = [(await self.run("config", "--global", "--get", f"user.{key}", check=False))[1].strip() for key in ("name", "email")]
        info = {"name": values[0], "email": values[1], "saved": all(values)}
        if not info["saved"]:
            try:
                code, output, _ = await self.run("api", "user", "--hostname", "github.com", "--jq", '[.id, .login, .name // .login] | @tsv', program="gh", check=False)
            except HTTPException:
                code = 1
            parts = output.strip().split("\t") if not code else []
            if len(parts) == 3:
                # GitHub's private address still links commits to the account.
                info["name"] = info["name"] or parts[2]
                info["email"] = info["email"] or f"{parts[0]}+{parts[1]}@users.noreply.github.com"
        return info

    async def set_identity(self, name, email):
        name, email = name.strip(), email.strip()
        if not name or not email:
            raise HTTPException(400, "Enter a name and an email")
        if any(char in value for value in (name, email) for char in "<>\n"):
            raise HTTPException(400, "Names and emails can't contain <, > or line breaks")
        await self.run("config", "--global", "user.name", name)
        await self.run("config", "--global", "user.email", email)
        return await self.identity()

    async def status(self):
        if not await self.detect():
            return {"is_repo": False, "branch": "", "files": [], "ahead": 0, "behind": 0}
        _, output, _ = await self.run("status", "--porcelain=v2", "--branch", "-z", "--untracked-files=all")
        result = {"is_repo": True, "root": self.root, "branch": "", "upstream": "", "ahead": 0, "behind": 0, "files": []}
        records = iter(output.split("\0"))
        for record in records:
            if record.startswith("# branch.head "):
                result["branch"] = record[14:]
            elif record.startswith("# branch.oid "):
                result["head"] = record[13:]
            elif record.startswith("# branch.upstream "):
                result["upstream"] = record[18:]
            elif record.startswith("# branch.ab "):
                ahead, behind = record[12:].split()
                result.update(ahead=int(ahead), behind=abs(int(behind)))
            elif record.startswith(("1 ", "2 ", "u ", "? ")):
                if record.startswith("? "):
                    path, xy = record[2:], "??"
                else:
                    fields = record.split(" ", {"1": 8, "2": 9, "u": 10}[record[0]])
                    path, xy = fields[-1], fields[1]
                entry = {"path": path, "staged": xy[0] not in ".?", "unstaged": xy[1] != ".", "staged_status": xy[0], "unstaged_status": xy[1], "additions": 0, "deletions": 0}
                entry["status"] = "conflict" if record.startswith("u ") else "untracked" if xy == "??" else self.status_name(xy[1] if xy[1] != "." else xy[0])
                if record.startswith("2 "):
                    entry["original_path"] = next(records)
                result["files"].append(entry)
        files = {file["path"]: file for file in result["files"]}
        for args in ((), ("--cached",)):
            _, stats, _ = await self.run("diff", "--no-ext-diff", "--no-textconv", "--numstat", "-z", *args)
            records = iter(stats.split("\0"))
            for record in records:
                if not record:
                    continue
                added, deleted, path = record.split("\t", 2)
                if not path:
                    next(records)  # old path for a rename
                    path = next(records)
                file = files.get(path)
                if file is None:
                    continue
                if added == "-":
                    file["binary"] = True
                else:
                    file["additions"] += int(added)
                    file["deletions"] += int(deleted)
        untracked = []
        for file in result["files"]:
            if file["status"] == "untracked":
                try:
                    untracked.append(self.file_path(file["path"]))
                except HTTPException:
                    pass
        if untracked:
            _, stats, _ = await self.run(program="line-stats", input_data=json.dumps(untracked).encode())
            for path, count in json.loads(stats).items():
                if count is None:
                    files[path]["binary"] = True
                else:
                    files[path]["additions"] = count
        code, remote, _ = await self.run("remote", "get-url", "origin", check=False)
        result["remote_url"] = remote.strip() if code == 0 else ""
        return result

    @staticmethod
    def status_name(code):
        return {"M": "modified", "A": "added", "D": "deleted", "R": "renamed", "C": "copied", "T": "type-changed", "U": "conflict"}.get(code, code)

    async def diff(self, path, staged=False, untracked=False, ignore_whitespace=False):
        if not await self.detect():
            raise HTTPException(400, "Not a Git repository")
        path = self.file_path(path)
        args = ["diff", "--no-ext-diff", "--no-textconv", "--color=never", "--unified=3"]
        if ignore_whitespace:
            args.append("--ignore-all-space")
        if untracked:
            args += ["--no-index", "--", os.devnull, path]
        else:
            if staged:
                args += ["--cached"]
            args += ["--", f":(literal){path}"]
        code, output, err = await self.run(*args, check=False)
        if code not in ((0, 1) if untracked else (0,)):
            raise HTTPException(400, err.strip() or "Cannot read diff")
        return {"diff": output}

    async def history(self, limit=50, offset=0):
        if not await self.detect():
            raise HTTPException(400, "Not a Git repository")
        code, _, _ = await self.run("rev-parse", "--verify", "HEAD", check=False)
        if code:
            return []
        _, output, _ = await self.run("log", f"-{max(1, min(limit, 200))}", f"--skip={max(0, offset)}", "--format=%H%x00%h%x00%an%x00%aI%x00%s%x00")
        fields = output.split("\0")
        return [dict(zip(("hash", "short_hash", "author", "date", "message"), [fields[i].lstrip("\n"), *fields[i + 1:i + 5]])) for i in range(0, len(fields) - 5, 5)]

    async def show(self, commit):
        if not re.fullmatch(r"[0-9a-fA-F]{40,64}", commit):
            raise HTTPException(400, "Expected a commit hash")
        if not await self.detect():
            raise HTTPException(400, "Not a Git repository")
        _, output, _ = await self.run("show", "--format=", "--no-ext-diff", "--no-textconv", "--color=never", commit, "--")
        return {"diff": output}

    async def branches(self):
        if not await self.detect():
            raise HTTPException(400, "Not a Git repository")
        _, output, _ = await self.run("for-each-ref", "--format=%(refname:short)%00%(HEAD)%00%(upstream:short)%00%(symref)%00%(refname)", "refs/heads", "refs/remotes")
        return [{"name": name, "current": current == "*", "upstream": upstream, "is_local": ref.startswith("refs/heads/")} for line in output.splitlines() if len(parts := line.split("\0")) == 5 for name, current, upstream, symbolic, ref in [parts] if not symbolic]

    async def worktrees(self):
        if not await self.detect():
            raise HTTPException(400, "Not a Git repository")
        _, output, _ = await self.run("worktree", "list", "--porcelain", "-z")
        trees = []
        tree = {}
        for field in output.split("\0"):
            if field.startswith("worktree "):
                tree = {"path": field[9:], "branch": "", "current": os.path.realpath(field[9:]) == self.root}
                try:
                    self.checked_path(tree["path"])
                except HTTPException:
                    continue
                trees.append(tree)
            elif field.startswith("branch "):
                tree["branch"] = field[7:].removeprefix("refs/heads/")
            elif field == "detached":
                tree["branch"] = "(detached)"
        return trees

    async def pull_requests(self, view="list", number=0, state="open", search=""):
        if not await self.detect():
            return {"available": False} if view == "capabilities" else []
        if view == "capabilities":
            forge = await self.forge()
            info = {"provider": None, "host": None, "base": None, "account": None}
            if forge:
                info.update(provider=forge["provider"], host=forge["host"], base=forge["base"])
            if forge and forge["provider"] != "github":
                try:
                    async with await self.client(forge) as client:
                        return {**info, **await client.capabilities(), "account": await client.account()}
                except HTTPException:
                    return {**info, "available": False}
            try:
                code, _, _ = await self.run("--version", program="gh", check=False)
                if code:
                    return {**info, "available": False}
                code, output, _ = await self.run("repo", "view", "--json", "nameWithOwner,defaultBranchRef,hasIssuesEnabled,pullRequests,issues", program="gh", check=False)
                repo = json.loads(output) if code == 0 else {}
                if code == 0 and forge:
                    _, login, _ = await self.run("api", "user", "--jq", ".login", "--hostname", forge["host"], program="gh", check=False)
                    info["account"] = login.strip() or None
                return {
                    **info,
                    "provider": info["provider"] or ("github" if code == 0 else None),
                    "available": code == 0,
                    "default_branch": (repo.get("defaultBranchRef") or {}).get("name", "main"),
                    "issues": code == 0 and repo.get("hasIssuesEnabled", True),
                    # Exact open counts; `gh repo view` counts open pull requests and issues only.
                    "open_pull_requests": (repo.get("pullRequests") or {}).get("totalCount"),
                    "open_issues": (repo.get("issues") or {}).get("totalCount"),
                }
            except HTTPException:
                return {**info, "available": False}
        if view not in ("list", "view", "diff", "checks"):
            raise HTTPException(400, "Unknown pull request view")
        if view == "list" and state not in ("open", "closed", "merged", "all"):
            raise HTTPException(400, "Invalid pull request state")
        if view != "list" and number <= 0:
            raise HTTPException(400, "Select a pull request")
        forge = await self.forge()
        if forge and forge["provider"] != "github":
            async with await self.client(forge) as client:
                return await client.pull_requests(view, number, state, search)
        fields = "number,title,state,isDraft,author,headRefName,headRefOid,baseRefName,url,body,mergeable,reviewDecision"
        if view == "list":
            args = ["pr", "list", "--state", state, "--limit", "50", "--json", fields + ",statusCheckRollup,updatedAt,labels"]
            if search.strip():
                args += ["--search", search.strip()]
        elif view == "view":
            args = ["pr", "view", str(number), "--json", fields + ",comments,reviews,statusCheckRollup,reviewRequests,assignees,labels"]
        elif view == "diff":
            code, output, error = await self.run("pr", "view", str(number), "--json", "headRefOid", program="gh", check=False)
            if code and 'Unknown JSON field: "headRefOid"' not in error:
                raise HTTPException(400, error.strip() or output.strip() or "Git operation failed")
            head_oid = "" if code else (json.loads(output).get("headRefOid") or "")
            _, output, _ = await self.run("pr", "diff", str(number), "--color=never", program="gh")
            return {"diff": output, "headRefOid": head_oid}
        else:
            code, output, error = await self.run("pr", "checks", str(number), "--json", "bucket,completedAt,description,event,link,name,startedAt,state,workflow", program="gh", check=False)
            if code not in (0, 1, 8):
                raise HTTPException(400, error.strip() or "Cannot read checks")
            return {"items": json.loads(output) if output.strip() else []}
        code, output, error = await self.run(*args, program="gh", check=False)
        if code and 'Unknown JSON field: "headRefOid"' in error:
            args = [arg.replace(",headRefOid", "") for arg in args]
            _, output, _ = await self.run(*args, program="gh")
        elif code:
            raise HTTPException(400, error.strip() or output.strip() or "Git operation failed")
        if view == "list":
            # `search` tells the client these items were already searched by GitHub.
            return {"items": json.loads(output), "search": search.strip()}
        pull_request = json.loads(output)
        pull_request["reviewComments"] = await self.review_comments(pull_request["url"], number)
        return pull_request

    async def review_comments(self, url, number):
        """The comments of unresolved review threads, which `gh pr view` leaves out."""
        parts = urlsplit(url)
        owner, name = parts.path.strip("/").split("/")[:2]
        query = (
            "query($owner:String!,$name:String!,$number:Int!){repository(owner:$owner,name:$name){pullRequest(number:$number){"
            "reviewThreads(last:100){nodes{isResolved path line startLine comments(first:50){nodes{id body author{login}}}}}}}}"
        )
        _, output, _ = await self.run(
            "api", "graphql", "--hostname", parts.netloc, "-f", f"query={query}",
            "-f", f"owner={owner}", "-f", f"name={name}", "-F", f"number={number}", program="gh",
        )
        threads = json.loads(output)["data"]["repository"]["pullRequest"]["reviewThreads"]["nodes"]
        return [
            # An outdated thread has no line in the current code.
            {**comment, "path": thread["path"], "line": thread["line"], "startLine": thread["startLine"]}
            for thread in threads
            if not thread["isResolved"]
            for comment in thread["comments"]["nodes"]
        ]

    async def pull_request_action(self, action, number=0, title="", body="", base="", head="", draft=False, method="squash", head_oid: str = ""):
        if not await self.detect():
            raise HTTPException(400, "Not a Git repository")
        head_oid = head_oid.strip().lower()
        if head_oid and not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", head_oid):
            raise HTTPException(400, "Expected a commit hash")
        if action == "create":
            if not title.strip() or not base.strip() or not head.strip():
                raise HTTPException(400, "Enter a title, base branch, and head branch")
            args = ["pr", "create", "--title", title, "--body", body, "--base", base, "--head", head]
            if draft:
                args.append("--draft")
        elif number <= 0:
            raise HTTPException(400, "Select a pull request")
        elif action in ("checkout", "close", "reopen", "ready", "update-branch"):
            args = ["pr", action, str(number)]
        elif action in ("comment", "approve", "request-changes", "review-comment"):
            if action != "approve" and not body.strip():
                raise HTTPException(400, "Enter a comment")
            args = ["pr", "comment", str(number), "--body", body] if action == "comment" else ["pr", "review", str(number), "--" + ("comment" if action == "review-comment" else action), "--body", body]
        elif action == "edit":
            if not title.strip():
                raise HTTPException(400, "Enter a title")
            args = ["pr", "edit", str(number), "--title", title, "--body", body]
        elif action == "merge":
            if method not in ("squash", "merge", "rebase"):
                raise HTTPException(400, "Invalid merge method")
            args = ["pr", "merge", str(number), "--" + method]
        else:
            raise HTTPException(400, "Unknown pull request action")
        forge = await self.forge()
        if forge and forge["provider"] != "github":
            async with await self.client(forge) as client:
                if action != "checkout":
                    return await client.pull_request_action(action, number, title, body, base, head, draft, method, head_oid)
                branch, ref = await client.head(number)
            # A deleted head branch is reported as its ref.
            if branch.startswith(("refs/", "-")):
                branch = ref.removesuffix("/head")
            await self.run("check-ref-format", "--branch", branch)
            await self.run("fetch", "origin", ref)
            code, _, _ = await self.run("show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
            if code:
                await self.run("switch", "-c", branch, "FETCH_HEAD")
            else:
                await self.run("switch", branch)
                await self.run("merge", "--ff-only", "FETCH_HEAD")
            return {"message": ""}
        if head_oid and action == "merge":
            try:
                _, output, _ = await self.run(*args, "--match-head-commit", head_oid, program="gh")
            except HTTPException as exc:
                if "head branch was modified" in exc.detail.lower():
                    raise HTTPException(409, "This pull request changed. Open the Code tab to review the latest commits first.") from exc
                raise
            return {"message": output.strip()}
        if head_oid and action == "approve":
            _, output, _ = await self.run("pr", "view", str(number), "--json", "headRefOid", program="gh")
            if (json.loads(output).get("headRefOid") or "").lower() != head_oid:
                raise HTTPException(409, "This pull request changed. Open the Code tab to review the latest commits first.")
        _, output, _ = await self.run(*args, program="gh")
        return {"message": output.strip()}

    async def issues(self, view="list", number=0, state="open", search=""):
        if not await self.detect():
            raise HTTPException(400, "Not a Git repository")
        fields = "number,title,state,stateReason,author,labels,assignees,url,updatedAt"
        if view == "list":
            if state not in ("open", "closed", "all"):
                raise HTTPException(400, "Invalid issue state")
            args = ["issue", "list", "--state", state, "--limit", "50", "--json", fields]
            if search.strip():
                args += ["--search", search.strip()]
        elif number <= 0:
            raise HTTPException(400, "Select an issue")
        elif view == "view":
            args = ["issue", "view", str(number), "--json", fields + ",body,comments,createdAt"]
        else:
            raise HTTPException(400, "Unknown issue view")
        forge = await self.forge()
        if forge and forge["provider"] != "github":
            async with await self.client(forge) as client:
                return await client.issues(view, number, state, search)
        code, output, error = await self.run(*args, program="gh", check=False)
        if code and 'Unknown JSON field: "stateReason"' in error:
            # Older GitHub CLI releases, such as Debian's, can't report why an issue was closed.
            args = [arg.replace(",stateReason", "") for arg in args]
            _, output, _ = await self.run(*args, program="gh")
        elif code:
            raise HTTPException(400, error.strip() or output.strip() or "Git operation failed")
        # `search` tells the client these items were already searched by GitHub.
        return {"items": json.loads(output), "search": search.strip()} if view == "list" else json.loads(output)

    async def issue_action(self, action, number=0, title="", body="", reason="completed"):
        if not await self.detect():
            raise HTTPException(400, "Not a Git repository")
        if action == "create":
            if not title.strip():
                raise HTTPException(400, "Enter a title")
            args = ["issue", "create", "--title", title, "--body", body]
        elif number <= 0:
            raise HTTPException(400, "Select an issue")
        elif action == "edit":
            if not title.strip():
                raise HTTPException(400, "Enter a title")
            args = ["issue", "edit", str(number), "--title", title, "--body", body]
        elif action == "comment":
            if not body.strip():
                raise HTTPException(400, "Enter a comment")
            args = ["issue", "comment", str(number), "--body", body]
        elif action == "close":
            if reason not in ("completed", "not planned"):
                raise HTTPException(400, "Invalid close reason")
            args = ["issue", "close", str(number), "--reason", reason]
        elif action == "reopen":
            args = ["issue", "reopen", str(number)]
        else:
            raise HTTPException(400, "Unknown issue action")
        if action in ("close", "reopen") and body.strip():
            args += ["--comment", body]
        forge = await self.forge()
        if forge and forge["provider"] != "github":
            async with await self.client(forge) as client:
                return await client.issue_action(action, number, title, body, reason)
        _, output, _ = await self.run(*args, program="gh")
        return {"message": output.strip()}

    async def action(self, action, paths=None, message="", branch="", target=""):
        if not await self.detect():
            raise HTTPException(400, "Not a Git repository")
        paths = [self.file_path(path) for path in (paths or [])]
        pathspecs = [f":(literal){path}" for path in paths]
        if action in ("stage", "unstage", "discard") and not paths:
            raise HTTPException(400, "Select files first")
        if action == "stage":
            args = ["add", "--", *pathspecs]
        elif action == "unstage":
            code, _, _ = await self.run("rev-parse", "--verify", "HEAD", check=False)
            args = ["rm", "--cached", "--", *pathspecs] if code else ["reset", "HEAD", "--", *pathspecs]
        elif action == "discard":
            status = await self.status()
            changed = {}
            for file in status["files"]:
                # A recreated path can appear as both tracked and untracked.
                changed[file["path"]] = changed.get(file["path"], False) or file["status"] != "untracked"
                if file.get("original_path"):
                    changed[file["original_path"]] = True
            if any(path not in changed for path in paths):
                raise HTTPException(400, "Select changed files first")
            # With --untracked-files=all, untracked directories are nested repositories.
            if any(not changed[path] and path.endswith("/") for path in paths):
                raise HTTPException(400, "Cannot discard a nested Git repository; remove it separately")
            tracked = [spec for path, spec in zip(paths, pathspecs) if changed[path]]
            untracked = [spec for path, spec in zip(paths, pathspecs) if not changed[path]]
            if tracked:
                code, _, _ = await self.run("rev-parse", "--verify", "HEAD", check=False)
                if code:
                    await self.run("rm", "-f", "--", *tracked)
                else:
                    await self.run("restore", "--source=HEAD", "--staged", "--worktree", "--", *tracked)
            if untracked:
                await self.run("clean", "-f", "--", *untracked)
            return {"message": ""}
        elif action == "commit":
            if not message.strip():
                raise HTTPException(400, "Enter a commit message")
            args = ["commit", "-m", message]
        elif action == "fetch":
            args = ["fetch"]
        elif action == "pull":
            args = ["pull", "--ff-only"]
        elif action == "push":
            args = ["push"]
        elif action == "publish":
            _, current, _ = await self.run("symbolic-ref", "--short", "HEAD")
            args = ["push", "--set-upstream", "origin", current.strip()]
        elif action in ("checkout", "branch"):
            if not branch or branch.startswith("-"):
                raise HTTPException(400, "Enter a branch name")
            await self.run("check-ref-format", "--branch", branch)
            if action == "branch":
                args = ["switch", "-c", branch]
            else:
                remote, _, _ = await self.run("show-ref", "--verify", f"refs/remotes/{branch}", check=False)
                args = ["switch", "--track", branch] if remote == 0 else ["switch", branch]
        elif action == "worktree":
            if not branch or branch.startswith("-") or not target:
                raise HTTPException(400, "Enter a branch and worktree directory")
            await self.run("check-ref-format", "--branch", branch)
            destination = self.checked_path(self.fs.resolve_path(target, cwd=self.root))
            args = ["worktree", "add", "-b", branch, destination]
        elif action == "rename_branch":
            if not branch or not target or branch.startswith("-") or target.startswith("-"):
                raise HTTPException(400, "Enter valid branch names")
            await self.run("check-ref-format", "--branch", target)
            args = ["branch", "-m", branch, target]
        elif action == "delete_branch":
            if not branch or branch.startswith("-"):
                raise HTTPException(400, "Enter a branch name")
            args = ["branch", "-d", branch]
        elif action == "uncommit":
            args = ["reset", "--soft", "HEAD~1"]
        elif action == "stash":
            args = ["stash", "push", "-u"]
            if message.strip():
                args += ["-m", message]
        elif action == "unstash":
            args = ["stash", "pop"]
        else:
            raise HTTPException(400, "Unknown Git action")
        _, output, _ = await self.run(*args)
        return {"message": output.strip(), **({"path": destination} if action == "worktree" else {})}


if __name__ == "__main__":
    # Count untracked files in one bounded worker under the terminal user's identity.
    counts = {}
    for path in json.load(sys.stdin):
        try:
            if os.path.islink(path):
                data = os.readlink(path).encode()
                counts[path] = data.count(b"\n") + int(bool(data) and not data.endswith(b"\n"))
                continue
            count, last, binary = 0, b"", False
            with open(path, "rb") as source:
                while chunk := source.read(65536):
                    if b"\0" in chunk:
                        binary = True
                        break
                    count += chunk.count(b"\n")
                    last = chunk[-1:]
            counts[path] = None if binary else count + int(bool(last) and last != b"\n")
        except OSError:
            counts[path] = None
    json.dump(counts, sys.stdout)
