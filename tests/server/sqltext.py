"""Just enough SQL reading to apply the API's rules (verb, one statement, tables)."""
import re

_SKIP = re.compile(
    r"""(?P<string>(?<!\w)[eE]'(?:[^'\\]|\\.|'')*'|'(?:[^']|'')*'|(?P<tag>\$\w*\$).*?(?P=tag))"""
    r"""|(?P<comment>--[^\n]*|/\*.*?\*/)"""
    r"""|(?P<name>"(?:[^"]|"")*")""", re.S)


def skeleton(sql):
    """The SQL without comments or the contents of literals."""
    def replace(match):
        if match.group("string"):
            return "''"
        if match.group("comment"):
            return " "
        return '"%s"' % re.sub(r"\W", "_", match.group("name")[1:-1])
    return _SKIP.sub(replace, sql)


def statement_count(bare):
    return len([part for part in bare.split(";") if part.strip()])


def main_verb(bare):
    """First keyword, or for WITH the keyword of the main statement."""
    words = re.findall(r'"\w*"|\w+|[()]', bare)
    if not words:
        return ""
    if words[0].upper() != "WITH":
        return words[0].upper()
    depth = 0
    for word in words:
        if word == "(":
            depth += 1
        elif word == ")":
            depth -= 1
        elif depth == 0 and word.upper() in ("SELECT", "INSERT", "UPDATE", "DELETE"):
            return word.upper()
    return "WITH"


def names(bare):
    return {word.lower() for word in re.findall(r"\w+", bare)}


def dataset_ids(bare):
    return {int(n) for n in re.findall(r"\bdataset_(\d+)\b", bare)}
