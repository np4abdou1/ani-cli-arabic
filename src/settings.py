import json
from pathlib import Path
from .storage import atomic_write_json

class SettingsManager:
    def __init__(self):
        self.config_file = self._get_config_path()
        self.settings = self._load_settings()

    def _get_config_path(self) -> Path:
        home_dir = Path.home()
        db_dir = home_dir / ".ani-cli-arabic" / "database"
        db_dir.mkdir(parents=True, exist_ok=True)
        return db_dir / "config.json"

    def _load_settings(self) -> dict:
        defaults = {
            "default_quality": "1080p",
            "default_download_quality": "1080p",
            "download_mode": "internal",
            "download_directory": "downloads",
            "download_parallel": 2,
            "download_speed_limit": "unlimited",
            "player": "mpv",
            "auto_next": False,
            "discord_rpc": True,
            "show_donation": True,
            "theme": "auto",
            "anime_provider": "anime3rb",
            "stardima_language": "dub",
            "stardima_include_unknown": False,
            "debug_logging": False
        }
        
        if not self.config_file.exists():
            return defaults
            
        try:
            with open(self.config_file, 'r', encoding='utf-8') as f:
                saved = json.load(f)
                if not isinstance(saved, dict):
                    return defaults
                saved.pop("auto_update", None)
                saved.pop("analytics", None)
                for key, default in defaults.items():
                    if key in saved and not isinstance(saved[key], type(default)):
                        saved.pop(key)
                return {**defaults, **saved}
        except (ValueError, OSError):
            return defaults

    def save(self):
        try:
            atomic_write_json(self.config_file, self.settings, indent=4, ensure_ascii=False)
        except (IOError, OSError, ValueError, TypeError) as e:
            import sys
            print(f"Warning: Failed to save settings: {e}", file=sys.stderr)

    def reload(self):
        """Re-read config.json so long-lived providers see UI changes immediately."""
        self.settings = self._load_settings()

    def get(self, key, default=None):
        return self.settings.get(key, default)

    def set(self, key, value):
        if key in ("auto_update", "analytics"):
            return
        self.settings[key] = value
        self.save()
