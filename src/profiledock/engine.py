import os

from .models import Profile


def resolve_engine_strict(cli_engine: str | None, profile: Profile) -> str:

    if cli_engine:
        clean = cli_engine.strip().lower()
        if clean not in ("direct", "playwright"):
            raise ValueError("engine must be 'direct' or 'playwright'")
        return clean

    launch_config = getattr(profile, "launch_config", None)
    if launch_config and launch_config.engine:
        return str(launch_config.engine)
    profile_engine = getattr(profile, "engine", None)
    if profile_engine:
        if profile_engine not in ("direct", "playwright"):
            raise ValueError("stored profile engine must be 'direct' or 'playwright'")
        return str(profile_engine)
    env_value = os.environ.get("PROFILEDOCK_DEFAULT_ENGINE", "").strip()
    if env_value:
        env_engine = env_value.lower()
        if env_engine not in ("direct", "playwright"):
            raise ValueError("PROFILEDOCK_DEFAULT_ENGINE must be 'direct' or 'playwright'")
        return env_engine
    return "direct"
