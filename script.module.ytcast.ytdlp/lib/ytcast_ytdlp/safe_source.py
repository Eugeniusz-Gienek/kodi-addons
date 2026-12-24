# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Python source rewritten around two traps of Python 3.11 in Kodi, which runs every add-on in an interpreter of
its own and ends it when the add-on stops. Both come from something kept in C for the whole process, from the
interpreter that first needed it:

- \\N{NAME} escapes in strings: what the names are looked up with lives in memory of that interpreter, freed when
  it ends; the next one to compile such an escape (a service restarted after an update, say) reads freed memory
  and Kodi crashes. Each escape is written as the code point it names (\\uXXXX or \\UXXXXXXXX), the same string.
  Raw strings are left alone: there \\N{} is text, or a regular expression's escape, which doesn't go that way.
- datetime.datetime.strptime (3.11 and older; 3.12 imports _strptime on each call): it keeps that interpreter's
  _strptime module, emptied (all None) when it ends, so every later call fails with "'NoneType' object is not
  callable" (for every add-on). A call is written as what it does there, _strptime._strptime_datetime(the class,
  ...), with this interpreter's own _strptime. Only for those Pythons: 3.14 calls the function something else.

Plain Python.
"""

import io
import re
import tokenize
import unicodedata

NAMED = re.compile(r"(\\+)N\{([^}\n]*)\}")


def _escape(match):
    slashes, name = match.group(1), match.group(2)
    if len(slashes) % 2 == 0:
        return match.group(0)  # an escaped backslash, then plain text
    try:
        char = unicodedata.lookup(name)
    except KeyError:
        return match.group(0)
    if len(char) != 1:
        return match.group(0)
    code = ord(char)
    return slashes[:-1] + ("\\u%04x" % code if code <= 0xFFFF else "\\U%08x" % code)


def _strings(text):
    """(start, end, opening) of each string literal in text, outermost f-strings whole"""
    lines = io.StringIO(text).readlines()
    starts = [0]
    for line in lines:
        starts.append(starts[-1] + len(line))

    def offset(position):
        row, col = position
        return starts[row - 1] + col

    spans, depth, opened = [], 0, None
    for token in tokenize.generate_tokens(io.StringIO(text).readline):
        kind = tokenize.tok_name.get(token.type)
        if kind == "FSTRING_START":  # Python 3.12 and newer split f-strings into pieces
            if depth == 0:
                opened = token
            depth += 1
        elif kind == "FSTRING_END":
            depth -= 1
            if depth == 0:
                spans.append((offset(opened.start), offset(token.end), opened.string))
        elif token.type == tokenize.STRING and depth == 0:
            spans.append((offset(token.start), offset(token.end), token.string))
    return spans


def _offsets(text):
    starts = [0]
    for line in io.StringIO(text).readlines():
        starts.append(starts[-1] + len(line))
    return lambda position: starts[position[0] - 1] + position[1]


def _named_escapes(text):
    for start, end, opening in reversed(_strings(text)):
        prefix = re.match(r"[A-Za-z]*", opening).group(0).lower()
        if "r" in prefix or "b" in prefix:
            continue
        piece = text[start:end]
        changed = NAMED.sub(_escape, piece)
        if changed != piece:
            text = text[:start] + changed + text[end:]
    return text


def _strptime_calls(text):
    """Each call like dt.datetime.strptime(s, f) or datetime.strptime(s, f), in code (not strings or comments),
    as __import__('_strptime')._strptime_datetime(dt.datetime, s, f)"""
    offset = _offsets(text)
    skip = (tokenize.NL, tokenize.NEWLINE, tokenize.COMMENT, tokenize.INDENT, tokenize.DEDENT)
    tokens = [t for t in tokenize.generate_tokens(io.StringIO(text).readline) if t.type not in skip]

    def name(i, value=None):
        return 0 <= i < len(tokens) and tokens[i].type == tokenize.NAME and value in (None, tokens[i].string)

    def op(i, value):
        return 0 <= i < len(tokens) and tokens[i].type == tokenize.OP and tokens[i].string == value

    calls = []
    for i in range(len(tokens)):
        if not (name(i, "strptime") and op(i - 1, ".") and name(i - 2, "datetime") and op(i + 1, "(")):
            continue
        first = i - 2
        while op(first - 1, ".") and name(first - 2):
            first -= 2
        if op(first - 1, "."):
            continue  # something like f().datetime: not a plain name to pass along
        cls = text[offset(tokens[first].start):offset(tokens[i - 2].end)]
        calls.append((offset(tokens[first].start), offset(tokens[i + 1].end), cls))
    for start, end, cls in reversed(calls):
        text = text[:start] + "__import__('_strptime')._strptime_datetime(%s, " % cls + text[end:]
    return text


def rewrite(source, strptime=True):
    """source (bytes) with \\N{NAME} escapes in its non-raw strings written as code points, and (strptime: for
    Python 3.11 and older) datetime's strptime calls made through this interpreter's own _strptime"""
    if b"\\N{" not in source and not (strptime and b"strptime" in source):
        return source
    encoding = tokenize.detect_encoding(io.BytesIO(source).readline)[0]
    text = source.decode(encoding)
    if "\\N{" in text:
        text = _named_escapes(text)
    if strptime and "strptime" in text:
        text = _strptime_calls(text)
    return text.encode(encoding)
