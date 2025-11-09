# hubspot.py

import json
import secrets
import urllib.parse
import asyncio
from fastapi import Request, HTTPException
from fastapi.responses import HTMLResponse
import httpx
import requests
from integrations.integration_item import IntegrationItem
from redis_client import add_key_value_redis, get_value_redis, delete_key_redis
from integrations.config import HUBSPOT_CLIENT_ID, HUBSPOT_CLIENT_SECRET

CLIENT_ID = HUBSPOT_CLIENT_ID
CLIENT_SECRET = HUBSPOT_CLIENT_SECRET
REDIRECT_URI = 'http://localhost:8000/integrations/hubspot/oauth2callback'

# Scopes: adjust to your app requirements
SCOPES = 'oauth crm.objects.contacts.read crm.objects.contacts.write crm.objects.companies.read crm.objects.companies.write crm.objects.deals.read crm.objects.deals.write'
AUTH_BASE = 'https://app.hubspot.com/oauth/authorize'
TOKEN_URL = 'https://api.hubapi.com/oauth/v1/token'

async def authorize_hubspot(user_id, org_id):
    """
    Build HubSpot auth URL, save state to redis, and return the auth URL.
    """
    print(user_id, org_id)
    state_data = {
        'state': secrets.token_urlsafe(32),
        'user_id': user_id,
        'org_id': org_id,
    }
    # Use JSON string for state (matches notion pattern)
    encoded_state = json.dumps(state_data)

    # Persist the state so the callback can validate it
    await add_key_value_redis(f'hubspot_state:{org_id}:{user_id}', encoded_state, expire=600)

    # URL-encode redirect_uri and scopes
    redirect_enc = urllib.parse.quote(REDIRECT_URI, safe='')
    scope_enc = urllib.parse.quote(SCOPES, safe='')

    auth_url = f'{AUTH_BASE}?client_id={CLIENT_ID}&redirect_uri={redirect_enc}&scope={scope_enc}&state={urllib.parse.quote(encoded_state, safe="")}&response_type=code'
    print(auth_url)
    return auth_url


async def oauth2callback_hubspot(request: Request):
    """
    Handle the callback from HubSpot. Exchange code for tokens and store them to Redis.
    Returns an HTML page that closes the popup.
    """
    if request.query_params.get('error'):
        raise HTTPException(status_code=400, detail=request.query_params.get('error_description') or request.query_params.get('error'))

    code = request.query_params.get('code')
    encoded_state = request.query_params.get('state')

    if not code or not encoded_state:
        raise HTTPException(status_code=400, detail='Missing code or state in callback.')

    try:
        state_data = json.loads(urllib.parse.unquote(encoded_state))
    except Exception:
        raise HTTPException(status_code=400, detail='Invalid state parameter.')

    user_id = state_data.get('user_id')
    org_id = state_data.get('org_id')
    original_state = state_data.get('state')

    saved_state = await get_value_redis(f'hubspot_state:{org_id}:{user_id}')
    if not saved_state:
        raise HTTPException(status_code=400, detail='Saved state not found.')

    try:
        if isinstance(saved_state, bytes):
            saved_state = saved_state.decode('utf-8')
        saved_state_json = json.loads(saved_state)
    except Exception:
        raise HTTPException(status_code=400, detail='Corrupt saved state.')

    if original_state != saved_state_json.get('state'):
        # remove saved state keys for hygiene
        await delete_key_redis(f'hubspot_state:{org_id}:{user_id}')
        raise HTTPException(status_code=400, detail='State does not match.')

    # Exchange code for tokens (form-encoded)
    async with httpx.AsyncClient() as client:
        try:
            token_resp = await client.post(
                TOKEN_URL,
                data={
                    'grant_type': 'authorization_code',
                    'client_id': CLIENT_ID,
                    'client_secret': CLIENT_SECRET,
                    'redirect_uri': REDIRECT_URI,
                    'code': code,
                },
                headers={'Content-Type': 'application/x-www-form-urlencoded'},
                timeout=30.0
            )
        finally:
            # delete saved state regardless of success to avoid reuse
            await delete_key_redis(f'hubspot_state:{org_id}:{user_id}')

    if token_resp.status_code != 200:
        detail_text = ''
        try:
            detail_text = token_resp.json()
        except Exception:
            detail_text = token_resp.text
        raise HTTPException(status_code=token_resp.status_code, detail={'token_error': detail_text})

    # Save credentials to redis for frontend retrieval (short-lived)
    await add_key_value_redis(f'hubspot_credentials:{org_id}:{user_id}', json.dumps(token_resp.json()), expire=600)

    close_window_script = """
    <html>
        <script>
            window.close();
        </script>
    </html>
    """
    return HTMLResponse(content=close_window_script)


async def get_hubspot_credentials(user_id, org_id):
    """
    Retrieve stored credentials for user/org then delete the redis key (single-use).
    """
    credentials = await get_value_redis(f'hubspot_credentials:{org_id}:{user_id}')
    if not credentials:
        raise HTTPException(status_code=400, detail='No credentials found.')
    # decode bytes if necessary and parse JSON
    try:
        if isinstance(credentials, bytes):
            print(credentials)
            credentials = credentials.decode('utf-8')
        credentials_json = json.loads(credentials)
    except Exception:
        raise HTTPException(status_code=500, detail='Failed to parse credentials.')
    await delete_key_redis(f'hubspot_credentials:{org_id}:{user_id}')
    return credentials_json

# ---- optional helpers to fetch items from HubSpot ----
def create_integration_item_metadata_object(response_json: dict, item_type: str) -> IntegrationItem:
    # Map HubSpot object to IntegrationItem (keep it minimal)
    item_id = response_json.get('id') or response_json.get('objectId') or None
    properties = response_json.get('properties', {})
    # Try common name fields
    name = properties.get('name') or properties.get('firstname') or properties.get('company') or item_type
    creation_time = response_json.get('createdAt') or properties.get('createdAt') or None
    last_modified_time = response_json.get('updatedAt') or properties.get('updatedAt') or None

    return IntegrationItem(
        id=item_id,
        type=item_type,
        name=name,
        creation_time=creation_time,
        last_modified_time=last_modified_time,
    )


async def get_items_hubspot(credentials):
    """
    Fetch a few object lists (contacts, companies, deals) using the credentials.
    Returns a list of IntegrationItem objects (or raises HTTPException on error).
    """
    if isinstance(credentials, str):
        credentials = json.loads(credentials)

    access_token = credentials.get('access_token')
    if not access_token:
        raise HTTPException(status_code=400, detail='No access token in credentials.')

    headers = {'Authorization': f'Bearer {access_token}', 'Accept': 'application/json'}

    endpoints = {
        'contacts': 'https://api.hubapi.com/crm/v3/objects/contacts',
        'companies': 'https://api.hubapi.com/crm/v3/objects/companies',
        'deals': 'https://api.hubapi.com/crm/v3/objects/deals',
    }

    items = []
    for obj_type, url in endpoints.items():
        try:
            resp = requests.get(url, headers=headers, params={'limit': 100})
        except Exception as e:
            continue

        if resp.status_code == 200:
            data = resp.json()
            for record in data.get('results', []):
                items.append(create_integration_item_metadata_object(record, obj_type))
        else:
            if resp.status_code == 401:
                raise HTTPException(status_code=401, detail='Unauthorized — token invalid or expired.')
            continue

    return items