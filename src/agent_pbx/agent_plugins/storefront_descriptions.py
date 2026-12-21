"""Read display-only descriptions from a configured plugin's source repository."""
from functools import lru_cache
from pathlib import Path
import re
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

import httpx

from .catalogs import GitSnapshot
from .repository import PluginConflict

MAX_README = 65536
MAX_DESCRIPTION = 4000


def readme_intro(raw: bytes) -> str:
    """Return the introductory section, excluding the document title."""
    text = raw.decode('utf-8', errors='replace').strip()
    chunks: list[str] = []
    started = False
    for line in text.splitlines():
        if re.match(r'^\s*#{1,6}\s+', line):
            if started:
                break
            continue
        if not started and not line.strip():
            continue
        if line.strip():
            started = True
        chunks.append(line)
    return '\n'.join(chunks).strip()[:MAX_DESCRIPTION]


@lru_cache(maxsize=128)
def pinned_readme(url: str, tag: str, commit: str) -> str:
    with TemporaryDirectory(prefix='apbx-store-description-') as directory:
        snapshot = GitSnapshot(Path(directory), url, 'refs/tags/' + tag, expected=commit)
        for filename in ('README.md', 'README.rst', 'README.txt', 'README'):
            try:
                return readme_intro(snapshot.blob(filename, MAX_README))
            except ValueError:
                continue
    return ''


def github_about(url: str) -> str:
    """Read public GitHub About metadata without using daemon credentials."""
    parsed = urlsplit(url)
    if parsed.hostname != 'github.com' or parsed.port not in (None, 443):
        return ''
    parts = parsed.path.removeprefix('/').removesuffix('.git').split('/')
    if len(parts) != 2 or not all(re.fullmatch(r'[A-Za-z0-9_.-]+', part) for part in parts):
        return ''
    try:
        with httpx.Client(trust_env=False, follow_redirects=False, timeout=4) as client:
            response = client.get('https://api.github.com/repos/' + '/'.join(parts), headers={
                'Accept': 'application/vnd.github+json', 'User-Agent': 'Agent-PBX-Plugin-Store',
            })
            response.raise_for_status()
            value = response.json().get('description')
            return value[:MAX_DESCRIPTION].strip() if isinstance(value, str) else ''
    except (httpx.HTTPError, ValueError):
        return ''


def source_descriptions(entry: dict) -> dict[str, str]:
    source = entry['source']
    try:
        readme = pinned_readme(source['url'], source['tag'], source['commit'])
    except (PluginConflict, ValueError, OSError):
        readme = ''
    return {'repository_description': github_about(source['url']), 'readme_description': readme}
