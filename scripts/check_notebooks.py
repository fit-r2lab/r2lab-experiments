import ast
from pathlib import Path

import nbformat
from IPython.core.inputtransformer2 import TransformerManager


def main() -> None:
    notebooks = sorted(
        path
        for path in Path("notebooks").rglob("*.ipynb")
        if ".ipynb_checkpoints" not in path.parts
    )
    if not notebooks:
        raise SystemExit("No Jupyter notebooks found under notebooks/")

    transformer = TransformerManager()
    errors: list[str] = []

    for path in notebooks:
        try:
            notebook = nbformat.read(path, as_version=nbformat.NO_CONVERT)
            nbformat.validate(notebook)
        except Exception as error:
            errors.append(f"{path}: invalid notebook format: {error}")
            continue

        for cell_number, cell in enumerate(notebook.cells, start=1):
            if cell.cell_type != "code":
                continue

            try:
                source = transformer.transform_cell(cell.source)
                compile(
                    source,
                    f"{path}:cell {cell_number}",
                    "exec",
                    flags=ast.PyCF_ALLOW_TOP_LEVEL_AWAIT,
                    dont_inherit=True,
                )
            except (SyntaxError, ValueError) as error:
                line = getattr(error, "lineno", None)
                location = f" line {line}" if line else ""
                errors.append(f"{path}: cell {cell_number}{location}: {error}")

    if errors:
        raise SystemExit("\n".join(errors))

    print(f"Validated format and Python syntax in {len(notebooks)} notebooks.")


if __name__ == "__main__":
    main()
