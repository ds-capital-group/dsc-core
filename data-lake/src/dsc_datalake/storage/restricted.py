"""Reserved subtree for data neither copied nor exported by the lake's migration helper."""

KALSHI_RESTRICTED_PREFIX = "_restricted_kalshi"


def is_kalshi_restricted(path: str) -> bool:
    return KALSHI_RESTRICTED_PREFIX in path.split("/")
