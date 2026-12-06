import os
import json
import base64
import logging
from datetime import datetime, timezone
from my_utils import helpers
import boto3
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

REQUIRED_FIELDS = ["zipcode", "ID", "interested", "providerType", "cUserId"]

# Resolve environment configuration for each provider type
EAT_PROVIDER_TABLE_NAME = os.environ.get("EAT_PROVIDER_TABLE_NAME", "eabu-eat-provider")
LIVE_PROVIDER_TABLE_NAME = os.environ.get("LIVE_PROVIDER_TABLE_NAME", "eabu-live-provider")
MOVE_PROVIDER_TABLE_NAME = os.environ.get("MOVE_PROVIDER_TABLE_NAME", "eabu-move-provider")
LIFESTYLE_PROVIDER_TABLE_NAME = os.environ.get("LIFESTYLE_PROVIDER_TABLE_NAME", "eabu-lifestyle-provider")
OTHER_PROVIDER_TABLE_NAME = os.environ.get("OTHER_PROVIDER_TABLE_NAME", "eabu-other-provider")

# New: interested tables
EAT_INTERESTED_TABLE_NAME = os.environ.get("EAT_INTERESTED_TABLE_NAME", "eabu-eat-interested")
LIVE_INTERESTED_TABLE_NAME = os.environ.get("LIVE_INTERESTED_TABLE_NAME", "eabu-live-interested")
MOVE_INTERESTED_TABLE_NAME = os.environ.get("MOVE_INTERESTED_TABLE_NAME", "eabu-move-interested")
LIFESTYLE_INTERESTED_TABLE_NAME = os.environ.get("LIFESTYLE_INTERESTED_TABLE_NAME", "eabu-lifestyle-interested")
OTHER_INTERESTED_TABLE_NAME = os.environ.get("OTHER_INTERESTED_TABLE_NAME", "eabu-other-interested")

REGION_NAME = os.environ.get("REGION_NAME", "us-east-1")

# Initialize AWS resources
dynamodb = boto3.resource("dynamodb", region_name=REGION_NAME)
eat_table = dynamodb.Table(EAT_PROVIDER_TABLE_NAME)
live_table = dynamodb.Table(LIVE_PROVIDER_TABLE_NAME)
move_table = dynamodb.Table(MOVE_PROVIDER_TABLE_NAME)
lifestyle_table = dynamodb.Table(LIFESTYLE_PROVIDER_TABLE_NAME)
other_table = dynamodb.Table(OTHER_PROVIDER_TABLE_NAME)

eat_interested_table = dynamodb.Table(EAT_INTERESTED_TABLE_NAME)
live_interested_table = dynamodb.Table(LIVE_INTERESTED_TABLE_NAME)
move_interested_table = dynamodb.Table(MOVE_INTERESTED_TABLE_NAME)
lifestyle_interested_table = dynamodb.Table(LIFESTYLE_INTERESTED_TABLE_NAME)
other_interested_table = dynamodb.Table(OTHER_INTERESTED_TABLE_NAME)

lambda_client = boto3.client("lambda", region_name=REGION_NAME)


def _get_table_for_provider(provider_type: str):
    """Return (table, table_name) for a given providerType."""
    normalized = (provider_type or "").strip().lower()
    if normalized == "live":
        return live_table, LIVE_PROVIDER_TABLE_NAME
    if normalized == "move":
        return move_table, MOVE_PROVIDER_TABLE_NAME
    if normalized == "lifestyle":
        return lifestyle_table, LIFESTYLE_PROVIDER_TABLE_NAME
    if normalized == "other":
        return other_table, OTHER_PROVIDER_TABLE_NAME
    # default / "eat"
    return eat_table, EAT_PROVIDER_TABLE_NAME


def _get_interested_table_for_provider(provider_type: str):
    normalized = (provider_type or "").strip().lower()
    if normalized == "live":
        return live_interested_table, LIVE_INTERESTED_TABLE_NAME
    if normalized == "move":
        return move_interested_table, MOVE_INTERESTED_TABLE_NAME
    if normalized == "lifestyle":
        return lifestyle_interested_table, LIFESTYLE_INTERESTED_TABLE_NAME
    if normalized == "other":
        return other_interested_table, OTHER_INTERESTED_TABLE_NAME
    # default / "eat"
    return eat_interested_table, EAT_INTERESTED_TABLE_NAME


def _ensure_interested_item_exists(provider_type: str, ID: int, cUserId: str):
    """
    For the given providerType, ensure a row exists in the corresponding *-interested table
    with the composite key (ID, cUserId). If it doesn't exist, insert one.
    """
    interested_table, interested_table_name = _get_interested_table_for_provider(provider_type)

    try:
        # Try to insert a new item only if it does not exist yet
        interested_table.put_item(
            Item={
                "ID": ID,
                "cUserId": cUserId,
                "createdAt": datetime.now(timezone.utc).isoformat(),
            },
            ConditionExpression="attribute_not_exists(ID) AND attribute_not_exists(cUserId)",
        )
        logger.info(
            "Inserted new interested item in %s for ID=%s, cUserId=%s",
            interested_table_name,
            ID,
            cUserId,
        )
        return True  # Indicate that a new item was created
    except interested_table.meta.client.exceptions.ConditionalCheckFailedException:
        # Item already exists; nothing to do
        logger.info(
            "Interested item already exists in %s for ID=%s, cUserId=%s",
            interested_table_name,
            ID,
            cUserId,
        )
        return False  # Indicate that the item already existed
    except (BotoCoreError, ClientError):
        logger.exception("Failed to ensure interested item exists in %s", interested_table_name)
        raise


def _remove_interested_item(provider_type: str, ID: int, cUserId: str):
    """Roll back the 'already interested' marker when the provider update did not apply."""
    interested_table, interested_table_name = _get_interested_table_for_provider(provider_type)
    try:
        interested_table.delete_item(Key={"ID": ID, "cUserId": cUserId})
    except (BotoCoreError, ClientError):
        logger.exception("Failed to roll back interested item in %s", interested_table_name)


def lambda_handler(event, context):
    logger.info("version=%s, top_keys=%s", event.get("version"), list(event.keys()))

    # Ensure method and body are valid
    if event.get("httpMethod") != "POST":
        return helpers._response(400, {"msg": "Bad Request: only POST is supported"})

    try:
        payload = helpers._parse_body(event)
        helpers._validate_payload(payload, REQUIRED_FIELDS)
    except ValueError as ve:
        logger.warning("Validation error: %s", ve)
        return helpers._response(400, {"msg": str(ve)})

    # Only the signed-in user may act as themselves.
    denied = helpers.authorize_user(event, payload.get("cUserId"))
    if denied:
        return denied

    provider_type = payload.get("providerType", "eat")
    table, table_name = _get_table_for_provider(provider_type)

    try:
        zipcode = str(payload["zipcode"])
        ID = int(payload["ID"])
        interested = int(payload["interested"])
        cUserId = str(payload["cUserId"])
    except (TypeError, ValueError):
        return helpers._response(400, {"msg": "Invalid payload"})

    if interested < 1:
        return helpers._response(400, {"msg": "Invalid interested value"})

    # 1) Ensure row exists in appropriate *-interested table
    try:
        created = _ensure_interested_item_exists(provider_type, ID, cUserId)
    except Exception:
        return helpers._response(
            500,
            {
                "msg": "Failed to update interested table "
                },
        )

    # If the row already existed, stop and tell the caller
    if not created:
        return helpers._response(
            200,
            {
                "message": "You already showed interest for this item",
                "providerType": provider_type,
            }
        )

    # 2) Update the provider's interest counter, allowing only an increment of exactly one.
    condition = "attribute_exists(zipcode) AND attribute_exists(ID) AND "
    if interested == 1:
        condition += "(attribute_not_exists(interested_by) OR interested_by = :prev)"
    else:
        condition += "interested_by = :prev"
    try:
        response = table.update_item(
            Key={
                "zipcode": zipcode,
                "ID": ID
            },
            UpdateExpression="SET interested_by = :is",
            ExpressionAttributeValues={
                ":is": interested,
                ":prev": interested - 1,
            },
            ConditionExpression=condition,
            ReturnValues="UPDATED_NEW",
        )
    except table.meta.client.exceptions.ConditionalCheckFailedException:
        logger.warning(
            "Interest update rejected for %s: zipcode=%s, ID=%s, interested=%s",
            table_name, zipcode, ID, interested,
        )
        _remove_interested_item(provider_type, ID, cUserId)
        return helpers._response(409, {"msg": "Could not update interest; refresh and try again"})
    except (BotoCoreError, ClientError):
        logger.exception("Failed to update item in DynamoDB")
        _remove_interested_item(provider_type, ID, cUserId)
        return helpers._response(500, {"msg": "Failed to update interest"})

    return helpers._response(
        200,
        {
            "message": "Rating updated",
            "providerType": provider_type,
        }
    )