"""Read public package metadata and single-file skills without running repository code."""

import json
import re
from time import monotonic
from urllib.parse import quote, urlencode

import httpx

_GITHUB = "https://api.github.com"
_NPM = "https://registry.npmjs.org"
_REPO = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}"
_PART = r"[A-Za-z0-9_.-]{1,128}"
_PACKAGE = r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*"
_VERSION = r"(?:0|[1-9][0-9]*)"
_VERSION = rf"{_VERSION}\.{_VERSION}\.{_VERSION}(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
_SHA = r"[0-9a-f]{40}"
_LIMIT = 8
README_LIMIT = 6000


def _read(url: str, *, accept: str = "application/json", limit: int = 1024 * 1024) -> str:
    # Use a one-shot transport to avoid credentials, cookies, URL logging and redirects.
    deadline = monotonic() + 10
    request = httpx.Request(
        "GET",
        url,
        headers={"Accept": accept, "Accept-Encoding": "identity", "User-Agent": "XNOBrain"},
        extensions={"timeout": httpx.Timeout(5).as_dict()},
    )
    try:
        with httpx.HTTPTransport(trust_env=False) as transport:
            response = transport.handle_request(request)
            try:
                if response.status_code != 200:
                    raise ValueError(f"Public source returned HTTP {response.status_code}.")
                data = bytearray()
                for chunk in response.iter_raw():
                    if monotonic() > deadline or len(data) + len(chunk) > limit:
                        raise ValueError("Public source exceeded the download limit.")
                    data.extend(chunk)
                return data.decode("utf-8")
            finally:
                response.close()
    except (httpx.HTTPError, OSError, UnicodeError) as exc:
        raise ValueError("Could not read the public source.") from exc


def _metadata(url: str, **options) -> dict:
    try:
        value = json.loads(_read(url, **options))
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ValueError("Invalid public metadata.") from exc
    if not isinstance(value, dict):
        raise ValueError("Expected public metadata.")
    return value


def _valid_path(path: str) -> bool:
    parts = path.split("/")
    return len(parts) <= 16 and all(
        part not in (".", "..") and re.fullmatch(_PART, part) for part in parts
    )


def _repository(source: str) -> tuple[str, str, str]:
    source = source.removeprefix("https://github.com/").removeprefix("github:")
    if source.startswith("https://raw.githubusercontent.com/"):
        parts = source.removeprefix("https://raw.githubusercontent.com/").split("/", 2)
        if len(parts) == 3:
            source = f"{parts[0]}/{parts[1]}/blob/{parts[2]}"
    match = re.fullmatch(
        rf"({_REPO})(?:#({_PART})|/(blob|tree)/({_PART})(?:/([a-zA-Z0-9_./-]+))?)?/?",
        source,
    )
    if not match:
        raise ValueError("Provide a public GitHub repository or skill URL.")
    repo, revision, view, ref, path = match.groups()
    repo = repo.removesuffix(".git")
    ref = revision or ref or "HEAD"
    path = (path or "").rstrip("/")
    if not _valid_path(repo) or not _valid_path(ref) or (path and not _valid_path(path)):
        raise ValueError("Invalid GitHub source path.")
    if view == "blob" and path.split("/")[-1] != "SKILL.md":
        raise ValueError("Select a SKILL.md file.")
    return repo, ref, path


def _commit(repo: str, ref: str) -> str:
    if re.fullmatch(_SHA, ref):
        return ref
    sha = _read(
        f"{_GITHUB}/repos/{repo}/commits/{ref}", accept="application/vnd.github.sha"
    ).strip()
    if not re.fullmatch(_SHA, sha):
        raise ValueError("Could not pin GitHub commit.")
    return sha


def _candidate(registry: str, name: str, source: str, url: str, description="") -> dict:
    return {
        "registry": registry,
        "name": name,
        "source": source,
        "url": url,
        "description": description[:240] if isinstance(description, str) else "",
    }


def _skill_listing(repo: str, sha: str, directory: str) -> list[dict]:
    tree = _metadata(f"{_GITHUB}/repos/{repo}/git/trees/{sha}?recursive=1", limit=4 * 1024 * 1024)
    if tree.get("truncated") or not isinstance(tree.get("tree"), list):
        raise ValueError("Provide a direct GitHub SKILL.md URL for this repository.")
    prefix = directory + "/" if directory else ""
    results = []
    for item in tree["tree"]:
        if not isinstance(item, dict) or item.get("mode") not in ("100644", "100755"):
            continue
        path = item.get("path")
        if not isinstance(path, str) or not _valid_path(path):
            continue
        if path != directory and not path.startswith(prefix):
            continue
        if path.split("/")[-1] != "SKILL.md":
            continue
        url = f"https://github.com/{repo}/blob/{sha}/{path}"
        name = path.split("/")[-2] if "/" in path else repo.split("/")[-1]
        results.append(_candidate("github", name, url, url))
        if len(results) == _LIMIT:
            break
    return results


def _search(registry: str, query: str) -> list[dict]:
    npm = registry == "npm"
    if npm:
        url = f"{_NPM}/-/v1/search?" + urlencode({"text": query, "size": _LIMIT})
    else:
        url = f"{_GITHUB}/search/repositories?" + urlencode({"q": query, "per_page": _LIMIT})
    rows = _metadata(url).get("objects" if npm else "items")
    if not isinstance(rows, list):
        raise ValueError("Invalid search response.")
    results = []
    for row in rows[:_LIMIT]:
        if not isinstance(row, dict):
            continue
        package = row.get("package") if npm else row
        if not isinstance(package, dict):
            continue
        name = package.get("name" if npm else "full_name")
        if not isinstance(name, str) or not re.fullmatch(_PACKAGE if npm else _REPO, name):
            continue
        if npm:
            version = package.get("version")
            if not isinstance(version, str) or not re.fullmatch(_VERSION, version):
                continue
            source = f"{name}@{version}"
            url = f"https://www.npmjs.com/package/{name}"
        else:
            source = url = f"https://github.com/{name}"
        results.append(_candidate(registry, name, source, url, package.get("description")))
    return results


def search_sources(kind: str, query: str) -> list[dict]:
    """Return untrusted discovery results. Resolve a selection before installation."""
    if kind not in ("mcp", "skill") or not isinstance(query, str) or len(query) > 512:
        raise ValueError("Invalid capability search.")
    query = query.strip()
    if "/" in query and not query.startswith("@"):
        repo, ref, path = _repository(query)
        url = f"https://github.com/{repo}"
        if kind == "mcp":
            if path:
                raise ValueError("Select a repository root.")
            return [_candidate("github", repo, query, url)]
        return _skill_listing(repo, _commit(repo, ref), path)
    if not re.fullmatch(r"[\w. -]{1,100}", query) and not re.fullmatch(_PACKAGE, query):
        raise ValueError("Provide a short search term or public repository.")
    if kind == "skill":
        return _search("github", f'{query} "SKILL.md" in:name,description,readme')
    try:
        results = _search("npm", f"{query} mcp")
    except ValueError:
        return _search("github", f"{query} mcp")
    try:
        results.extend(_search("github", f"{query} mcp"))
    except ValueError:
        if not results:
            raise
    return results


def _bin(package: dict) -> str:
    entry = package.get("bin")
    if isinstance(entry, dict) and len(entry) == 1:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9._-]*", next(iter(entry))):
            raise ValueError("Invalid npm executable name.")
        entry = next(iter(entry.values()))
    if not isinstance(entry, str) or not _valid_path(entry.removeprefix("./")):
        raise ValueError("Select an npm package with one executable.")
    return entry.removeprefix("./")


def _npm_package(name: str, version: str) -> dict:
    package = _metadata(f"{_NPM}/{quote(name, safe='@')}/{version}")
    actual = package.get("version")
    if (
        package.get("name") != name
        or not isinstance(actual, str)
        or not re.fullmatch(_VERSION, actual)
        or version not in ("latest", actual)
    ):
        raise ValueError("Could not verify npm package version.")
    _bin(package)
    return package


def pinned_mcp_package(value: str) -> bool:
    """Only canonical registry versions and full GitHub commits may reach npx."""
    return bool(re.fullmatch(rf"{_PACKAGE}@{_VERSION}|github:{_REPO}#{_SHA}", value))


def resolve_mcp(source: str) -> str:
    """Pin one executable npm package or repository root."""
    if not isinstance(source, str) or len(source) > 512:
        raise ValueError("Invalid MCP source.")
    match = re.fullmatch(rf"(?:npm:)?({_PACKAGE})(?:@({_VERSION}|latest))?", source)
    if match:
        name, version = match.groups()
        package = _npm_package(name, version or "latest")
        return f"{name}@{package['version']}"
    repo, ref, path = _repository(source)
    if path:
        raise ValueError("Select a repository root.")
    sha = _commit(repo, ref)
    base = f"{_GITHUB}/repos/{repo}/contents"
    package = _metadata(f"{base}/package.json?ref={sha}", accept="application/vnd.github.raw+json")
    executable = _bin(package)
    name, version = package.get("name"), package.get("version")
    if not isinstance(name, str) or not re.fullmatch(_PACKAGE, name):
        raise ValueError("Invalid repository package name.")
    if (
        not source.startswith("github:")
        and isinstance(version, str)
        and re.fullmatch(_VERSION, version)
        and not package.get("private")
    ):
        try:
            published = _npm_package(name, version)
        except ValueError:
            published = {}
        repository = published.get("repository")
        if isinstance(repository, dict):
            repository = repository.get("url")
        if (
            isinstance(repository, str)
            and repository.removeprefix("git+").removesuffix(".git").lower()
            == f"https://github.com/{repo}".lower()
            and published.get("gitHead") == sha
            and _bin(published) == executable
        ):
            return f"{name}@{version}"
    try:
        entry = _metadata(f"{base}/{executable}?ref={sha}")
        built = entry.get("type") == "file" and entry.get("path") == executable
    except ValueError:
        built = False
    if not built:
        hint = f" {name}" if re.fullmatch(_PACKAGE, name) else ""
        raise ValueError(
            "The repository does not contain a built executable. "
            f"Install the published npm package{hint} instead."
        )
    return f"github:{repo}#{sha}"


def mcp_readme(package: str) -> str:
    """README of a resolved package, untrusted and truncated; empty when unavailable."""
    try:
        if package.startswith("github:"):
            repo, sha = package.removeprefix("github:").split("#")
            text = _read(
                f"{_GITHUB}/repos/{repo}/readme?ref={sha}",
                accept="application/vnd.github.raw+json",
                limit=256 * 1024,
            )
        else:
            # Only the packument root carries the README, not the per-version document.
            name = package.rsplit("@", 1)[0]
            text = _metadata(f"{_NPM}/{quote(name, safe='@')}", limit=4 * 1024 * 1024).get("readme")
    except ValueError:
        return ""
    return text[:README_LIMIT] if isinstance(text, str) else ""


def resolve_skill(source: str) -> tuple[str, str]:
    """Retrieve only the selected UTF-8 SKILL.md, pinned to a commit."""
    if not isinstance(source, str) or len(source) > 512:
        raise ValueError("Invalid skill source.")
    repo, ref, path = _repository(source)
    sha = _commit(repo, ref)
    if path.split("/")[-1] != "SKILL.md":
        candidates = _skill_listing(repo, sha, path)
        if len(candidates) != 1:
            raise ValueError("Select one SKILL.md from the repository search results.")
        _, _, path = _repository(candidates[0]["source"])
    content = _read(
        f"{_GITHUB}/repos/{repo}/contents/{path}?ref={sha}",
        accept="application/vnd.github.raw+json",
        limit=256 * 1024,
    )
    if not content.strip() or "\x00" in content:
        raise ValueError("Expected a nonempty text skill.")
    return f"https://github.com/{repo}/blob/{sha}/{path}", content
