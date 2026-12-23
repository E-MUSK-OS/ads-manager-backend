import asyncio
import gzip
import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

import httpx
from fastapi import HTTPException
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import flag_modified

from app.config import settings
from app.core.crypto import decrypt, encrypt
from app.core.marketplace_rules import MARKETPLACE_RULES, today_for, round_money
from app.models.ad_group import AdGroup
from app.models.ads_account import AdsAccount
from app.models.campaign import Campaign
from app.models.campaign_history import CampaignHistory
from app.models.campaign_product import CampaignProduct
from app.models.campaign_status_daily import CampaignStatusDaily
from app.models.keyword import Keyword
from app.models.metric_daily import MetricDaily
from app.models.negative_keyword import NegativeKeyword
from app.models.placement_metric_daily import PlacementMetricDaily
from app.models.product import Product
from app.models.search_term import SearchTerm
from app.models.sync_run import SyncRun
from app.models.target import Target
from app.providers.ads.base import AdsProvider

logger = logging.getLogger(__name__)

# Official Amazon Ads API Reporting limits
# TODO(verify against official Amazon Ads API docs: max window 31 days, max lookback 95 days)
MAX_REPORT_WINDOW_DAYS = 31
MAX_REPORT_LOOKBACK_DAYS = 95
REPORT_POLL_TIMEOUT_SECONDS = 300
SYNC_COOLDOWN_SECONDS = 300  # 5 minutes cooldown per account
SYNC_STALE_LOCK_SECONDS = 360  # Clear stale 'syncing' locks after 6 minutes


def ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def split_date_range(start_date: date, end_date: date, max_chunk_days: int = 31) -> list[tuple[date, date]]:
    """Splits a date range into contiguous chunks each of at most max_chunk_days."""
    chunks = []
    curr_start = start_date
    while curr_start <= end_date:
        curr_end = min(curr_start + timedelta(days=max_chunk_days - 1), end_date)
        chunks.append((curr_start, curr_end))
        curr_start = curr_end + timedelta(days=1)
    return chunks


def _extract_duplicate_report_id(resp: httpx.Response) -> Optional[str]:
    try:
        dup_body = resp.json()
    except Exception:
        dup_body = {}
    dup_detail = str(dup_body.get("detail") or resp.text)
    match = re.search(r"duplicate of\s*:\s*([A-Za-z0-9._-]+)", dup_detail, re.IGNORECASE)
    return dup_body.get("reportId") or (match.group(1) if match else None)


def _normalize_placement_name(raw_val: Any) -> str:
    txt = str(raw_val or "").upper()
    if "TOP" in txt:
        return "TOP_OF_SEARCH"
    if "PRODUCT" in txt or "DETAIL" in txt:
        return "PRODUCT_PAGES"
    return "REST_OF_SEARCH"


class AmazonAdsProvider(AdsProvider):
    # In-memory access token cache keyed by (account_id, profile_id, encrypted_refresh_token)
    _access_token_cache: dict[tuple[int, str, str], tuple[str, datetime]] = {}

    def __init__(self, db: AsyncSession):
        self.db = db

    async def get_access_token(self, account: AdsAccount) -> str:
        """
        Decrypt the stored refresh token, exchange for an access token if expired,
        and update connection status to reauth_required on invalid_grant.
        """
        if not account.refresh_token_encrypted:
            raise ValueError(f"Account {account.id} has no encrypted refresh token configured.")

        now = datetime.now(timezone.utc)
        cache_key = (account.id, str(account.profile_id or ""), account.refresh_token_encrypted)

        # Check in-memory cache with a 5-minute safety buffer
        cached = self._access_token_cache.get(cache_key)
        if cached:
            cached_token, cached_expires_at = cached
            if cached_expires_at > now + timedelta(minutes=5):
                return cached_token

        # Check database expiration
        access_expires = ensure_utc(account.access_token_expires_at)
        if access_expires and access_expires > now + timedelta(minutes=5) and cached:
            return cached[0]

        # Decrypt refresh token
        try:
            plain_refresh_token = decrypt(account.refresh_token_encrypted)
        except Exception as e:
            logger.error("Failed to decrypt refresh token for ads account %s", account.id)
            raise ValueError("Failed to decrypt stored Amazon refresh token") from e

        # Exchange refresh token for new access token at LWA token URL for account region
        token_url = settings.lwa_token_url_for(account.region)
        data = {
            "grant_type": "refresh_token",
            "refresh_token": plain_refresh_token,
            "client_id": settings.AMAZON_LWA_CLIENT_ID,
            "client_secret": settings.AMAZON_LWA_CLIENT_SECRET,
        }

        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                resp = await client.post(
                    token_url,
                    data=data,
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )

                if resp.status_code in (400, 401):
                    resp_json = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
                    error_type = resp_json.get("error", "")
                    if error_type in ("invalid_grant", "unauthorized_client") or "invalid_grant" in resp.text:
                        account.connection_status = "reauth_required"
                        account.sync_status = "failed"
                        if self.db.in_nested_transaction():
                            await self.db.flush()
                        else:
                            await self.db.commit()
                        logger.warning("LWA refresh failed for account %s: marked as reauth_required", account.id)
                        raise HTTPException(
                            status_code=401,
                            detail="Amazon authorization has expired or been revoked. Please reconnect your account.",
                        )

                resp.raise_for_status()
                token_data = resp.json()

        except HTTPException:
            raise
        except Exception as exc:
            logger.error("Network or HTTP error during LWA token refresh for account %s: %s", account.id, exc)
            raise HTTPException(
                status_code=502,
                detail="Failed to refresh Amazon access token due to an upstream service error",
            ) from exc

        access_token = token_data["access_token"]
        expires_in = token_data.get("expires_in", 3600)
        new_expires_at = now + timedelta(seconds=expires_in)

        # Update account in DB
        account.access_token_expires_at = new_expires_at
        account.connection_status = "connected"

        # Rotate refresh token if a new one was returned
        if "refresh_token" in token_data and token_data["refresh_token"]:
            account.refresh_token_encrypted = encrypt(token_data["refresh_token"])

        updated_cache_key = (account.id, str(account.profile_id or ""), account.refresh_token_encrypted)
        self._access_token_cache[updated_cache_key] = (access_token, new_expires_at)
        if self.db.in_nested_transaction():
            await self.db.flush()
        else:
            await self.db.commit()

        return access_token

    async def request_api(
        self,
        account: AdsAccount,
        method: str,
        path: str,
        params: Optional[dict[str, Any]] = None,
        json_data: Optional[Any] = None,
        content_type: str = "application/json",
        accept: str = "application/json",
        max_retries: int = 3,
        timeout: float = 30.0,
    ) -> httpx.Response:
        """
        Shared helper to execute authenticated requests to Amazon Advertising API
        with profile scope, client headers, exponential backoff for 429/5xx, Retry-After,
        and safe token handling (never logging sensitive credentials).
        """
        access_token = await self.get_access_token(account)
        base_url = settings.ads_api_base_url_for(account.region).rstrip("/")
        url = f"{base_url}/{path.lstrip('/')}"

        headers = {
            "Amazon-Advertising-API-ClientId": settings.AMAZON_LWA_CLIENT_ID or "",
            "Authorization": f"Bearer {access_token}",
            "Content-Type": content_type,
            "Accept": accept,
        }
        if account.profile_id:
            headers["Amazon-Advertising-API-Scope"] = str(account.profile_id)

        last_response: Optional[httpx.Response] = None
        async with httpx.AsyncClient(timeout=timeout) as client:
            for attempt in range(max_retries):
                try:
                    resp = await client.request(
                        method=method,
                        url=url,
                        headers=headers,
                        params=params,
                        json=json_data,
                    )
                    last_response = resp

                    if resp.status_code == 429 or resp.status_code in (500, 502, 503, 504):
                        if attempt < max_retries - 1:
                            retry_after = resp.headers.get("Retry-After")
                            if retry_after:
                                try:
                                    delay = float(retry_after)
                                except ValueError:
                                    delay = 0.5 * (2**attempt)
                            else:
                                delay = 0.5 * (2**attempt)

                            logger.warning(
                                "Amazon Ads API returned %s on %s %s. Retrying in %.1fs (attempt %d/%d)",
                                resp.status_code,
                                method,
                                path,
                                delay,
                                attempt + 1,
                                max_retries,
                            )
                            await asyncio.sleep(delay)
                            continue

                    return resp

                except (httpx.ConnectError, httpx.TimeoutException) as exc:
                    if attempt < max_retries - 1:
                        delay = 0.5 * (2**attempt)
                        logger.warning(
                            "Network exception calling %s %s: %s. Retrying in %.1fs",
                            method,
                            path,
                            exc,
                            delay,
                        )
                        await asyncio.sleep(delay)
                        continue
                    raise HTTPException(
                        status_code=504,
                        detail="Upstream Amazon Ads API timeout",
                    ) from exc

        if last_response is not None:
            return last_response
        raise HTTPException(status_code=502, detail="Failed to communicate with Amazon Ads API")

    async def fetch_sp_campaigns(self, account: AdsAccount) -> list[Campaign]:
        """
        Fetch paginated Sponsored Products v3 campaigns from Amazon Ads API
        and upsert them into local campaigns table.
        Endpoint: POST /sp/campaigns/list
        """
        all_campaign_records: list[dict[str, Any]] = []
        next_token: Optional[str] = None

        while True:
            payload: dict[str, Any] = {
                "maxResults": 100,
                "includeExtendedDataFields": True,
            }
            if next_token:
                payload["nextToken"] = next_token

            resp = await self.request_api(
                account=account,
                method="POST",
                path="/sp/campaigns/list",
                json_data=payload,
                content_type="application/vnd.spCampaign.v3+json",
                accept="application/vnd.spCampaign.v3+json",
            )
            if resp.status_code != 200:
                logger.error("Failed to list SP campaigns: %s %s", resp.status_code, resp.text)
                resp.raise_for_status()

            data = resp.json()
            campaigns = data.get("campaigns", [])
            all_campaign_records.extend(campaigns)

            next_token = data.get("nextToken")
            if not next_token:
                break

        # Map and upsert into database
        existing_res = await self.db.execute(
            select(Campaign).where(Campaign.ads_account_id == account.id)
        )
        existing_map = {c.amazon_campaign_id: c for c in existing_res.scalars().all() if c.amazon_campaign_id}

        today = today_for(account.marketplace)
        upserted_campaigns: list[Campaign] = []

        for rec in all_campaign_records:
            amazon_campaign_id = str(rec.get("campaignId"))
            name = rec.get("name", f"Amazon Campaign {amazon_campaign_id}")
            state = rec.get("state", "ENABLED").upper()
            if state not in ("ENABLED", "PAUSED", "ARCHIVED"):
                state = "ENABLED"

            extended = rec.get("extendedData") or {}
            serving_status_raw = str(extended.get("servingStatus") or "").upper()
            if "OUT_OF_BUDGET" in serving_status_raw:
                delivery_status = "OUT_OF_BUDGET"
            elif "ENDED" in serving_status_raw:
                delivery_status = "ENDED"
            elif state == "PAUSED":
                delivery_status = "PAUSED"
            elif state == "ARCHIVED":
                delivery_status = "ARCHIVED"
            else:
                delivery_status = "DELIVERING"

            targeting_type = str(rec.get("targetingType") or "MANUAL").upper()
            if targeting_type not in ("AUTO", "MANUAL"):
                targeting_type = "MANUAL"

            budget_obj = rec.get("budget") or {}
            daily_budget = float(budget_obj.get("budget", 100.0) or 100.0)

            # Dates (support both YYYY-MM-DD and YYYYMMDD)
            start_date_str = rec.get("startDate")
            start_date = today
            if start_date_str:
                for fmt in ("%Y-%m-%d", "%Y%m%d"):
                    try:
                        start_date = datetime.strptime(str(start_date_str), fmt).date()
                        break
                    except ValueError:
                        pass

            end_date_str = rec.get("endDate")
            end_date = None
            if end_date_str:
                for fmt in ("%Y-%m-%d", "%Y%m%d"):
                    try:
                        end_date = datetime.strptime(str(end_date_str), fmt).date()
                        break
                    except ValueError:
                        pass

            # Bidding Strategy & Placements
            bidding_obj = rec.get("dynamicBidding") or {}
            strategy_raw = str(bidding_obj.get("strategy") or "DOWN_ONLY").upper()
            if strategy_raw in ("LEGACY_FOR_SALES", "AUTO_FOR_SALES", "DOWN_ONLY", "UP_AND_DOWN", "FIXED", "MANUAL"):
                bidding_strategy = strategy_raw
            else:
                bidding_strategy = "DOWN_ONLY"

            top_pct = 0
            pages_pct = 0
            rest_pct = 0
            for pb in (bidding_obj.get("placementBidding") or []):
                placement = pb.get("placement", "")
                pct = int(pb.get("percentage", 0) or 0)
                if placement == "PLACEMENT_TOP":
                    top_pct = min(900, max(0, pct))
                elif placement == "PLACEMENT_PRODUCT_PAGE":
                    pages_pct = min(900, max(0, pct))
                elif placement == "PLACEMENT_REST_OF_SEARCH":
                    rest_pct = min(900, max(0, pct))

            portfolio_name = rec.get("portfolioName") or rec.get("portfolioId")

            site_raw = str(rec.get("site") or rec.get("siteType") or "").upper()
            site_val = "AMAZON_BUSINESS" if site_raw == "AMAZON_BUSINESS" else "AMAZON_AND_BEYOND"

            campaign = existing_map.get(amazon_campaign_id)
            if campaign:
                campaign.name = name
                campaign.state = state
                campaign.delivery_status = delivery_status
                campaign.targeting_type = targeting_type
                campaign.daily_budget = daily_budget
                campaign.start_date = start_date
                campaign.end_date = end_date
                campaign.bidding_strategy = bidding_strategy
                campaign.placement_top_of_search_pct = top_pct
                campaign.placement_product_pages_pct = pages_pct
                campaign.placement_rest_of_search_pct = rest_pct
                campaign.placement_top_pct = top_pct
                campaign.placement_product_page_pct = pages_pct
                campaign.placement_rest_pct = rest_pct
                if portfolio_name:
                    campaign.portfolio_name = str(portfolio_name)
            else:
                campaign = Campaign(
                    ads_account_id=account.id,
                    amazon_campaign_id=amazon_campaign_id,
                    external_id=f"amzn_{amazon_campaign_id}",
                    name=name,
                    state=state,
                    delivery_status=delivery_status,
                    targeting_type=targeting_type,
                    campaign_type="SPONSORED_PRODUCTS",
                    site=site_val,
                    daily_budget=daily_budget,
                    start_date=start_date,
                    end_date=end_date,
                    bidding_strategy=bidding_strategy,
                    placement_top_of_search_pct=top_pct,
                    placement_product_pages_pct=pages_pct,
                    placement_rest_of_search_pct=rest_pct,
                    placement_top_pct=top_pct,
                    placement_product_page_pct=pages_pct,
                    placement_rest_pct=rest_pct,
                    portfolio_name=str(portfolio_name) if portfolio_name else None,
                )
                self.db.add(campaign)
                existing_map[amazon_campaign_id] = campaign

            upserted_campaigns.append(campaign)

        await self.db.commit()
        for c in upserted_campaigns:
            await self.db.refresh(c)

        # Record daily campaign status snapshot (R3.4)
        from sqlalchemy.dialects.postgresql import insert as pg_insert
        today_ist = today_for(account.marketplace)
        for c in upserted_campaigns:
            status_stmt = pg_insert(CampaignStatusDaily).values(
                ads_account_id=account.id,
                campaign_id=c.id,
                date=today_ist,
                state=c.state,
                serving_status=c.delivery_status or c.state,
            ).on_conflict_do_update(
                index_elements=["ads_account_id", "campaign_id", "date"],
                set_={
                    "state": c.state,
                    "serving_status": c.delivery_status or c.state,
                }
            )
            await self.db.execute(status_stmt)
        await self.db.commit()

        return upserted_campaigns

    async def fetch_sp_ad_groups(self, account: AdsAccount, campaigns: list[Campaign]) -> dict[str, AdGroup]:
        """Fetch and sync paginated Sponsored Products ad groups. Returns {external_id: AdGroup}."""
        if not campaigns:
            return {}

        ad_groups_data: list[dict[str, Any]] = []
        next_token: Optional[str] = None
        while True:
            payload: dict[str, Any] = {"maxResults": 1000}
            if next_token:
                payload["nextToken"] = next_token

            resp = await self.request_api(
                account=account,
                method="POST",
                path="/sp/adGroups/list",
                json_data=payload,
                content_type="application/vnd.spAdGroup.v3+json",
                accept="application/vnd.spAdGroup.v3+json",
            )
            if resp.status_code != 200:
                logger.warning("Failed to list SP ad groups: %s %s", resp.status_code, resp.text)
                break

            page_json = resp.json()
            ad_groups_data.extend(page_json.get("adGroups", []))
            next_token = page_json.get("nextToken")
            if not next_token:
                break

        camp_by_amzn_id = {c.amazon_campaign_id: c.id for c in campaigns if c.amazon_campaign_id}
        camp_ids = list({c.id for c in campaigns})
        existing_ags = (
            await self.db.execute(select(AdGroup).where(AdGroup.campaign_id.in_(camp_ids)))
        ).scalars().all()
        by_ext: dict[str, AdGroup] = {
            str(ag.external_id): ag for ag in existing_ags if ag.external_id
        }
        by_camp_name: dict[tuple[int, str], AdGroup] = {
            (ag.campaign_id, ag.name): ag for ag in existing_ags
        }

        for ag_rec in ad_groups_data:
            amzn_camp_id = str(ag_rec.get("campaignId"))
            camp_id = camp_by_amzn_id.get(amzn_camp_id)
            if not camp_id:
                continue

            ext_ag_id = str(ag_rec.get("adGroupId") or "") or None
            name = ag_rec.get("name", "Ad Group")
            raw_bid = ag_rec.get("defaultBid")
            if isinstance(raw_bid, dict):
                raw_bid = raw_bid.get("amount")
            default_bid = float(raw_bid or 15.0)
            state = str(ag_rec.get("state") or "ENABLED").upper()

            existing_ag = (by_ext.get(ext_ag_id) if ext_ag_id else None) or by_camp_name.get((camp_id, name))
            if existing_ag:
                existing_ag.default_bid = default_bid
                existing_ag.state = state
                existing_ag.name = name
                if ext_ag_id and not existing_ag.external_id:
                    existing_ag.external_id = ext_ag_id
                if ext_ag_id:
                    by_ext[ext_ag_id] = existing_ag
            else:
                ag = AdGroup(
                    campaign_id=camp_id,
                    external_id=ext_ag_id,
                    name=name,
                    default_bid=default_bid,
                    state=state,
                )
                self.db.add(ag)
                if ext_ag_id:
                    by_ext[ext_ag_id] = ag
                by_camp_name[(camp_id, name)] = ag

        await self.db.commit()
        return by_ext

    async def fetch_sp_keywords(
        self,
        account: AdsAccount,
        campaigns: list[Campaign],
        ad_groups_by_ext: dict[str, AdGroup],
    ) -> int:
        """Fetch and upsert paginated Sponsored Products keywords via POST /sp/keywords/list."""
        if not ad_groups_by_ext:
            return 0

        keywords_data: list[dict[str, Any]] = []
        next_token: Optional[str] = None
        while True:
            payload: dict[str, Any] = {"maxResults": 1000}
            if next_token:
                payload["nextToken"] = next_token

            resp = await self.request_api(
                account=account,
                method="POST",
                path="/sp/keywords/list",
                json_data=payload,
                content_type="application/vnd.spKeyword.v3+json",
                accept="application/vnd.spKeyword.v3+json",
            )
            if resp.status_code != 200:
                logger.warning("Failed to list SP keywords: %s %s", resp.status_code, resp.text)
                break

            page_json = resp.json()
            keywords_data.extend(page_json.get("keywords", []))
            next_token = page_json.get("nextToken")
            if not next_token:
                break

        if not keywords_data:
            return 0

        ag_db_ids = list({ag.id for ag in ad_groups_by_ext.values() if ag.id})
        existing_kws = (
            await self.db.execute(select(Keyword).where(Keyword.ad_group_id.in_(ag_db_ids)))
        ).scalars().all() if ag_db_ids else []
        by_ext = {str(k.external_id): k for k in existing_kws if k.external_id}
        by_key = {(k.ad_group_id, k.keyword_text, k.match_type): k for k in existing_kws}

        synced = 0
        for rec in keywords_data:
            ag = ad_groups_by_ext.get(str(rec.get("adGroupId") or ""))
            if not ag or not ag.id:
                continue
            ext_id = str(rec.get("keywordId") or "") or None
            kw_text = str(rec.get("keywordText") or "").strip()
            match_type = str(rec.get("matchType") or "BROAD").upper()
            if not kw_text:
                continue
            state = str(rec.get("state") or "ENABLED").upper()
            raw_bid = rec.get("bid")
            bid = float(raw_bid) if raw_bid is not None else None

            existing = (by_ext.get(ext_id) if ext_id else None) or by_key.get((ag.id, kw_text, match_type))
            if existing:
                existing.keyword_text = kw_text
                existing.match_type = match_type
                existing.state = state
                existing.bid = bid
                if ext_id and not existing.external_id:
                    existing.external_id = ext_id
            else:
                kw = Keyword(
                    ad_group_id=ag.id,
                    external_id=ext_id,
                    keyword_text=kw_text,
                    match_type=match_type,
                    state=state,
                    bid=bid,
                )
                self.db.add(kw)
                if ext_id:
                    by_ext[ext_id] = kw
                by_key[(ag.id, kw_text, match_type)] = kw
            synced += 1

        await self.db.commit()
        return synced

    async def fetch_sp_targets(
        self,
        account: AdsAccount,
        campaigns: list[Campaign],
        ad_groups_by_ext: dict[str, AdGroup],
    ) -> int:
        """Fetch and upsert paginated SP auto & product/category targets via POST /sp/targets/list."""
        if not ad_groups_by_ext:
            return 0

        targets_data: list[dict[str, Any]] = []
        next_token: Optional[str] = None
        while True:
            payload: dict[str, Any] = {"maxResults": 1000}
            if next_token:
                payload["nextToken"] = next_token

            resp = await self.request_api(
                account=account,
                method="POST",
                path="/sp/targets/list",
                json_data=payload,
                content_type="application/vnd.spTargetingClause.v3+json",
                accept="application/vnd.spTargetingClause.v3+json",
            )
            if resp.status_code != 200:
                logger.warning("Failed to list SP targets: %s %s", resp.status_code, resp.text)
                break

            page_json = resp.json()
            targets_data.extend(page_json.get("targetingClauses", []))
            next_token = page_json.get("nextToken")
            if not next_token:
                break

        if not targets_data:
            return 0

        auto_expr_map = {
            "QUERY_HIGH_REL_MATCHES": "CLOSE_MATCH",
            "QUERY_BROAD_REL_MATCHES": "LOOSE_MATCH",
            "ASIN_SUBSTITUTE_RELATED": "SUBSTITUTES",
            "ASIN_ACCESSORY_RELATED": "COMPLEMENTS",
        }

        ag_db_ids = list({ag.id for ag in ad_groups_by_ext.values() if ag.id})
        existing_targets = (
            await self.db.execute(select(Target).where(Target.ad_group_id.in_(ag_db_ids)))
        ).scalars().all() if ag_db_ids else []
        by_ext = {str(t.external_id): t for t in existing_targets if getattr(t, "external_id", None)}
        by_key = {
            (t.ad_group_id, t.target_type, t.expression_type, t.expression_value): t
            for t in existing_targets
        }

        synced = 0
        for rec in targets_data:
            ag = ad_groups_by_ext.get(str(rec.get("adGroupId") or ""))
            if not ag or not ag.id:
                continue

            ext_target_id = str(rec.get("targetId") or "") or None
            expr_list = rec.get("expression") or []
            first_expr = expr_list[0] if isinstance(expr_list, list) and expr_list else {}
            raw_type = str(first_expr.get("type") or "").upper()
            raw_val = first_expr.get("value")

            if raw_type in auto_expr_map:
                target_type = "AUTO_GROUP"
                expr_type = auto_expr_map[raw_type]
                expr_value = expr_type
            elif "CATEGORY" in raw_type or ("KEYWORD_GROUP" in raw_type and str(raw_val or "").lower() == "category"):
                target_type = "CATEGORY"
                expr_type = raw_type if raw_type else "CATEGORY_SAME_AS"
                expr_value = str(raw_val or raw_type)
            else:
                target_type = "ASIN"
                expr_type = raw_type or "ASIN_SAME_AS"
                expr_value = str(raw_val or raw_type or "UNKNOWN")

            raw_state = str(rec.get("state") or "ENABLED").upper()
            state = raw_state if raw_state in ("ENABLED", "PAUSED", "ARCHIVED") else "PAUSED"
            raw_bid = rec.get("bid")
            bid = float(raw_bid) if raw_bid is not None else None

            key = (ag.id, target_type, expr_type, expr_value)
            existing = (by_ext.get(ext_target_id) if ext_target_id else None) or by_key.get(key)
            if existing:
                existing.state = state
                existing.bid = bid
                if ext_target_id and not existing.external_id:
                    existing.external_id = ext_target_id
                if ext_target_id:
                    by_ext[ext_target_id] = existing
            else:
                tg = Target(
                    external_id=ext_target_id,
                    campaign_id=ag.campaign_id,
                    ad_group_id=ag.id,
                    target_type=target_type,
                    expression_type=expr_type,
                    expression_value=expr_value,
                    bid=bid,
                    state=state,
                )
                self.db.add(tg)
                if ext_target_id:
                    by_ext[ext_target_id] = tg
                by_key[key] = tg
            synced += 1

        await self.db.commit()
        return synced

    async def fetch_sp_negative_keywords(
        self,
        account: AdsAccount,
        campaigns: list[Campaign],
        ad_groups_by_ext: dict[str, AdGroup],
    ) -> int:
        """Fetch and insert active SP ad-group and campaign negative keywords."""
        if not campaigns:
            return 0

        camp_by_amzn_id = {c.amazon_campaign_id: c.id for c in campaigns if c.amazon_campaign_id}
        camp_ids = [c.id for c in campaigns]
        existing_negs = (
            await self.db.execute(select(NegativeKeyword).where(NegativeKeyword.campaign_id.in_(camp_ids)))
        ).scalars().all()
        existing_keys = {
            (n.campaign_id, n.ad_group_id, n.keyword_text, n.match_type)
            for n in existing_negs
        }

        added = 0
        endpoints = [
            ("/sp/negativeKeywords/list", "application/vnd.spNegativeKeyword.v3+json", "negativeKeywords", True),
            ("/sp/campaignNegativeKeywords/list", "application/vnd.spCampaignNegativeKeyword.v3+json", "campaignNegativeKeywords", False),
        ]
        for path, media_type, body_key, is_ad_group_level in endpoints:
            next_token: Optional[str] = None
            while True:
                payload: dict[str, Any] = {
                    "maxResults": 1000,
                    "stateFilter": {"include": ["ENABLED"]},
                }
                if next_token:
                    payload["nextToken"] = next_token

                resp = await self.request_api(
                    account=account,
                    method="POST",
                    path=path,
                    json_data=payload,
                    content_type=media_type,
                    accept=media_type,
                )
                if resp.status_code != 200:
                    logger.warning("Failed to list SP %s: %s %s", body_key, resp.status_code, resp.text)
                    break

                page_json = resp.json()
                for rec in page_json.get(body_key, []):
                    if str(rec.get("state") or "ENABLED").upper() == "ARCHIVED":
                        continue
                    match_type = str(rec.get("matchType") or "").upper()
                    if match_type not in ("NEGATIVE_EXACT", "NEGATIVE_PHRASE"):
                        continue
                    kw_text = str(rec.get("keywordText") or "").strip()
                    if not kw_text:
                        continue

                    camp_id = camp_by_amzn_id.get(str(rec.get("campaignId") or ""))
                    if not camp_id:
                        continue

                    ag_id: Optional[int] = None
                    if is_ad_group_level:
                        ag = ad_groups_by_ext.get(str(rec.get("adGroupId") or ""))
                        if not ag or not ag.id:
                            continue
                        ag_id = ag.id

                    key = (camp_id, ag_id, kw_text, match_type)
                    if key not in existing_keys:
                        self.db.add(
                            NegativeKeyword(
                                campaign_id=camp_id,
                                ad_group_id=ag_id,
                                keyword_text=kw_text,
                                match_type=match_type,
                            )
                        )
                        existing_keys.add(key)
                        added += 1

                next_token = page_json.get("nextToken")
                if not next_token:
                    break

        if added:
            await self.db.commit()
        return added

    async def fetch_sp_product_ads(
        self,
        account: AdsAccount,
        campaigns: list[Campaign],
    ) -> int:
        """Fetch SP product ads via POST /sp/productAds/list and link Products + CampaignProducts."""
        if not campaigns:
            return 0

        product_ads: list[dict[str, Any]] = []
        next_token: Optional[str] = None
        while True:
            payload: dict[str, Any] = {"maxResults": 1000}
            if next_token:
                payload["nextToken"] = next_token

            resp = await self.request_api(
                account=account,
                method="POST",
                path="/sp/productAds/list",
                json_data=payload,
                content_type="application/vnd.spProductAd.v3+json",
                accept="application/vnd.spProductAd.v3+json",
            )
            if resp.status_code != 200:
                logger.warning("Failed to list SP product ads: %s %s", resp.status_code, resp.text)
                break

            page_json = resp.json()
            product_ads.extend(page_json.get("productAds", []))
            next_token = page_json.get("nextToken")
            if not next_token:
                break

        if not product_ads:
            return 0

        camp_by_amzn_id = {c.amazon_campaign_id: c.id for c in campaigns if c.amazon_campaign_id}
        camp_ids = list({c.id for c in campaigns})
        existing_products = (
            await self.db.execute(select(Product).where(Product.ads_account_id == account.id))
        ).scalars().all()
        prod_by_asin = {p.asin: p for p in existing_products if p.asin}

        # Bulk ensure Products exist cleanly
        new_prods: list[Product] = []
        seen_new_asins: set[str] = set()
        for rec in product_ads:
            asin = str(rec.get("asin") or "").strip()
            if not asin or not camp_by_amzn_id.get(str(rec.get("campaignId") or "")):
                continue
            sku = str(rec.get("sku") or "").strip() or None
            existing_p = prod_by_asin.get(asin)
            if not existing_p and asin not in seen_new_asins:
                seen_new_asins.add(asin)
                p_obj = Product(
                    ads_account_id=account.id,
                    asin=asin,
                    sku=sku,
                    title=f"ASIN {asin}",
                    price=0.0,
                )
                new_prods.append(p_obj)
            elif existing_p and sku and not existing_p.sku:
                existing_p.sku = sku
        if new_prods:
            self.db.add_all(new_prods)
            await self.db.flush()
            for np in new_prods:
                prod_by_asin[np.asin] = np

        existing_cps = (
            await self.db.execute(select(CampaignProduct).where(CampaignProduct.campaign_id.in_(camp_ids)))
        ).scalars().all() if camp_ids else []
        cp_by_key = {(cp.campaign_id, cp.product_id): cp for cp in existing_cps}

        linked = 0
        for rec in product_ads:
            asin = str(rec.get("asin") or "").strip()
            camp_id = camp_by_amzn_id.get(str(rec.get("campaignId") or ""))
            if not asin or not camp_id:
                continue
            prod = prod_by_asin.get(asin)
            if not prod or not prod.id:
                continue
            state = str(rec.get("state") or "ENABLED").upper()
            key = (camp_id, prod.id)
            existing_cp = cp_by_key.get(key)
            if existing_cp:
                existing_cp.state = state
            else:
                cp = CampaignProduct(campaign_id=camp_id, product_id=prod.id, state=state)
                self.db.add(cp)
                cp_by_key[key] = cp
                linked += 1

        await self.db.commit()
        return linked

    async def fetch_sb_and_sd_campaigns(self, account: AdsAccount) -> list[Campaign]:
        """Optionally fetch Sponsored Brands (v4) & Sponsored Display campaigns if enabled on the account."""
        extra_records: list[tuple[str, dict[str, Any]]] = []

        # Sponsored Brands v4 list
        try:
            sb_next: Optional[str] = None
            while True:
                sb_payload: dict[str, Any] = {"maxResults": 100}
                if sb_next:
                    sb_payload["nextToken"] = sb_next
                sb_resp = await self.request_api(
                    account=account,
                    method="POST",
                    path="/sb/v4/campaigns/list",
                    json_data=sb_payload,
                    content_type="application/vnd.sbcampaignresource.v4+json",
                    accept="application/vnd.sbcampaignresource.v4+json",
                )
                if sb_resp.status_code != 200:
                    break
                sb_json = sb_resp.json()
                for item in sb_json.get("campaigns", []):
                    extra_records.append(("SPONSORED_BRANDS", item))
                sb_next = sb_json.get("nextToken")
                if not sb_next:
                    break
        except Exception as exc:
            logger.debug("Optional SB campaigns fetch skipped: %s", exc)

        # Sponsored Display list
        try:
            sd_resp = await self.request_api(
                account=account,
                method="GET",
                path="/sd/campaigns",
                accept="application/json",
            )
            if sd_resp.status_code == 200:
                sd_items = sd_resp.json()
                if isinstance(sd_items, list):
                    for item in sd_items:
                        extra_records.append(("SPONSORED_DISPLAY", item))
        except Exception as exc:
            logger.debug("Optional SD campaigns fetch skipped: %s", exc)

        if not extra_records:
            return []

        upserted: list[Campaign] = []
        for camp_type, rec in extra_records:
            amzn_id = str(rec.get("campaignId") or "")
            if not amzn_id:
                continue
            existing = (
                await self.db.execute(
                    select(Campaign).where(
                        Campaign.ads_account_id == account.id,
                        Campaign.amazon_campaign_id == amzn_id,
                    )
                )
            ).scalars().first()
            name = rec.get("name") or f"{camp_type} {amzn_id}"
            raw_state = str(rec.get("state") or "ENABLED").upper()
            state = raw_state if raw_state in ("ENABLED", "PAUSED", "ARCHIVED") else "PAUSED"
            budget_obj = rec.get("budget")
            daily_budget = float(
                budget_obj.get("budget") if isinstance(budget_obj, dict) else (budget_obj or 100.0)
            )
            start_dt = today_for(account.marketplace)
            if existing:
                existing.name = name
                existing.state = state
                existing.daily_budget = daily_budget
                existing.campaign_type = camp_type
                upserted.append(existing)
            else:
                c = Campaign(
                    ads_account_id=account.id,
                    amazon_campaign_id=amzn_id,
                    external_id=f"amzn_{amzn_id}",
                    name=name,
                    state=state,
                    delivery_status="DELIVERING" if state == "ENABLED" else state,
                    daily_budget=daily_budget,
                    targeting_type="MANUAL",
                    campaign_type=camp_type,
                    site="AMAZON_AND_BEYOND",
                    start_date=start_dt,
                    bidding_strategy="DOWN_ONLY",
                )
                self.db.add(c)
                upserted.append(c)

        if upserted:
            await self.db.commit()
        return upserted

    async def request_and_download_report(
        self,
        account: AdsAccount,
        start_date: date,
        end_date: date,
    ) -> list[dict[str, Any]]:
        """
        Request, poll, and download async GZIP_JSON performance reports from Amazon v3 Reporting API.
        Respects MAX_REPORT_WINDOW_DAYS (31 days) and MAX_REPORT_LOOKBACK_DAYS (95 days).
        Splits date ranges longer than 31 days into multiple sequential report requests.
        """
        today = today_for(account.marketplace)
        earliest_allowed = today - timedelta(days=MAX_REPORT_LOOKBACK_DAYS)
        effective_start = max(start_date, earliest_allowed)
        effective_end = min(end_date, today)

        if effective_start > effective_end:
            return []

        chunks = split_date_range(effective_start, effective_end, max_chunk_days=MAX_REPORT_WINDOW_DAYS)
        all_report_records: list[dict[str, Any]] = []

        for chunk_start, chunk_end in chunks:
            create_payload = {
                "name": f"SP Campaigns Performance {chunk_start} to {chunk_end}",
                "startDate": chunk_start.strftime("%Y-%m-%d"),
                "endDate": chunk_end.strftime("%Y-%m-%d"),
                "configuration": {
                    "adProduct": "SPONSORED_PRODUCTS",
                    "reportTypeId": "spCampaigns",
                    "timeUnit": "DAILY",
                    "format": "GZIP_JSON",
                    "groupBy": ["campaign"],
                    "columns": [
                        "date",
                        "campaignId",
                        "impressions",
                        "clicks",
                        "cost",
                        "purchases7d",
                        "sales7d",
                    ],
                },
            }

            create_resp = await self.request_api(
                account=account,
                method="POST",
                path="/reporting/reports",
                json_data=create_payload,
                content_type="application/vnd.createasyncreportrequest.v3+json",
                accept="application/vnd.createasyncreportrequest.v3+json",
            )
            report_id: Optional[str] = None
            if create_resp.status_code == 425:
                try:
                    dup_body = create_resp.json()
                except Exception:
                    dup_body = {}
                dup_detail = str(dup_body.get("detail") or create_resp.text)
                match = re.search(r"duplicate of\s*:\s*([A-Za-z0-9._-]+)", dup_detail, re.IGNORECASE)
                report_id = dup_body.get("reportId") or (match.group(1) if match else None)
                if report_id:
                    logger.info(
                        "Amazon returned 425 duplicate report for window %s-%s; reusing report_id=%s",
                        chunk_start,
                        chunk_end,
                        report_id,
                    )
            if not report_id:
                if create_resp.status_code not in (200, 202):
                    logger.error("Failed to create report for window %s-%s: %s", chunk_start, chunk_end, create_resp.text)
                    create_resp.raise_for_status()

                report_meta = create_resp.json()
                report_id = report_meta.get("reportId")
                if not report_id:
                    raise ValueError("Amazon reporting API did not return a reportId")

            # Poll for completion with exponential backoff up to REPORT_POLL_TIMEOUT_SECONDS
            poll_start = datetime.now(timezone.utc)
            download_url: Optional[str] = None
            attempt = 0
            reused_duplicate = create_resp.status_code == 425

            while (datetime.now(timezone.utc) - poll_start).total_seconds() < REPORT_POLL_TIMEOUT_SECONDS:
                poll_delay = 0.0 if (attempt == 0 and reused_duplicate) else min(3.0 + (attempt * 2.0), 15.0)
                if poll_delay > 0:
                    await asyncio.sleep(poll_delay)
                attempt += 1

                poll_resp = await self.request_api(
                    account=account,
                    method="GET",
                    path=f"/reporting/reports/{report_id}",
                    accept="application/json",
                )
                if poll_resp.status_code == 404:
                    logger.error("Report %s not found (404): %s", report_id, poll_resp.text[:200])
                    raise HTTPException(status_code=502, detail=f"Amazon reporting error: report {report_id} not found")
                if poll_resp.status_code not in (200, 202):
                    logger.warning(
                        "Report %s poll HTTP %s: %s",
                        report_id,
                        poll_resp.status_code,
                        poll_resp.text[:200],
                    )
                    continue

                poll_data = poll_resp.json()
                status = poll_data.get("status", "").upper()
                if status == "COMPLETED":
                    download_url = poll_data.get("url")
                    break
                elif status in ("FAILED", "CANCELLED"):
                    failure_reason = poll_data.get("failureReason", "Report generation failed")
                    logger.error("Report %s failed: %s", report_id, failure_reason)
                    raise HTTPException(status_code=502, detail=f"Amazon reporting error: {failure_reason}")

            if not download_url:
                raise HTTPException(
                    status_code=504,
                    detail=f"Amazon report generation timed out after {REPORT_POLL_TIMEOUT_SECONDS}s",
                )

            # Download gzip JSON from presigned URL
            async with httpx.AsyncClient(timeout=60.0) as dl_client:
                dl_resp = await dl_client.get(download_url)
                dl_resp.raise_for_status()
                decompressed = gzip.decompress(dl_resp.content)
                records = json.loads(decompressed.decode("utf-8"))
                if isinstance(records, list):
                    all_report_records.extend(records)

        return all_report_records

    async def upsert_report_metrics(
        self,
        account: AdsAccount,
        campaigns: list[Campaign],
        records: list[dict[str, Any]],
    ) -> int:
        """
        Upsert daily reporting records into MetricDaily and PlacementMetricDaily.
        Ensures idempotent metric ingestion with clean sums and exact placement reconciliation.
        """
        if not records or not campaigns:
            return 0

        amzn_to_db_id = {c.amazon_campaign_id: c.id for c in campaigns if c.amazon_campaign_id}
        dates = set()
        for r in records:
            d_str = r.get("date")
            if d_str:
                try:
                    dates.add(datetime.strptime(d_str, "%Y-%m-%d").date())
                except ValueError:
                    pass

        if not dates:
            return 0

        camp_db_ids = list(amzn_to_db_id.values())

        # Clean existing campaign metric rows for the ingested dates to guarantee idempotence
        await self.db.execute(
            delete(MetricDaily).where(
                MetricDaily.entity_type == "campaign",
                MetricDaily.entity_id.in_(camp_db_ids),
                MetricDaily.date.in_(list(dates)),
            )
        )

        metric_rows = []
        for rec in records:
            amzn_id = str(rec.get("campaignId"))
            camp_db_id = amzn_to_db_id.get(amzn_id)
            if not camp_db_id:
                continue

            d_str = rec.get("date")
            try:
                rec_date = datetime.strptime(d_str, "%Y-%m-%d").date()
            except (ValueError, TypeError):
                continue

            imps = int(rec.get("impressions", 0) or 0)
            clks = int(rec.get("clicks", 0) or 0)
            spend = float(rec.get("cost", 0.0) or 0.0)
            sales = float(rec.get("sales7d") or rec.get("sales14d") or rec.get("sales") or 0.0)
            orders = int(rec.get("purchases7d") or rec.get("purchases14d") or rec.get("purchases") or 0)

            metric_rows.append(
                MetricDaily(
                    entity_type="campaign",
                    entity_id=camp_db_id,
                    date=rec_date,
                    impressions=imps,
                    clicks=clks,
                    spend=spend,
                    sales=sales,
                    orders=orders,
                    organic_sales=0.0,
                )
            )

        if metric_rows:
            self.db.add_all(metric_rows)

        await self.db.commit()
        return len(metric_rows)

    async def upsert_placement_report_metrics(
        self,
        account: AdsAccount,
        campaigns: list[Campaign],
        records: list[dict[str, Any]],
    ) -> int:
        """Upsert genuine Amazon placement breakdown rows (never synthetic splits)."""
        if not records or not campaigns:
            return 0

        amzn_to_db_id = {c.amazon_campaign_id: c.id for c in campaigns if c.amazon_campaign_id}
        dates = set()
        for r in records:
            d_str = r.get("date")
            if d_str:
                try:
                    dates.add(datetime.strptime(d_str, "%Y-%m-%d").date())
                except ValueError:
                    pass
        if not dates:
            return 0

        camp_db_ids = list(amzn_to_db_id.values())
        await self.db.execute(
            delete(PlacementMetricDaily).where(
                PlacementMetricDaily.campaign_id.in_(camp_db_ids),
                PlacementMetricDaily.date.in_(list(dates)),
            )
        )

        # Aggregate by (campaign_id, placement, date) in case Amazon emits multiple sub-placements
        agg: dict[tuple[int, str, date], dict[str, Any]] = {}
        for rec in records:
            camp_db_id = amzn_to_db_id.get(str(rec.get("campaignId") or ""))
            if not camp_db_id:
                continue
            try:
                rec_date = datetime.strptime(str(rec.get("date")), "%Y-%m-%d").date()
            except (ValueError, TypeError):
                continue

            placement = _normalize_placement_name(rec.get("placementClassification"))
            key = (camp_db_id, placement, rec_date)
            bucket = agg.setdefault(
                key,
                {"impressions": 0, "clicks": 0, "spend": 0.0, "sales": 0.0, "orders": 0},
            )
            bucket["impressions"] += int(rec.get("impressions", 0) or 0)
            bucket["clicks"] += int(rec.get("clicks", 0) or 0)
            bucket["spend"] = round(bucket["spend"] + float(rec.get("cost", 0.0) or 0.0), 2)
            bucket["sales"] = round(
                bucket["sales"] + float(rec.get("sales7d") or rec.get("sales14d") or rec.get("sales") or 0.0),
                2,
            )
            bucket["orders"] += int(rec.get("purchases7d") or rec.get("purchases14d") or rec.get("purchases") or 0)

        rows = [
            PlacementMetricDaily(
                campaign_id=cid,
                placement=pl,
                date=dt,
                impressions=vals["impressions"],
                clicks=vals["clicks"],
                spend=vals["spend"],
                sales=vals["sales"],
                orders=vals["orders"],
            )
            for (cid, pl, dt), vals in agg.items()
        ]
        if rows:
            self.db.add_all(rows)
            await self.db.commit()
        return len(rows)

    async def upsert_targeting_report_metrics(
        self,
        account: AdsAccount,
        campaigns: list[Campaign],
        records: list[dict[str, Any]],
    ) -> int:
        """Upsert keyword & target daily metrics from spTargeting reports."""
        if not records or not campaigns:
            return 0

        camp_ids = [c.id for c in campaigns]
        ag_ids = (
            await self.db.execute(select(AdGroup.id).where(AdGroup.campaign_id.in_(camp_ids)))
        ).scalars().all()
        if not ag_ids:
            return 0

        kws = (await self.db.execute(select(Keyword).where(Keyword.ad_group_id.in_(ag_ids)))).scalars().all()
        tgs = (await self.db.execute(select(Target).where(Target.campaign_id.in_(camp_ids)))).scalars().all()
        kw_by_ext = {str(k.external_id): k.id for k in kws if k.external_id}
        tg_by_ext = {str(t.external_id): t.id for t in tgs if getattr(t, "external_id", None)}

        dates = set()
        for r in records:
            d_str = r.get("date")
            if d_str:
                try:
                    dates.add(datetime.strptime(d_str, "%Y-%m-%d").date())
                except ValueError:
                    pass
        if not dates:
            return 0

        kw_db_ids = [k.id for k in kws]
        tg_db_ids = [t.id for t in tgs]
        if kw_db_ids:
            await self.db.execute(
                delete(MetricDaily).where(
                    MetricDaily.entity_type == "keyword",
                    MetricDaily.entity_id.in_(kw_db_ids),
                    MetricDaily.date.in_(list(dates)),
                )
            )
        if tg_db_ids:
            await self.db.execute(
                delete(MetricDaily).where(
                    MetricDaily.entity_type == "target",
                    MetricDaily.entity_id.in_(tg_db_ids),
                    MetricDaily.date.in_(list(dates)),
                )
            )

        agg: dict[tuple[str, int, date], dict[str, Any]] = {}
        for rec in records:
            ext_id = str(rec.get("keywordId") or rec.get("targetId") or "")
            if not ext_id:
                continue
            try:
                rec_date = datetime.strptime(str(rec.get("date")), "%Y-%m-%d").date()
            except (ValueError, TypeError):
                continue

            if ext_id in kw_by_ext:
                etype, eid = "keyword", kw_by_ext[ext_id]
            elif ext_id in tg_by_ext:
                etype, eid = "target", tg_by_ext[ext_id]
            else:
                continue

            b = agg.setdefault(
                (etype, eid, rec_date),
                {"impressions": 0, "clicks": 0, "spend": 0.0, "sales": 0.0, "orders": 0},
            )
            b["impressions"] += int(rec.get("impressions", 0) or 0)
            b["clicks"] += int(rec.get("clicks", 0) or 0)
            b["spend"] = round(b["spend"] + float(rec.get("cost", 0.0) or 0.0), 2)
            b["sales"] = round(b["sales"] + float(rec.get("sales7d") or rec.get("sales14d") or rec.get("sales") or 0.0), 2)
            b["orders"] += int(rec.get("purchases7d") or rec.get("purchases14d") or rec.get("purchases") or 0)

        rows = [
            MetricDaily(
                entity_type=et,
                entity_id=eid,
                date=dt,
                impressions=vals["impressions"],
                clicks=vals["clicks"],
                spend=vals["spend"],
                sales=vals["sales"],
                orders=vals["orders"],
                organic_sales=0.0,
            )
            for (et, eid, dt), vals in agg.items()
        ]
        if rows:
            self.db.add_all(rows)
            await self.db.commit()
        return len(rows)

    async def upsert_search_term_report(
        self,
        account: AdsAccount,
        campaigns: list[Campaign],
        records: list[dict[str, Any]],
    ) -> int:
        """Upsert genuine Amazon SP search term report rows into search_terms."""
        if not records or not campaigns:
            return 0

        amzn_to_camp_id = {c.amazon_campaign_id: c.id for c in campaigns if c.amazon_campaign_id}
        camp_ids = list(amzn_to_camp_id.values())
        ags = (await self.db.execute(select(AdGroup).where(AdGroup.campaign_id.in_(camp_ids)))).scalars().all()
        ag_by_ext = {str(a.external_id): a for a in ags if a.external_id}
        first_ag_by_camp: dict[int, int] = {}
        for a in ags:
            first_ag_by_camp.setdefault(a.campaign_id, a.id)

        ag_ids = [a.id for a in ags]
        kws = (await self.db.execute(select(Keyword).where(Keyword.ad_group_id.in_(ag_ids)))).scalars().all() if ag_ids else []
        tgs = (await self.db.execute(select(Target).where(Target.campaign_id.in_(camp_ids)))).scalars().all()
        kw_by_ext = {str(k.external_id): k.id for k in kws if k.external_id}
        tg_by_ext = {str(t.external_id): t.id for t in tgs if getattr(t, "external_id", None)}

        dates = set()
        for r in records:
            d_str = r.get("date")
            if d_str:
                try:
                    dates.add(datetime.strptime(d_str, "%Y-%m-%d").date())
                except ValueError:
                    pass
        if not dates:
            return 0

        await self.db.execute(
            delete(SearchTerm).where(
                SearchTerm.campaign_id.in_(camp_ids),
                SearchTerm.date.in_(list(dates)),
            )
        )

        st_rows = []
        for rec in records:
            term = str(rec.get("searchTerm") or "").strip()
            if not term:
                continue
            camp_id = amzn_to_camp_id.get(str(rec.get("campaignId") or ""))
            if not camp_id:
                continue
            try:
                rec_date = datetime.strptime(str(rec.get("date")), "%Y-%m-%d").date()
            except (ValueError, TypeError):
                continue

            ag_obj = ag_by_ext.get(str(rec.get("adGroupId") or ""))
            ag_id = ag_obj.id if ag_obj else first_ag_by_camp.get(camp_id)
            if not ag_id:
                continue

            ext_kw_id = str(rec.get("keywordId") or "")
            kw_id = kw_by_ext.get(ext_kw_id)
            tg_id = tg_by_ext.get(ext_kw_id) if not kw_id else None

            st_rows.append(
                SearchTerm(
                    date=rec_date,
                    search_term=term,
                    campaign_id=camp_id,
                    ad_group_id=ag_id,
                    keyword_id=kw_id,
                    target_id=tg_id,
                    impressions=int(rec.get("impressions", 0) or 0),
                    clicks=int(rec.get("clicks", 0) or 0),
                    spend=round(float(rec.get("cost", 0.0) or 0.0), 2),
                    sales=round(float(rec.get("sales7d") or rec.get("sales14d") or rec.get("sales") or 0.0), 2),
                    orders=int(rec.get("purchases7d") or rec.get("purchases14d") or rec.get("purchases") or 0),
                )
            )

        if st_rows:
            self.db.add_all(st_rows)
            await self.db.commit()
        return len(st_rows)

    def _build_report_specs(
        self,
        account: AdsAccount,
        start_date: date,
        end_date: date,
        has_sb: bool = False,
        has_sd: bool = False,
    ) -> list[dict[str, Any]]:
        today = today_for(account.marketplace)
        earliest_allowed = today - timedelta(days=MAX_REPORT_LOOKBACK_DAYS)
        effective_start = max(start_date, earliest_allowed)
        effective_end = min(end_date, today)
        if effective_start > effective_end:
            return []

        chunks = split_date_range(effective_start, effective_end, max_chunk_days=MAX_REPORT_WINDOW_DAYS)
        specs: list[dict[str, Any]] = []
        for cs, ce in chunks:
            s_str, e_str = cs.strftime("%Y-%m-%d"), ce.strftime("%Y-%m-%d")
            specs.extend([
                {
                    "kind": "sp_campaign",
                    "payload": {
                        "name": f"SP Campaigns {s_str} to {e_str}",
                        "startDate": s_str,
                        "endDate": e_str,
                        "configuration": {
                            "adProduct": "SPONSORED_PRODUCTS",
                            "reportTypeId": "spCampaigns",
                            "timeUnit": "DAILY",
                            "format": "GZIP_JSON",
                            "groupBy": ["campaign"],
                            "columns": ["date", "campaignId", "impressions", "clicks", "cost", "purchases7d", "sales7d"],
                        },
                    },
                },
                {
                    "kind": "sp_placement",
                    "payload": {
                        "name": f"SP Placements {s_str} to {e_str}",
                        "startDate": s_str,
                        "endDate": e_str,
                        "configuration": {
                            "adProduct": "SPONSORED_PRODUCTS",
                            "reportTypeId": "spCampaigns",
                            "timeUnit": "DAILY",
                            "format": "GZIP_JSON",
                            "groupBy": ["campaignPlacement"],
                            "columns": ["date", "campaignId", "placementClassification", "impressions", "clicks", "cost", "purchases7d", "sales7d"],
                        },
                    },
                },
                {
                    "kind": "sp_targeting",
                    "payload": {
                        "name": f"SP Targeting {s_str} to {e_str}",
                        "startDate": s_str,
                        "endDate": e_str,
                        "configuration": {
                            "adProduct": "SPONSORED_PRODUCTS",
                            "reportTypeId": "spTargeting",
                            "timeUnit": "DAILY",
                            "format": "GZIP_JSON",
                            "groupBy": ["targeting"],
                            "columns": ["date", "campaignId", "adGroupId", "keywordId", "impressions", "clicks", "cost", "purchases7d", "sales7d"],
                        },
                    },
                },
                {
                    "kind": "sp_search_term",
                    "payload": {
                        "name": f"SP Search Terms {s_str} to {e_str}",
                        "startDate": s_str,
                        "endDate": e_str,
                        "configuration": {
                            "adProduct": "SPONSORED_PRODUCTS",
                            "reportTypeId": "spSearchTerm",
                            "timeUnit": "DAILY",
                            "format": "GZIP_JSON",
                            "groupBy": ["searchTerm"],
                            "columns": ["date", "campaignId", "adGroupId", "keywordId", "searchTerm", "impressions", "clicks", "cost", "purchases7d", "sales7d"],
                        },
                    },
                },
            ])
            if has_sb:
                specs.append({
                    "kind": "sb_campaign",
                    "payload": {
                        "name": f"SB Campaigns {s_str} to {e_str}",
                        "startDate": s_str,
                        "endDate": e_str,
                        "configuration": {
                            "adProduct": "SPONSORED_BRANDS",
                            "reportTypeId": "sbCampaigns",
                            "timeUnit": "DAILY",
                            "format": "GZIP_JSON",
                            "groupBy": ["campaign"],
                            "columns": ["date", "campaignId", "impressions", "clicks", "cost", "purchases", "sales"],
                        },
                    },
                })
            if has_sd:
                specs.append({
                    "kind": "sd_campaign",
                    "payload": {
                        "name": f"SD Campaigns {s_str} to {e_str}",
                        "startDate": s_str,
                        "endDate": e_str,
                        "configuration": {
                            "adProduct": "SPONSORED_DISPLAY",
                            "reportTypeId": "sdCampaigns",
                            "timeUnit": "DAILY",
                            "format": "GZIP_JSON",
                            "groupBy": ["campaign"],
                            "columns": ["date", "campaignId", "impressions", "clicks", "cost", "purchases", "sales"],
                        },
                    },
                })
        return specs

    async def enqueue_reports(
        self,
        account: AdsAccount,
        start_date: date,
        end_date: date,
        existing_pending: Optional[list[dict[str, Any]]] = None,
        has_sb: bool = False,
        has_sd: bool = False,
    ) -> list[dict[str, Any]]:
        """Create or reuse Amazon Ads Reporting v3 async reports without blocking."""
        reused_map: dict[tuple[str, str, str], dict[str, Any]] = {}
        for item in (existing_pending or []):
            key = (str(item.get("kind")), str(item.get("start_date")), str(item.get("end_date")))
            if item.get("report_id") and item.get("status") in ("PENDING", "PROCESSING"):
                reused_map[key] = dict(item)

        specs = self._build_report_specs(account, start_date, end_date, has_sb=has_sb, has_sd=has_sd)
        tracked: list[dict[str, Any]] = []

        for spec in specs:
            p = spec["payload"]
            key = (spec["kind"], p["startDate"], p["endDate"])
            if key in reused_map:
                tracked.append(reused_map[key])
                continue

            resp = await self.request_api(
                account=account,
                method="POST",
                path="/reporting/reports",
                json_data=p,
                content_type="application/vnd.createasyncreportrequest.v3+json",
                accept="application/vnd.createasyncreportrequest.v3+json",
            )
            rid: Optional[str] = None
            if resp.status_code == 425:
                rid = _extract_duplicate_report_id(resp)
            elif resp.status_code in (200, 202):
                rid = resp.json().get("reportId")
            else:
                logger.warning("Skipping %s report request (%s): %s", spec["kind"], resp.status_code, resp.text[:250])
                continue

            if rid:
                tracked.append({
                    "kind": spec["kind"],
                    "report_id": rid,
                    "start_date": p["startDate"],
                    "end_date": p["endDate"],
                    "status": "PENDING",
                    "created_at": datetime.now(timezone.utc).isoformat(),
                })

        return tracked

    async def poll_and_ingest_pending_reports(
        self,
        account: AdsAccount,
        sync_run: SyncRun,
    ) -> dict[str, Any]:
        """Non-blocking single-pass check & ingestion for persisted SyncRun reportIds."""
        items = list(sync_run.pending_reports or [])
        if not items:
            return {"status": "completed", "pending_count": 0, "ingested_rows": 0}

        campaigns = (
            await self.db.execute(select(Campaign).where(Campaign.ads_account_id == account.id))
        ).scalars().all()

        ingested_total = 0
        pending_remaining = 0

        for item in items:
            if item.get("status") not in ("PENDING", "PROCESSING"):
                continue
            rid = item.get("report_id")
            if not rid:
                item["status"] = "FAILED"
                continue

            poll_resp = await self.request_api(
                account=account,
                method="GET",
                path=f"/reporting/reports/{rid}",
                accept="application/json",
            )
            if poll_resp.status_code == 404:
                item["status"] = "FAILED"
                item["error"] = "Report not found (404)"
                continue
            if poll_resp.status_code not in (200, 202):
                pending_remaining += 1
                continue

            poll_data = poll_resp.json()
            r_status = str(poll_data.get("status") or "").upper()
            if r_status == "COMPLETED" and poll_data.get("url"):
                async with httpx.AsyncClient(timeout=60.0) as dl_client:
                    dl_resp = await dl_client.get(poll_data["url"])
                    dl_resp.raise_for_status()
                    records = json.loads(gzip.decompress(dl_resp.content).decode("utf-8"))
                if not isinstance(records, list):
                    records = []

                kind = item.get("kind")
                cnt = 0
                if kind in ("sp_campaign", "sb_campaign", "sd_campaign"):
                    cnt = await self.upsert_report_metrics(account, campaigns, records)
                elif kind == "sp_placement":
                    cnt = await self.upsert_placement_report_metrics(account, campaigns, records)
                elif kind == "sp_targeting":
                    cnt = await self.upsert_targeting_report_metrics(account, campaigns, records)
                elif kind == "sp_search_term":
                    cnt = await self.upsert_search_term_report(account, campaigns, records)

                ingested_total += cnt
                item["status"] = "COMPLETED"
                item["ingested_rows"] = cnt
                item["completed_at"] = datetime.now(timezone.utc).isoformat()
            elif r_status in ("FAILED", "CANCELLED"):
                item["status"] = r_status
                item["error"] = poll_data.get("failureReason") or "Report failed"
            else:
                item["status"] = r_status or "PENDING"
                pending_remaining += 1

        sync_run.pending_reports = items
        flag_modified(sync_run, "pending_reports")
        sync_run.metrics_rows_count = int(sync_run.metrics_rows_count or 0) + ingested_total

        now_done = datetime.now(timezone.utc)
        if pending_remaining == 0:
            account.sync_status = "idle"
            account.connection_status = "connected"
            account.last_synced_at = now_done
            sync_run.status = "completed"
            sync_run.completed_at = now_done
            sync_run.error_message = None
        else:
            account.sync_status = "idle"
            account.connection_status = "connected"
            sync_run.status = "awaiting_reports"
            sync_run.error_message = (
                f"{pending_remaining} Amazon Ads report(s) queued by Amazon; "
                "background poller will ingest metrics automatically once ready."
            )

        await self.db.commit()
        return {
            "status": sync_run.status,
            "pending_count": pending_remaining,
            "ingested_rows": ingested_total,
            "pending_reports": items,
        }

    async def sync_account_data(
        self,
        ads_account_id: int,
        days_back: int = 30,
        force: bool = False,
        wait_for_reports: bool = True,
    ) -> dict[str, Any]:
        """
        Orchestrates full account synchronization:
        1. Checks concurrency lock (409 if sync running) & cooldown (429 if < 5m).
        2. Sets sync_status='syncing' and creates a SyncRun audit entry.
        3. Fetches & upserts Sponsored Products campaigns via POST /sp/campaigns/list.
        4. Fetches & upserts SP ad groups via POST /sp/adGroups/list.
        5. Requests, polls, and downloads async reports via POST /reporting/reports.
        6. Upserts daily performance metrics into MetricDaily & PlacementMetricDaily.
        7. Updates AdsAccount last_synced_at, marks sync_status='idle' and SyncRun='completed'.
        """
        account_res = await self.db.execute(select(AdsAccount).where(AdsAccount.id == ads_account_id))
        account = account_res.scalars().first()
        if not account:
            raise HTTPException(status_code=404, detail="Ads account not found")

        now = datetime.now(timezone.utc)

        # 1. Concurrency Check: Only ONE sync per account at a time
        if account.sync_status == "syncing":
            recent_run_res = await self.db.execute(
                select(SyncRun)
                .where(SyncRun.ads_account_id == ads_account_id, SyncRun.status == "running")
                .order_by(SyncRun.started_at.desc())
            )
            active_run = recent_run_res.scalars().first()
            active_started = ensure_utc(active_run.started_at) if active_run else None
            if (
                not force
                and active_run
                and active_started
                and (now - active_started).total_seconds() < SYNC_STALE_LOCK_SECONDS
            ):
                raise HTTPException(
                    status_code=409,
                    detail="A synchronization is already running for this account. Please wait for it to complete.",
                )
            else:
                # Stale or orphaned lock: mark as failed and proceed
                if active_run:
                    active_run.status = "failed"
                    active_run.completed_at = now
                    active_run.error_message = "Timed out or interrupted"
                    await self.db.commit()

        # Cooldown check: 5 minutes between manual syncs unless force=True
        last_synced = ensure_utc(account.last_synced_at)
        if not force and last_synced:
            elapsed = (now - last_synced).total_seconds()
            if elapsed < SYNC_COOLDOWN_SECONDS:
                remaining = int(SYNC_COOLDOWN_SECONDS - elapsed)
                raise HTTPException(
                    status_code=429,
                    detail=f"Sync cooldown active. Please wait {remaining} seconds before syncing again.",
                )

        # Mark account syncing
        account.sync_status = "syncing"
        today = today_for(account.marketplace)
        start_date = today - timedelta(days=days_back)
        end_date = today

        sync_run = SyncRun(
            ads_account_id=account.id,
            status="running",
            sync_type="full",
            started_at=now,
            date_range_start=start_date,
            date_range_end=end_date,
        )
        self.db.add(sync_run)
        await self.db.commit()
        await self.db.refresh(sync_run)
        sync_run_id = sync_run.id

        try:
            # 2. Fetch & upsert campaigns (SP + optional SB/SD)
            campaigns = await self.fetch_sp_campaigns(account)
            extra_campaigns = await self.fetch_sb_and_sd_campaigns(account)
            has_sb = any(c.campaign_type == "SPONSORED_BRANDS" for c in extra_campaigns)
            has_sd = any(c.campaign_type == "SPONSORED_DISPLAY" for c in extra_campaigns)
            all_campaigns = list(campaigns) + list(extra_campaigns)

            # 3. Fetch & upsert ad groups, keywords, targets, negative keywords, product ads
            ad_groups_by_ext = await self.fetch_sp_ad_groups(account, campaigns)
            await self.fetch_sp_keywords(account, campaigns, ad_groups_by_ext)
            await self.fetch_sp_targets(account, campaigns, ad_groups_by_ext)
            await self.fetch_sp_negative_keywords(account, campaigns, ad_groups_by_ext)
            await self.fetch_sp_product_ads(account, campaigns)

            if not wait_for_reports:
                prior_awaiting = (
                    await self.db.execute(
                        select(SyncRun)
                        .where(
                            SyncRun.ads_account_id == account.id,
                            SyncRun.status == "awaiting_reports",
                            SyncRun.pending_reports.isnot(None),
                        )
                        .order_by(SyncRun.started_at.desc())
                        .limit(1)
                    )
                ).scalars().first()
                prior_pending = list(prior_awaiting.pending_reports or []) if prior_awaiting else []
                tracked = await self.enqueue_reports(
                    account,
                    start_date,
                    end_date,
                    existing_pending=prior_pending,
                    has_sb=has_sb,
                    has_sd=has_sd,
                )
                sync_run.campaigns_count = len(all_campaigns)
                sync_run.pending_reports = tracked
                flag_modified(sync_run, "pending_reports")
                await self.db.commit()

                if prior_awaiting and prior_awaiting.id != sync_run.id:
                    prior_awaiting.status = "completed"
                    prior_awaiting.completed_at = datetime.now(timezone.utc)
                    await self.db.commit()

                poll_res = await self.poll_and_ingest_pending_reports(account, sync_run)
                return {
                    "status": "ok" if poll_res["pending_count"] == 0 else "awaiting_reports",
                    "campaigns_synced": len(all_campaigns),
                    "metrics_rows_synced": sync_run.metrics_rows_count or 0,
                    "pending_reports_count": poll_res["pending_count"],
                    "message": sync_run.error_message or "Sync completed.",
                }

            # 4. Synchronous reporting mode (used by unit tests & direct sync calls)
            try:
                report_records = await self.request_and_download_report(account, start_date, end_date)
            except HTTPException as report_exc:
                if report_exc.status_code == 504:
                    now_partial = datetime.now(timezone.utc)
                    account.sync_status = "idle"
                    account.connection_status = "connected"
                    sync_run.status = "completed"
                    sync_run.completed_at = now_partial
                    sync_run.campaigns_count = len(all_campaigns)
                    sync_run.metrics_rows_count = 0
                    sync_run.error_message = (
                        "Amazon performance report is still pending on Amazon servers; "
                        "campaigns and targeting synced cleanly. Retry Sync shortly for metrics/ACOS."
                    )
                    await self.db.commit()
                    return {
                        "status": "partial",
                        "campaigns_synced": len(all_campaigns),
                        "metrics_rows_synced": 0,
                        "message": sync_run.error_message,
                    }
                raise

            # 5. Upsert metrics
            upserted_count = await self.upsert_report_metrics(account, all_campaigns, report_records)

            # Mark completed
            now_done = datetime.now(timezone.utc)
            account.sync_status = "idle"
            account.last_synced_at = now_done
            account.connection_status = "connected"

            sync_run.status = "completed"
            sync_run.completed_at = now_done
            sync_run.campaigns_count = len(all_campaigns)
            sync_run.metrics_rows_count = upserted_count

            await self.db.commit()

            return {
                "status": "ok",
                "campaigns_synced": len(all_campaigns),
                "metrics_rows_synced": upserted_count,
                "synced_at": now_done.isoformat(),
            }

        except BaseException as exc:
            now_err = datetime.now(timezone.utc)
            err_msg = str(exc) or type(exc).__name__

            async def _mark_failed():
                await self.db.rollback()
                await self.db.execute(
                    update(AdsAccount)
                    .where(AdsAccount.id == ads_account_id)
                    .values(sync_status="failed")
                )
                await self.db.execute(
                    update(SyncRun)
                    .where(SyncRun.id == sync_run_id)
                    .values(status="failed", completed_at=now_err, error_message=err_msg)
                )
                await self.db.commit()

            try:
                await asyncio.shield(_mark_failed())
            except BaseException as commit_exc:
                logger.error("Failed to record sync error status for account %s: %s", ads_account_id, commit_exc)
            logger.error("Sync failed for account %s: %s", ads_account_id, err_msg)
            raise

    async def update_sp_campaign(
        self,
        account: AdsAccount,
        campaign: Campaign,
        updates: dict[str, Any],
        user_id: Optional[int] = None,
    ) -> Campaign:
        """
        Update Sponsored Products campaign fields on Amazon Ads via PUT /sp/campaigns.
        Records a CampaignHistory audit entry and re-fetches updated state.
        Q6 Fields allowed: state, name, daily_budget, start_date, end_date, bidding_strategy.
        """
        if not campaign.amazon_campaign_id:
            campaign.amazon_campaign_id = f"amzn_c_{campaign.ads_account_id}_{campaign.id}"

        payload_campaign: dict[str, Any] = {
            "campaignId": campaign.amazon_campaign_id,
        }

        history_events: list[CampaignHistory] = []

        if "name" in updates and updates["name"] != campaign.name:
            payload_campaign["name"] = updates["name"]
            history_events.append(
                CampaignHistory(
                    campaign_id=campaign.id,
                    event_type="NAME_UPDATE",
                    event_title="Campaign Name Updated",
                    description=f"Name changed from '{campaign.name}' to '{updates['name']}'",
                    previous_value=campaign.name,
                    new_value=updates["name"],
                    user_id=user_id,
                )
            )

        if "state" in updates and updates["state"] != campaign.state:
            payload_campaign["state"] = updates["state"]
            history_events.append(
                CampaignHistory(
                    campaign_id=campaign.id,
                    event_type="STATE_CHANGE",
                    event_title="Campaign State Changed",
                    description=f"State changed from {campaign.state} to {updates['state']}",
                    previous_value=campaign.state,
                    new_value=updates["state"],
                    user_id=user_id,
                )
            )

        if "daily_budget" in updates and float(updates["daily_budget"]) != float(campaign.daily_budget):
            payload_campaign["budget"] = {
                "budget": float(updates["daily_budget"]),
                "budgetType": "DAILY",
            }
            history_events.append(
                CampaignHistory(
                    campaign_id=campaign.id,
                    event_type="BUDGET_UPDATE",
                    event_title="Daily Budget Updated",
                    description=f"Budget changed from ₹{campaign.daily_budget:,.2f} to ₹{float(updates['daily_budget']):,.2f}",
                    previous_value=str(campaign.daily_budget),
                    new_value=str(updates["daily_budget"]),
                    user_id=user_id,
                )
            )

        if "bidding_strategy" in updates and updates["bidding_strategy"] != campaign.bidding_strategy:
            payload_campaign["dynamicBidding"] = {
                "strategy": updates["bidding_strategy"],
            }
            history_events.append(
                CampaignHistory(
                    campaign_id=campaign.id,
                    event_type="STRATEGY_UPDATE",
                    event_title="Bidding Strategy Updated",
                    description=f"Strategy changed from {campaign.bidding_strategy} to {updates['bidding_strategy']}",
                    previous_value=campaign.bidding_strategy,
                    new_value=updates["bidding_strategy"],
                    user_id=user_id,
                )
            )

        if "start_date" in updates or "end_date" in updates:
            new_s = updates.get("start_date", campaign.start_date)
            new_e = updates.get("end_date", campaign.end_date)
            new_s_obj = new_s if isinstance(new_s, date) or new_s is None else datetime.strptime(str(new_s), "%Y-%m-%d").date()
            new_e_obj = new_e if isinstance(new_e, date) or new_e is None else datetime.strptime(str(new_e), "%Y-%m-%d").date()
            
            if new_s_obj != campaign.start_date or new_e_obj != campaign.end_date:
                history_events.append(
                    CampaignHistory(
                        campaign_id=campaign.id,
                        event_type="SCHEDULE_UPDATE",
                        event_title="Campaign Schedule Updated",
                        description=f"Schedule changed from {campaign.start_date} - {campaign.end_date or 'No end date'} to {new_s_obj} - {new_e_obj or 'No end date'}",
                        previous_value=f"{campaign.start_date} - {campaign.end_date}",
                        new_value=f"{new_s_obj} - {new_e_obj}",
                        user_id=user_id,
                    )
                )

        if "start_date" in updates:
            d_val = updates["start_date"]
            start_str = d_val.strftime("%Y-%m-%d") if isinstance(d_val, date) else str(d_val)
            payload_campaign["startDate"] = start_str

        if "end_date" in updates:
            d_val = updates["end_date"]
            if d_val is None:
                payload_campaign["endDate"] = None
            else:
                end_str = d_val.strftime("%Y-%m-%d") if isinstance(d_val, date) else str(d_val)
                payload_campaign["endDate"] = end_str

        is_dummy = bool(account.profile_id and account.profile_id.startswith("dummy_"))
        if not is_dummy and account.refresh_token_encrypted:
            try:
                resp = await self.request_api(
                    account=account,
                    method="PUT",
                    path="/sp/campaigns",
                    json_data={"campaigns": [payload_campaign]},
                    content_type="application/vnd.spCampaign.v3+json",
                    accept="application/vnd.spCampaign.v3+json",
                )
                if resp.status_code not in (200, 207):
                    logger.error("Failed to update campaign on Amazon Ads: %s", resp.text)
                    resp.raise_for_status()
            except httpx.HTTPStatusError as e:
                err_text = e.response.text if e.response else str(e)
                raise HTTPException(status_code=400, detail=f"Amazon Ads API error: {err_text}")
            except HTTPException:
                raise
            except Exception as e:
                logger.error("Error communicating with Amazon Ads API: %s", e)
                raise HTTPException(status_code=502, detail=f"Failed to communicate with Amazon Ads: {str(e)}")

        # Update local DB model
        if "name" in updates:
            campaign.name = updates["name"]
        if "state" in updates:
            campaign.state = updates["state"]
            if updates["state"] == "PAUSED":
                campaign.delivery_status = "PAUSED"
            elif updates["state"] == "ARCHIVED":
                campaign.delivery_status = "ARCHIVED"
            elif updates["state"] == "ENABLED" and campaign.delivery_status in ("PAUSED", "ARCHIVED"):
                campaign.delivery_status = "DELIVERING"
        if "daily_budget" in updates:
            campaign.daily_budget = float(updates["daily_budget"])
        if "bidding_strategy" in updates:
            campaign.bidding_strategy = updates["bidding_strategy"]
        if "start_date" in updates:
            campaign.start_date = updates["start_date"] if isinstance(updates["start_date"], date) else datetime.strptime(str(updates["start_date"]), "%Y-%m-%d").date()
        if "end_date" in updates:
            campaign.end_date = updates["end_date"] if isinstance(updates["end_date"], date) or updates["end_date"] is None else datetime.strptime(str(updates["end_date"]), "%Y-%m-%d").date()

        if history_events:
            self.db.add_all(history_events)

        await self.db.commit()
        await self.db.refresh(campaign)

        return campaign

    # -------------------------------------------------------------
    # SP Recommendations Write & Live Check Methods (Phase R4)
    # -------------------------------------------------------------

    def _parse_batch_mutation_response(
        self,
        entity_key: str,
        id_field: str,
        items: list[dict[str, Any]],
        resp: httpx.Response,
    ) -> list[dict[str, Any]]:
        """
        Parses Amazon SP v3 207 Multi-Status or 200 response for batch mutations:
        Expected structure: {entity_key: {"success": [...], "error": [...]}}
        Returns aligned list: [{"success": bool, "error": Optional[str], ...}, ...]
        """
        if resp.status_code not in (200, 207):
            err_text = resp.text
            return [
                {
                    **it,
                    "success": False,
                    "error": f"Amazon API HTTP {resp.status_code}: {err_text}",
                }
                for it in items
            ]

        try:
            body = resp.json()
        except Exception:
            return [
                {
                    **it,
                    "success": False,
                    "error": f"Invalid JSON response from Amazon (HTTP {resp.status_code})",
                }
                for it in items
            ]

        root = body.get(entity_key, {})
        if not isinstance(root, dict):
            if isinstance(body, list):
                return [{**it, "success": True, "error": None} for it in items]
            root = body

        success_entries = root.get("success", [])
        error_entries = root.get("error", [])

        success_by_idx = {entry.get("index"): entry for entry in success_entries if "index" in entry}
        error_by_idx = {entry.get("index"): entry for entry in error_entries if "index" in entry}

        success_by_id = {str(entry.get(id_field)): entry for entry in success_entries if id_field in entry}
        error_by_id = {str(entry.get(id_field)): entry for entry in error_entries if id_field in entry}

        results = []
        for idx, it in enumerate(items):
            target_id = str(it.get(id_field) or it.get("keyword_id") or it.get("target_id") or it.get("campaign_id") or it.get("entity_id") or "")

            if idx in success_by_idx:
                results.append({**it, "success": True, "error": None, "response": success_by_idx[idx]})
            elif idx in error_by_idx:
                err = error_by_idx[idx]
                err_msg = err.get("details") or err.get("code") or err.get("message") or str(err)
                results.append({**it, "success": False, "error": err_msg, "response": err})
            elif target_id and target_id in success_by_id:
                results.append({**it, "success": True, "error": None, "response": success_by_id[target_id]})
            elif target_id and target_id in error_by_id:
                err = error_by_id[target_id]
                err_msg = err.get("details") or err.get("code") or err.get("message") or str(err)
                results.append({**it, "success": False, "error": err_msg, "response": err})
            else:
                if resp.status_code == 200 and not error_entries:
                    results.append({**it, "success": True, "error": None})
                else:
                    results.append({**it, "success": False, "error": "Unknown status in Amazon Multi-Status response"})

        return results

    async def update_keyword_bids(
        self,
        account: AdsAccount,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Update Sponsored Products keyword bids via PUT /sp/keywords.
        items: [{"keyword_id": str, "bid": float}, ...]
        Returns: [{"keyword_id": str, "bid": float, "success": bool, "error": Optional[str]}, ...]
        """
        if not items:
            return []

        all_results = []
        for i in range(0, len(items), 1000):
            batch = items[i:i + 1000]
            payload = {
                "keywords": [
                    {
                        "keywordId": str(it["keyword_id"]),
                        "bid": round_money(it["bid"]),
                    }
                    for it in batch
                ]
            }

            resp = await self.request_api(
                account=account,
                method="PUT",
                path="/sp/keywords",
                json_data=payload,
                content_type="application/vnd.spKeyword.v3+json",
                accept="application/vnd.spKeyword.v3+json",
            )
            parsed = self._parse_batch_mutation_response("keywords", "keywordId", batch, resp)
            all_results.extend(parsed)

        return all_results

    async def update_target_bids(
        self,
        account: AdsAccount,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Update Sponsored Products targeting clause bids via PUT /sp/targets.
        items: [{"target_id": str, "bid": float}, ...]
        """
        if not items:
            return []

        all_results = []
        for i in range(0, len(items), 1000):
            batch = items[i:i + 1000]
            payload = {
                "targetingClauses": [
                    {
                        "targetId": str(it["target_id"]),
                        "bid": round_money(it["bid"]),
                    }
                    for it in batch
                ]
            }

            resp = await self.request_api(
                account=account,
                method="PUT",
                path="/sp/targets",
                json_data=payload,
                content_type="application/vnd.spTargetingClause.v3+json",
                accept="application/vnd.spTargetingClause.v3+json",
            )
            parsed = self._parse_batch_mutation_response("targetingClauses", "targetId", batch, resp)
            all_results.extend(parsed)

        return all_results

    async def update_campaign_budgets(
        self,
        account: AdsAccount,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Update Sponsored Products campaign daily budgets via PUT /sp/campaigns.
        items: [{"campaign_id": str, "daily_budget": float}, ...]
        """
        if not items:
            return []

        all_results = []
        for i in range(0, len(items), 1000):
            batch = items[i:i + 1000]
            payload = {
                "campaigns": [
                    {
                        "campaignId": str(it["campaign_id"]),
                        "budget": {
                            "budget": round_money(it["daily_budget"]),
                            "budgetType": "DAILY",
                        },
                    }
                    for it in batch
                ]
            }

            resp = await self.request_api(
                account=account,
                method="PUT",
                path="/sp/campaigns",
                json_data=payload,
                content_type="application/vnd.spCampaign.v3+json",
                accept="application/vnd.spCampaign.v3+json",
            )
            parsed = self._parse_batch_mutation_response("campaigns", "campaignId", batch, resp)
            all_results.extend(parsed)

        return all_results

    async def set_states(
        self,
        account: AdsAccount,
        entity_type: str,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Update entity states (PAUSED/ENABLED) via official SP v3 endpoints.
        entity_type: "keyword" | "target" | "campaign"
        items: [{"entity_id": str, "state": str}, ...]
        """
        if not items:
            return []

        all_results = []
        for i in range(0, len(items), 1000):
            batch = items[i:i + 1000]
            if entity_type == "keyword":
                payload = {
                    "keywords": [
                        {
                            "keywordId": str(it["entity_id"]),
                            "state": it["state"],
                        }
                        for it in batch
                    ]
                }
                resp = await self.request_api(
                    account=account,
                    method="PUT",
                    path="/sp/keywords",
                    json_data=payload,
                    content_type="application/vnd.spKeyword.v3+json",
                    accept="application/vnd.spKeyword.v3+json",
                )
                parsed = self._parse_batch_mutation_response("keywords", "keywordId", batch, resp)
            elif entity_type == "target":
                payload = {
                    "targetingClauses": [
                        {
                            "targetId": str(it["entity_id"]),
                            "state": it["state"],
                        }
                        for it in batch
                    ]
                }
                resp = await self.request_api(
                    account=account,
                    method="PUT",
                    path="/sp/targets",
                    json_data=payload,
                    content_type="application/vnd.spTargetingClause.v3+json",
                    accept="application/vnd.spTargetingClause.v3+json",
                )
                parsed = self._parse_batch_mutation_response("targetingClauses", "targetId", batch, resp)
            elif entity_type == "campaign":
                payload = {
                    "campaigns": [
                        {
                            "campaignId": str(it["entity_id"]),
                            "state": it["state"],
                        }
                        for it in batch
                    ]
                }
                resp = await self.request_api(
                    account=account,
                    method="PUT",
                    path="/sp/campaigns",
                    json_data=payload,
                    content_type="application/vnd.spCampaign.v3+json",
                    accept="application/vnd.spCampaign.v3+json",
                )
                parsed = self._parse_batch_mutation_response("campaigns", "campaignId", batch, resp)
            else:
                raise ValueError(f"Unsupported entity type for set_states: {entity_type}")

            all_results.extend(parsed)

        return all_results

    async def create_negative_keywords(
        self,
        account: AdsAccount,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Create ad-group or campaign level negative keywords on Amazon Ads.
        items: [{"campaign_id": str, "ad_group_id": Optional[str], "keyword_text": str, "match_type": str}, ...]
        """
        if not items:
            return []

        ad_group_items = [it for it in items if it.get("ad_group_id")]
        campaign_items = [it for it in items if not it.get("ad_group_id")]

        results = []

        if ad_group_items:
            for i in range(0, len(ad_group_items), 1000):
                batch = ad_group_items[i:i + 1000]
                payload = {
                    "negativeKeywords": [
                        {
                            "campaignId": str(it["campaign_id"]),
                            "adGroupId": str(it["ad_group_id"]),
                            "keywordText": it["keyword_text"],
                            "matchType": it["match_type"],
                            "state": "ENABLED",
                        }
                        for it in batch
                    ]
                }
                resp = await self.request_api(
                    account=account,
                    method="POST",
                    path="/sp/negativeKeywords",
                    json_data=payload,
                    content_type="application/vnd.spNegativeKeyword.v3+json",
                    accept="application/vnd.spNegativeKeyword.v3+json",
                )
                parsed = self._parse_batch_mutation_response("negativeKeywords", "negativeKeywordId", batch, resp)
                results.extend(parsed)

        if campaign_items:
            for i in range(0, len(campaign_items), 1000):
                batch = campaign_items[i:i + 1000]
                payload = {
                    "campaignNegativeKeywords": [
                        {
                            "campaignId": str(it["campaign_id"]),
                            "keywordText": it["keyword_text"],
                            "matchType": it["match_type"],
                            "state": "ENABLED",
                        }
                        for it in batch
                    ]
                }
                resp = await self.request_api(
                    account=account,
                    method="POST",
                    path="/sp/campaignNegativeKeywords",
                    json_data=payload,
                    content_type="application/vnd.spCampaignNegativeKeyword.v3+json",
                    accept="application/vnd.spCampaignNegativeKeyword.v3+json",
                )
                parsed = self._parse_batch_mutation_response("campaignNegativeKeywords", "campaignNegativeKeywordId", batch, resp)
                results.extend(parsed)

        return results

    async def create_keywords(
        self,
        account: AdsAccount,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Create Sponsored Products biddable keywords via POST /sp/keywords.
        Doc: https://advertising.amazon.com/API/docs/en-us/sponsored-products/3-0/openapi/prod#/Keywords/createKeywords
        Quote: "Creates one or more keywords."
        items: [{"ad_group_id": str, "keyword_text": str, "match_type": str, "bid": float}, ...]
        Returns aligned list: [{"keyword_id": Optional[str], "success": bool, "error": Optional[str]}, ...]
        """
        if not items:
            return []

        all_results = []
        for i in range(0, len(items), 1000):
            batch = items[i:i + 1000]
            payload = {
                "keywords": [
                    {
                        "adGroupId": str(it["ad_group_id"]),
                        "keywordText": it["keyword_text"],
                        "matchType": it["match_type"],
                        "bid": round_money(it["bid"]),
                        "state": "ENABLED",
                    }
                    for it in batch
                ]
            }

            resp = await self.request_api(
                account=account,
                method="POST",
                path="/sp/keywords",
                json_data=payload,
                content_type="application/vnd.spKeyword.v3+json",
                accept="application/vnd.spKeyword.v3+json",
            )
            parsed = self._parse_batch_mutation_response("keywords", "keywordId", batch, resp)
            all_results.extend(parsed)

        return all_results

    async def update_sp_keywords(
        self,
        account: AdsAccount,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Update Sponsored Products keywords (bids and/or state) via PUT /sp/keywords.
        Doc: https://advertising.amazon.com/API/docs/en-us/sponsored-products/3-0/openapi/prod#/Keywords/updateKeywords
        Quote: "Updates one or more keywords."
        items: [{"keyword_id": str, "bid": Optional[float], "state": Optional[str]}, ...]
        """
        if not items:
            return []

        all_results = []
        for i in range(0, len(items), 1000):
            batch = items[i:i + 1000]
            kw_payloads = []
            for it in batch:
                obj: dict[str, Any] = {"keywordId": str(it["keyword_id"])}
                if it.get("bid") is not None:
                    obj["bid"] = round_money(it["bid"])
                if it.get("state") is not None:
                    obj["state"] = it["state"]
                kw_payloads.append(obj)

            resp = await self.request_api(
                account=account,
                method="PUT",
                path="/sp/keywords",
                json_data={"keywords": kw_payloads},
                content_type="application/vnd.spKeyword.v3+json",
                accept="application/vnd.spKeyword.v3+json",
            )
            parsed = self._parse_batch_mutation_response("keywords", "keywordId", batch, resp)
            all_results.extend(parsed)

        return all_results

    async def update_sp_targets(
        self,
        account: AdsAccount,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Update Sponsored Products targeting clauses (bids and/or state) via PUT /sp/targets.
        Doc: https://advertising.amazon.com/API/docs/en-us/sponsored-products/3-0/openapi/prod#/Targeting%20Clauses/updateTargetingClauses
        Quote: "Updates one or more targeting clauses."
        items: [{"target_id": str, "bid": Optional[float], "state": Optional[str]}, ...]
        """
        if not items:
            return []

        all_results = []
        for i in range(0, len(items), 1000):
            batch = items[i:i + 1000]
            tg_payloads = []
            for it in batch:
                obj: dict[str, Any] = {"targetId": str(it["target_id"])}
                if it.get("bid") is not None:
                    obj["bid"] = round_money(it["bid"])
                if it.get("state") is not None:
                    obj["state"] = it["state"]
                tg_payloads.append(obj)

            resp = await self.request_api(
                account=account,
                method="PUT",
                path="/sp/targets",
                json_data={"targetingClauses": tg_payloads},
                content_type="application/vnd.spTargetingClause.v3+json",
                accept="application/vnd.spTargetingClause.v3+json",
            )
            parsed = self._parse_batch_mutation_response("targetingClauses", "targetId", batch, resp)
            all_results.extend(parsed)

        return all_results

    async def update_sp_campaigns_bulk(
        self,
        account: AdsAccount,
        items: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        """
        Update Sponsored Products campaigns (state and/or daily budget) via PUT /sp/campaigns.
        Doc: https://advertising.amazon.com/API/docs/en-us/sponsored-products/3-0/openapi/prod#/Campaigns/updateCampaigns
        Quote: "Updates one or more campaigns."
        items: [{"campaign_id": str, "state": Optional[str], "daily_budget": Optional[float]}, ...]
        """
        if not items:
            return []

        all_results = []
        for i in range(0, len(items), 1000):
            batch = items[i:i + 1000]
            camp_payloads = []
            for it in batch:
                obj: dict[str, Any] = {"campaignId": str(it["campaign_id"])}
                if it.get("state") is not None:
                    obj["state"] = it["state"]
                if it.get("daily_budget") is not None:
                    obj["budget"] = {
                        "budget": round_money(it["daily_budget"]),
                        "budgetType": "DAILY",
                    }
                camp_payloads.append(obj)

            resp = await self.request_api(
                account=account,
                method="PUT",
                path="/sp/campaigns",
                json_data={"campaigns": camp_payloads},
                content_type="application/vnd.spCampaign.v3+json",
                accept="application/vnd.spCampaign.v3+json",
            )
            parsed = self._parse_batch_mutation_response("campaigns", "campaignId", batch, resp)
            all_results.extend(parsed)

        return all_results

    async def fetch_live_keywords(
        self,
        account: AdsAccount,
        external_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        """
        Fetch current live keywords from Amazon Ads via POST /sp/keywords/list.
        Returns: {keywordId: {"bid": float, "state": str, ...}}
        """
        clean_ids = [str(x) for x in external_ids if x]
        if not clean_ids:
            return {}

        results: dict[str, dict[str, Any]] = {}
        for i in range(0, len(clean_ids), 1000):
            batch = clean_ids[i:i + 1000]
            payload = {
                "keywordIdFilter": {"include": batch},
                "maxResults": len(batch),
            }
            resp = await self.request_api(
                account=account,
                method="POST",
                path="/sp/keywords/list",
                json_data=payload,
                content_type="application/vnd.spKeyword.v3+json",
                accept="application/vnd.spKeyword.v3+json",
            )
            if resp.status_code == 200:
                data = resp.json()
                for kw in data.get("keywords", []):
                    kid = str(kw.get("keywordId"))
                    results[kid] = {
                        "bid": float(kw["bid"]) if kw.get("bid") is not None else None,
                        "state": kw.get("state"),
                        "raw": kw,
                    }
            else:
                logger.warning("fetch_live_keywords HTTP %s: %s", resp.status_code, resp.text)

        return results

    async def fetch_live_targets(
        self,
        account: AdsAccount,
        external_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        """
        Fetch current live targeting clauses from Amazon Ads via POST /sp/targets/list.
        Returns: {targetId: {"bid": float, "state": str, ...}}
        """
        clean_ids = [str(x) for x in external_ids if x]
        if not clean_ids:
            return {}

        results: dict[str, dict[str, Any]] = {}
        for i in range(0, len(clean_ids), 1000):
            batch = clean_ids[i:i + 1000]
            payload = {
                "targetIdFilter": {"include": batch},
                "maxResults": len(batch),
            }
            resp = await self.request_api(
                account=account,
                method="POST",
                path="/sp/targets/list",
                json_data=payload,
                content_type="application/vnd.spTargetingClause.v3+json",
                accept="application/vnd.spTargetingClause.v3+json",
            )
            if resp.status_code == 200:
                data = resp.json()
                for tc in data.get("targetingClauses", []):
                    tid = str(tc.get("targetId"))
                    results[tid] = {
                        "bid": float(tc["bid"]) if tc.get("bid") is not None else None,
                        "state": tc.get("state"),
                        "raw": tc,
                    }
            else:
                logger.warning("fetch_live_targets HTTP %s: %s", resp.status_code, resp.text)

        return results

    async def fetch_live_campaigns(
        self,
        account: AdsAccount,
        external_ids: list[str],
    ) -> dict[str, dict[str, Any]]:
        """
        Fetch current live campaigns from Amazon Ads via POST /sp/campaigns/list.
        Returns: {campaignId: {"daily_budget": float, "state": str, ...}}
        """
        clean_ids = [str(x) for x in external_ids if x]
        if not clean_ids:
            return {}

        results: dict[str, dict[str, Any]] = {}
        for i in range(0, len(clean_ids), 1000):
            batch = clean_ids[i:i + 1000]
            payload = {
                "campaignIdFilter": {"include": batch},
                "maxResults": len(batch),
            }
            resp = await self.request_api(
                account=account,
                method="POST",
                path="/sp/campaigns/list",
                json_data=payload,
                content_type="application/vnd.spCampaign.v3+json",
                accept="application/vnd.spCampaign.v3+json",
            )
            if resp.status_code == 200:
                data = resp.json()
                for c in data.get("campaigns", []):
                    cid = str(c.get("campaignId"))
                    b_val = c.get("budget", {}).get("budget")
                    results[cid] = {
                        "daily_budget": float(b_val) if b_val is not None else None,
                        "state": c.get("state"),
                        "raw": c,
                    }
            else:
                logger.warning("fetch_live_campaigns HTTP %s: %s", resp.status_code, resp.text)

        return results

    def search_brands(self, q: str = "") -> list[str]:
        # Negative brand search placeholder
        return []
