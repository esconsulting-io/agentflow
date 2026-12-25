# path: agentflow_core/rules_fixture.py
import os
from pathlib import Path


def stage(temp_dir, file_id, filename, upload):
    a = resolve_path_under_root(Path(temp_dir), f"{file_id}_{filename}")
    b = Path(temp_dir) / Path(upload.filename).name
    c = os.path.join(temp_dir, os.path.basename(filename))
    d = Path(temp_dir) / f"{file_id}.bin"
    return a, b, c, d
