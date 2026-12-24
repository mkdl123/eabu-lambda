"""Signed tokens for the shareable web pages (www.eabu.net/p/<token>).

A token is <code>-<category>-<zip>-<ID>-<HMAC>, code s (seller post), b (buyer request) or c ("From our
community" card). The key is the SSM SecureString /eabu/share-link-secret; changing it breaks every link.
Used by eabu-public-post (makes and checks them), eabu-community (each card carries its shareUrl, so
guests can share it too) and scripts/community.py (prints it).
"""
import hashlib
import hmac
import os
import re

import boto3

SITE = os.environ.get("SHARE_SITE_URL", "https://www.eabu.net")
SECRET_PARAM = os.environ.get("SHARE_SECRET_PARAM", "/eabu/share-link-secret")
MASK = "[sign up to see]"
_EMAIL_IN_TEXT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_PHONE_IN_TEXT = re.compile(r"(?<!\w)(?:\+?(?:1|91)[\s.-]?)?\(?\d{3,5}\)?[\s.-]?\d{3}[\s.-]?\d{4}(?!\w)")
_secret = None


def _key():
    global _secret
    if _secret is None:
        ssm = boto3.client("ssm", region_name=os.environ.get("REGION_NAME", "us-east-1"))
        _secret = ssm.get_parameter(Name=SECRET_PARAM, WithDecryption=True)["Parameter"]["Value"].encode()
    return _secret


def sign(code, category, zipcode, item_id):
    msg = f"{code}-{category}-{zipcode}-{item_id}".encode()
    return hmac.new(_key(), msg, hashlib.sha256).hexdigest()[:20]


def url(code, category, zipcode, item_id):
    item_id = int(item_id)
    return f"{SITE}/p/{code}-{category}-{zipcode}-{item_id}-{sign(code, category, zipcode, item_id)}"


def community_url(card):
    return url("c", card["category"], card["zipcode"], card["ID"])


def mask_contacts(text):
    """The text without phone numbers and emails (what guests see)."""
    return _PHONE_IN_TEXT.sub(MASK, _EMAIL_IN_TEXT.sub(MASK, text))
