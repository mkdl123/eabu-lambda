import os
import json
import base64
import logging
from datetime import datetime, timezone
from my_utils import helpers
import boto3
from botocore.exceptions import BotoCoreError, ClientError
from boto3.dynamodb.conditions import Key

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

REQUIRED_FIELDS = ["itemId", "serviceCategory", "zipcode"]

EAT_PROVIDER_TABLE_NAME = "eabu-eat-provider"
LIVE_PROVIDER_TABLE_NAME = "eabu-live-provider"
MOVE_PROVIDER_TABLE_NAME = "eabu-move-provider"
LIFESTYLE_PROVIDER_TABLE_NAME = "eabu-lifestyle-provider"
OTHER_PROVIDER_TABLE_NAME = "eabu-other-provider"

# Existing index (if you still use it elsewhere)
ITEM_ID_INDEX_NAME = "itemId-index"
# New composite index to locate the item via (userId, itemId)

# Set these to your table's *actual* primary key attribute names.


def _resolve_table_name(service_category: str) -> str:
    if service_category == "Eat":
        return os.environ.get("EAT_PROVIDER_TABLE_NAME", EAT_PROVIDER_TABLE_NAME)
    if service_category == "Live":
        return os.environ.get("LIVE_PROVIDER_TABLE_NAME", LIVE_PROVIDER_TABLE_NAME)
    if service_category == "Lifestyle":
        return os.environ.get("LIFESTYLE_PROVIDER_TABLE_NAME", LIFESTYLE_PROVIDER_TABLE_NAME)
    if service_category == "Other":
        return os.environ.get("OTHER_PROVIDER_TABLE_NAME", OTHER_PROVIDER_TABLE_NAME)
    return os.environ.get("MOVE_PROVIDER_TABLE_NAME", MOVE_PROVIDER_TABLE_NAME)


region = os.environ.get("REGION_NAME", "us-east-1")
dynamodb = boto3.resource("dynamodb", region_name=region)


def lambda_handler(event, context):
    logger.info("version=%s, top_keys=%s", event.get("version"), list(event.keys()))

    if event.get("httpMethod") != "POST":
        return helpers._response(400, {"msg": "Bad Request: only POST is supported"})

    try:
        payload = helpers._parse_body(event)
        helpers._validate_payload(payload, REQUIRED_FIELDS)
    except ValueError as ve:
        logger.warning("Validation error: %s", ve)
        return helpers._response(400, {"msg": str(ve)})

    table_name = _resolve_table_name(payload.get("serviceCategory"))
    table = dynamodb.Table(table_name)

    # Ensure itemId is an integer (since your ID comparisons expect numeric)
    try:
        item_id = int(payload["itemId"])
    except (TypeError, ValueError):
        return helpers._response(400, {"msg": "itemId must be an integer"})

    zipcode = str(payload["zipcode"])
    created_at = datetime.now(timezone.utc).isoformat()

    denied = helpers.require_authenticated(event)
    if denied:
        return denied

    # Reposting a listing from more than 30 days ago counts as a new post toward the limit;
    # reposting a newer one doesn't (it is already counted).
    try:
        current = table.get_item(Key={"zipcode": zipcode, "ID": item_id},
                                 ProjectionExpression="userId, createdAt").get("Item")
    except (BotoCoreError, ClientError):
        logger.exception("Failed to look up listing")
        return helpers._response(500, {"msg": "Failed to update item"})
    if not current or (helpers.auth_enforced() and current.get("userId") != helpers.get_caller_id(event)):
        return helpers._response(404, {"msg": f"No item found for itemId={item_id}"})
    spent_credit = False
    if str(current.get("createdAt", "")) < helpers.post_limit_cutoff():
        limited, spent_credit = helpers.post_allowance(table, current.get("userId"))
        if limited:
            return limited

    # Only the owner of a listing may repost it.
    condition = "attribute_exists(ID)"
    values = {":createdAt": created_at, ":expiresAt": helpers.post_expires_at()}
    if helpers.auth_enforced():
        condition += " AND userId = :caller"
        values[":caller"] = helpers.get_caller_id(event)

    try:
        # 1) Query by the (userId, itemId) GSI to locate the exact record.
        # Assumes index keys are: partition key = userId, sort key = itemId


        updated = table.update_item(
            Key={
                "zipcode": zipcode,
                "ID": item_id
            },
            UpdateExpression="SET createdAt = :createdAt, expiresAt = :expiresAt",
            ConditionExpression=condition,
            ExpressionAttributeValues=values,
            ReturnValues="ALL_NEW",
        ).get("Attributes", {})

    except (ClientError, BotoCoreError, ValueError) as e:
        if spent_credit:
            helpers.refund_post_credit(current.get("userId"))
        if isinstance(e, ClientError) and e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return helpers._response(404, {"msg": f"No item found for itemId={item_id}"})
        logger.exception("Failed to update item in DynamoDB")
        return helpers._response(
            500,
            {"msg": "Failed to update item"},
        )

    # The listing now lives another POST_TTL_DAYS; give its pictures the same.
    category = {"Eat": "eat", "Live": "live", "Lifestyle": "lifestyle", "Other": "other"}.get(payload.get("serviceCategory"), "move")
    helpers.refresh_listing_pictures(updated, category)

    return helpers._response(200, {"message": "Item updated", "itemId": item_id,  "createdAt": created_at})