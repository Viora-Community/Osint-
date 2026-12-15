"""Environment-variable configuration. Every setting has a safe default."""
import os


def _int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.getenv(name, default))
    except ValueError:
        value = default
    return max(low, min(high, value))


def _bool(name: str, default: bool) -> bool:
    value = os.getenv(name)
    return default if value is None else value.strip().lower() in {"1", "true", "yes", "on"}


class Settings:
    def __init__(self) -> None:
        self.site_timeout = _int("SITE_TIMEOUT", 8, 2, 60)
        self.search_timeout = _int("SEARCH_TIMEOUT", 150, 10, 900)
        self.workers = _int("WORKERS", 48, 1, 64)
        self.max_concurrent_searches = _int("MAX_CONCURRENT_SEARCHES", 4, 1, 10)
        self.rate_limit_searches = _int("RATE_LIMIT_SEARCHES", 5, 1, 1000)
        self.rate_limit_window = _int("RATE_LIMIT_WINDOW", 600, 10, 86400)
        self.global_rate_limit = _int("GLOBAL_RATE_LIMIT", 60, 1, 10000)
        self.result_ttl = _int("RESULT_TTL", 900, 60, 86400)
        self.include_nsfw = _bool("INCLUDE_NSFW", False)
        # "live": the current upstream site list, falling back to the bundled copy.
        # "local": only the copy bundled in this repository.
        self.site_data_source = os.getenv("SITE_DATA_SOURCE", "live").strip().lower()
        # Additional sites kept in web/extra_sites.json.
        self.extra_sites = _bool("EXTRA_SITES", True)
        # Optional comma-separated subset of site names (useful for testing).
        self.sites = [s.strip() for s in os.getenv("SITES", "").split(",") if s.strip()]
        # Render sets RENDER=true and puts the real client IP first in X-Forwarded-For.
        self.trust_proxy = _bool("TRUST_PROXY", _bool("RENDER", False))
        # Optional shared secret for the Viora auth server. When a request carries it (X-Viora-Key), the
        # per-user id in X-Viora-User is used for rate limiting instead of the caller's IP address.
        self.viora_api_key = os.getenv("VIORA_API_KEY", "").strip()
        self.github_url = os.getenv("GITHUB_URL", "https://github.com/sherlock-project/sherlock")
        if not self.github_url.startswith("https://"):
            self.github_url = "https://github.com/sherlock-project/sherlock"
