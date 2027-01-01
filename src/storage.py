import json
import os
import tempfile
from pathlib import Path
from typing import Any


def atomic_write_json(path: Path, data: Any, indent: int = 4, ensure_ascii: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)

    fd, temp_path = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )

    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, indent=indent, ensure_ascii=ensure_ascii)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
    finally:
        try:
            if os.path.exists(temp_path):
                os.remove(temp_path)
        except OSError:
            pass


def cleanup_temporary_files() -> None:
    """Safely cleans up stale sockets, temp files, and prunes old logs on startup."""
    import glob
    import time
    
    # 1. Clean stale MPV IPC sockets older than 1 hour or unlinked
    try:
        tmp_dir = tempfile.gettempdir()
        now = time.time()
        for sock in glob.glob(os.path.join(tmp_dir, "ani_mpv_*.sock")):
            try:
                if now - os.path.getmtime(sock) > 3600:
                    os.remove(sock)
            except OSError:
                pass
    except Exception:
        pass

    # 2. Clean orphaned .tmp database files
    try:
        db_dir = Path.home() / ".ani-cli-arabic" / "database"
        if db_dir.exists():
            for tmp_file in db_dir.glob(".*.tmp"):
                try:
                    if time.time() - tmp_file.stat().st_mtime > 3600:
                        os.remove(tmp_file)
                except OSError:
                    pass
    except Exception:
        pass

    # 3. Prune old log files (keep latest 20)
    try:
        log_dir = Path.home() / ".ani-cli-arabic" / "logs"
        if log_dir.exists():
            log_files = sorted(log_dir.glob("*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old_log in log_files[20:]:
                try:
                    old_log.unlink(missing_ok=True)
                except OSError:
                    pass
    except Exception:
        pass
def provider_id(value):
    from .providers.manager import ProviderManager

    name = str(value or "").strip().casefold()
    if not name:
        return ""
    for provider in ProviderManager.list_providers():
        if name in (provider["name"].casefold(), provider["id"]):
            return provider["id"]
    return ProviderManager.canonical_id(name)


def library_key(anime_id, provider):
    return json.dumps([provider_id(provider), str(anime_id)], ensure_ascii=False)


def load_library(path, legacy_paths, normalize, scalar_field):
    source = path if path.exists() else next(iter(legacy_paths), None)
    if source is None:
        return {}
    try:
        raw = json.loads(source.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        raw = None

    entries = {}
    if isinstance(raw, list):
        rows = ((item.get("anime_id") or item.get("id"), item)
                for item in raw if isinstance(item, dict))
    elif isinstance(raw, dict):
        rows = raw.items()
    else:
        rows = ()

    migrated = source != path or not isinstance(raw, dict)
    for key, item in rows:
        if isinstance(item, (str, int, float)):
            item = {"title": str(key), scalar_field: str(item)}
        if not isinstance(item, dict) or key is None:
            migrated = True
            continue
        aid = str(item.get("anime_id", key))
        provider = provider_id(item.get("provider"))
        identity = library_key(aid, provider)
        migrated |= identity != key
        entries[identity] = dict(normalize(item), anime_id=aid, provider=provider)

    if migrated:
        if source == path:
            backup = path.with_suffix(".pre-migration.json")
            if not backup.exists():
                atomic_write_bytes(backup, path.read_bytes())
        if entries:
            atomic_write_json(path, entries)
    return entries


def atomic_write_bytes(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as handle:
        handle.write(data)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(handle.name, path)
