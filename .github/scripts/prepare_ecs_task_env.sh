#!/usr/bin/env bash
set -euo pipefail

: "${DEPLOY_ENVIRONMENT:?DEPLOY_ENVIRONMENT is required}"
: "${ECS_CONTAINER_NAME:?ECS_CONTAINER_NAME is required}"
: "${ECS_SECRET_NAMES:?ECS_SECRET_NAMES is required as a comma-separated allowlist}"
: "${GITHUB_SHA:?GITHUB_SHA is required}"
: "${GITHUB_ACTOR:?GITHUB_ACTOR is required}"

TASK_DEFINITION_PATH="${TASK_DEFINITION_PATH:-task-definition.json}"
ENV_VARS_PATH="${ENV_VARS_PATH:-env-vars.txt}"
SANITIZED_TASK_DEFINITION_PATH="${SANITIZED_TASK_DEFINITION_PATH:-task-definition-next.json}"
SECRET_NAME_PATTERN="${SECRET_NAME_PATTERN:-(_SECRET|SECRET$|TOKEN|PASSWORD|API_KEY|PRIVATE_KEY|DATABASE_URL|REDIS_URL|AURORA_)}"

jq 'to_entries | map(select(.key | test("^(github_|GITHUB_)") | not)) | from_entries' secrets.json > secrets-filtered.json
jq --arg secretPattern "$SECRET_NAME_PATTERN" \
  'to_entries
   | map(
       select(.key | test("^(github_|GITHUB_)") | not)
       | select(.key | test($secretPattern) | not)
     )
   | from_entries' vars.json > vars-filtered.json

jq -r 'to_entries | map("\(.key)=\(.value|tostring)") | .[]' vars-filtered.json > "$ENV_VARS_PATH"

{
  echo "GITHUB_SHA=$GITHUB_SHA"
  echo "RELEASE_VERSION=$GITHUB_SHA"
  echo "DD_VERSION=$GITHUB_SHA"
  echo "DEPLOYED_AT=$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "DEPLOYED_BY=$GITHUB_ACTOR"
} >> "$ENV_VARS_PATH"

SECRET_PREFIX="agentflow/${DEPLOY_ENVIRONMENT}/${ECS_CONTAINER_NAME}"
: > secret-refs.jsonl

while IFS= read -r key; do
  [ -n "$key" ] || continue
  if ! jq -e --arg key "$key" 'has($key)' secrets-filtered.json >/dev/null; then
    echo "Required GitHub secret '$key' is not configured" >&2
    exit 1
  fi

  value="$(jq -r --arg key "$key" '.[$key] | tostring' secrets-filtered.json)"
  secret_name="${SECRET_PREFIX}/${key}"

  if arn="$(aws secretsmanager describe-secret --secret-id "$secret_name" --query ARN --output text 2>/dev/null)"; then
    aws secretsmanager put-secret-value --secret-id "$secret_name" --secret-string "$value" >/dev/null
  else
    arn="$(
      aws secretsmanager create-secret \
        --name "$secret_name" \
        --description "Managed by AgentFlow deploy workflow for ${DEPLOY_ENVIRONMENT}/${ECS_CONTAINER_NAME}/${key}" \
        --secret-string "$value" \
        --query ARN \
        --output text
    )"
  fi

  jq -cn --arg name "$key" --arg valueFrom "$arn" '{name: $name, valueFrom: $valueFrom}' >> secret-refs.jsonl

  if [ "$key" = "DATADOG_API_KEY" ]; then
    jq -cn --arg name "DD_API_KEY" --arg valueFrom "$arn" '{name: $name, valueFrom: $valueFrom}' >> secret-refs.jsonl
  fi
done < <(printf '%s\n' "$ECS_SECRET_NAMES" | tr ',' '\n' | sed 's/^[[:space:]]*//;s/[[:space:]]*$//' | sed '/^$/d')

jq -s '.' secret-refs.jsonl > secret-refs.json

jq \
  --arg container "$ECS_CONTAINER_NAME" \
  --arg secretPattern "$SECRET_NAME_PATTERN" \
  --slurpfile secretRefs secret-refs.json \
  '
    ($secretRefs[0] // []) as $refs
    | ($refs | map(.name)) as $refNames
    | .containerDefinitions |= map(
        if .name == $container then
          (
            [(.environment // [])[]?.name | select(test($secretPattern))]
            + $refNames
          ) as $scrubNames
          | .environment = (
              (.environment // [])
              | map(select(.name as $name | ($scrubNames | index($name) | not)))
            )
          | .secrets = (
              ((.secrets // []) | map(select(.name as $name | ($refNames | index($name) | not))))
              + $refs
            )
        else
          .
        end
      )
  ' "$TASK_DEFINITION_PATH" > "$SANITIZED_TASK_DEFINITION_PATH"

mv "$SANITIZED_TASK_DEFINITION_PATH" "$TASK_DEFINITION_PATH"

echo "Prepared $(wc -l < "$ENV_VARS_PATH") non-secret environment variables"
echo "Prepared $(jq 'length' secret-refs.json) ECS secret references"

rm -f secrets-filtered.json vars-filtered.json secret-refs.json secret-refs.jsonl
