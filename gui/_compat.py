"""The only place where gui looks for its sibling packages."""
try:
    from ..core import errors, links
except ImportError:  # running from the repo root, as the tests do
    from core import errors, links

AmigoError = errors.AmigoError
parse_connection = links.parse_connection
