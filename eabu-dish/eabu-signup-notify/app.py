"""Cognito post confirmation trigger: email the admin when someone finishes signing up.

Runs once a new account is confirmed (PostConfirmation_ConfirmSignUp), for US and India alike
(one user pool). The email to SIGNUP_EMAIL names the User Id, the time and, if they used
Invited by, the inviter (read from the ref#<user> row eabu-pre-signup saved). The new user's
email and other details are left out, and nothing about them is logged.

Never fails the sign-up: any error is logged and the event is returned unchanged. Password
resets (PostConfirmation_ConfirmForgotPassword) are ignored. This function has no API route;
it's attached to the user pool by scripts/attach-pre-signup-trigger.py --trigger post-confirmation.
"""
import logging
import os
from datetime import datetime, timezone

import boto3

from my_utils import helpers

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

REGION = os.environ.get("REGION_NAME", "us-east-1")
ses = boto3.client("ses", region_name=REGION)
credits = boto3.resource("dynamodb", region_name=REGION).Table(
    os.environ.get("POST_CREDITS_TABLE_NAME", "eabu-post-credits"))
SENDER = f"eabu <{os.environ.get('SENDER_EMAIL', 'eabu@eabu.net')}>"
SIGNUP_EMAIL = os.environ.get("SIGNUP_EMAIL", "")


def _inviter(user_id):
    try:
        item = credits.get_item(Key={"userId": helpers.referral_key(user_id)}).get("Item") or {}
        return item.get("invitedBy")
    except Exception:
        logger.exception("Inviter lookup failed; emailing without it")
        return None


def lambda_handler(event, context):
    if event.get("triggerSource") != "PostConfirmation_ConfirmSignUp" or not SIGNUP_EMAIL:
        return event
    try:
        user_id = str(event.get("userName") or "").strip()
        when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
        lines = [f"New eabu sign-up: {user_id}", f"Time: {when}"]
        inviter = _inviter(user_id)
        if inviter:
            lines.append(f"Invited by: {inviter}")
        ses.send_email(
            Source=SENDER,
            Destination={"ToAddresses": [SIGNUP_EMAIL]},
            Message={"Subject": {"Data": f"New eabu sign-up: {user_id}"},
                     "Body": {"Text": {"Data": "\n".join(lines)}}},
        )
    except Exception:
        logger.exception("Sign-up email failed; sign-up goes ahead")
    return event
