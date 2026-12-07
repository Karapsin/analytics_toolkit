"""Keep generated GP codec calls catalog-bound and aliases outside source scope."""

from __future__ import annotations

from sqlglot import exp, parse_one
from sqlglot.tokens import Tokenizer

_BUILTINS = frozenset(
    [
        "abs",
        "array_length",
        "array_dims",
        "array_lower",
        "array_ndims",
        "btrim",
        "chr",
        "convert_from",
        "current_setting",
        "encode",
        "float8send",
        "floor",
        "generate_subscripts",
        "get_byte",
        "isfinite",
        "length",
        "lpad",
        "lower",
        "mod",
        "ltrim",
        "regexp_replace",
        "replace",
        "split_part",
        "string_agg",
        "substring",
        "to_char",
        "to_json",
        "translate",
        "unnest",
        "upper",
    ]
)


def catalog_codec_sql(expression: str) -> str:
    tokens = Tokenizer(dialect="postgres").tokenize(expression)
    starts = [
        token.start
        for index, token in enumerate(tokens[:-1])
        if token.text.lower() in _BUILTINS
        and tokens[index + 1].text == "("
        and (not index or tokens[index - 1].text != ".")
    ]
    for start in reversed(starts):
        expression = expression[:start] + "pg_catalog." + expression[start:]
    return expression


def array_alias_prefix(source: str, prefix: str) -> str:
    names = {
        node.name.casefold() for node in parse_one(source, read="postgres").find_all(exp.Identifier)
    }
    while any(name == prefix or name.startswith(prefix + "_") for name in names):
        prefix += "_"
    return prefix
