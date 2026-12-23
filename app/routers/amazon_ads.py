"""Amazon Ads (Login with Amazon, LWA) OAuth Connection Router for NETU TECHNO Netuads.

Follows official Amazon Ads API documentation:
- Authorization Grant: https://advertising.amazon.com/API/docs/en-us/guides/get-started/create-authorization-grant
- Retrieve Access Token: https://advertising.amazon.com/API/docs/en-us/guides/get-started/retrieve-access-token
- Profiles API Reference: https://advertising.amazon.com/API/docs/en-us/reference/2/profiles
"""

from typing import Optional, Any
from datetime import datetime, timezone, timedelta
import secrets
import hashlib
import logging
import urllib.parse
import httpx

from fastapi import APIRouter, Depends, Query, Body, HTTPException, status
from fastapi.responses import RedirectResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, delete
from pydantic import BaseModel

from app.database import get_db
from app.dependencies import get_current_user
from app.models.user import User
from app.models.ads_account import AdsAccount
from app.models.amazon_ads import AmazonOAuthState, AmazonConnection, AmazonProfile
from app.config import settings, AMAZON_REGIONAL_ENDPOINTS
from app.core.crypto import encrypt, decrypt
from app.core.marketplace_rules import marketplace_or_in

logger = logging.getLogger(__name__)

router = APIRouter(tags=["amazon-ads"])


def ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class AmazonAdsException(HTTPException):
    def __init__(self, status_code: int, code: str, message: str):
        super().__init__(status_code=status_code, detail=message)
        self.code = code
        self.message = message


class TokenExchangeError(Exception):
    pass


# ---------------------------------------------------------------------------
# Request / Response Schemas
# ---------------------------------------------------------------------------

class ConnectRequest(BaseModel):
    region: Optional[str] = "EU"


class SelectAccountRequest(BaseModel):
    profileId: Optional[str] = None
    profileIds: Optional[list[str]] = None


class DisconnectRequest(BaseModel):
    profileId: Optional[str] = None


# ---------------------------------------------------------------------------
# Amazon Ads Helpers
# ---------------------------------------------------------------------------

async def exchange_code(code: str, region: Optional[str] = None) -> dict[str, Any]:
    """
    Exchange authorization code for LWA access and refresh tokens at the regional LWA token URL.
    """
    token_url = settings.lwa_token_url_for(region)
    client_id = settings.AMAZON_LWA_CLIENT_ID or ""
    client_secret = settings.AMAZON_LWA_CLIENT_SECRET or ""
    redirect_uri = settings.AMAZON_LWA_REDIRECT_URI or ""

    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": client_id,
        "client_secret": client_secret,
    }

    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as c:
        r = await c.post(
            token_url,
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    if r.status_code != 200:
        err = "unknown"
        try:
            if r.headers.get("content-type", "").startswith("application/json"):
                err = r.json().get("error", "unknown")
        except Exception:
            pass
        # Log only status and Amazon's error field; NEVER the body, NEVER the code, NEVER secrets
        logger.error("Token exchange failed with status %s, error=%s", r.status_code, err)
        raise TokenExchangeError(err)

    body = r.json()
    return {
        "access_token": body["access_token"],
        "refresh_token": body["refresh_token"],
        "expires_in": int(body.get("expires_in", 3600)),
    }


async def refresh_connection_token(conn: AmazonConnection, db: AsyncSession) -> str:
    """
    Refresh LWA access token for an existing AmazonConnection.
    Treats invalid_grant as REAUTH_REQUIRED per contract A5.
    """
    if not conn.refresh_token_encrypted:
        raise AmazonAdsException(
            status_code=409,
            code="NOT_CONNECTED",
            message="No refresh token configured",
        )

    try:
        plain_refresh_token = decrypt(conn.refresh_token_encrypted)
    except Exception as exc:
        logger.error("Failed to decrypt stored Amazon refresh token: %s", type(exc).__name__)
        raise AmazonAdsException(
            status_code=500,
            code="INTERNAL_ERROR",
            message="Failed to decrypt stored credentials",
        ) from exc

    data = {
        "grant_type": "refresh_token",
        "refresh_token": plain_refresh_token,
        "client_id": settings.AMAZON_LWA_CLIENT_ID or "",
        "client_secret": settings.AMAZON_LWA_CLIENT_SECRET or "",
    }

    async with httpx.AsyncClient(timeout=httpx.Timeout(15.0)) as c:
        r = await c.post(
            settings.lwa_token_url_for(conn.region),
            data=data,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )

    if r.status_code != 200:
        err = "unknown"
        try:
            if r.headers.get("content-type", "").startswith("application/json"):
                err = r.json().get("error", "unknown")
        except Exception:
            pass

        if err == "invalid_grant" or r.status_code == 400:
            conn.status = "REAUTH_REQUIRED"
            conn.last_error = "Authorization expired or revoked by Amazon"
            await db.commit()
            raise AmazonAdsException(
                status_code=409,
                code="REAUTH_REQUIRED",
                message="Amazon authorization expired. Please reconnect.",
            )
        raise AmazonAdsException(
            status_code=502,
            code="TOKEN_EXCHANGE_FAILED",
            message="Failed to refresh Amazon access token",
        )

    body = r.json()
    access_token = body["access_token"]
    if "refresh_token" in body and body["refresh_token"]:
        conn.refresh_token_encrypted = encrypt(body["refresh_token"])
    expires_in = body.get("expires_in", 3600)
    conn.access_token_expires_at = datetime.now(timezone.utc) + timedelta(seconds=expires_in)
    await db.commit()
    return access_token


async def list_profiles(access_token: str, region: Optional[str] = None) -> list[dict[str, Any]]:
    """
    Fetch advertiser profiles from Amazon Ads API for the specified region.
    """
    url = f"{settings.ads_api_base_url_for(region)}/v2/profiles"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Amazon-Advertising-API-ClientId": settings.AMAZON_LWA_CLIENT_ID or "",
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as c:
        r = await c.get(url, headers=headers)
    r.raise_for_status()
    data = r.json()
    if isinstance(data, list):
        return data
    return []


# ---------------------------------------------------------------------------
# Endpoints (Section A4)
# ---------------------------------------------------------------------------

@router.post("/connect")
async def connect_amazon_ads(
    body: Optional[ConnectRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    A4.1 POST /amazon-ads/connect
    Creates a one-time CSRF state hash, stores it, and returns the Amazon LWA authorization URL.
    """
    req = body or ConnectRequest()
    region_str = (req.region or "EU").strip().upper()
    region_key = region_str.lower()

    if region_key not in AMAZON_REGIONAL_ENDPOINTS:
        raise AmazonAdsException(
            status_code=400,
            code="VALIDATION_ERROR",
            message="Unsupported Amazon Ads region. Allowed values: EU, NA, FE",
        )

    # Lazy cleanup of states older than 24 hours (A7 rule: only state table deletion allowed)
    cutoff = datetime.now(timezone.utc) - timedelta(hours=24)
    await db.execute(delete(AmazonOAuthState).where(AmazonOAuthState.created_at < cutoff))

    # Generate 32-byte urlsafe state and hash it with SHA-256
    raw_state = secrets.token_urlsafe(32)
    state_hash = hashlib.sha256(raw_state.encode("utf-8")).hexdigest()
    expires_at = datetime.now(timezone.utc) + timedelta(minutes=settings.AMAZON_OAUTH_STATE_TTL_MINUTES)

    oauth_state = AmazonOAuthState(
        user_id=current_user.id,
        region=region_key,
        state_hash=state_hash,
        expires_at=expires_at,
    )
    db.add(oauth_state)
    await db.commit()

    # Log at most first 6 characters of the SHA-256 state hash (A1.1)
    logger.info("Created Amazon OAuth state hash %s... for user_id=%s region=%s", state_hash[:6], current_user.id, region_str)

    # Build Amazon LWA authorization URL for the chosen region (defaults to EU for India)
    params = {
        "client_id": settings.AMAZON_LWA_CLIENT_ID or "",
        "scope": settings.AMAZON_LWA_SCOPE,
        "response_type": "code",
        "redirect_uri": settings.AMAZON_LWA_REDIRECT_URI or "",
        "state": raw_state,
    }
    authorization_url = f"{settings.lwa_authorize_url_for(region_key)}?{urllib.parse.urlencode(params)}"

    return {
        "success": True,
        "message": "Authorization URL generated successfully",
        "data": {
            "authorizationUrl": authorization_url,
            "region": region_str,
        },
    }


@router.get("/callback")
async def amazon_ads_callback(
    code: Optional[str] = Query(None),
    state: Optional[str] = Query(None),
    scope: Optional[str] = Query(None),
    error: Optional[str] = Query(None),
    error_description: Optional[str] = Query(None),
    db: AsyncSession = Depends(get_db),
):
    """
    A4.2 GET /amazon-ads/callback
    Public endpoint called by Amazon LWA via the user's browser.
    Answers strictly with HTTP 302 redirect to the frontend.
    """
    frontend_base = settings.frontend_base_url

    # Step 1: Check for denial / error parameter from Amazon
    if error:
        logger.warning("Amazon OAuth consent error received: %s (description: %s)", error, error_description)
        if state:
            state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
            res = await db.execute(select(AmazonOAuthState).where(AmazonOAuthState.state_hash == state_hash))
            oauth_state = res.scalars().first()
            if oauth_state and not oauth_state.used_at:
                oauth_state.used_at = datetime.now(timezone.utc)
                await db.commit()
        return RedirectResponse(
            url=f"{frontend_base}/connect-amazon?status=error&reason=access_denied",
            status_code=302,
        )

    # Step 2: Missing code or state
    if not code or not state:
        logger.warning("Amazon OAuth callback received missing code or state parameters")
        return RedirectResponse(
            url=f"{frontend_base}/connect-amazon?status=error&reason=invalid_request",
            status_code=302,
        )

    # Step 3: Look up state by SHA-256 hash
    state_hash = hashlib.sha256(state.encode("utf-8")).hexdigest()
    state_hash_prefix = state_hash[:6]
    res = await db.execute(select(AmazonOAuthState).where(AmazonOAuthState.state_hash == state_hash))
    oauth_state = res.scalars().first()

    now = datetime.now(timezone.utc)
    expires_at_utc = ensure_utc(oauth_state.expires_at) if oauth_state else None
    if not oauth_state or oauth_state.used_at is not None or (expires_at_utc and expires_at_utc < now):
        logger.warning(
            "Amazon OAuth state invalid, expired, or reused: hash_prefix=%s (found=%s, used=%s)",
            state_hash_prefix,
            oauth_state is not None,
            oauth_state.used_at is not None if oauth_state else None,
        )
        return RedirectResponse(
            url=f"{frontend_base}/connect-amazon?status=error&reason=invalid_state",
            status_code=302,
        )

    # Step 4: Mark state used BEFORE token exchange (one-time use, even if subsequent steps fail)
    oauth_state.used_at = now
    await db.commit()
    logger.info("Marked OAuth state used: hash_prefix=%s for user_id=%s", state_hash_prefix, oauth_state.user_id)

    # Step 5: Exchange code at regional token endpoint
    try:
        token_data = await exchange_code(code, region=oauth_state.region)
    except Exception as exc:
        logger.error(
            "OAuth token exchange failed for state hash_prefix=%s: %s",
            state_hash_prefix,
            type(exc).__name__,
        )
        return RedirectResponse(
            url=f"{frontend_base}/connect-amazon?status=error&reason=token_exchange_failed",
            status_code=302,
        )

    # Step 6: Encrypt and store refresh token for user and region
    refresh_token = token_data.get("refresh_token")
    access_token = token_data.get("access_token", "")
    expires_in = token_data.get("expires_in", 3600)
    encrypted_refresh_token = encrypt(refresh_token) if refresh_token else None

    res = await db.execute(
        select(AmazonConnection).where(
            AmazonConnection.user_id == oauth_state.user_id,
            AmazonConnection.region == oauth_state.region,
        )
    )
    conn = res.scalars().first()
    if not conn:
        conn = AmazonConnection(
            user_id=oauth_state.user_id,
            region=oauth_state.region,
            refresh_token_encrypted=encrypted_refresh_token,
            status="CONNECTED",
            connected_at=now,
            last_error=None,
            access_token_expires_at=now + timedelta(seconds=expires_in),
        )
        db.add(conn)
    else:
        conn.refresh_token_encrypted = encrypted_refresh_token
        conn.status = "CONNECTED"
        conn.connected_at = now
        conn.last_error = None
        conn.access_token_expires_at = now + timedelta(seconds=expires_in)
    await db.commit()
    await db.refresh(conn)

    # Step 7: Call GET /v2/profiles and store advertiser profiles
    try:
        profiles_list = await list_profiles(access_token, region=oauth_state.region)
    except Exception as exc:
        logger.error(
            "Failed to fetch Amazon profiles during OAuth callback for conn_id=%s: %s",
            conn.id,
            type(exc).__name__,
        )
        conn.status = "PENDING_PROFILES"
        conn.last_error = "Failed to fetch advertiser profiles"
        await db.commit()
        return RedirectResponse(
            url=f"{frontend_base}/connect-amazon?status=success&needs_profile_refresh=1",
            status_code=302,
        )

    # Upsert profiles
    for p in profiles_list:
        p_id = str(p.get("profileId"))
        acc_info = p.get("accountInfo") or {}
        acc_name = acc_info.get("name") or p.get("accountName") or p.get("name") or f"Profile {p_id}"
        country = (p.get("countryCode") or "IN").upper()
        m_rules = marketplace_or_in(country)
        currency = p.get("currencyCode") or m_rules["currency_code"]
        tz = p.get("timezone") or m_rules["timezone"]

        res = await db.execute(
            select(AmazonProfile).where(
                AmazonProfile.connection_id == conn.id,
                AmazonProfile.profile_id == p_id,
            )
        )
        prof_obj = res.scalars().first()
        if prof_obj:
            prof_obj.account_name = acc_name
            prof_obj.country_code = country
            prof_obj.currency_code = currency
            prof_obj.timezone = tz
        else:
            prof_obj = AmazonProfile(
                connection_id=conn.id,
                profile_id=p_id,
                account_name=acc_name,
                country_code=country,
                currency_code=currency,
                timezone=tz,
                is_selected=False,
            )
            db.add(prof_obj)
    await db.commit()

    # Step 8: Redirect to success page
    return RedirectResponse(
        url=f"{frontend_base}/connect-amazon?status=success",
        status_code=302,
    )


@router.get("/accounts")
async def list_amazon_accounts(
    refresh: bool = Query(False),
    region: Optional[str] = Query(None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    A4.3 GET /amazon-ads/accounts
    Lists user's Amazon advertiser profiles across active regional connections.
    India (IN) profiles are prioritized first, and all valid marketplace profiles are selectable.
    """
    stmt = select(AmazonConnection).where(
        AmazonConnection.user_id == current_user.id,
        AmazonConnection.status != "NOT_CONNECTED",
        AmazonConnection.refresh_token_encrypted.isnot(None),
    )
    if region:
        stmt = stmt.where(AmazonConnection.region == region.strip().lower())
    stmt = stmt.order_by(AmazonConnection.connected_at.desc())

    res = await db.execute(stmt)
    conns = res.scalars().all()
    if not conns:
        raise AmazonAdsException(
            status_code=409,
            code="NOT_CONNECTED",
            message="No connected Amazon Ads account found",
        )

    # Refresh profiles from Amazon if requested
    if refresh:
        for conn in conns:
            access_token = await refresh_connection_token(conn, db)
            try:
                profiles_list = await list_profiles(access_token, region=conn.region)
                for p in profiles_list:
                    p_id = str(p.get("profileId"))
                    acc_info = p.get("accountInfo") or {}
                    acc_name = acc_info.get("name") or p.get("accountName") or p.get("name") or f"Profile {p_id}"
                    country = (p.get("countryCode") or "IN").upper()
                    m_rules = marketplace_or_in(country)
                    currency = p.get("currencyCode") or m_rules["currency_code"]
                    tz = p.get("timezone") or m_rules["timezone"]

                    res = await db.execute(
                        select(AmazonProfile).where(
                            AmazonProfile.connection_id == conn.id,
                            AmazonProfile.profile_id == p_id,
                        )
                    )
                    prof_obj = res.scalars().first()
                    if prof_obj:
                        prof_obj.account_name = acc_name
                        prof_obj.country_code = country
                        prof_obj.currency_code = currency
                        prof_obj.timezone = tz
                    else:
                        prof_obj = AmazonProfile(
                            connection_id=conn.id,
                            profile_id=p_id,
                            account_name=acc_name,
                            country_code=country,
                            currency_code=currency,
                            timezone=tz,
                            is_selected=False,
                        )
                        db.add(prof_obj)
                if conn.status == "PENDING_PROFILES":
                    conn.status = "CONNECTED"
                    conn.last_error = None
                await db.commit()
            except AmazonAdsException:
                raise
            except Exception as exc:
                logger.error("Failed to refresh advertiser profiles from Amazon: %s", type(exc).__name__)
                raise AmazonAdsException(
                    status_code=502,
                    code="AMAZON_API_ERROR",
                    message="Failed to refresh advertiser profiles from Amazon",
                )

    conn_region_by_id = {c.id: (c.region or "eu").upper() for c in conns}
    res = await db.execute(
        select(AmazonProfile).where(AmazonProfile.connection_id.in_(list(conn_region_by_id.keys())))
    )
    profiles = res.scalars().all()

    active_accs_res = await db.execute(
        select(AdsAccount).where(
            AdsAccount.user_id == current_user.id,
            AdsAccount.is_active == True,
            AdsAccount.connection_status == "connected",
        )
    )
    active_profile_ids = {str(a.profile_id) for a in active_accs_res.scalars().all() if a.profile_id}

    profiles.sort(
        key=lambda p: (
            0 if (p.country_code or "").upper() == "IN" else 1,
            0 if (p.is_selected or p.profile_id in active_profile_ids) else 1,
            (p.account_name or "").lower(),
        )
    )

    profiles_data = [
        {
            "profileId": p.profile_id,
            "accountName": p.account_name,
            "countryCode": p.country_code,
            "currencyCode": p.currency_code,
            "timezone": p.timezone,
            "marketplace": p.country_code,
            "region": conn_region_by_id.get(p.connection_id, "EU"),
            "isSelected": bool(p.is_selected or p.profile_id in active_profile_ids),
            "isSelectable": True,
        }
        for p in profiles
    ]

    msg = (
        "Profiles retrieved successfully"
        if profiles_data
        else "No advertiser profiles found yet. Amazon profiles can take a few minutes to appear after linking."
    )

    return {
        "success": True,
        "message": msg,
        "data": {
            "profiles": profiles_data,
            "count": len(profiles_data),
        },
    }


@router.post("/accounts/select")
async def select_amazon_account(
    req: SelectAccountRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    A4.4 POST /amazon-ads/accounts/select
    Verifies profile ownership under the user's connection(s) and activates one or multiple
    selected Amazon Advertising profiles as AdsAccount rows.
    """
    requested_ids: list[str] = []
    if req.profileIds:
        for pid in req.profileIds:
            pid_s = str(pid or "").strip()
            if pid_s and pid_s not in requested_ids:
                requested_ids.append(pid_s)
    if req.profileId and str(req.profileId).strip():
        pid_s = str(req.profileId).strip()
        if pid_s not in requested_ids:
            requested_ids.insert(0, pid_s)

    if not requested_ids:
        raise AmazonAdsException(
            status_code=400,
            code="VALIDATION_ERROR",
            message="profileId is required",
        )

    # Verify user has at least one active connection
    res = await db.execute(
        select(AmazonConnection).where(
            AmazonConnection.user_id == current_user.id,
            AmazonConnection.status != "NOT_CONNECTED",
            AmazonConnection.refresh_token_encrypted.isnot(None),
        )
    )
    conns = res.scalars().all()
    if not conns:
        raise AmazonAdsException(
            status_code=409,
            code="NOT_CONNECTED",
            message="No connected Amazon Ads account found",
        )

    conn_by_id = {c.id: c for c in conns}

    # Check profile ownership for all requested profiles
    res = await db.execute(
        select(AmazonProfile).where(AmazonProfile.profile_id.in_(requested_ids))
    )
    all_matching = res.scalars().all()
    matching_by_pid: dict[str, list[AmazonProfile]] = {}
    for mp in all_matching:
        matching_by_pid.setdefault(mp.profile_id, []).append(mp)

    selected_profiles: list[AmazonProfile] = []
    for pid_str in requested_ids:
        matches = matching_by_pid.get(pid_str, [])
        owned = next((p for p in matches if p.connection_id in conn_by_id), None)
        if not owned:
            if matches:
                raise AmazonAdsException(
                    status_code=403,
                    code="PROFILE_NOT_OWNED",
                    message="You do not have access to this profile",
                )
            raise AmazonAdsException(
                status_code=400,
                code="VALIDATION_ERROR",
                message="Profile not found in your connection",
            )
        selected_profiles.append(owned)

    # Check none of these profiles belong to another user in ads_accounts
    res = await db.execute(
        select(AdsAccount).where(
            AdsAccount.profile_id.in_(requested_ids),
            AdsAccount.user_id != current_user.id,
        )
    )
    if res.scalars().first():
        raise AmazonAdsException(
            status_code=409,
            code="PROFILE_ALREADY_CONNECTED",
            message="This Amazon Ads profile is already connected to another user",
        )

    # Upsert AdsAccount rows (preserving existing active accounts so 1 user can hold multiple profiles)
    res = await db.execute(
        select(AdsAccount).where(AdsAccount.user_id == current_user.id)
    )
    existing_by_pid = {a.profile_id: a for a in res.scalars().all() if a.profile_id}

    touched_conn_ids = {p.connection_id for p in selected_profiles}
    selected_data: list[dict[str, Any]] = []

    for profile in selected_profiles:
        owner_conn = conn_by_id[profile.connection_id]
        owner_region = (owner_conn.region or "eu").lower()
        marketplace_code = (profile.country_code or "IN").upper()

        ads_acc = existing_by_pid.get(profile.profile_id)
        if not ads_acc:
            ads_acc = AdsAccount(
                user_id=current_user.id,
                profile_id=profile.profile_id,
                amazon_account_name=profile.account_name,
                marketplace=marketplace_code,
                currency_code=profile.currency_code,
                timezone=profile.timezone,
                region=owner_region,
                connection_status="connected",
                refresh_token_encrypted=owner_conn.refresh_token_encrypted,
                access_token_expires_at=owner_conn.access_token_expires_at,
                last_synced_at=None,
                is_mock=False,
                is_active=True,
            )
            db.add(ads_acc)
            existing_by_pid[profile.profile_id] = ads_acc
        else:
            ads_acc.amazon_account_name = profile.account_name
            ads_acc.marketplace = marketplace_code
            ads_acc.currency_code = profile.currency_code
            ads_acc.timezone = profile.timezone
            ads_acc.region = owner_region
            ads_acc.connection_status = "connected"
            ads_acc.refresh_token_encrypted = owner_conn.refresh_token_encrypted
            ads_acc.access_token_expires_at = owner_conn.access_token_expires_at
            ads_acc.is_active = True

        selected_data.append({
            "profileId": profile.profile_id,
            "accountName": profile.account_name,
            "countryCode": marketplace_code,
            "currencyCode": profile.currency_code,
            "timezone": profile.timezone,
            "region": owner_region.upper(),
            "isSelected": True,
        })

    # Keep is_selected True on every profile active in AdsAccount for this user
    active_pids_now = {
        pid
        for pid, acc in existing_by_pid.items()
        if acc.is_active and acc.connection_status == "connected"
    }
    res = await db.execute(
        select(AmazonProfile).where(AmazonProfile.connection_id.in_(list(touched_conn_ids)))
    )
    for p in res.scalars().all():
        p.is_selected = p.profile_id in active_pids_now

    await db.commit()

    primary = selected_data[0]
    return {
        "success": True,
        "message": (
            "Profile selected successfully"
            if len(selected_data) == 1
            else f"{len(selected_data)} profiles selected successfully"
        ),
        "data": {
            **primary,
            "profiles": selected_data,
            "count": len(selected_data),
        },
    }


@router.get("/status")
async def get_amazon_status(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    A4.5 GET /amazon-ads/status
    Returns connection status and selected profile metadata. Never returns any token strings.
    """
    res = await db.execute(
        select(AmazonConnection)
        .where(AmazonConnection.user_id == current_user.id)
        .order_by(AmazonConnection.connected_at.desc())
    )
    conns = res.scalars().all()
    active_conns = [c for c in conns if c.status != "NOT_CONNECTED" and c.refresh_token_encrypted]
    conn = next((c for c in active_conns if c.status == "CONNECTED"), active_conns[0] if active_conns else (conns[0] if conns else None))
    if not conn or conn.status == "NOT_CONNECTED" or not conn.refresh_token_encrypted:
        return {
            "success": True,
            "message": "No active Amazon Ads connection",
            "data": {
                "connected": False,
                "connectionStatus": "NOT_CONNECTED",
                "amazonAccountName": None,
                "selectedProfileId": None,
                "region": "EU",
                "connectedAt": None,
                "tokenExpiresAt": None,
            },
        }

    res = await db.execute(
        select(AmazonProfile).where(
            AmazonProfile.connection_id == conn.id,
            AmazonProfile.is_selected == True,
        )
    )
    selected_profile = res.scalars().first()

    return {
        "success": True,
        "message": "Connection status retrieved successfully",
        "data": {
            "connected": conn.status == "CONNECTED",
            "connectionStatus": conn.status,
            "amazonAccountName": selected_profile.account_name if selected_profile else None,
            "selectedProfileId": selected_profile.profile_id if selected_profile else None,
            "region": conn.region.upper(),
            "connectedAt": conn.connected_at.isoformat() if conn.connected_at else None,
            "tokenExpiresAt": conn.access_token_expires_at.isoformat() if conn.access_token_expires_at else None,
        },
    }


@router.post("/disconnect")
async def disconnect_amazon_ads(
    body: Optional[DisconnectRequest] = Body(default=None),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    A4.6 POST /amazon-ads/disconnect
    Disconnects profile or entire connection without deleting DB history rows.
    Removes encrypted token locally (Amazon LWA does not offer a public token revocation endpoint).
    """
    req = body or DisconnectRequest()

    res = await db.execute(
        select(AmazonConnection).where(
            AmazonConnection.user_id == current_user.id,
            AmazonConnection.status != "NOT_CONNECTED",
        )
    )
    conns = res.scalars().all()
    if not conns:
        return {
            "success": True,
            "message": "Already disconnected",
            "data": {
                "connected": False,
                "connectionStatus": "NOT_CONNECTED",
            },
        }

    logger.info(
        "Disconnecting Amazon Ads connection for user_id=%s (profileId=%s)",
        current_user.id,
        req.profileId,
    )

    conn_ids = [c.id for c in conns]
    if req.profileId:
        res = await db.execute(
            select(AmazonProfile).where(
                AmazonProfile.connection_id.in_(conn_ids),
                AmazonProfile.profile_id == req.profileId,
            )
        )
        profile = res.scalars().first()
        if profile:
            profile.is_selected = False

        res = await db.execute(
            select(AdsAccount).where(
                AdsAccount.user_id == current_user.id,
                AdsAccount.profile_id == req.profileId,
            )
        )
        acc = res.scalars().first()
        if acc:
            acc.connection_status = "disconnected"
            acc.refresh_token_encrypted = None
            acc.is_active = False

        # If no selected profiles remain on that profile's connection, mark it NOT_CONNECTED
        if profile:
            owner_conn = next((c for c in conns if c.id == profile.connection_id), None)
            if owner_conn:
                res = await db.execute(
                    select(AmazonProfile).where(
                        AmazonProfile.connection_id == owner_conn.id,
                        AmazonProfile.is_selected == True,
                    )
                )
                if not res.scalars().first():
                    owner_conn.status = "NOT_CONNECTED"
                    owner_conn.refresh_token_encrypted = None
                    owner_conn.access_token_expires_at = None
    else:
        for conn in conns:
            conn.status = "NOT_CONNECTED"
            conn.refresh_token_encrypted = None
            conn.access_token_expires_at = None

        res = await db.execute(
            select(AmazonProfile).where(AmazonProfile.connection_id.in_(conn_ids))
        )
        for p in res.scalars().all():
            p.is_selected = False

        res = await db.execute(
            select(AdsAccount).where(AdsAccount.user_id == current_user.id)
        )
        for acc in res.scalars().all():
            acc.connection_status = "disconnected"
            acc.refresh_token_encrypted = None
            acc.is_active = False

    await db.commit()

    return {
        "success": True,
        "message": "Disconnected successfully",
        "data": {
            "connected": False,
            "connectionStatus": "NOT_CONNECTED",
        },
    }
