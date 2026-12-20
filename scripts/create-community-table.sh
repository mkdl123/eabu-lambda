#!/usr/bin/env bash
# Create eabu-community: "From our community" cards, business posts copied (with the member's
# consent) from the eabu Facebook group by scripts/community.py ({zipcode, ID}; the ID counter is
# the row {zipcode "11111", ID 100}). DynamoDB TTL on expiresAt removes a card 60 days after it was
# added or refreshed. Not part of the SAM stack, like the other tables.
#
#   ./scripts/create-community-table.sh            # report only, changes nothing
#   ./scripts/create-community-table.sh --apply    # create it if missing (and seed the counter)
#
# Run this BEFORE `sam deploy`.
set -euo pipefail

REGION="${AWS_REGION:-us-east-1}"
NAME="eabu-community"
APPLY=false
[[ "${1:-}" == "--apply" ]] && APPLY=true
[[ $# -eq 0 || "${1:-}" == "--apply" ]] || { echo "usage: $0 [--apply]" >&2; exit 2; }

if aws dynamodb describe-table --region "$REGION" --table-name "$NAME" >/dev/null 2>&1; then
  echo "ok       $NAME"; exit 0
fi
if ! $APPLY; then echo "missing  $NAME"; exit 0; fi
aws dynamodb create-table --region "$REGION" --table-name "$NAME" --billing-mode PAY_PER_REQUEST \
  --attribute-definitions AttributeName=zipcode,AttributeType=S AttributeName=ID,AttributeType=N \
  --key-schema AttributeName=zipcode,KeyType=HASH AttributeName=ID,KeyType=RANGE >/dev/null
aws dynamodb wait table-exists --region "$REGION" --table-name "$NAME"
aws dynamodb update-time-to-live --region "$REGION" --table-name "$NAME" \
  --time-to-live-specification Enabled=true,AttributeName=expiresAt >/dev/null
aws dynamodb put-item --region "$REGION" --table-name "$NAME" \
  --item '{"zipcode": {"S": "11111"}, "ID": {"N": "100"}, "total_count": {"N": "100"}}' >/dev/null
echo "created  $NAME (TTL on expiresAt, counter at 100)"
