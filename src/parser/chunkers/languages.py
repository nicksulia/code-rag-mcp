"""Language definitions, separator hierarchies, shared types, and import extraction."""

import re
from dataclasses import dataclass
from enum import StrEnum

from ...models.schema import ChunkType


class SupportedLanguage(StrEnum):
    """Supported source, markup, and declarative configuration languages."""

    PYTHON = "python"
    TYPESCRIPT = "typescript"
    JAVASCRIPT = "javascript"
    GO = "go"
    RUST = "rust"
    JAVA = "java"
    CPP = "cpp"
    C = "c"
    CSHARP = "csharp"
    RUBY = "ruby"
    PHP = "php"
    MARKDOWN = "markdown"
    HTML = "html"
    SQL = "sql"
    SOLIDITY = "solidity"
    JSON = "json"
    YAML = "yaml"
    TOML = "toml"
    BASH = "bash"
    REGO = "rego"
    HCL = "hcl"
    TEXT = "text"


LANGUAGE_EXTENSIONS: dict[str, str] = {
    ".py": SupportedLanguage.PYTHON.value,
    ".pyi": SupportedLanguage.PYTHON.value,
    ".ts": SupportedLanguage.TYPESCRIPT.value,
    ".tsx": SupportedLanguage.TYPESCRIPT.value,
    ".js": SupportedLanguage.JAVASCRIPT.value,
    ".jsx": SupportedLanguage.JAVASCRIPT.value,
    ".mjs": SupportedLanguage.JAVASCRIPT.value,
    ".cjs": SupportedLanguage.JAVASCRIPT.value,
    ".go": SupportedLanguage.GO.value,
    ".rs": SupportedLanguage.RUST.value,
    ".java": SupportedLanguage.JAVA.value,
    ".cpp": SupportedLanguage.CPP.value,
    ".cc": SupportedLanguage.CPP.value,
    ".cxx": SupportedLanguage.CPP.value,
    ".hpp": SupportedLanguage.CPP.value,
    ".hxx": SupportedLanguage.CPP.value,
    ".c": SupportedLanguage.C.value,
    ".h": SupportedLanguage.C.value,
    ".cs": SupportedLanguage.CSHARP.value,
    ".rb": SupportedLanguage.RUBY.value,
    ".php": SupportedLanguage.PHP.value,
    ".md": SupportedLanguage.MARKDOWN.value,
    ".markdown": SupportedLanguage.MARKDOWN.value,
    ".html": SupportedLanguage.HTML.value,
    ".htm": SupportedLanguage.HTML.value,
    ".sql": SupportedLanguage.SQL.value,
    ".sol": SupportedLanguage.SOLIDITY.value,
    ".json": SupportedLanguage.JSON.value,
    ".yaml": SupportedLanguage.YAML.value,
    ".yml": SupportedLanguage.YAML.value,
    ".toml": SupportedLanguage.TOML.value,
    ".sh": SupportedLanguage.BASH.value,
    ".bash": SupportedLanguage.BASH.value,
    ".zsh": SupportedLanguage.BASH.value,
    ".rego": SupportedLanguage.REGO.value,
    ".tf": SupportedLanguage.HCL.value,
    ".tfvars": SupportedLanguage.HCL.value,
    ".hcl": SupportedLanguage.HCL.value,
}

LANGCHAIN_SEPARATORS: dict[str, list[str]] = {
    SupportedLanguage.PYTHON.value: [
        "\nclass ",
        "\ndef ",
        "\nasync def ",
        "\n    def ",
        "\n    async def ",
        "\n\tdef ",
        "\n\tasync def ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.TYPESCRIPT.value: [
        "\nexport interface ",
        "\ninterface ",
        "\nexport class ",
        "\nclass ",
        "\nexport function ",
        "\nexport async function ",
        "\nfunction ",
        "\nasync function ",
        "\nexport const ",
        "\nconst ",
        "\nexport enum ",
        "\nenum ",
        "\nexport type ",
        "\ntype ",
        "\nnamespace ",
        "\nexport ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.JAVASCRIPT.value: [
        "\nexport class ",
        "\nclass ",
        "\nexport function ",
        "\nexport async function ",
        "\nfunction ",
        "\nasync function ",
        "\nexport const ",
        "\nconst ",
        "\nexport let ",
        "\nexport var ",
        "\nexport ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.GO.value: [
        "\nfunc ",
        "\ntype ",
        "\npackage ",
        "\nimport ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.RUST.value: [
        "\npub async fn ",
        "\nasync fn ",
        "\npub fn ",
        "\nfn ",
        "\npub struct ",
        "\nstruct ",
        "\npub enum ",
        "\nenum ",
        "\npub trait ",
        "\ntrait ",
        "\nimpl ",
        "\npub mod ",
        "\nmod ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.JAVA.value: [
        "\npublic class ",
        "\nclass ",
        "\npublic interface ",
        "\ninterface ",
        "\nenum ",
        "\npublic ",
        "\nprotected ",
        "\nprivate ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.CPP.value: [
        "\nclass ",
        "\nstruct ",
        "\nenum ",
        "\nnamespace ",
        "\ntemplate",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.C.value: [
        "\nstruct ",
        "\nenum ",
        "\ntypedef ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.CSHARP.value: [
        "\npublic class ",
        "\nclass ",
        "\npublic interface ",
        "\ninterface ",
        "\nenum ",
        "\nstruct ",
        "\nnamespace ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.RUBY.value: [
        "\ndef ",
        "\nclass ",
        "\nmodule ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.PHP.value: [
        "\nfunction ",
        "\nclass ",
        "\ninterface ",
        "\ntrait ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.MARKDOWN.value: [
        "\n# ",
        "\n## ",
        "\n### ",
        "\n#### ",
        "\n##### ",
        "\n###### ",
        "```\n",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.HTML.value: [
        "<body",
        "<main",
        "<header",
        "<footer",
        "<section",
        "<article",
        "<div",
        "<p",
        "<br",
        "<li",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.SQL.value: [
        "\nCREATE OR REPLACE ",
        "\nCREATE TABLE ",
        "\nCREATE ",
        "\nSELECT ",
        "\nINSERT ",
        "\nUPDATE ",
        "\nDELETE ",
        "\nALTER ",
        "\nDROP ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.SOLIDITY.value: [
        "\ncontract ",
        "\ninterface ",
        "\nlibrary ",
        "\nfunction ",
        "\nstruct ",
        "\nenum ",
        "\npragma ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.YAML.value: [
        "\n---\n",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.REGO.value: [
        "\npackage ",
        "\nimport ",
        "\ndefault ",
        "\n\n",
        "\n",
        " ",
        "",
    ],
    SupportedLanguage.HCL.value: [
        '\nresource "',
        '\ndata "',
        '\nmodule "',
        '\nvariable "',
        '\noutput "',
        "\nlocals {",
        '\nprovider "',
        "\nterraform {",
        "\n\n",
        "\n",
        " ",
        "",
    ],
}

DEFAULT_SEPARATORS: list[str] = ["\n\n", "\n", " ", ""]

SymbolHint = tuple[str | None, ChunkType, str | None, str | None] | None
SectionSpan = tuple[int, int, str, SymbolHint]


@dataclass(frozen=True)
class ChunkFileContext:
    """File-level metadata shared across all chunks emitted from one source file."""

    repo_id: str
    file_path: str
    language: str
    file_imports: list[str]


@dataclass(frozen=True)
class _ImportRule:
    max_lines: int
    prefixes: tuple[str, ...]
    pattern: re.Pattern[str] | None = None


_TS_JS_IMPORT_RE = re.compile(
    r'import\s+(?:(?:{[^}]+})|(?:[\w\s,*]+))\s+from\s+[\'"]([^\'"]+)[\'"]'
)

_PY_RULE = _ImportRule(max_lines=60, prefixes=("import ", "from "))
_TS_JS_RULE = _ImportRule(max_lines=60, prefixes=("import ",), pattern=_TS_JS_IMPORT_RE)
_GO_RULE = _ImportRule(max_lines=40, prefixes=("import ", '"'))
_RUST_C_RULE = _ImportRule(max_lines=40, prefixes=("use ", "#include"))
_JAVA_CS_RULE = _ImportRule(max_lines=40, prefixes=("import ", "using "))
_REGO_RULE = _ImportRule(max_lines=40, prefixes=("import ",))

_IMPORT_RULES: dict[str, _ImportRule] = {
    SupportedLanguage.PYTHON.value: _PY_RULE,
    SupportedLanguage.TYPESCRIPT.value: _TS_JS_RULE,
    SupportedLanguage.JAVASCRIPT.value: _TS_JS_RULE,
    SupportedLanguage.GO.value: _GO_RULE,
    SupportedLanguage.RUST.value: _RUST_C_RULE,
    SupportedLanguage.C.value: _RUST_C_RULE,
    SupportedLanguage.CPP.value: _RUST_C_RULE,
    SupportedLanguage.JAVA.value: _JAVA_CS_RULE,
    SupportedLanguage.CSHARP.value: _JAVA_CS_RULE,
    SupportedLanguage.REGO.value: _REGO_RULE,
}


def extract_file_imports(content: str, language: str) -> list[str]:
    """Extract up to six top-of-file import lines for the target language."""
    rule = _IMPORT_RULES.get(language)
    if rule is None:
        return []

    imports: list[str] = []
    for line in content.splitlines()[: rule.max_lines]:
        stripped = line.strip()
        if stripped.startswith(rule.prefixes) or (
            rule.pattern is not None and rule.pattern.search(line) is not None
        ):
            imports.append(stripped)
            if len(imports) >= 6:
                break
    return imports


__all__ = [
    "ChunkFileContext",
    "DEFAULT_SEPARATORS",
    "LANGCHAIN_SEPARATORS",
    "LANGUAGE_EXTENSIONS",
    "SectionSpan",
    "SupportedLanguage",
    "SymbolHint",
    "extract_file_imports",
]
