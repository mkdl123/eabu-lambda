#!/usr/bin/env bash
# Create the DynamoDB tables for "Something else" (category "other", 2.7.2): seller posts only, so
# no consumer or offer table. Not part of the SAM stack; keys and indexes match eabu-lifestyle-*.
#
#   ./scripts/create-other-tables.sh            # report only, changes nothing
#   ./scripts/create-other-tables.sh --apply    # create the missing tables and turn on post expiry
#
# Run this BEFORE `sam deploy`: the feeds, ratings, post limit and account deletion read
# eabu-other-provider (and the interest/rating tables), so they fail if the code goes out first.
set -euo pipefail

REGION="${AWS_REGION:-us-east-1}"
APPLY=false
[[ "${1:-}" == "--apply" ]] && APPLY=true
[[ $# -eq 0 || "${1:-}" == "--apply" ]] || { echo "usage: $0 [--apply]" >&2; exit 2; }

exists() { aws dynamodb describe-table --region "$REGION" --table-name "$1" >/dev/null 2>&1; }

create() { # name, then create-table arguments
  local name="$1"; shift
  if exists "$name"; then echo "ok       $name"; return; fi
  if ! $APPLY; then echo "missing  $name"; return; fi
  aws dynamodb create-table --region "$REGION" --table-name "$name" \
    --billing-mode PAY_PER_REQUEST "$@" >/dev/null
  aws dynamodb wait table-exists --region "$REGION" --table-name "$name"
  echo "created  $name"
}

create eabu-other-provider \
  --attribute-definitions AttributeName=zipcode,AttributeType=S AttributeName=ID,AttributeType=N AttributeName=userId,AttributeType=S \
  --key-schema AttributeName=zipcode,KeyType=HASH AttributeName=ID,KeyType=RANGE \
  --global-secondary-indexes '[{"IndexName":"userId-index","KeySchema":[{"AttributeName":"userId","KeyType":"HASH"}],"Projection":{"ProjectionType":"ALL"}}]'

for table in eabu-other-interested eabu-other-rated; do
  create "$table" \
    --attribute-definitions AttributeName=ID,AttributeType=N AttributeName=cUserId,AttributeType=S \
    --key-schema AttributeName=ID,KeyType=HASH AttributeName=cUserId,KeyType=RANGE
done

if $APPLY; then
  # The ID counter row (ID 100, zipcode 11111, helpers.increment_counter), started at 100 so the first
  # post is 101 like the other tables' range; left alone if it's there.
  aws dynamodb put-item --region "$REGION" --table-name eabu-other-provider \
    --item '{"zipcode":{"S":"11111"},"ID":{"N":"100"},"total_count":{"N":"100"}}' \
    --condition-expression "attribute_not_exists(ID)" >/dev/null 2>&1 && echo "counter  eabu-other-provider" || echo "ok       eabu-other-provider counter"
  # Posts expire 60 days after their last post or repost, like the other seller tables.
  status=$(aws dynamodb describe-time-to-live --region "$REGION" --table-name eabu-other-provider \
    --query TimeToLiveDescription.TimeToLiveStatus --output text)
  if [[ "$status" != "ENABLED" && "$status" != "ENABLING" ]]; then
    aws dynamodb update-time-to-live --region "$REGION" --table-name eabu-other-provider \
      --time-to-live-specification Enabled=true,AttributeName=expiresAt >/dev/null
    echo "ttl      eabu-other-provider expiresAt"
  else
    echo "ok       eabu-other-provider ttl"
  fi
else
  echo "Report only. Re-run with --apply to create missing tables."
fi
