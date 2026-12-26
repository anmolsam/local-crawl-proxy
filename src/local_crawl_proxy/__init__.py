"""Local HTTP fetching, caching and text extraction."""

__version__ = "0.1.0"

from .cache import CacheEntry, SQLiteCache
from .extract import Extraction, extract_html
from .fetcher import CrawlFetcher, FetchResult, RobotsDenied
from .policy import HostLimiter, PolicyError, URLPolicy, canonicalize_url
from .robots import RobotsCache, RobotsRules
from .transport import FetchError, HTTPResponse, ResponseTooLarge

__all__ = [
    "CacheEntry",
    "CrawlFetcher",
    "Extraction",
    "FetchError",
    "FetchResult",
    "HTTPResponse",
    "HostLimiter",
    "PolicyError",
    "ResponseTooLarge",
    "RobotsCache",
    "RobotsDenied",
    "RobotsRules",
    "SQLiteCache",
    "URLPolicy",
    "canonicalize_url",
    "extract_html",
]
