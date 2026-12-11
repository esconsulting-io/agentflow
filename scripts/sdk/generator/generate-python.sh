#!/usr/bin/env bash
set -euo pipefail
repo=$(pwd)
stage=$(mktemp -d)
trap 'rm -rf "$stage"' EXIT
dest="$repo/packages/sdk-python/src/agentflow/generated"
cp "$1" "$stage/agentflow.openapi.json"
cd "$stage"
python3 "$repo/scripts/sdk/generator/python-streams.py" agentflow.openapi.json > protocols.json
uv run --project "$repo/scripts/sdk/generator" --python 3.11 --locked datamodel-codegen \
  --input agentflow.openapi.json --input-file-type openapi --output-model-type pydantic_v2.BaseModel \
  --target-python-version 3.11 --disable-timestamp --output models.py \
  --generate-client httpx2 --client-protocols protocols.json --client-default-base-url http://localhost:8000 \
  --client-output client --client-package agentflow.generated.client --client-model-package agentflow.generated.models
mkdir -p "$dest/client"
rsync -a --delete client/ "$dest/client/"
cp models.py "$dest/models.py"
touch "$dest/__init__.py"
python3 -c 'import hashlib, pathlib; print(hashlib.sha256(pathlib.Path("agentflow.openapi.json").read_bytes()).hexdigest())' > "$dest/openapi.sha256"
