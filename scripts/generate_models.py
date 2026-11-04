#!/usr/bin/env python3
"""Generate pydantic models with datamodel-code-generator."""

from __future__ import annotations

import ast
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any


def validate_imports(output_file: Path, parent_init: Path) -> int:
    tree = ast.parse(output_file.read_text())
    generated_names = {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)}
    init_source = parent_init.read_text()
    import_names: list[str] = []
    for match in re.finditer(r"from \._generated\.models import \((.*?)\)", init_source, re.DOTALL):
        import_names.extend(re.findall(r"\b([A-Z]\w+)\b", match.group(1)))
    missing = sorted(set(import_names) - generated_names)
    if missing:
        print("models/__init__.py imports names that do not exist in generated models:")
        for name in missing:
            print(f"  - {name}")
        return 1
    print(f"Validated {len(import_names)} explicit model imports.")
    return 0


def _is_nullable(schema: dict[str, Any]) -> bool:
    if schema.get("nullable") is True:
        return True
    schema_type = schema.get("type")
    if isinstance(schema_type, list) and "null" in schema_type:
        return True
    return any(
        isinstance(part, dict) and part.get("nullable") is True for part in schema.get("allOf", [])
    )


def nullable_properties(spec: dict[str, Any]) -> list[tuple[str, str]]:
    """Every (schema, property) pair the spec marks nullable, in spec order."""
    pairs: list[tuple[str, str]] = []
    for schema_name, schema in spec.get("components", {}).get("schemas", {}).items():
        for prop_name, prop in (schema.get("properties") or {}).items():
            if isinstance(prop, dict) and _is_nullable(prop):
                pairs.append((schema_name, prop_name))
    return pairs


def _allows_none(node: ast.expr) -> bool:
    if isinstance(node, ast.Constant) and node.value is None:
        return True
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _allows_none(node.left) or _allows_none(node.right)
    if isinstance(node, ast.Subscript) and isinstance(node.value, ast.Name):
        return node.value.id == "Optional"
    return False


def _offset(line_starts: list[int], lineno: int, col: int) -> int:
    return line_starts[lineno - 1] + col


def apply_nullable_fixes(source: str, pairs: list[tuple[str, str]]) -> tuple[str, int]:
    """Make spec-nullable fields accept None.

    datamodel-code-generator drops `nullable` when it sits on an `allOf` wrapper or
    on a required property, so responses carrying null fail validation. The type
    (or the first argument of `Annotated[...]`) becomes `<type> | None`; defaults
    and `Field(...)` stay as generated, so a required field stays required.
    Idempotent: fields that already allow None are left alone. Raises when a listed
    class or field is missing from the generated module.
    """
    tree = ast.parse(source)
    classes = {node.name: node for node in tree.body if isinstance(node, ast.ClassDef)}
    line_starts = [0]
    for line in source.splitlines(keepends=True):
        line_starts.append(line_starts[-1] + len(line))
    edits: list[tuple[int, int, str]] = []
    missing: list[str] = []
    for class_name, field_name in pairs:
        cls = classes.get(class_name)
        field = None
        if cls is not None:
            for stmt in cls.body:
                if (
                    isinstance(stmt, ast.AnnAssign)
                    and isinstance(stmt.target, ast.Name)
                    and stmt.target.id == field_name
                ):
                    field = stmt
                    break
        if field is None:
            missing.append(f"{class_name}.{field_name}")
            continue
        target = field.annotation
        if (
            isinstance(target, ast.Subscript)
            and isinstance(target.value, ast.Name)
            and target.value.id == "Annotated"
            and isinstance(target.slice, ast.Tuple)
        ):
            target = target.slice.elts[0]
        if _allows_none(target):
            continue
        assert target.end_lineno is not None and target.end_col_offset is not None
        start = _offset(line_starts, target.lineno, target.col_offset)
        end = _offset(line_starts, target.end_lineno, target.end_col_offset)
        edits.append((start, end, source[start:end] + " | None"))
    if missing:
        raise RuntimeError(
            "Nullable properties missing from generated models: " + ", ".join(missing)
        )
    for start, end, text in sorted(edits, reverse=True):
        source = source[:start] + text + source[end:]
    return source, len(edits)


def main() -> int:
    root = Path(__file__).resolve().parent.parent
    spec_path = root / "openapi.json"
    output_dir = root / "src" / "postzen" / "models" / "_generated"
    output_dir.mkdir(parents=True, exist_ok=True)
    output_file = output_dir / "models.py"

    cmd = [
        sys.executable,
        "-m",
        "datamodel_code_generator",
        "--input",
        str(spec_path),
        "--input-file-type",
        "openapi",
        "--output",
        str(output_file),
        "--output-model-type",
        "pydantic_v2.BaseModel",
        "--use-annotated",
        "--field-constraints",
        "--collapse-root-models",
        "--use-union-operator",
        "--target-python-version",
        "3.10",
        # Drop the header timestamp so regeneration is byte-for-byte idempotent.
        "--disable-timestamp",
        # Restore the intended model contract that the raw generator drops:
        # populate_by_name + extra="ignore" (parity with the old _PostZenModel base).
        "--allow-population-by-field-name",
        "--extra-fields",
        "ignore",
        # Keep `format: uri` fields as plain str (authUrl/uploadUrl/publicUrl/...)
        # so they compare/serialize as strings instead of pydantic AnyUrl.
        "--type-mappings",
        "string+uri=string",
        # Plain datetime (not AwareDatetime) to match resource signatures.
        "--output-datetime-class",
        "datetime",
        # Emit enum-typed fields as Literal[...] of their string values instead of
        # Enum classes. Keeps string-equality ergonomics (status == "connected") on
        # the py310 target, where StrEnum/--use-specialized-enum is unavailable, and
        # avoids leaking numerically-suffixed enum class names (Status1, Type, ...).
        "--enum-field-as-literal",
        "all",
        # Pin external formatters so datamodel-code-generator's FutureWarning about
        # default formatters going opt-in cannot change output across versions.
        "--formatters",
        "black",
        "isort",
    ]
    print("Generating models:")
    print(" ".join(cmd))
    try:
        result = subprocess.run(cmd, check=True, capture_output=True, text=True)
    except subprocess.CalledProcessError as exc:
        print(exc.stdout)
        print(exc.stderr)
        return exc.returncode
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr)

    pairs = nullable_properties(json.loads(spec_path.read_text()))
    fixed, count = apply_nullable_fixes(output_file.read_text(), pairs)
    output_file.write_text(fixed)
    print(f"Allowed None on {count} of {len(pairs)} nullable properties.")

    (output_dir / "__init__.py").write_text(
        '"""Auto-generated PostZen models."""\n\n'
        "from __future__ import annotations\n\n"
        "from .models import *  # noqa: F401, F403\n"
    )
    return validate_imports(output_file, output_dir.parent / "__init__.py")


if __name__ == "__main__":
    raise SystemExit(main())
