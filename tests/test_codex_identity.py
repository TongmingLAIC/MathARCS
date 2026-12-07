"""Credential isolation checks use only synthetic temporary Codex profiles."""

import os
import stat
import subprocess
import tomllib

import pytest

from matharcs.config import BackendConfig
from matharcs.providers.codex import NativeWorkBackend
from matharcs.providers.identity import CatalogIdentity, CodexIdentity
from matharcs.web.model_directory import codex_models


@pytest.fixture
def personal_profile(tmp_path, monkeypatch):
    user_home = tmp_path / "user"
    personal = user_home / ".codex"
    personal.mkdir(parents=True)
    (personal / "auth.json").write_text('{"tokens":"synthetic-personal-credentials"}\n')
    (personal / "config.toml").write_text('cli_auth_credentials_store = "keyring"\n')
    monkeypatch.setenv("HOME", str(user_home))
    monkeypatch.setenv("CODEX_HOME", str(personal))
    yield personal
    assert (personal / "auth.json").read_text() == '{"tokens":"synthetic-personal-credentials"}\n'
    assert (personal / "config.toml").read_text() == 'cli_auth_credentials_store = "keyring"\n'


def test_new_profile_neither_imports_nor_mutates_personal_state(tmp_path, personal_profile):
    identity = CodexIdentity(tmp_path / "workspace")
    profile = identity.prepare()
    assert profile == tmp_path / "workspace" / ".matharcs" / "codex-home"
    assert profile.is_dir() and not list(profile.iterdir())
    assert stat.S_IMODE(profile.stat().st_mode) == 0o700
    profile.chmod(0o755)
    assert identity.prepare() == profile
    assert stat.S_IMODE(profile.stat().st_mode) == 0o700


def test_child_environment_is_private_without_mutating_parent(tmp_path, personal_profile, monkeypatch):
    excluded = (
        "OPENAI_API_KEY", "CODEX_API_KEY", "CODEX_AUTH_TOKEN", "CODEX_ACCESS_TOKEN",
        "OPENAI_BASE_URL", "OPENAI_IDENTITY_TOKEN_FILE", "OPENAI_WORKLOAD_IDENTITY_PROVIDER",
    )
    for key in excluded:
        monkeypatch.setenv(key, "synthetic-inherited-value")
    monkeypatch.setenv("CODEX_SQLITE_HOME", str(personal_profile / "sqlite"))
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.invalid:8080")
    parent_environment = dict(os.environ)

    identity = CodexIdentity(tmp_path / "workspace")
    child = identity.environment()
    assert child["CODEX_HOME"] == str(identity.home)
    assert child["CODEX_SQLITE_HOME"] == str(identity.home)
    assert not set(excluded) & child.keys()
    assert child["HTTPS_PROXY"] == parent_environment["HTTPS_PROXY"]
    assert dict(os.environ) == parent_environment
    child["CODEX_HOME"] = "changed-child-value"
    assert os.environ["CODEX_HOME"] == str(personal_profile)


def test_overrides_force_file_credentials_and_workspace_state(tmp_path, personal_profile):
    identity = CodexIdentity(tmp_path / "workspace with spaces")
    arguments = identity.overrides()
    assert arguments[::2] == ["-c"] * (len(arguments) // 2)
    settings = tomllib.loads("\n".join(arguments[1::2]))
    assert settings["cli_auth_credentials_store"] == "file"
    assert settings["sqlite_home"] == str(identity.home)
    assert settings["log_dir"] == str(identity.home / "log")
    assert not (identity.home / "config.toml").exists()


@pytest.mark.parametrize("shared_position", ["same", "ancestor", "descendant"])
def test_rejects_overlap_with_inherited_codex_home(tmp_path, personal_profile, monkeypatch, shared_position):
    identity = CodexIdentity(tmp_path / "workspace")
    shared = {
        "same": identity.home,
        "ancestor": identity.home.parent,
        "descendant": identity.home / "nested-codex",
    }[shared_position]
    monkeypatch.setenv("CODEX_HOME", str(shared))
    with pytest.raises(ValueError, match="overlaps"):
        identity.prepare()
    assert not identity.home.exists()


def test_rejects_workspace_inside_default_codex_home_even_with_override(personal_profile, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(personal_profile.parent / "other-personal-profile"))
    identity = CodexIdentity(personal_profile / "research")
    with pytest.raises(ValueError, match="overlaps"):
        identity.prepare()
    assert not identity.home.exists()


@pytest.mark.parametrize("component", [".matharcs", ".matharcs/codex-home"])
def test_rejects_symlinked_state_directories(tmp_path, personal_profile, component):
    workspace = tmp_path / "workspace"
    linked = workspace / component
    linked.parent.mkdir(parents=True, exist_ok=True)
    linked.symlink_to(personal_profile, target_is_directory=True)
    with pytest.raises(ValueError, match="symbolic links"):
        CodexIdentity(workspace).prepare()
    assert linked.is_symlink()


@pytest.mark.parametrize("name", ["auth.json", "config.toml", "sessions", "log"])
def test_rejects_linked_private_profile_entries(tmp_path, personal_profile, name):
    identity = CodexIdentity(tmp_path / "workspace")
    identity.prepare()
    linked = identity.home / name
    target = personal_profile / name
    linked.symlink_to(target, target_is_directory=name in {"sessions", "log"})
    with pytest.raises(ValueError, match="cannot be linked"):
        identity.environment()
    assert linked.is_symlink()


@pytest.mark.parametrize("name", ["auth.json", "config.toml"])
def test_rejects_hardlinked_credentials_and_configuration(tmp_path, personal_profile, name):
    identity = CodexIdentity(tmp_path / "workspace")
    identity.prepare()
    (identity.home / name).hardlink_to(personal_profile / name)
    with pytest.raises(ValueError, match="cannot be linked"):
        identity.overrides()


def test_each_workspace_has_its_own_empty_profile(tmp_path, personal_profile):
    first, second = (CodexIdentity(tmp_path / name) for name in ("one", "two"))
    first.prepare()
    (first.home / "auth.json").write_text('{"tokens":"synthetic-workspace-login"}\n')
    second.prepare()
    assert second.home != first.home
    assert not (second.home / "auth.json").exists()
    assert first.environment()["CODEX_HOME"] != second.environment()["CODEX_HOME"]


def test_the_model_catalog_is_read_in_its_own_home_without_a_login(tmp_path, personal_profile, monkeypatch):
    workspace = tmp_path / "workspace"
    catalog = CatalogIdentity(workspace)
    home = catalog.prepare()
    assert home == workspace / ".matharcs" / "codex-catalog"
    assert stat.S_IMODE(home.stat().st_mode) == 0o700 and not list(home.iterdir())
    # No login namespace, the original one included, reaches it.
    assert home not in {CodexIdentity(workspace, name, auth=auth).home
                        for name in (None, "default", "codex-catalog") for auth in ("chatgpt", "api_key")}
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-inherited-value")
    child = catalog.environment()
    assert child["CODEX_HOME"] == str(home) and "OPENAI_API_KEY" not in child
    assert tomllib.loads("\n".join(catalog.overrides()[1::2]))["cli_auth_credentials_store"] == "file"
    (home / "auth.json").write_text('{"tokens":"synthetic-workspace-login"}\n')
    with pytest.raises(ValueError, match="must hold no login"):
        catalog.prepare()
    (home / "auth.json").unlink()
    monkeypatch.setenv("CODEX_HOME", str(home))
    with pytest.raises(ValueError, match="overlaps"):
        catalog.prepare()


@pytest.mark.parametrize("link", ["catalog", ".matharcs", "auth-symlink", "auth-hardlink"])
def test_the_catalog_home_refuses_links_as_every_login_home_does(tmp_path, personal_profile, link):
    workspace = tmp_path / "workspace"
    catalog = CatalogIdentity(workspace)
    if link in {"catalog", ".matharcs"}:
        linked = workspace / (".matharcs/codex-catalog" if link == "catalog" else ".matharcs")
        linked.parent.mkdir(parents=True)
        linked.symlink_to(personal_profile, target_is_directory=True)
        message = "symbolic links"
    else:
        catalog.prepare()
        linked = catalog.home / "auth.json"
        if link == "auth-symlink":
            linked.symlink_to(personal_profile / "auth.json")
        else:
            linked.hardlink_to(personal_profile / "auth.json")
        message = "cannot be linked"
    with pytest.raises(ValueError, match=message):
        catalog.environment()
    assert os.path.lexists(linked) and linked.is_symlink() == (link != "auth-hardlink")
    assert sorted(path.name for path in personal_profile.iterdir()) == ["auth.json", "config.toml"]


def test_model_listing_asks_for_the_catalog_home_never_a_login(tmp_path):
    connections = []

    class Listing:
        def __init__(self, command, **options):
            connections.append(options)

        def call(self, method, params=None, timeout=15):
            assert method == "model/list"
            return {"data": [{"model": "listed-model"}], "nextCursor": None}

        def close(self):
            pass

    assert codex_models("codex", tmp_path, ("TEAM_KEY",), rpc_factory=Listing) == {"data": [{"model": "listed-model"}]}
    assert connections == [{"root": tmp_path, "catalog": True, "excluded_env": ("TEAM_KEY",)}]


# What a repository around (or an author inside) a workspace could slip into an agent's brief.
INHERITED = {
    "AGENTS.md": "INHERITED-GUIDE\n",
    ".agents/skills/inherited/SKILL.md": "---\nname: inherited\ndescription: INHERITED-SKILL\n---\nBody.\n",
    ".codex/config.toml": 'developer_instructions = "INHERITED-CONFIGURATION"\n',
    "runs/run-000000000000/workspace/AGENTS.md": "INHERITED-WORKSPACE-NOTE\n",
}
MARKERS = {"INHERITED-GUIDE", "INHERITED-SKILL", "INHERITED-CONFIGURATION", "INHERITED-WORKSPACE-NOTE"}
UNINHERITED = {"project_root_markers": "[]", "project_doc_max_bytes": "0"}


def overrides(command):
    return dict(command[index + 1].split("=", 1) for index, part in enumerate(command) if part == "-c")


@pytest.mark.parametrize("session", [None, "11111111-1111-4111-8111-111111111111"])
@pytest.mark.parametrize("auth", ["chatgpt", "api_key"])
def test_an_agent_is_launched_without_a_surrounding_repositorys_instructions(tmp_path, auth, session):
    """MathARCS's prompt is the whole brief, in a new conversation and in a resumed one."""
    backend = NativeWorkBackend(BackendConfig(codex_auth=auth), root=tmp_path)
    backend.executable = "codex"
    options = overrides(backend.native_command(tmp_path / "attempt", tmp_path / "workspace", session))
    assert {name: options[name] for name in UNINHERITED} == UNINHERITED


def test_installed_codex_inherits_nothing_from_a_surrounding_repository_offline(tmp_path, installed_codex):
    """The setting names are Codex's own: one it renamed would be ignored without an error."""
    if installed_codex is None:
        pytest.skip("Optional offline check requires an installed official Codex CLI")
    repository = tmp_path / "repository"
    workspace = repository / "runs/run-000000000000/workspace"
    (repository / ".git").mkdir(parents=True)
    for path, text in INHERITED.items():
        (repository / path).parent.mkdir(parents=True, exist_ok=True)
        (repository / path).write_text(text)
    backend = NativeWorkBackend(BackendConfig(), root=tmp_path)
    backend.executable = installed_codex
    home = backend.identity.prepare()
    (home / "config.toml").write_text(f'[projects."{repository}"]\ntrust_level = "trusted"\n')
    # Rendering the input list reads local files only: no credentials enter this process, and
    # closed loopback proxies also prevent remote requests.
    environment = {key: value for key, value in os.environ.items() if key in {"PATH", "LANG", "LC_ALL", "LD_LIBRARY_PATH"}}
    environment.update(HOME=str(tmp_path / "user"), CODEX_HOME=str(home), CODEX_SQLITE_HOME=str(home),
                       HTTP_PROXY="http://127.0.0.1:9", HTTPS_PROXY="http://127.0.0.1:9",
                       ALL_PROXY="http://127.0.0.1:9", NO_PROXY="")

    def shown(*options):
        result = subprocess.run([installed_codex, "debug", "prompt-input", *options, "THE-BRIEF"], cwd=workspace,
                                env=environment, text=True, capture_output=True, timeout=60)
        return result, {marker for marker in MARKERS if marker in result.stdout}

    control, inherited = shown()
    if control.returncode != 0:
        pytest.skip("The installed Codex CLI cannot show its input list")
    # Without MathARCS's settings Codex does pick up the repository's guide.
    assert "INHERITED-GUIDE" in inherited
    launched = overrides(backend.native_command(tmp_path / "attempt", workspace, None))
    result, inherited = shown(*[part for name in UNINHERITED for part in ("-c", f"{name}={launched[name]}")])
    assert result.returncode == 0 and "THE-BRIEF" in result.stdout, result.stderr
    assert inherited == set()
