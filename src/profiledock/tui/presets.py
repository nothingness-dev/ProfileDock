from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field, replace
from pathlib import Path

from ..browser_detection import executable_candidate
from ..data_root import DataPaths, DataRootError
from ..launch_service import LaunchPlanError, build_launch_plan, resolve_launch_engine, resolve_launch_tabs
from ..models import LaunchConfig, Profile
from ..profile_manager import ProfileManager, ProfileNotFoundError
from ..profile_reader import load_profiles_read_only
from ..redaction import display_url, redact_sensitive_data
from ..storage import MetadataLockedError, StorageError
from ..validation import (
    MAX_START_URLS,
    ValidationError,
    normalize_browser_choice,
    retains_only_saved_urls,
    validate_browser,
    validate_locale,
    validate_proxy,
    validate_time_zone,
    validate_url,
    validate_user_agent,
)
from .actions import DEFAULT_LAUNCH_TABS

PRESET_SAVE_NOTICE = "TUI only. Save applies the preset in one transaction."
_SAVE_CONFLICT = "The saved preset or engine changed. Reload before saving."
_PROFILE_MISSING = "This profile no longer exists. Select another profile."


@dataclass(frozen=True)
class PresetDraft:
    tabs: str = ""
    browser: str = field(default="", repr=False)
    width: str = ""
    height: str = ""
    urls: str = field(default="", repr=False)
    # Write-only edits. Empty keeps the current value, "-" clears it.
    engine: str = ""
    proxy: str = field(default="", repr=False)
    user_agent: str = field(default="", repr=False)
    locale: str = field(default="", repr=False)
    timezone: str = field(default="", repr=False)


@dataclass(frozen=True)
class LaunchPreset:
    root: Path
    profile_id: str
    engine: str
    revision: str = field(repr=False)
    draft: PresetDraft = field(repr=False)
    launch_note: str = ""
    saved: tuple[str, ...] = ()
    preset_engine: str = ""
    inherited_engine: str = ""
    hidden_urls: bool = False


@dataclass(frozen=True)
class PresetResult:
    preset: LaunchPreset | None = None
    message: str = ""
    category: str = ""
    profiles: tuple[Profile, ...] | None = field(default=None, repr=False)


class PresetInputError(ValueError):
    pass


class PresetConflictError(Exception):
    pass


def _draft(config: LaunchConfig | None) -> PresetDraft:
    if config is None:
        return PresetDraft()
    return PresetDraft(
        str(config.default_tabs or ""),
        config.browser or "",
        str(config.window_width or ""),
        str(config.window_height or ""),
        "\n".join(config.start_urls),
    )


def preset_revision(profile: Profile) -> str:
    stored = profile.launch_config.to_dict() if profile.launch_config is not None else None
    basis = (profile.id, profile.created_at, profile.data_dir, profile.engine, stored)
    return hashlib.sha256(json.dumps(basis, sort_keys=True).encode()).hexdigest()


def _engine(profile: Profile) -> str:
    try:
        return resolve_launch_engine(None, profile)
    except LaunchPlanError:
        return ""


def _snapshot(paths: DataPaths, profile: Profile) -> LaunchPreset:
    engine = _engine(profile)
    notice = ""
    try:
        plan = build_launch_plan(profile, tabs=resolve_launch_tabs(profile, None) or DEFAULT_LAUNCH_TABS)
        if plan.browser and Path(plan.browser).is_absolute():
            available = executable_candidate(Path(plan.browser))
            if available is not True:
                notice = (
                    "Unverified launcher."
                    if available is None
                    else "Invalid executable. Change Browser before launch."
                )
    except LaunchPlanError as exc:
        if exc.setting == "manual":
            notice = str(exc)
        elif exc.setting == "start_urls":
            notice = "Check the saved URLs and use more tabs if needed."
        elif exc.setting == "browser":
            notice = "Check the saved browser. Choose a supported alias or an available executable."
        elif not engine:
            notice = "Set PROFILEDOCK_DEFAULT_ENGINE to direct, manual or playwright before launching."

    except (OSError, ValueError, RuntimeError):
        notice = "Check the profile's launch settings before launching."
    cfg = profile.launch_config or LaunchConfig()
    hidden_urls = any(display_url(url) != url for url in cfg.start_urls)
    draft = _draft(cfg)
    if hidden_urls:
        draft = replace(draft, urls="")
        notice = (
            notice + " Saved URLs hidden. Blank keeps the list, - clears it, new URLs replace it."
        ).strip()
    return LaunchPreset(
        paths.root,
        profile.id,
        engine,
        preset_revision(profile),
        draft,
        notice,
        tuple(k for k in ("engine", "proxy", "user_agent", "locale", "timezone") if getattr(cfg, k)),
        cfg.engine or "",
        _engine(replace(profile, launch_config=None)),
        hidden_urls,
    )


def load_preset(paths: DataPaths, profile_id: str) -> PresetResult:
    try:
        profiles = load_profiles_read_only(paths)
        choices = tuple(replace(profile, launch_config=None) for profile in profiles)
        if not profile_id and not profiles:
            return PresetResult(message="Create a profile to save a launch preset.", profiles=choices)
        if not profile_id:
            return PresetResult(message="Choose a profile to edit its launch preset.", profiles=choices)
        profile = next((profile for profile in profiles if profile.id == profile_id), None)
        if profile is None:
            return PresetResult(message=_PROFILE_MISSING, category="not_found", profiles=choices)
        return PresetResult(_snapshot(paths, profile), profiles=choices)
    except DataRootError:
        return PresetResult(
            message="Unsafe or unavailable data root. Reopen the editor.", category="security_violation"
        )
    except (OSError, ValueError, StorageError):
        return PresetResult(message="Could not read launch presets. Try Reload.", category="storage_error")


def _integer(raw: str, minimum: int, name: str) -> int | None:
    if not raw:
        return None
    try:
        if raw.isdecimal() and (value := int(raw)) >= minimum:
            return value
    except ValueError:
        pass
    raise PresetInputError(f"{name} must be a whole number of at least {minimum}.")


def _startup_urls(text: str, saved: str) -> list[str]:
    lines = [line.strip() for line in text.split("\n") if line.strip()]
    if retains_only_saved_urls(lines, saved.split("\n")):
        return lines
    urls: list[str] = []
    for line, raw in enumerate(text.split("\n"), start=1):
        url = raw.strip()
        if not url:
            continue
        if len(urls) >= MAX_START_URLS:
            raise PresetInputError(f"Enter at most {MAX_START_URLS} startup URLs.")
        try:
            validate_url(raw.removesuffix("\r"))
        except ValueError:
            raise PresetInputError(f"Enter a valid http, https, or about URL on line {line}.") from None
        urls.append(url)
    return urls


def _browser(raw: str, engine: str) -> str | None:
    if not raw:
        return None
    if not engine:
        raise PresetInputError("Set PROFILEDOCK_DEFAULT_ENGINE to direct, manual or playwright.")
    try:
        browser = normalize_browser_choice(raw)
        validate_browser(browser, engine, require_executable=True)
    except (OSError, ValueError, RuntimeError):
        raise PresetInputError(
            f"Choose a browser alias supported by {engine} or an existing executable. "
            "Clear Browser to use the default."
        ) from None
    return browser


def _editable_settings(draft: PresetDraft, engine: str, saved: PresetDraft) -> LaunchConfig:
    tabs = _integer(draft.tabs, 1, "Default tabs")
    width = _integer(draft.width, 100, "Window width")
    height = _integer(draft.height, 100, "Window height")
    if (width is None) != (height is None):
        raise PresetInputError("Enter both window dimensions or clear both.")
    return LaunchConfig(
        default_tabs=tabs,
        browser=(saved.browser or None)
        if draft.browser == saved.browser
        else _browser(draft.browser, engine),
        window_width=width,
        window_height=height,
        start_urls=[] if draft.urls.strip() == "-" else _startup_urls(draft.urls, saved.urls),
    )


def save_preset(paths: DataPaths, baseline: LaunchPreset, draft: PresetDraft) -> PresetResult:
    if baseline.root != paths.root:
        return PresetResult(message=_SAVE_CONFLICT, category="conflict")
    try:
        engine = baseline.inherited_engine if draft.engine == "-" else draft.engine or baseline.engine
        edited = _editable_settings(draft, engine, baseline.draft) if draft != baseline.draft else None
        if "@" in draft.proxy and redact_sensitive_data(draft.proxy) == draft.proxy:
            raise PresetInputError("Enter the real proxy credentials or leave Proxy blank.")
        for key, validate in (
            ("proxy", validate_proxy),
            ("user_agent", validate_user_agent),
            ("locale", validate_locale),
            ("timezone", validate_time_zone),
        ):
            value = getattr(draft, key)
            if value and value != "-":
                try:
                    validate(value)
                except (ValueError, OSError):
                    raise PresetInputError(
                        f"Invalid {key.replace('_', ' ')}. Enter a new value or - to clear."
                    ) from None
    except PresetInputError as exc:
        return PresetResult(message=str(exc), category="invalid_input")

    def update(current: Profile) -> LaunchConfig | None:
        if preset_revision(current) != baseline.revision or _engine(current) != baseline.engine:
            raise PresetConflictError
        if edited is None:
            return current.launch_config
        base = current.launch_config or LaunchConfig()

        def setting(key: str) -> str | None:
            value = getattr(draft, key)
            return None if value == "-" else value or getattr(base, key)

        updated = replace(
            base,
            engine=setting("engine"),
            proxy=setting("proxy"),
            user_agent=setting("user_agent"),
            locale=setting("locale"),
            timezone=setting("timezone"),
            default_tabs=edited.default_tabs,
            browser=edited.browser,
            window_width=edited.window_width,
            window_height=edited.window_height,
            start_urls=base.start_urls
            if baseline.hidden_urls and not draft.urls.strip()
            else edited.start_urls,
        )
        return current.launch_config if updated == base else updated

    try:
        profile = ProfileManager(paths).edit_launch_config(baseline.profile_id, update)
    except PresetConflictError:
        return PresetResult(message=_SAVE_CONFLICT, category="conflict")
    except ProfileNotFoundError:
        return PresetResult(message=_PROFILE_MISSING, category="not_found")
    except DataRootError:
        return PresetResult(
            message="Unsafe or unavailable data root. Reopen the editor.", category="security_violation"
        )
    except ValidationError as exc:
        message = (
            str(exc)
            if str(exc).startswith("Manual uses native")
            else "Check engine, browser and launch settings."
        )
        return PresetResult(message=message, category="invalid_input")
    except MetadataLockedError:
        return PresetResult(
            message="Profile metadata is locked. Try saving again shortly.", category="storage_error"
        )
    except (OSError, ValueError, StorageError):
        return PresetResult(
            message="Could not save the preset. Check the browser setting and data root, then try again.",
            category="storage_error",
        )
    saved = _snapshot(paths, profile)
    message = "No changes to save." if saved.revision == baseline.revision else "Launch preset saved."
    return PresetResult(saved, message)
