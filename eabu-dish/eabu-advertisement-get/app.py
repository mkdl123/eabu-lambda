import hashlib
import json
import logging
import os
from datetime import datetime, timezone
from decimal import Decimal

from my_utils import helpers
import boto3

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)

# Created once per container and reused by every request it serves.
table = boto3.resource("dynamodb", region_name=os.environ.get("REGION_NAME", "us-east-1")).Table(
    os.environ.get("AD_TABLE_NAME", "eabu-advertisement"))

# Only these fields are public. The submitter's name, phone and address never are; the email only
# as _contact below allows.
PUBLIC_AD_FIELDS = ("ID", "zipcode", "status", "country", "title", "subtitle", "url", "description", "createdAt",
                    "picture1", "picture2", "picture3", "picture4", "coverSlot")


def _contact(ad, signed_in):
    """How customers reach an ad with no website: the advertiser's verified email, for signed-in users
    only, if the advertiser posted from an app whose form said it is shown (showEmail, build 136+).
    Guests get contactHidden, so the app can ask them to sign up."""
    if ad.get("showEmail") is not True or ad.get("url") or not ad.get("email"):
        return {}
    return {"email": ad["email"]} if signed_in else {"contactHidden": True}


def _public_statuses():
    """Statuses that may be listed publicly (AD_PUBLIC_STATUSES, comma separated)."""
    raw = os.environ.get("AD_PUBLIC_STATUSES", "active,approved,published")
    return {s.strip().lower() for s in raw.split(",") if s.strip()}


SUBMIT_URL = "https://www.eabu.net/feedback/submit"

HTML_PAGE = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>Feedback</title>
  <style>
    :root {{ color-scheme: light; }}
    body {{
      margin: 0; font-family: system-ui, -apple-system, Segoe UI, Roboto, Arial, sans-serif;
      background: #f6f7fb; color: #111827;
    }}
    .wrap {{ min-height: 100vh; display: grid; place-items: center; padding: 24px; }}
    .card {{
      width: min(560px, 100%); background: #fff; border: 1px solid #e5e7eb; border-radius: 14px;
      box-shadow: 0 10px 30px rgba(17,24,39,.08); padding: 18px 18px 14px;
    }}
    h1 {{ font-size: 16px; margin: 0 0 10px; font-weight: 650; }}
    p  {{ margin: 0 0 14px; color: #4b5563; font-size: 13px; line-height: 1.4; }}

    textarea, input[type="email"] {{
      box-sizing: border-box;
      width: 100%;
      max-width: 100%;
      padding: 12px 12px;
      border-radius: 12px;
      border: 1px solid #d1d5db;
      outline: none;
      font-size: 14px;
      background: #fff;
    }}

    textarea {{
      min-height: 120px;
      resize: vertical;
    }}

    textarea:focus, input[type="email"]:focus {{
      border-color: #6366f1;
      box-shadow: 0 0 0 4px rgba(99,102,241,.15);
    }}

    .field {{ margin-top: 12px; }}
    .hint {{ margin-top: 6px; font-size: 12px; color: #6b7280; }}

    .row {{ display: flex; gap: 10px; align-items: center; margin-top: 12px; }}
    button {{
      border: 0; border-radius: 12px; padding: 10px 12px; font-weight: 650;
      background: #111827; color: #fff; cursor: pointer;
    }}
    button:disabled {{ opacity: .6; cursor: not-allowed; }}
    .status {{ font-size: 13px; color: #4b5563; }}
    .status.ok {{ color: #166534; }}
    .status.err {{ color: #991b1b; }}
  </style>
</head>
<body>
  <div class="wrap">
    <form class="card" id="feedbackForm" novalidate>
      <h1>Send feedback</h1>
      <p>Tell us what worked well and what we can improve.</p>

      <div class="field">
        <input
          id="email"
          name="email"
          type="email"
          inputmode="email"
          autocomplete="email"
          placeholder="Email (optional)"
        />
        <div class="hint">Optional — include if you want a reply.</div>
      </div>

      <div class="field">
        <textarea
          id="feedback"
          name="feedback"
          maxlength="2000"
          placeholder="Write your feedback…"
          required
        ></textarea>
      </div>

      <div class="row">
        <button id="submitBtn" type="submit">Submit</button>
        <span id="status" class="status" aria-live="polite"></span>
      </div>
    </form>
  </div>

  <script>
    const ENDPOINT_URL = {SUBMIT_URL!r};

    const form = document.getElementById("feedbackForm");
    const emailEl = document.getElementById("email");
    const textarea = document.getElementById("feedback");
    const btn = document.getElementById("submitBtn");
    const statusEl = document.getElementById("status");

    function setStatus(msg, kind) {{
      statusEl.textContent = msg || "";
      statusEl.className = "status" + (kind ? " " + kind : "");
    }}

    form.addEventListener("submit", async (e) => {{
      e.preventDefault();

      const feedback = textarea.value.trim();
      const email = emailEl.value.trim();

      if (!feedback) {{
        setStatus("Please enter feedback.", "err");
        textarea.focus();
        return;
      }}

      // Optional email validation (browser will also validate type="email" on submit in many cases)
      if (email && !emailEl.checkValidity()) {{
        setStatus("Please enter a valid email or leave it blank.", "err");
        emailEl.focus();
        return;
      }}

      btn.disabled = true;
      setStatus("Sending…");

      try {{
        const res = await fetch(ENDPOINT_URL, {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ feedback, email: email || undefined }})
        }});

        const data = await res.json().catch(() => ({{}}));

        if (!res.ok) {{
          setStatus((data && data.msg) || "Failed to send feedback.", "err");
          return;
        }}

        textarea.value = "";
        emailEl.value = "";
        setStatus("Thanks! Your feedback was sent.", "ok");
      }} catch {{
        setStatus("Network error. Please try again.", "err");
      }} finally {{
        btn.disabled = false;
      }}
    }});
  </script>
</body>
</html>
"""


def lambda_handler(event, context):
    method = (event.get("httpMethod") or "GET").upper()
    if method != "GET":
        return {
            "statusCode": 405,
            "headers": {"Content-Type": "application/json", "Cache-Control": "no-store"},
            "body": '{"msg":"Method Not Allowed"}',
        }

    return {
        "statusCode": 200,
        "headers": {"Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store"},
        "body": HTML_PAGE,
    }


def decimal_serializer(obj):
    if isinstance(obj, Decimal):
        return str(obj)  # Convert Decimal to string
    raise TypeError("Object of type {} is not JSON serializable".format(type(obj).__name__))


# ---------------------------------------------------------------------------
# Views and taps (POST /ad-stats signed in, POST /guest/ad-stats before sign-up), shown to the
# advertiser under My Ad. The app reports an ad once it has really been on screen, and each tap.
# A person counts once per ad, kind and UTC day; the advertiser's own visits don't count. Totals
# live on the ad's row (viewCount, tapCount), so they go with it. "Once a day" is a marker row in
# eabu-rate-limit keyed by a hash of day + caller (User Id, or IP for a guest) + ad that deletes
# itself after 2 days: who saw which ad is never stored.
# ---------------------------------------------------------------------------
STAT_FIELDS = {"view": "viewCount", "tap": "tapCount"}
MAX_STAT_EVENTS = 20


def _first_today(day, ts, ident, kind, zipcode, ad_id):
    digest = hashlib.sha256(f"{day}|{ident}|{kind}|{zipcode}|{ad_id}".encode()).hexdigest()[:32]
    try:
        helpers._rate_limit_table().update_item(
            Key={"key": f"adseen#{digest}"},
            UpdateExpression="SET expiresAt = :exp",
            ConditionExpression="attribute_not_exists(#k)",
            ExpressionAttributeNames={"#k": "key"},
            ExpressionAttributeValues={":exp": ts + 2 * 86400})
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise


def _count_event(item, caller, ident, now):
    """Count one {zipcode, ID, type}; True if it counted. Anything malformed is ignored."""
    if not isinstance(item, dict):
        return False
    kind, zipcode = item.get("type"), str(item.get("zipcode") or "").strip()[:10]
    field = STAT_FIELDS.get(kind) if isinstance(kind, str) else None
    raw_id = str(item.get("ID") or "")
    if not field or not zipcode or not (raw_id.isascii() and raw_id.isdigit() and len(raw_id) <= 12):
        return False
    key = {"zipcode": zipcode, "ID": int(raw_id)}
    ad = table.get_item(Key=key).get("Item")
    if not ad or str(ad.get("status") or "").lower() not in _public_statuses():
        return False
    if caller and str(ad.get("ownerUserId") or "").lower() == caller.lower():
        return False
    if not _first_today(now.strftime("%Y-%m-%d"), int(now.timestamp()), ident, kind, zipcode, raw_id):
        return False
    try:
        table.update_item(Key=key, UpdateExpression="ADD #f :one",
                          ConditionExpression="attribute_exists(ID)",  # never bring a deleted ad back
                          ExpressionAttributeNames={"#f": field}, ExpressionAttributeValues={":one": 1})
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return False
        raise
    return True


def _record_stats(event):
    caller = helpers.get_caller_id(event)
    if helpers.is_guest_route(event):
        caller, ident = None, f"ip#{helpers.source_ip(event)}"
    elif caller:
        ident = f"user#{caller.lower()}"
    else:
        return helpers._response(401, {"msg": "Unauthorized"})
    try:
        events = helpers._parse_body(event).get("events")
    except (ValueError, AttributeError):
        events = None
    if not isinstance(events, list):
        return helpers._response(400, {"msg": "events must be a list"})
    now = datetime.now(timezone.utc)
    counted = 0
    for item in events[:MAX_STAT_EVENTS]:
        try:
            counted += _count_event(item, caller, ident, now)
        except Exception:  # noqa: BLE001 - a missed count must never bother the person browsing
            logger.exception("Ad count failed")
    return helpers._response(200, {"counted": counted})


@helpers.cors
@helpers.rate_limited
def lambda_handler(event, context):
    if str(event.get("httpMethod") or "").upper() == "POST":
        return _record_stats(event)
    return _list_ads(event, context)


def _list_ads(event, context):
    # GET /guest/ads?zip= (public, before sign-up) lists the active ads, the same as /eabu-ad/active.
    status = 'active' if helpers.is_guest_route(event) else (event.get('pathParameters') or {}).get('status')

    # Anything not explicitly published (pending, rejected, drafts...) stays private.
    if str(status).strip().lower() not in _public_statuses():
        return {
            'statusCode': 403,
            'body': json.dumps({'msg': 'Forbidden'})
        }

    # Optional ?zip=12345 limits the ads to advertisers within 25 miles of that ZIP.
    zip_code = str(((event.get('queryStringParameters') or {}).get('zip') or '')).strip()[:10]

    try:
        kwargs = {'IndexName': 'status-index', 'KeyConditionExpression': Key('status').eq(status)}
        found = []
        while True:
            response = table.query(**kwargs)
            found += response.get('Items', [])
            if 'LastEvaluatedKey' not in response:
                break
            kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']

        # Paid ads show to everyone in the ad's country (US ZIP / India PIN), whatever the ZIP,
        # while their paid period lasts. Free ads only show within helpers.nearby_miles of the ZIP (25 miles US, 50 km India).
        now = int(datetime.now(timezone.utc).timestamp())
        paid = [i for i in found if i.get('paid') is True]
        viewer_country = helpers.country_of_zip(zip_code) if zip_code else None
        if viewer_country:
            paid = [i for i in paid if helpers.country_of_zip(i.get('zipcode')) == viewer_country]
        free = [i for i in found if i.get('paid') is not True]
        signed_in = bool(helpers.get_caller_id(event)) and not helpers.is_guest_route(event)
        national = [{**{k: i[k] for k in PUBLIC_AD_FIELDS if k in i}, **_contact(i, signed_in), 'nationwide': True}
                    for i in paid if int(i.get('paidThrough') or 0) > now]
        items = [{**{k: i[k] for k in PUBLIC_AD_FIELDS if k in i}, **_contact(i, signed_in)} for i in free]
        if zip_code:
            items = helpers.within_miles(zip_code, items)
        items = national + items
        # Picture links (short-lived) for ads with pictures; picture1..4 are the upload times.
        helpers.attach_picture_urls(items, helpers.AD_PICTURE_CATEGORY)
        return {
            'statusCode': 200,
            'body': json.dumps({'Items': items, 'Count': len(items),
                                'radiusMiles': round(helpers.nearby_miles(zip_code), 2) if zip_code else None},
                               default=decimal_serializer)
        }

    except Exception:
        logger.exception("Ad query failed")

        return {
            'statusCode': 500,
            'body': 'Error retrieving item'
        }
