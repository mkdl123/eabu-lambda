"""Sellers post in "Something else" (category "other"): anything that doesn't fit Food, Household,
Transport or Lifestyle, items as well as services. Seller only: there are no buyer requests or offers
in this category. Otherwise the same as provider-post-lifestyle."""
import os
import json
import base64
import logging
from datetime import datetime, timezone
from my_utils import content_filter, helpers
import boto3
from botocore.exceptions import BotoCoreError, ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Contact: a verified email (helpers.checked_seller_contact; a phone too while CONTACT_VERIFY_MODE is off).
REQUIRED_FIELDS = ["zipcode", "title", "description", "userId", "latitude", "longitude"]

# Resolve environment configuration
table_name = os.environ.get("OTHER_PROVIDER_TABLE_NAME", "eabu-other-provider")
region = os.environ.get("REGION_NAME", "us-east-1")
# Initialize AWS resources (reuse across invocations if desired)
dynamodb = boto3.resource("dynamodb", region_name=region)
table = dynamodb.Table(table_name)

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
    # Something else can list items as well as services: no weapons, drugs or tobacco.
    bad_field = content_filter.prohibited_item_field(payload)
    if bad_field:
        return helpers._response(400, {"msg": content_filter.prohibited_item_message(bad_field), "code": "ITEM_NOT_ALLOWED"})

    # Only the signed-in user may act as themselves.
    denied = helpers.authorize_user(event, payload.get("userId"))
    if denied:
        return denied
    # The seller's contact: a verified email (no phone) once CONTACT_VERIFY_MODE is enforce.
    phone, email, bad_contact = helpers.checked_seller_contact(event, payload, payload.get("userId"), "phone", "email")
    if bad_contact:
        return bad_contact
    # At most helpers.POST_LIMIT posts in 30 days across all categories (sellers can't delete posts).
    limited, spent_credit = helpers.post_allowance(table, payload["userId"])
    if limited:
        return limited
    logger.info("userId=%s", payload["userId"] if isinstance(payload["userId"], str) else str(payload["userId"]));
    partition_key = 100
    new_counter_value = helpers.increment_counter(partition_key, table)
    item = {
        "ID": int(new_counter_value),
        "zipcode": str(payload["zipcode"]),
        "userId": payload["userId"] if isinstance(payload["userId"], str) else str(payload["userId"]),
        "title": payload["title"],
        "description": payload["description"],
        "interested_by": 0,
        "totalstars": 0,
        "ratingscount": 0,
        "phone": phone,
        "latitude": str(payload["latitude"]),
        "longitude": str(payload["longitude"]),
        "createdAt": str(datetime.now().isoformat()),
        "expiresAt": helpers.post_expires_at(),  # DynamoDB TTL deletes the post then
    }
    if email:
        item["email"] = email
    # Optional street address so buyers/sellers can find the place on a map.
    address = helpers.optional_address(payload)
    if address:
        item["address"] = address
        item.update(helpers.address_location(payload))  # pin for the Home map

    try:
        table.put_item(Item=item)
    except (BotoCoreError, ClientError) as e:
        logger.exception("Failed to write item to DynamoDB")
        if spent_credit:
            helpers.refund_post_credit(payload["userId"])
        return helpers._response(500, {"msg": "Failed to create listing"})

    body = {"message": "Listing posted", "ID": item["ID"]}
    # Their first post after being invited by a friend counts for the inviter (no post reward).
    reward = helpers.reward_referral(item["userId"])
    if reward:
        body["referralPosts"] = reward
    return helpers._response(200, body)
