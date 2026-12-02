"""Verify an email address a seller or advertiser wants buyers to contact them at.

POST /verify-email  body {"email"}          -> sends a 6-digit code to that address
                    body {"email", "code"}  -> checks the code
Both answer {"verified": true} when the address is (now) verified for the caller, and the first
answers {"verified": false, "sent": true} when a code went out.

The caller's account email is already verified (its code was confirmed at sign-up), so it never
needs a code. A verified address is remembered as its SHA-256 in verifiedEmails on the caller's
eabu-post-credits row (deleted with the account); the post, offer and ad functions check it
(helpers.checked_seller_contact). Pending codes live in eabu-rate-limit for CODE_MINUTES (TTL),
stored only as a hash, with at most MAX_TRIES guesses. Codes are limited per user and per address
per hour, so the route can't be used to flood someone's inbox. Addresses and codes are never logged.
"""
import hashlib
import hmac
import logging
import os
import secrets
import time

import boto3
from botocore.exceptions import BotoCoreError, ClientError

from my_utils import helpers

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

CODE_MINUTES = 15
MAX_TRIES = 5
CODES_PER_USER_PER_HOUR = 5
CODES_PER_EMAIL_PER_HOUR = 3
SENDER = f"eabu <{os.environ.get('SENDER_EMAIL', 'eabu@eabu.net')}>"

ses = boto3.client("ses", region_name=os.environ.get("REGION_NAME", "us-east-1"))


def _code_key(user_id, email_h):
    return f"vcode#{user_id}#{email_h}"


def _code_hash(user_id, email_h, code):
    return hashlib.sha256(f"{user_id}#{email_h}#{code}".encode("utf-8")).hexdigest()


def _over_limit(key, limit):
    """Count one more use of key this hour; True if that goes over limit."""
    hour = int(time.time() // 3600)
    res = helpers._rate_limit_table().update_item(
        Key={"key": f"{key}#{hour}"},
        UpdateExpression="ADD #n :one SET expiresAt = if_not_exists(expiresAt, :exp)",
        ExpressionAttributeNames={"#n": "count"},
        ExpressionAttributeValues={":one": 1, ":exp": (hour + 2) * 3600},
        ReturnValues="UPDATED_NEW",
    )
    return int(res["Attributes"]["count"]) > limit


def _already_verified(event, user_id, email):
    return helpers.email_verified_for(event, user_id, email)


def _send_code(user_id, email, email_h):
    if _over_limit(f"vemail#u#{user_id}", CODES_PER_USER_PER_HOUR) or \
            _over_limit(f"vemail#e#{email_h}", CODES_PER_EMAIL_PER_HOUR):
        return helpers._response(429, {"msg": "Too many codes asked for. Please try again in an hour.",
                                       "code": "TOO_MANY_CODES"})
    code = f"{secrets.randbelow(10 ** 6):06d}"
    helpers._rate_limit_table().put_item(Item={
        "key": _code_key(user_id, email_h),
        "codeHash": _code_hash(user_id, email_h, code),
        "tries": 0,
        "expiresAt": int(time.time()) + CODE_MINUTES * 60,
    })
    ses.send_email(
        Source=SENDER,
        Destination={"ToAddresses": [email]},
        Message={
            "Subject": {"Data": f"Your eabu code: {code}"},
            "Body": {"Text": {"Data": (
                f"Your eabu verification code is {code}\n\n"
                "Enter it in the eabu app so buyers can contact you at this email address. "
                f"It expires in {CODE_MINUTES} minutes.\n\n"
                "If you didn't ask for this, you can ignore this email: nothing will be posted with "
                "your address unless the code is entered.\n\n— eabu")}},
        },
    )
    return helpers._response(200, {"verified": False, "sent": True, "minutes": CODE_MINUTES})


def _check_code(user_id, email_h, code):
    table = helpers._rate_limit_table()
    key = {"key": _code_key(user_id, email_h)}
    row = table.get_item(Key=key).get("Item")
    if not row or int(row.get("expiresAt") or 0) < time.time():
        return helpers._response(400, {"msg": "That code has expired. Please ask for a new one.",
                                       "code": "CODE_EXPIRED"})
    if int(row.get("tries") or 0) >= MAX_TRIES:
        table.delete_item(Key=key)
        return helpers._response(400, {"msg": "Too many wrong codes. Please ask for a new one.",
                                       "code": "CODE_EXPIRED"})
    if not hmac.compare_digest(str(row.get("codeHash")), _code_hash(user_id, email_h, code)):
        table.update_item(Key=key, UpdateExpression="ADD tries :one", ExpressionAttributeValues={":one": 1})
        return helpers._response(400, {"msg": "That code isn't right. Please check it and try again.",
                                       "code": "BAD_CODE"})
    helpers.post_credits_table().update_item(
        Key={"userId": str(user_id)},
        UpdateExpression=f"ADD {helpers.VERIFIED_EMAILS_FIELD} :h",
        ExpressionAttributeValues={":h": {email_h}},
    )
    table.delete_item(Key=key)
    return helpers._response(200, {"verified": True})


@helpers.cors
def lambda_handler(event, context):
    if (event.get("httpMethod") or "").upper() != "POST":
        return helpers._response(405, {"msg": "Method not allowed"})
    try:
        body = helpers._parse_body(event)
    except ValueError:
        return helpers._response(400, {"msg": "Invalid JSON format"})

    user_id = helpers.get_caller_id(event)
    if user_id is None:
        return helpers._response(401, {"msg": "Unauthorized"})
    email = str(body.get("email") or "").strip()
    if not email or len(email) > 254 or not helpers.EMAIL_RE.match(email):
        return helpers._response(400, {"msg": "Enter a valid email address"})
    code = str(body.get("code") or "").strip()
    if code and (len(code) != 6 or not code.isdigit()):
        return helpers._response(400, {"msg": "The code is 6 digits.", "code": "BAD_CODE"})

    try:
        if _already_verified(event, user_id, email):
            return helpers._response(200, {"verified": True})
        email_h = helpers.email_hash(email)
        return _check_code(user_id, email_h, code) if code else _send_code(user_id, email, email_h)
    except (BotoCoreError, ClientError):
        logger.exception("Email verification failed")
        return helpers._response(503, {"msg": "Couldn't verify the email right now. Please try again."})
