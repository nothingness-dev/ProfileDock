class ProfileRunningError(Exception):
    def __init__(self, message: str, stopped: bool = False) -> None:
        super().__init__(message)
        self.stopped = stopped


class AutomationDisabled(ProfileRunningError):
    def __init__(self) -> None:
        super().__init__("AUTOMATION_DISABLED: Manual sessions do not allow page control")


class BrowserLaunchError(Exception):
    def __init__(self, message: str, category: str = "browser_launch_failed") -> None:
        super().__init__(message)
        self.category = category


class AccessRestricted(BrowserLaunchError):
    def __init__(self) -> None:
        super().__init__(
            "The site restricted this request. Stop automation and "
            "use the site's official verification or support process.",
            "ACCESS_RESTRICTED",
        )
