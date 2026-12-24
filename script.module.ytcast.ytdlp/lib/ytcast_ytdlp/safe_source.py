# Copyright 2026 Eugeniusz-Gienek
# Licensed under the MIT License, see LICENSE.txt
"""Python source without \\N{NAME} escapes in its strings, for Kodi's Python.

Python 3.11 keeps what it looks the names up with in one pointer for the whole process, into memory of the
interpreter that first needed it, and resets it only for the main interpreter. Kodi runs every add-on in an
interpreter of its own and ends it when the add-on stops: the next one to compile a \\N{} escape (a service
restarted after an update, say) reads freed memory and Kodi crashes. So yt-dlp's source gets each such escape
written as the code point it names (\\uXXXX or \\UXXXXXXXX), which is the same string, before Kodi compiles it.
unicodedata.lookup doesn't go through that pointer. Raw strings are left alone: there \\N{} is text (or a
regular expression's escape, looked up when the expression is compiled, also not through it). Plain Python.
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


def rewrite(source):
    """source (bytes) with every \\N{NAME} escape in its non-raw strings written as a code point"""
    if b"\\N{" not in source:
        return source
    encoding = tokenize.detect_encoding(io.BytesIO(source).readline)[0]
    text = source.decode(encoding)
    for start, end, opening in reversed(_strings(text)):
        prefix = re.match(r"[A-Za-z]*", opening).group(0).lower()
        if "r" in prefix or "b" in prefix:
            continue
        piece = text[start:end]
        changed = NAMED.sub(_escape, piece)
        if changed != piece:
            text = text[:start] + changed + text[end:]
    return text.encode(encoding)
