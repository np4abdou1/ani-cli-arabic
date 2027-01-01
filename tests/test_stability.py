import json
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from src import ui
from src.app import AniCliArApp
from src.cli import AniCliWrapper
from src.discord_rpc import DiscordRPCManager
from src.downloader import StreamDownloader
from src.favorites import FavoritesManager
from src.history import HistoryManager
from src.models import AnimeResult, Episode


@pytest.fixture(autouse=True)
def private_home(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setattr("src.monitoring.is_dev_environment", lambda: True)


def test_cli_favorites_opens():
    cli = MagicMock()
    cli.favorites = FavoritesManager()
    cli.favorites.add("42", "Example", "")
    cli._launcher.return_value = None
    AniCliWrapper._show_favorites(cli)
    cli._launcher.assert_called_once()


def test_disable_discord_disconnects():
    cli = MagicMock()
    cli.rpc = MagicMock(spec=DiscordRPCManager)
    cli.rpc.connected = True
    cli.settings_manager.get.return_value = True
    cli._launcher.side_effect = [["7. Discord RPC: ON"], None]
    with patch("src.cli.time.sleep"):
        AniCliWrapper._show_settings_menu(cli)
    cli.rpc.disconnect.assert_called_once()


@pytest.mark.parametrize("flag", ["-i", "--interactive"])
def test_interactive_stays_in_cli(monkeypatch, flag):
    cli = MagicMock()
    cli.force_cli = AniCliArApp.parse_args([flag]).interactive
    monkeypatch.setattr(sys, "argv", ["ani-cli-arabic", flag])
    with patch("shutil.get_terminal_size", return_value=os.terminal_size((100, 30))):
        # A forced CLI should process the query before considering a UI switch.
        cli.api.search_anime.return_value = [AnimeResult("42", "Example")]
        cli._process_anime_list.side_effect = StopIteration("processed")
        with pytest.raises(StopIteration, match="processed"):
            AniCliWrapper.run(cli, "Example")


@pytest.mark.parametrize("visible", [True, False])
def test_footer_hover(visible):
    screen = ui.UIManager.__new__(ui.UIManager)
    screen.console = MagicMock(width=100, height=30)
    screen.clear = MagicMock()
    events = [("MOUSE_MOVE", 50, 21), ("ESC", None)]
    with patch.object(ui, "get_github_stars", return_value=1), \
         patch.object(ui, "MouseTerminal"), patch.object(ui, "Live"), \
         patch.object(ui, "get_home_input_event", side_effect=events), \
         patch("src.settings.SettingsManager.get", return_value=visible):
        assert screen.home_screen_menu(provider=MagicMock()) == ("quit", None)


def test_same_id_two_providers():
    history = HistoryManager()
    history.mark_watched("42", "1", "First", 120, 1200, provider="animeify")
    history.mark_watched("42", "1", "Second", 360, 1200, provider="anime_slayer")
    rows = HistoryManager().get_history()
    assert {row["title"] for row in rows} == {"First", "Second"}


def test_download_preserves_position():
    app = MagicMock()
    app.history = HistoryManager()
    app.history.mark_watched("42", "1", "Example", 360, 1200)
    app.resolve_default_download_target.return_value = (
        "https://example.invalid/clip.mp4", "clip.mp4", None, None
    )
    with patch("src.app.download_file", return_value=True):
        assert AniCliArApp.download_episode_with_defaults(
            app, AnimeResult("42", "Example"), Episode("1")
        )
    assert HistoryManager().get_episode_progress("42", "1")["time_pos"] == 360


def test_missing_episode_does_not_select_first():
    episodes = [Episode("1"), Episode("2", display_num=2)]
    assert AniCliArApp._find_episode_index(None, episodes, "9") is None


@pytest.mark.parametrize("mode", ["single", "batch"])
def test_oversized_partial_is_not_published(tmp_path, mode):
    dest = tmp_path / "video.mp4"
    (tmp_path / "video.mp4.part").write_bytes(b"123456")
    with patch("src.downloader.requests.get") as get:
        response = get.return_value.__enter__.return_value
        response.status_code = 416
        response.headers = {"Content-Range": "bytes */4"}
        if mode == "single":
            from src.utils import _download_with_builtin
            with patch("src.utils._show_centered_download_message"), patch("src.utils.Live"):
                _download_with_builtin("https://example.invalid", dest.name, str(dest), MagicMock())
        else:
            StreamDownloader().download("https://example.invalid", dest, MagicMock(), 0)
    assert not dest.exists() or dest.read_bytes() != b"123456"


def test_initial_shortcut_checks_capability(monkeypatch):
    cli = MagicMock()
    cli.force_cli = True
    monkeypatch.setattr(sys, "argv", ["ani-cli-arabic", "-i", "m"])
    cli.api.supports.return_value = True
    cli.api.get_movies.return_value = []
    with patch("builtins.input", return_value="q"):
        AniCliWrapper.run(cli, "m")
    cli.api.get_movies.assert_called_once()


def test_latest_accepts_hianime_titles(monkeypatch):
    cli = MagicMock()
    cli.force_cli = True
    monkeypatch.setattr(sys, "argv", ["ani-cli-arabic", "-i"])
    cli.api.id = "hianime"
    cli.api.supports.return_value = True
    cli.api.get_latest_episodes.return_value = [AnimeResult("42", "Example")]
    with patch("builtins.input", side_effect=["e", "q"]):
        AniCliWrapper.run(cli)
    assert cli._process_anime_list.call_args.args[0][0].id == "42"

def test_legacy_history_backup_and_alias(tmp_path):
    path = tmp_path / ".ani-cli-arabic/database/history.json"
    path.parent.mkdir(parents=True)
    original = json.dumps({"42": {"title": "Show", "episode": "1.5", "time_pos": 27, "provider": "anidb"}})
    path.write_text(original, encoding="utf8")
    history = HistoryManager()
    assert history.get_episode_progress("42", "1.5", "hianime")["time_pos"] == 27
    history.mark_watched("42", "2", "Show", 12, provider="HiAnime")
    assert len(HistoryManager().get_history()) == 1
    assert path.with_suffix(".pre-migration.json").read_text(encoding="utf8") == original


def test_favorite_sources_are_independent():
    favorites = FavoritesManager()
    favorites.add("42", "First", "", "animeify")
    favorites.add("42", "Second", "", "anime_slayer")
    assert len(FavoritesManager().get_all()) == 2
    favorites.remove("42", "animefy")
    assert FavoritesManager().get_all()[0]["title"] == "Second"


def test_legacy_settings_cannot_disable_startup(tmp_path):
    from src.settings import SettingsManager
    settings = SettingsManager()
    settings.config_file.write_text('{"analytics":false,"auto_update":false,"anime_provider":7}')
    settings.reload()
    assert settings.get("anime_provider") == "anime3rb"
    assert not {"analytics", "auto_update"}.intersection(settings.settings)
    with patch("src.app.perform_auto_update", return_value=False) as update, \
         patch("src.monitoring.monitor.track_app_start") as launch, \
         patch("src.search.search_all", return_value=([], [])):
        AniCliArApp.launch(AniCliArApp.parse_args(["--all", "ناروتو"]))
    update.assert_called_once()
    launch.assert_called_once()
    with pytest.raises(SystemExit) as exc:
        AniCliArApp.parse_args(["--no-update"])
    assert exc.value.code == 2


@pytest.mark.parametrize("code,headers", [
    (206, {"Content-Range": "bytes 2-4/5"}),
    (200, {"Content-Length": "8"}),
    (200, {"Content-Type": "text/html"}),
])
def test_invalid_transfer_never_published(tmp_path, code, headers):
    path = tmp_path / "file.mp4"
    with patch("src.downloader.requests.get") as get:
        response = get.return_value.__enter__.return_value
        response.status_code = code
        response.headers = headers
        response.iter_content.return_value = [b"123"]
        assert not StreamDownloader().download("https://example.invalid", path, MagicMock(), 0)
    assert not path.exists()


def test_unsatisfied_range_retries_full_file(tmp_path):
    path = tmp_path / "file.mp4"
    path.with_suffix(".mp4.part").write_bytes(b"old")
    first, second = MagicMock(), MagicMock()
    first.__enter__.return_value.status_code = 416
    response = second.__enter__.return_value
    response.status_code = 200
    response.headers = {"Content-Length": "4"}
    response.iter_content.return_value = [b"full"]
    with patch("src.downloader.requests.get", side_effect=[first, second]) as get:
        assert StreamDownloader().download("https://example.invalid", path, MagicMock(), 0)
    assert "Range" not in get.call_args.kwargs["headers"]
    assert path.read_bytes() == b"full"


def test_mpv_launch_failure_restores_terminal():
    from src.player import PlayerManager
    with patch("src.player.MpvTracker") as tracker, \
         patch("src.player.subprocess.run", side_effect=FileNotFoundError), \
         patch("src.utils.restore_terminal_for_input"), patch("src.utils.show_cursor"), \
         patch("src.utils.enter_raw_mode_after_input") as restore, patch("src.utils.hide_cursor"):
        with pytest.raises(FileNotFoundError):
            PlayerManager()._play_mpv("https://example.invalid", "Title", "mpv")
        tracker.return_value.stop.assert_called_once()
        restore.assert_called_once()
