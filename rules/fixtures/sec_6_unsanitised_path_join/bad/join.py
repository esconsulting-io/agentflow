# path: agentflow_core/rules_fixture.py
import os
from pathlib import Path


def stage(temp_dir, file_id, cleaned_filename, upload):
    a = os.path.join(temp_dir, f"{file_id}_{cleaned_filename}")  # expect: SEC-6/unsanitised-path-join
    b = Path(temp_dir) / upload.filename  # expect: SEC-6/unsanitised-path-join
    return a, b
