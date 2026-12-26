"""Apple in-app purchase checks: paid ads (the $9.99 / 3-month auto-renewing subscription)
and extra posts (the $0.99 consumable pack).

Only the functions that take payments import this module, and only they list
app-store-server-library in their requirements, so the other functions stay small.

The app buys the subscription with StoreKit and passes `appAccountToken`, a UUID the
backend derives from the signed-in user (`account_token`). Every signed transaction
or notification is verified against Apple's root certificates (bundled next to this
file) before anything is trusted, and the token ties a purchase to the Eabu user who
made it.
"""
import hashlib
import os
import uuid
from datetime import datetime, timezone

CERT_DIR = os.path.join(os.path.dirname(__file__), "apple_certs")
# A fixed namespace, so the same user always gets the same token. Never change it:
# existing subscriptions carry tokens made from it.
_TOKEN_NAMESPACE = uuid.UUID("6f1c9a52-4d8e-4b7a-9f3e-2c5d8a1b7e40")

PAID_STATUS = "active"        # the status the public ad list shows
AWAITING_STATUS = "awaiting_payment"
EXPIRED_STATUS = "expired"
FREE_AD_DAYS = 90             # a free ad runs for 3 months, like one paid period
# Since 2026-12-26 every ad is free, one at a time per owner. False brings back the old rule:
# the first ad free, later ones through the App Store subscription.
ADS_FREE = True


def first_ad_free(owner_ads):
    """True if none of the owner's ads (paid=True rows) has ever gone live, free or bought."""
    return not any(a.get("freeAd") or a.get("activatedAt") or a.get("originalTransactionId")
                   for a in owner_ads)


def free_ad_marker_keys(user_id, email=None):
    """Ad-table keys of the rows that say "this User Id / account email already had an ad".

    They hold only hashes and no ownerUserId, so deleting the account keeps them: a
    re-created account with the same User Id or email doesn't get a second free ad.
    """
    def h(value):
        return hashlib.sha256(str(value).strip().lower().encode("utf-8")).hexdigest()
    keys = [{"zipcode": f"freead#u#{h(user_id)}", "ID": 0}]
    if email:
        keys.append({"zipcode": f"freead#e#{h(email)}", "ID": 0})
    return keys


def free_ad_used_before(table, user_id, email=None):
    """True if a marker exists for this User Id or email (an earlier, deleted account)."""
    return any("Item" in table.get_item(Key=k) for k in free_ad_marker_keys(user_id, email))


def mark_free_ad_used(writer, user_id, email=None):
    """Write the markers; writer is the ad table or a batch_writer on it."""
    now = datetime.now(timezone.utc).isoformat()
    for k in free_ad_marker_keys(user_id, email):
        writer.put_item(Item={**k, "freeAdUsed": True, "markedAt": now})


def next_ad_free(table, owner_ads, user_id, email=None):
    """True if this owner's next ad costs nothing."""
    return ADS_FREE or (first_ad_free(owner_ads) and not free_ad_used_before(table, user_id, email))


class PurchaseError(ValueError):
    """A purchase or notification that failed verification or doesn't belong here."""


def bundle_id():
    return os.environ.get("APP_BUNDLE_ID", "net.eabu.app")


def product_id():
    return os.environ.get("AD_PRODUCT_ID", "net.eabu.app.ad.quarterly")


def posts_product_id():
    """The $0.99 consumable that adds helpers.POSTS_PER_PACK extra posts."""
    return os.environ.get("POSTS_PRODUCT_ID", "net.eabu.app.posts15")


def account_token(user_id):
    """The appAccountToken for a user: a stable UUID, so no user id goes to Apple."""
    return str(uuid.uuid5(_TOKEN_NAMESPACE, str(user_id)))


def _root_certs():
    certs = []
    for name in sorted(os.listdir(CERT_DIR)):
        if name.endswith(".cer"):
            with open(os.path.join(CERT_DIR, name), "rb") as f:
                certs.append(f.read())
    return certs


_verifiers = {}


def _verifier(environment):
    """One verifier per environment, reused while the container is warm."""
    if environment not in _verifiers:
        from appstoreserverlibrary.models.Environment import Environment
        from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier
        env = Environment.PRODUCTION if environment == "Production" else Environment.SANDBOX
        app_id = os.environ.get("APP_APPLE_ID", "").strip()
        _verifiers[environment] = SignedDataVerifier(
            _root_certs(), True, env, bundle_id(),
            int(app_id) if environment == "Production" and app_id.isdigit() else None)
    return _verifiers[environment]


def _environments():
    """Production first; Sandbox (TestFlight and Xcode builds) unless turned off.

    Production purchases can only be verified once APP_APPLE_ID is set."""
    envs = ["Production"] if os.environ.get("APP_APPLE_ID", "").strip().isdigit() else []
    if os.environ.get("IAP_ALLOW_SANDBOX", "true").lower() == "true":
        envs.append("Sandbox")
    return envs


def _try_each(method, signed):
    from appstoreserverlibrary.signed_data_verifier import VerificationException
    last = "no App Store environment is configured"
    for environment in _environments():
        try:
            return getattr(_verifier(environment), method)(signed), environment
        except VerificationException as e:
            last = e
    raise PurchaseError(f"verification failed: {getattr(last, 'status', last)}")


def verify_transaction(signed_transaction):
    """Verified transaction details as a plain dict, or PurchaseError."""
    tx, environment = _try_each("verify_and_decode_signed_transaction", signed_transaction)
    return _transaction_dict(tx, environment)


def verify_renewal_info(signed_renewal_info):
    info, _ = _try_each("verify_and_decode_renewal_info", signed_renewal_info)
    return {"autoRenew": getattr(info, "rawAutoRenewStatus", None) == 1,
            "originalTransactionId": info.originalTransactionId}


def verify_notification(signed_payload):
    """A verified App Store Server Notification (V2) as a plain dict, or PurchaseError."""
    note, environment = _try_each("verify_and_decode_notification", signed_payload)
    data = note.data
    out = {"type": note.rawNotificationType, "subtype": note.rawSubtype,
           "uuid": note.notificationUUID, "environment": environment,
           "transaction": None, "renewal": None}
    if data is not None and data.signedTransactionInfo:
        out["transaction"] = verify_transaction(data.signedTransactionInfo)
    if data is not None and data.signedRenewalInfo:
        out["renewal"] = verify_renewal_info(data.signedRenewalInfo)
    return out


def _transaction_dict(tx, environment):
    return {
        "originalTransactionId": tx.originalTransactionId,
        "transactionId": tx.transactionId,
        "bundleId": tx.bundleId,
        "productId": tx.productId,
        "appAccountToken": (tx.appAccountToken or "").lower(),
        "expiresAt": int((tx.expiresDate or 0) / 1000),   # epoch seconds
        "revoked": tx.revocationDate is not None,
        "environment": environment,
    }


def check_ad_purchase(tx, user_id, now=None):
    """Raise PurchaseError unless tx is a live ad subscription bought by user_id."""
    now = now or int(datetime.now(timezone.utc).timestamp())
    if tx["bundleId"] != bundle_id() or tx["productId"] != product_id():
        raise PurchaseError("not an Eabu ad subscription")
    if tx["appAccountToken"] != account_token(user_id):
        raise PurchaseError("purchase belongs to another account")
    if tx["revoked"]:
        raise PurchaseError("purchase was refunded or revoked")
    if tx["expiresAt"] <= now:
        raise PurchaseError("subscription has expired")


def check_posts_purchase(tx, user_id):
    """Raise PurchaseError unless tx is an extra-posts pack bought by user_id."""
    if tx["bundleId"] != bundle_id() or tx["productId"] != posts_product_id():
        raise PurchaseError("not an Eabu extra-posts pack")
    if tx["appAccountToken"] != account_token(user_id):
        raise PurchaseError("purchase belongs to another account")
    if tx["revoked"]:
        raise PurchaseError("purchase was refunded or revoked")
