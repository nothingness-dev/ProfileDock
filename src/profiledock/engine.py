import os
from pathlib import Path

from .models import Profile
from .validation import VALID_ENGINES


def resolve_engine_strict(cli_engine: str | None, profile: Profile) -> str:

    if cli_engine:
        clean = cli_engine.strip().lower()
        if clean not in VALID_ENGINES:
            raise ValueError("engine must be 'direct', 'playwright' or 'manual'")
        return clean

    launch_config = getattr(profile, "launch_config", None)
    if launch_config and launch_config.engine:
        if launch_config.engine not in VALID_ENGINES:
            raise ValueError("invalid preset engine")
        return str(launch_config.engine)
    profile_engine = getattr(profile, "engine", None)
    if profile_engine:
        if profile_engine not in VALID_ENGINES:
            raise ValueError("stored profile engine must be 'direct', 'playwright' or 'manual'")
        return str(profile_engine)
    env_value = os.environ.get("PROFILEDOCK_DEFAULT_ENGINE", "").strip()
    if env_value:
        env_engine = env_value.lower()
        if env_engine not in VALID_ENGINES:
            raise ValueError("PROFILEDOCK_DEFAULT_ENGINE must be 'direct', 'playwright' or 'manual'")
        return env_engine
    return "direct"


def session_engine(profile: Profile, runtime_dir: Path) -> str:
    """A one-shot launch may differ from the preset for the next launch."""
    from .process.state import _read_state

    state = _read_state(runtime_dir / "running.json")
    if state and state.get("engine") in VALID_ENGINES:
        return str(state["engine"])
    return resolve_engine_strict(None, profile)


def allow_headless_start(profile: Profile, runtime_dir: Path) -> bool:
    """Only Playwright may start automatically. Honor explicit live overrides."""
    from .process.errors import AutomationDisabled

    configured = resolve_engine_strict(None, profile)
    if configured == "manual" and session_engine(profile, runtime_dir) == "manual":
        raise AutomationDisabled()
    return configured == "playwright"
