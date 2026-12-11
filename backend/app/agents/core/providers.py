"""Explicit Claude gateway routing. Keys never travel to another gateway's hostname."""
from urllib.parse import urlsplit


def failover_status(status: int) -> bool:
    return status in {401, 402, 403, 404, 408, 429} or status >= 500


def claude_endpoints(settings) -> list[tuple[str, str]]:
    primary = (settings.anthropic_base_url or "https://api.anthropic.com").strip().rstrip("/")
    endpoints = [(primary.removesuffix("/v1"), settings.anthropic_api_key.strip())]
    base = getattr(settings, "anthropic_fallback_base_url", "").strip().rstrip("/")
    key = getattr(settings, "anthropic_fallback_api_key", "").strip()
    if base and key:
        parsed = urlsplit(base)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("ANTHROPIC_FALLBACK_BASE_URL must be an HTTPS URL without credentials, query or fragment")
        endpoints.append((base.removesuffix("/v1"), key))
    return endpoints
