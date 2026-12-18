"""Read public package metadata and single-file skills without running repository code."""

import ipaddress
import json
import re
from time import monotonic
from typing import Any
from urllib.parse import quote, urlencode, urlsplit

import httpx

_GITHUB = "https://api.github.com"
_RAW_GITHUB = "https://raw.githubusercontent.com"
_NPM = "https://registry.npmjs.org"
_PYPI = "https://pypi.org/pypi"
_REPO = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9_.-]{1,100}"
_PART = r"[A-Za-z0-9_.-]{1,128}"
_PACKAGE = r"(?:@[a-z0-9][a-z0-9._-]*/)?[a-z0-9][a-z0-9._-]*"
_VERSION = r"(?:0|[1-9][0-9]*)"
_VERSION = rf"{_VERSION}\.{_VERSION}\.{_VERSION}(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
_PYPI_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]{0,98}[A-Za-z0-9])?"
_PYPI_VERSION = r"[0-9][0-9A-Za-z.+-]{0,63}"
_SHA = r"[0-9a-f]{40}"
_LIMIT = 8
README_LIMIT = 6000
_SAFE_NPX_FLAGS = {"-y", "--yes", "-q", "--quiet", "--ignore-scripts", "--no-install"}
_SAFE_UVX_FLAGS = {"--isolated", "--no-config", "--refresh", "--offline", "-q", "--quiet"}
_PY_VER = re.compile(r"3\.\d{1,2}")
_SHELL_META = re.compile(r"[;&|`<>]|\$\(|[\x00-\x1f\x7f]")
_PLACEHOLDER_ARG = re.compile(r"<[^>]+>|\{[^}]+\}|\$\{|/path/to/|YOUR_", re.IGNORECASE)
_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
_HEADER_NAME = re.compile(r"[A-Za-z0-9-]{1,64}")
_FORBIDDEN_ENV = {
    "PATH", "HOME", "SHELL", "USER", "LOGNAME", "PWD", "OLDPWD", "IFS", "ENV", "BASH_ENV",
    "TMPDIR", "NODE_OPTIONS", "NODE_PATH", "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP",
}  # fmt: skip
_FORBIDDEN_ENV_PREFIXES = (
    "LD_",
    "DYLD_",
    "NPM_CONFIG_",
    "NODE_",
    "XNOBRAIN_",
    "RUNTIME_",
    "HERMES_",
)


def safe_env_name(name: str) -> bool:
    """True when an env var name is safe to expose for MCP configuration."""
    if not isinstance(name, str) or not _ENV_NAME.fullmatch(name):
        return False
    upper = name.upper()
    return upper not in _FORBIDDEN_ENV and not any(
        upper.startswith(prefix) for prefix in _FORBIDDEN_ENV_PREFIXES
    )


def _read(
    url: str,
    *,
    accept: str = "application/json",
    limit: int = 1024 * 1024,
    method: str = "GET",
) -> str:
    # Use a one-shot transport to avoid credentials, cookies, URL logging and redirects.
    deadline = monotonic() + 10
    request = httpx.Request(
        method,
        url,
        headers={"Accept": accept, "Accept-Encoding": "identity", "User-Agent": "XNOBrain"},
        extensions={"timeout": httpx.Timeout(5).as_dict()},
    )
    try:
        with httpx.HTTPTransport(trust_env=False) as transport:
            response = transport.handle_request(request)
            try:
                if response.status_code != 200:
                    if response.status_code == 403 and url.startswith(_GITHUB):
                        raise ValueError(
                            "GitHub API rate limit reached (HTTP 403). "
                            "Try again later or install the npm package directly."
                        )
                    raise ValueError(f"Public source returned HTTP {response.status_code}.")
                if method == "HEAD":
                    return ""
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


def _git_info_refs_sha(repo: str, ref: str) -> str | None:
    """Resolve HEAD or a branch/tag via Git smart HTTP without consuming GitHub REST quota."""
    try:
        body = _read(
            f"https://github.com/{repo}.git/info/refs?service=git-upload-pack",
            accept="*/*",
            limit=512 * 1024,
        )
    except ValueError:
        return None
    if ref == "HEAD":
        match = re.search(rf"(?:^|\n)(?:0000)?[0-9a-f]{{4}}({_SHA}) HEAD(?:\x00|\n)", body)
        return match.group(1) if match else None
    escaped = re.escape(ref)
    for prefix in ("refs/heads/", "refs/tags/"):
        match = re.search(
            rf"(?:^|\n)(?:0000)?[0-9a-f]{{4}}({_SHA}) {prefix}{escaped}(?:\x00|\n)", body
        )
        if match:
            return match.group(1)
    return None


def _commit(repo: str, ref: str) -> str:
    if re.fullmatch(_SHA, ref):
        return ref
    sha = _git_info_refs_sha(repo, ref)
    if sha and re.fullmatch(_SHA, sha):
        return sha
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


def _normalize_pypi_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name.strip()).lower()


def _pypi_package(name: str, version: str | None = None) -> tuple[str, str]:
    """Verify a PyPI package exists, has a pre-built wheel, and return canonical (name, version)."""
    norm = _normalize_pypi_name(name)
    if not re.fullmatch(_PYPI_NAME, norm):
        raise ValueError("Invalid PyPI package name.")
    ver = version.strip() if isinstance(version, str) and version.strip() else ""
    if ver and not re.fullmatch(_PYPI_VERSION, ver):
        raise ValueError("Invalid PyPI package version.")
    url = f"{_PYPI}/{quote(norm)}/{quote(ver)}/json" if ver else f"{_PYPI}/{quote(norm)}/json"
    data = _metadata(url, limit=2 * 1024 * 1024)
    info = data.get("info")
    if not isinstance(info, dict):
        raise ValueError("Could not verify PyPI package.")
    actual_name = info.get("name")
    actual_ver = info.get("version")
    if (
        not isinstance(actual_name, str)
        or _normalize_pypi_name(actual_name) != norm
        or not isinstance(actual_ver, str)
        or not re.fullmatch(_PYPI_VERSION, actual_ver)
        or (ver and actual_ver != ver)
    ):
        raise ValueError("Could not verify PyPI package version.")
    urls = data.get("urls")
    if not isinstance(urls, list) or not any(
        isinstance(item, dict) and item.get("packagetype") == "bdist_wheel" for item in urls
    ):
        raise ValueError(f"PyPI package {norm}=={actual_ver} does not publish a pre-built wheel.")
    return norm, actual_ver


def _pin_pypi_verified(name: str, version: str | None = None) -> str:
    ver = version if version and re.fullmatch(_PYPI_VERSION, version) else None
    try:
        norm, actual = _pypi_package(name, ver)
    except ValueError:
        if not ver:
            raise
        norm, actual = _pypi_package(name, None)
    return f"pypi:{norm}=={actual}"


def pinned_mcp_package(value: str) -> bool:
    """Only canonical npm versions, PyPI wheel versions, and full GitHub commits may run."""
    return bool(
        re.fullmatch(
            rf"{_PACKAGE}@{_VERSION}|github:{_REPO}#{_SHA}|pypi:[a-z0-9](?:[a-z0-9-]{{0,98}}[a-z0-9])?=={_PYPI_VERSION}",
            value,
        )
    )


def _github_raw(repo: str, sha: str, path: str, *, limit: int = 1024 * 1024) -> str:
    return _read(f"{_RAW_GITHUB}/{repo}/{sha}/{path}", accept="text/plain", limit=limit)


def _github_file_exists(repo: str, sha: str, path: str) -> bool:
    try:
        _read(f"{_RAW_GITHUB}/{repo}/{sha}/{path}", accept="*/*", method="HEAD")
        return True
    except ValueError:
        return False


def _repo_matches_npm(repo: str, published: dict[str, Any]) -> bool:
    repository = published.get("repository")
    if isinstance(repository, dict):
        repository = repository.get("url")
    return (
        isinstance(repository, str)
        and repository.removeprefix("git+").removesuffix(".git").rstrip("/").lower()
        == f"https://github.com/{repo}".lower()
    )


def resolve_mcp(source: str) -> str:
    """Pin one executable npm package, PyPI wheel package, or repository root."""
    if not isinstance(source, str) or len(source) > 512:
        raise ValueError("Invalid MCP source.")
    pypi_match = re.fullmatch(rf"pypi:({_PYPI_NAME})(?:==({_PYPI_VERSION}))?", source)
    if pypi_match:
        name, version = pypi_match.groups()
        norm, actual = _pypi_package(name, version)
        return f"pypi:{norm}=={actual}"
    match = re.fullmatch(rf"(?:npm:)?({_PACKAGE})(?:@({_VERSION}|latest))?", source)
    if match:
        name, version = match.groups()
        package = _npm_package(name, version or "latest")
        return f"{name}@{package['version']}"
    repo, ref, path = _repository(source)
    if path:
        raise ValueError("Select a repository root.")
    sha = _commit(repo, ref)
    package = _metadata(f"{_RAW_GITHUB}/{repo}/{sha}/package.json", accept="text/plain")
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
        if (
            _repo_matches_npm(repo, published)
            and published.get("gitHead") == sha
            and _bin(published) == executable
        ):
            return f"{name}@{version}"
    if not _github_file_exists(repo, sha, executable):
        hint = f" {name}" if re.fullmatch(_PACKAGE, name) else ""
        raise ValueError(
            "The repository does not contain a built executable. "
            f"Install the published npm package{hint} instead."
        )
    return f"github:{repo}#{sha}"


def _safe_https_url(raw: str) -> str:
    if not isinstance(raw, str):
        return ""
    value = raw.strip()
    if not value or len(value) > 512 or _PLACEHOLDER_ARG.search(value):
        return ""
    parts = urlsplit(value)
    if (
        parts.scheme.lower() != "https"
        or not parts.hostname
        or parts.username
        or parts.password
        or parts.query
        or parts.fragment
    ):
        return ""
    host = parts.hostname.lower().rstrip(".")
    if host in {"localhost", "0.0.0.0"} or host.endswith((".local", ".internal")):
        return ""
    try:
        ip = ipaddress.ip_address(host)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
            return ""
    except ValueError:
        if "." not in host:
            return ""
    return value


def _strip_json_comments(text: str) -> str:
    """Strip // line comments outside strings and trailing commas for README JSONC blocks."""
    out: list[str] = []
    in_str = False
    escaped = False
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            while i < n and text[i] != "\n":
                i += 1
            continue
        out.append(ch)
        i += 1
    return re.sub(r",(\s*[}\]])", r"\1", "".join(out))


def _pin_npm_verified(name: str, version: str | None = None) -> str:
    ver = version if version and re.fullmatch(_VERSION, version) else "latest"
    try:
        pkg = _npm_package(name, ver)
    except ValueError:
        if ver == "latest":
            raise
        pkg = _npm_package(name, "latest")
    return f"{name}@{pkg['version']}"


def _collect_safe_env_names(items: Any) -> list[str]:
    names: list[str] = []
    if isinstance(items, dict):
        keys = list(items.keys())
    elif isinstance(items, list):
        keys = [item.get("name") if isinstance(item, dict) else item for item in items]
    else:
        return names
    for key in keys:
        if isinstance(key, str) and safe_env_name(key) and key not in names:
            names.append(key)
            if len(names) >= 16:
                break
    return names


def _extract_server_json_args(entry: dict[str, Any]) -> list[str]:
    args: list[str] = []
    for arg_spec in entry.get("packageArguments") or []:
        if not isinstance(arg_spec, dict) or arg_spec.get("isRequired") is False:
            continue
        val = arg_spec.get("value")
        if (
            isinstance(val, str)
            and val
            and len(val) <= 512
            and not _SHELL_META.search(val)
            and not _PLACEHOLDER_ARG.search(val)
        ):
            if arg_spec.get("type") == "named" and isinstance(arg_spec.get("name"), str):
                flag = arg_spec["name"].strip()
                if flag and not _SHELL_META.search(flag) and len(args) + 2 <= 16:
                    args.extend([flag, val])
            elif len(args) < 16:
                args.append(val)
    return args


def _parse_server_json(repo: str, sha: str, raw: str) -> tuple[dict[str, Any] | None, list[str]]:
    """Resolve an Official MCP Registry server.json into a verified stdio (npm/pypi) or remote spec."""
    try:
        doc = json.loads(raw)
    except (json.JSONDecodeError, RecursionError):
        return None, []
    if not isinstance(doc, dict):
        return None, []
    title = str(doc.get("title") or "").strip()[:120]
    desc = str(doc.get("description") or "").strip()[:200]
    unsupported: list[str] = []
    pypi_spec: dict[str, Any] | None = None

    packages = doc.get("packages")
    if isinstance(packages, list):
        for entry in packages:
            if not isinstance(entry, dict):
                continue
            reg = str(entry.get("registryType") or entry.get("registry_type") or "").lower()
            transport = entry.get("transport")
            ttype = (
                str(transport.get("type") or "").lower()
                if isinstance(transport, dict)
                else str(transport or "stdio").lower()
            )
            if ttype and ttype != "stdio":
                continue
            ident = str(entry.get("identifier") or entry.get("name") or "").strip()
            ver = str(entry.get("version") or doc.get("version") or "").strip()
            if reg == "npm":
                if not re.fullmatch(_PACKAGE, ident):
                    continue
                try:
                    pinned = _pin_npm_verified(ident, ver)
                except ValueError:
                    continue
                return (
                    {
                        "transport": "stdio",
                        "package": pinned,
                        "url": "",
                        "header": "",
                        "args": _extract_server_json_args(entry),
                        "env": _collect_safe_env_names(entry.get("environmentVariables")),
                        "detected_from": "github_server_json",
                        "title": title,
                        "description": desc,
                        "repository": f"https://github.com/{repo}",
                        "commit": sha,
                    },
                    unsupported,
                )
            if reg == "pypi" and pypi_spec is None:
                if not re.fullmatch(_PYPI_NAME, ident):
                    continue
                try:
                    pinned = _pin_pypi_verified(ident, ver)
                except ValueError:
                    continue
                pypi_spec = {
                    "transport": "stdio",
                    "package": pinned,
                    "url": "",
                    "header": "",
                    "args": _extract_server_json_args(entry),
                    "env": _collect_safe_env_names(entry.get("environmentVariables")),
                    "detected_from": "github_server_json",
                    "title": title,
                    "description": desc,
                    "repository": f"https://github.com/{repo}",
                    "commit": sha,
                }
                continue
            if reg and reg not in unsupported:
                unsupported.append(reg)

    if pypi_spec is not None:
        return pypi_spec, unsupported

    remotes = doc.get("remotes")
    if isinstance(remotes, list):
        for remote in remotes:
            if not isinstance(remote, dict):
                continue
            url = _safe_https_url(str(remote.get("url") or ""))
            if not url:
                continue
            header = ""
            for hdr in remote.get("headers") or []:
                if isinstance(hdr, dict):
                    hname = str(hdr.get("name") or "").strip()
                    if _HEADER_NAME.fullmatch(hname):
                        header = hname
                        break
            return (
                {
                    "transport": "http",
                    "package": "",
                    "url": url,
                    "header": header or "Authorization",
                    "args": [],
                    "env": [],
                    "detected_from": "github_server_json",
                    "title": title,
                    "description": desc,
                    "repository": f"https://github.com/{repo}",
                    "commit": sha,
                },
                unsupported,
            )
    return None, unsupported


def _parse_npx_args(raw_args: Any) -> tuple[str, list[str]] | None:
    if not isinstance(raw_args, list) or not raw_args:
        return None
    tokens = [str(item) for item in raw_args if isinstance(item, str) and item.strip()]
    idx = 0
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok in _SAFE_NPX_FLAGS:
            idx += 1
            continue
        if tok.startswith("-"):
            return None
        break
    if idx >= len(tokens):
        return None
    pkg_match = re.fullmatch(rf"(?:npm:)?({_PACKAGE})(?:@({_VERSION}|latest))?", tokens[idx])
    if not pkg_match:
        return None
    pkg_name, pkg_ver = pkg_match.groups()
    try:
        pinned = _pin_npm_verified(pkg_name, pkg_ver)
    except ValueError:
        return None
    extra: list[str] = []
    for arg in tokens[idx + 1 :]:
        if _PLACEHOLDER_ARG.search(arg):
            continue
        if len(arg) > 512 or _SHELL_META.search(arg):
            return None
        extra.append(arg)
        if len(extra) >= 16:
            break
    return pinned, extra


def _parse_uvx_args(raw_args: Any) -> tuple[str, list[str]] | None:
    if not isinstance(raw_args, list) or not raw_args:
        return None
    tokens = [str(item) for item in raw_args if isinstance(item, str) and item.strip()]
    idx = 0
    from_spec = ""
    while idx < len(tokens):
        tok = tokens[idx]
        if tok == "--":
            idx += 1
            break
        if tok in _SAFE_UVX_FLAGS:
            idx += 1
            continue
        if (
            tok in {"-p", "--python"}
            and idx + 1 < len(tokens)
            and _PY_VER.fullmatch(tokens[idx + 1])
        ):
            idx += 2
            continue
        if tok == "--from" and idx + 1 < len(tokens) and not from_spec:
            from_spec = tokens[idx + 1]
            idx += 2
            continue
        if tok.startswith("-"):
            return None
        break
    pkg_token = from_spec or (tokens[idx] if idx < len(tokens) else "")
    if not pkg_token:
        return None
    pkg_match = re.fullmatch(rf"({_PYPI_NAME})(?:==({_PYPI_VERSION}))?", pkg_token)
    if not pkg_match:
        return None
    pkg_name, pkg_ver = pkg_match.groups()
    try:
        pinned = _pin_pypi_verified(pkg_name, pkg_ver)
    except ValueError:
        return None
    rest_start = idx + 1 if not from_spec else idx
    if from_spec and rest_start < len(tokens):
        cand = _normalize_pypi_name(tokens[rest_start])
        norm = _normalize_pypi_name(pkg_name)
        if cand == norm or norm.startswith(f"{cand}-"):
            rest_start += 1
    extra: list[str] = []
    for arg in tokens[rest_start:]:
        if _PLACEHOLDER_ARG.search(arg):
            continue
        if len(arg) > 512 or _SHELL_META.search(arg):
            return None
        extra.append(arg)
        if len(extra) >= 16:
            break
    return pinned, extra


def _parse_readme_mcp(
    repo: str, sha: str, markdown: str
) -> tuple[dict[str, Any] | None, list[str]]:
    """Extract a verified npx, uvx, or HTTPS MCP server entry from README mcpServers blocks."""
    stdio_candidate: dict[str, Any] | None = None
    uvx_candidate: dict[str, Any] | None = None
    http_candidate: dict[str, Any] | None = None
    unsupported: list[str] = []

    for block in re.findall(r"```(?:json|jsonc)?\s*(\{[\s\S]*?\})\s*```", markdown):
        if '"mcpServers"' not in block and '"servers"' not in block:
            continue
        try:
            obj = json.loads(_strip_json_comments(block))
        except (json.JSONDecodeError, RecursionError):
            continue
        if not isinstance(obj, dict):
            continue
        servers = obj.get("mcpServers") or obj.get("servers")
        if not isinstance(servers, dict):
            continue
        for srv_key, cfg in servers.items():
            if not isinstance(cfg, dict):
                continue
            cmd = str(cfg.get("command") or "").strip().lower()
            if cmd == "npx" and stdio_candidate is None:
                parsed = _parse_npx_args(cfg.get("args"))
                if parsed:
                    pinned, extra_args = parsed
                    stdio_candidate = {
                        "transport": "stdio",
                        "package": pinned,
                        "url": "",
                        "header": "",
                        "args": extra_args,
                        "env": _collect_safe_env_names(cfg.get("env")),
                        "detected_from": "github_readme",
                        "suggested_name": str(srv_key or "").strip(),
                        "title": "",
                        "description": "",
                        "repository": f"https://github.com/{repo}",
                        "commit": sha,
                    }
                    return stdio_candidate, unsupported
            elif cmd == "uvx" and uvx_candidate is None:
                parsed = _parse_uvx_args(cfg.get("args"))
                if parsed:
                    pinned, extra_args = parsed
                    uvx_candidate = {
                        "transport": "stdio",
                        "package": pinned,
                        "url": "",
                        "header": "",
                        "args": extra_args,
                        "env": _collect_safe_env_names(cfg.get("env")),
                        "detected_from": "github_readme",
                        "suggested_name": str(srv_key or "").strip(),
                        "title": "",
                        "description": "",
                        "repository": f"https://github.com/{repo}",
                        "commit": sha,
                    }
            elif cmd and cmd not in {"npx", "uvx"}:
                if cmd not in unsupported:
                    unsupported.append(cmd)
            raw_url = cfg.get("url") or cfg.get("serverUrl") or ""
            if http_candidate is None and isinstance(raw_url, str):
                url = _safe_https_url(raw_url)
                if url:
                    header = "Authorization"
                    headers = cfg.get("headers")
                    if isinstance(headers, dict):
                        for hname in headers:
                            if isinstance(hname, str) and _HEADER_NAME.fullmatch(hname):
                                header = hname
                                break
                    http_candidate = {
                        "transport": "http",
                        "package": "",
                        "url": url,
                        "header": header,
                        "args": [],
                        "env": [],
                        "detected_from": "github_readme",
                        "suggested_name": str(srv_key or "").strip(),
                        "title": "",
                        "description": "",
                        "repository": f"https://github.com/{repo}",
                        "commit": sha,
                    }

    return stdio_candidate or uvx_candidate or http_candidate, unsupported


def resolve_mcp_spec(source: str) -> dict[str, Any]:
    """Resolve an npm, PyPI, or GitHub MCP source into a verified preview/install spec.

    For GitHub repositories, inspects server.json, README.md mcpServers blocks,
    and package.json via raw.githubusercontent.com + Git HTTP without hitting
    GitHub's 60 req/hr unauthenticated REST API rate limit.
    """
    if not isinstance(source, str) or len(source) > 512:
        raise ValueError("Invalid MCP source.")
    if source.startswith("pypi:"):
        pinned = resolve_mcp(source)
        return {
            "source": source,
            "transport": "stdio",
            "package": pinned,
            "url": "",
            "header": "",
            "args": [],
            "env": [],
            "detected_from": "pypi",
            "title": "",
            "description": "",
            "repository": "",
            "commit": "",
        }
    npm_match = re.fullmatch(rf"(?:npm:)?({_PACKAGE})(?:@({_VERSION}|latest))?", source)
    if npm_match:
        pinned = resolve_mcp(source)
        return {
            "source": source,
            "transport": "stdio",
            "package": pinned,
            "url": "",
            "header": "",
            "args": [],
            "env": [],
            "detected_from": "npm",
            "title": "",
            "description": "",
            "repository": "",
            "commit": "",
        }

    repo, ref, path = _repository(source)
    if path:
        raise ValueError("Select a repository root.")
    sha = _commit(repo, ref)

    # Explicit github: prefix prefers running the committed executable directly from the repo.
    if source.startswith("github:"):
        pinned = resolve_mcp(source)
        return {
            "source": source,
            "transport": "stdio",
            "package": pinned,
            "url": "",
            "header": "",
            "args": [],
            "env": [],
            "detected_from": "github_package_json",
            "title": "",
            "description": "",
            "repository": f"https://github.com/{repo}",
            "commit": sha,
        }

    unsupported: list[str] = []

    # 1. Official MCP Registry manifest (server.json)
    try:
        server_json_raw = _github_raw(repo, sha, "server.json", limit=256 * 1024)
    except ValueError:
        server_json_raw = ""
    if server_json_raw:
        spec, unsup = _parse_server_json(repo, sha, server_json_raw)
        unsupported.extend(unsup)
        if spec:
            return {"source": source, **spec}

    # 2. README.md mcpServers JSON configuration blocks
    readme_raw = ""
    for readme_name in ("README.md", "readme.md"):
        try:
            readme_raw = _github_raw(repo, sha, readme_name, limit=256 * 1024)
            break
        except ValueError:
            continue
    if readme_raw:
        spec, unsup = _parse_readme_mcp(repo, sha, readme_raw)
        for item in unsup:
            if item not in unsupported:
                unsupported.append(item)
        if spec:
            return {"source": source, **spec}

    # 3. Root package.json (npm match or committed executable)
    pkg_hint = ""
    try:
        package = _metadata(f"{_RAW_GITHUB}/{repo}/{sha}/package.json", accept="text/plain")
        executable = _bin(package)
        name = package.get("name")
        if isinstance(name, str) and re.fullmatch(_PACKAGE, name):
            pkg_hint = name
            if not package.get("private"):
                try:
                    published = _npm_package(name, "latest")
                except ValueError:
                    published = {}
                if _repo_matches_npm(repo, published):
                    return {
                        "source": source,
                        "transport": "stdio",
                        "package": f"{name}@{published['version']}",
                        "url": "",
                        "header": "",
                        "args": [],
                        "env": [],
                        "detected_from": "github_package_json",
                        "title": "",
                        "description": str(package.get("description") or "").strip()[:200],
                        "repository": f"https://github.com/{repo}",
                        "commit": sha,
                    }
            if _github_file_exists(repo, sha, executable):
                return {
                    "source": source,
                    "transport": "stdio",
                    "package": f"github:{repo}#{sha}",
                    "url": "",
                    "header": "",
                    "args": [],
                    "env": [],
                    "detected_from": "github_package_json",
                    "title": "",
                    "description": str(package.get("description") or "").strip()[:200],
                    "repository": f"https://github.com/{repo}",
                    "commit": sha,
                }
    except ValueError:
        pass

    if pkg_hint:
        raise ValueError(
            "The repository does not contain a built executable. "
            f"Install the published npm package {pkg_hint} instead."
        )
    if unsupported:
        runtimes = ", ".join(unsupported[:3])
        raise ValueError(
            f"This repository only documents {runtimes} setup, "
            "which is not supported for direct STDIO install."
        )
    raise ValueError(
        "Could not find a supported npx or HTTPS MCP configuration in this repository."
    )


def mcp_readme(package: str) -> str:
    """README of a resolved package, untrusted and truncated; empty when unavailable."""
    try:
        if package.startswith("pypi:"):
            name = package.removeprefix("pypi:").partition("==")[0]
            info = _metadata(f"{_PYPI}/{quote(name)}/json", limit=2 * 1024 * 1024).get("info")
            text = info.get("description") if isinstance(info, dict) else ""
        elif package.startswith("github:"):
            repo, sha = package.removeprefix("github:").split("#")
            try:
                text = _read(
                    f"{_GITHUB}/repos/{repo}/readme?ref={sha}",
                    accept="application/vnd.github.raw+json",
                    limit=256 * 1024,
                )
            except ValueError:
                text = _github_raw(repo, sha, "README.md", limit=256 * 1024)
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
