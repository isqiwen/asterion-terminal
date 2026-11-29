"""Package a strategy source directory for Trading.

A package holds the strategy's module and the modules of the directory it
imports (repository.closure), the same files a run copies, so the strategy
imports there what it imported in research. Building one never imports
strategy code. Trading is the authority for package admission and immutable
publication.
"""
import time
from pathlib import Path

from asterion.strategy_pb2 import Manifest, Package
from asterion_strategy import normalize_required_fields
from asterion_lab.repository import checked, closure

RUNTIME = "python3.12-numpy2.3.5-scipy1.17.1"


def build(root: Path, strategy: str, required_fields=()):
    root = checked(root).resolve()
    module, _, name = strategy.partition(".")
    entry = f"strategies/{module}.py"
    if not name or not (root / entry).is_file():
        raise ValueError(f"no strategy {strategy} in {root}")
    files = closure(root, entry)
    fields = list(normalize_required_fields(required_fields))
    # Each publication is a new version; Trading refuses to overwrite one.
    manifest = Manifest(name=strategy, version=time.strftime("%Y%m%d-%H%M%S"),
                        entry=f"strategies.{module}:{name}", runtime=RUNTIME, files=files,
                        required_fields=fields)
    result = Package(manifest=manifest)
    for file in files:
        result.files.add(path=file, content=(root / file).read_bytes())
    return result
