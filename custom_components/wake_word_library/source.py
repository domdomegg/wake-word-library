"""Fetch a wake word from a link."""

import hashlib
import json
import re
from typing import Any
from urllib.parse import quote, urljoin

import aiohttp
from yarl import URL

from .model import (
    MAX_MANIFEST_SIZE,
    MAX_MODEL_SIZE,
    BareModel,
    InvalidModel,
    WakeWordModel,
    bare_model,
    build_model,
    parse_manifest,
)

GITHUB_API = "https://api.github.com"
GITHUB_RAW = "https://raw.githubusercontent.com"
TIMEOUT = aiohttp.ClientTimeout(total=60)
_NAME = r"[A-Za-z0-9_.-]+"
_REPO = re.compile(rf"^https://github\.com/({_NAME})/({_NAME}?)(?:\.git)?/?$")
_BLOB = re.compile(rf"^https://github\.com/({_NAME})/({_NAME})/(?:blob|raw)/(.+)$")


async def fetch(
    session: aiohttp.ClientSession, url: str, limit: int, headers: Any = None
) -> bytes:
    """Download over HTTPS, stopping at a size limit."""
    if URL(url).scheme != "https":
        raise InvalidModel("not_https", url)
    try:
        async with session.get(url, timeout=TIMEOUT, headers=headers) as response:
            if response.url.scheme != "https":
                raise InvalidModel("not_https", str(response.url))
            response.raise_for_status()
            data = b""
            async for chunk in response.content.iter_chunked(65536):
                data += chunk
                if len(data) > limit:
                    raise InvalidModel("too_big", url)
            return data
    except (aiohttp.ClientError, TimeoutError, ValueError) as err:
        raise InvalidModel("cannot_download", f"{url}: {err!r}") from err


async def _github_json(session: aiohttp.ClientSession, path: str) -> Any:
    raw = await fetch(
        session,
        f"{GITHUB_API}/repos/{path}",
        1024 * 1024,
        {"Accept": "application/vnd.github+json"},
    )
    return json.loads(raw)


async def _find_in_repository(
    session: aiohttp.ClientSession, owner: str, repo: str
) -> str:
    """Find the wake word in a repository laid out the way HACS PR 5435 planned.

    One wake word per repository, as custom_wake_words/<name>.json and .tflite,
    or in the root if hacs.json says so. The commit is pinned, so what was
    checked is what gets installed.
    """
    name = f"{owner}/{repo}"
    commit = (await _github_json(session, f"{name}/commits/HEAD"))["sha"]
    raw = f"{GITHUB_RAW}/{name}/{commit}"
    try:
        hacs = json.loads(await fetch(session, f"{raw}/hacs.json", MAX_MANIFEST_SIZE))
    except InvalidModel, ValueError:
        hacs = {}
    in_root = isinstance(hacs, dict) and hacs.get("content_in_root") is True
    folder = "" if in_root else "custom_wake_words"
    try:
        listing = await _github_json(session, f"{name}/contents/{folder}?ref={commit}")
    except InvalidModel as err:
        raise InvalidModel("no_wake_word_in_repository", name) from err
    names = {
        item["name"]
        for item in listing
        if item.get("type") == "file" and item["name"] != "hacs.json"
    }
    manifests = [
        item
        for item in names
        if item.endswith(".json") and f"{item.removesuffix('.json')}.tflite" in names
    ]
    if not manifests:  # a model on its own will do
        manifests = [item for item in names if item.lower().endswith(".tflite")]
    if len(manifests) != 1:
        raise InvalidModel("no_wake_word_in_repository", f"{name}: {sorted(names)}")
    path = f"{folder}/{manifests[0]}" if folder else manifests[0]
    return f"{raw}/{quote(path)}"


async def download(
    session: aiohttp.ClientSession,
    link: str,
    manifest_sha256: str | None = None,
    model_sha256: str | None = None,
) -> WakeWordModel | BareModel:
    """Download and check a model, from a .json or .tflite link or a repository.

    Presets come with hashes, so a file that has changed since is refused.
    """
    link = link.strip()
    manifest_url = link
    if match := _REPO.match(link):
        manifest_url = await _find_in_repository(session, *match.groups())
    elif match := _BLOB.match(link):
        manifest_url = f"{GITHUB_RAW}/{'/'.join(match.groups())}"

    path = URL(manifest_url).path
    if path.lower().endswith(".tflite"):
        data = await fetch(session, manifest_url, MAX_MODEL_SIZE)
        return bare_model(data, path.rpartition("/")[2])

    raw = await fetch(session, manifest_url, MAX_MANIFEST_SIZE)
    if manifest_sha256 and hashlib.sha256(raw).hexdigest() != manifest_sha256:
        raise InvalidModel("changed", manifest_url)
    manifest = parse_manifest(raw)
    data = await fetch(
        session, urljoin(manifest_url, manifest["model"]), MAX_MODEL_SIZE
    )
    if model_sha256 and hashlib.sha256(data).hexdigest() != model_sha256:
        raise InvalidModel("changed", manifest["model"])
    return build_model(manifest, data)
