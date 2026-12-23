import asyncio
import gzip
import json
from datetime import date, datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from fastapi import HTTPException
from sqlalchemy import select

from app.core import crypto
from app.models.ads_account import AdsAccount
from app.models.campaign import Campaign
from app.models.metric_daily import MetricDaily
from app.models.placement_metric_daily import PlacementMetricDaily
from app.models.sync_run import SyncRun
from app.providers.ads.amazon_provider import (
    MAX_REPORT_LOOKBACK_DAYS,
    MAX_REPORT_WINDOW_DAYS,
    AmazonAdsProvider,
    split_date_range,
)


@pytest.fixture(autouse=True)
def setup_encryption_key(monkeypatch):
    test_key = crypto.generate_key()
    monkeypatch.setattr("app.config.settings.TOKEN_ENCRYPTION_KEY", test_key)
    monkeypatch.setattr("app.providers.ads.amazon_provider.settings.TOKEN_ENCRYPTION_KEY", test_key)
    monkeypatch.setattr("app.providers.ads.amazon_provider.settings.AMAZON_LWA_CLIENT_ID", "mock_client_id")
    monkeypatch.setattr("app.providers.ads.amazon_provider.settings.AMAZON_LWA_CLIENT_SECRET", "mock_client_secret")
    return test_key


_real_async_client = httpx.AsyncClient


def make_mock_client_factory(transport):
    def factory(*args, **kwargs):
        kwargs["transport"] = transport
        return _real_async_client(*args, **kwargs)
    return factory


@pytest_asyncio.fixture
async def mock_account(db_session, user_a, setup_encryption_key):
    acc = AdsAccount(
        user_id=user_a.id,
        profile_id="amzn_profile_in_123",
        marketplace="IN",
        is_mock=False,
        connection_status="connected",
        sync_status="idle",
        refresh_token_encrypted=crypto.encrypt("test_refresh_token_123", key=setup_encryption_key),
        region="eu",
        amazon_account_name="Test Seller India",
    )
    db_session.add(acc)
    await db_session.commit()
    await db_session.refresh(acc)
    return acc


# ---------------------------------------------------------------------------
# 1. Paging over SP v3 Campaigns List
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_paging_sp_campaigns(db_session, mock_account, monkeypatch):
    provider = AmazonAdsProvider(db_session)
    monkeypatch.setattr(provider, "get_access_token", AsyncMock(return_value="mock_access_token"))

    def mock_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("Amazon-Advertising-API-Scope") == "amzn_profile_in_123"
        assert request.headers.get("Authorization") == "Bearer mock_access_token"

        req_body = json.loads(request.content.decode("utf-8"))
        if not req_body.get("nextToken"):
            # Page 1: returns 2 campaigns with nextToken
            return httpx.Response(
                200,
                json={
                    "campaigns": [
                        {
                            "campaignId": "1001",
                            "name": "SP Campaign 1",
                            "state": "ENABLED",
                            "targetingType": "MANUAL",
                            "startDate": "2026-01-01",
                            "budget": {"budget": 500.0, "budgetType": "DAILY"},
                            "dynamicBidding": {
                                "strategy": "LEGACY_FOR_SALES",
                                "placementBidding": [{"placement": "PLACEMENT_TOP", "percentage": 50}],
                            },
                            "extendedData": {"servingStatus": "CAMPAIGN_DELIVERING"},
                        },
                        {
                            "campaignId": "1002",
                            "name": "SP Campaign 2",
                            "state": "PAUSED",
                            "targetingType": "AUTO",
                            "startDate": "2026-01-02",
                            "budget": {"budget": 300.0, "budgetType": "DAILY"},
                            "dynamicBidding": {"strategy": "DOWN_ONLY"},
                            "extendedData": {"servingStatus": "CAMPAIGN_OUT_OF_BUDGET"},
                        },
                    ],
                    "nextToken": "page_2_token",
                },
            )
        elif req_body.get("nextToken") == "page_2_token":
            # Page 2: returns 1 campaign, no nextToken
            return httpx.Response(
                200,
                json={
                    "campaigns": [
                        {
                            "campaignId": "1003",
                            "name": "SP Campaign 3",
                            "state": "ARCHIVED",
                            "targetingType": "MANUAL",
                            "startDate": "2026-01-03",
                            "budget": {"budget": 200.0, "budgetType": "DAILY"},
                            "dynamicBidding": {"strategy": "FIXED"},
                            "extendedData": {"servingStatus": "CAMPAIGN_ARCHIVED"},
                        }
                    ],
                    "nextToken": None,
                },
            )
        return httpx.Response(400, json={"error": "invalid_page"})

    transport = httpx.MockTransport(mock_handler)
    monkeypatch.setattr(httpx, "AsyncClient", make_mock_client_factory(transport))

    campaigns = await provider.fetch_sp_campaigns(mock_account)
    assert len(campaigns) == 3

    c1 = next(c for c in campaigns if c.amazon_campaign_id == "1001")
    assert c1.name == "SP Campaign 1"
    assert c1.state == "ENABLED"
    assert c1.delivery_status == "DELIVERING"
    assert c1.daily_budget == 500.0
    assert c1.bidding_strategy == "LEGACY_FOR_SALES"
    assert c1.placement_top_of_search_pct == 50

    c2 = next(c for c in campaigns if c.amazon_campaign_id == "1002")
    assert c2.delivery_status == "OUT_OF_BUDGET"

    c3 = next(c for c in campaigns if c.amazon_campaign_id == "1003")
    assert c3.state == "ARCHIVED"


# ---------------------------------------------------------------------------
# 2. Async Report Creation, Polling & Decompression
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_report_polling_success(db_session, mock_account, monkeypatch):
    provider = AmazonAdsProvider(db_session)
    monkeypatch.setattr(provider, "get_access_token", AsyncMock(return_value="mock_access_token"))

    today = date.today()
    sample_date = today - timedelta(days=2)
    poll_count = 0
    sample_records = [
        {
            "campaignId": "1001",
            "date": sample_date.strftime("%Y-%m-%d"),
            "impressions": 1200,
            "clicks": 45,
            "cost": 220.50,
            "purchases7d": 4,
            "sales7d": 1850.00,
        }
    ]
    compressed_gz = gzip.compress(json.dumps(sample_records).encode("utf-8"))

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal poll_count
        path = request.url.path

        if path.endswith("/reporting/reports") and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            cols = body.get("configuration", {}).get("columns", [])
            assert "date" in cols and "campaignId" in cols and "sales7d" in cols
            assert "metrics" not in body.get("configuration", {})
            return httpx.Response(200, json={"reportId": "rep_999", "status": "PENDING"})

        elif "/reporting/reports/rep_999" in path and request.method == "GET":
            poll_count += 1
            if poll_count < 2:
                return httpx.Response(200, json={"reportId": "rep_999", "status": "PROCESSING"})
            else:
                return httpx.Response(
                    200,
                    json={
                        "reportId": "rep_999",
                        "status": "COMPLETED",
                        "url": "https://s3.mock.amazon/reports/rep_999.json.gz",
                    },
                )

        elif "reports/rep_999.json.gz" in str(request.url):
            return httpx.Response(200, content=compressed_gz, headers={"Content-Type": "application/gzip"})

        return httpx.Response(404)

    transport = httpx.MockTransport(mock_handler)
    monkeypatch.setattr(httpx, "AsyncClient", make_mock_client_factory(transport))
    # Faster polling in tests
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))

    records = await provider.request_and_download_report(
        mock_account, start_date=sample_date, end_date=sample_date
    )

    assert len(records) == 1
    assert records[0]["campaignId"] == "1001"
    assert records[0]["impressions"] == 1200
    assert records[0]["sales7d"] == 1850.00
    assert poll_count >= 2


# ---------------------------------------------------------------------------
# 3. Report Polling Failure Handling
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_report_polling_failure(db_session, mock_account, monkeypatch):
    provider = AmazonAdsProvider(db_session)
    monkeypatch.setattr(provider, "get_access_token", AsyncMock(return_value="mock_access_token"))

    def mock_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/reporting/reports") and request.method == "POST":
            return httpx.Response(200, json={"reportId": "rep_failed", "status": "PENDING"})
        elif "/reporting/reports/rep_failed" in path:
            return httpx.Response(
                200,
                json={
                    "reportId": "rep_failed",
                    "status": "FAILED",
                    "failureReason": "Report generation service error",
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(mock_handler)
    monkeypatch.setattr(httpx, "AsyncClient", make_mock_client_factory(transport))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))

    today = date.today()
    with pytest.raises(HTTPException) as exc_info:
        await provider.request_and_download_report(
            mock_account, start_date=today - timedelta(days=5), end_date=today - timedelta(days=1)
        )
    assert exc_info.value.status_code == 502
    assert "Report generation service error" in exc_info.value.detail


# ---------------------------------------------------------------------------
# 4. Exponential Backoff and Retry-After on 429
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_exponential_backoff_and_retry_after(db_session, mock_account, monkeypatch):
    provider = AmazonAdsProvider(db_session)
    monkeypatch.setattr(provider, "get_access_token", AsyncMock(return_value="mock_access_token"))

    attempts = 0
    sleep_calls = []

    async def mock_sleep(d):
        sleep_calls.append(d)

    monkeypatch.setattr(asyncio, "sleep", mock_sleep)

    def mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(429, headers={"Retry-After": "1.5"}, text="Rate Limit Exceeded")
        return httpx.Response(200, json={"status": "ok"})

    transport = httpx.MockTransport(mock_handler)
    monkeypatch.setattr(httpx, "AsyncClient", make_mock_client_factory(transport))

    resp = await provider.request_api(mock_account, "GET", "/test/path")
    assert resp.status_code == 200
    assert attempts == 2
    assert 1.5 in sleep_calls


# ---------------------------------------------------------------------------
# 5. Date Window Splitting (Max 31 Days per Request)
# ---------------------------------------------------------------------------
def test_date_window_splitting():
    # 70 days range must split into 3 chunks (31 + 31 + 8)
    start = date(2026, 1, 1)
    end = start + timedelta(days=69)  # 70 days total
    chunks = split_date_range(start, end, max_chunk_days=31)
    assert len(chunks) == 3

    assert chunks[0] == (date(2026, 1, 1), date(2026, 1, 31))
    assert chunks[1] == (date(2026, 2, 1), date(2026, 3, 3))
    assert chunks[2][1] == end

    # Exactly 31 days -> 1 chunk
    c_31 = split_date_range(start, start + timedelta(days=30), max_chunk_days=31)
    assert len(c_31) == 1


# ---------------------------------------------------------------------------
# 6. Idempotent Metric Upsert
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_idempotent_metric_upsert(db_session, mock_account):
    await db_session.commit()
    await db_session.refresh(mock_account)

    provider = AmazonAdsProvider(db_session)
    camp = Campaign(
        ads_account_id=mock_account.id,
        amazon_campaign_id="amzn_1001",
        external_id="amzn_1001",
        name="Test Campaign",
        daily_budget=500.0,
    )
    db_session.add(camp)
    await db_session.commit()
    await db_session.refresh(camp)

    records_day1 = [
        {
            "campaignId": "amzn_1001",
            "date": "2026-02-10",
            "impressions": 1000,
            "clicks": 50,
            "cost": 150.0,
            "purchases7d": 3,
            "sales7d": 1200.0,
        }
    ]

    # Ingest day 1
    c1 = await provider.upsert_report_metrics(mock_account, [camp], records_day1)
    assert c1 == 1

    m1_res = await db_session.execute(
        select(MetricDaily).where(MetricDaily.entity_id == camp.id, MetricDaily.date == date(2026, 2, 10))
    )
    m1 = m1_res.scalars().all()
    assert len(m1) == 1
    assert m1[0].clicks == 50
    assert m1[0].spend == 150.0

    # Ingest corrected/updated metrics for the exact same day
    records_day1_updated = [
        {
            "campaignId": "amzn_1001",
            "date": "2026-02-10",
            "impressions": 1200,
            "clicks": 60,
            "cost": 180.0,
            "purchases7d": 4,
            "sales7d": 1600.0,
        }
    ]
    c2 = await provider.upsert_report_metrics(mock_account, [camp], records_day1_updated)
    assert c2 == 1

    # Verify no duplicate row created, values updated cleanly
    m2_res = await db_session.execute(
        select(MetricDaily).where(MetricDaily.entity_id == camp.id, MetricDaily.date == date(2026, 2, 10))
    )
    m2 = m2_res.scalars().all()
    assert len(m2) == 1
    assert m2[0].clicks == 60
    assert m2[0].spend == 180.0
    assert m2[0].sales == 1600.0

    # Synthetic placement splits were removed; verify upsert_report_metrics writes ONLY real campaign metrics
    p_empty = (await db_session.execute(
        select(PlacementMetricDaily).where(
            PlacementMetricDaily.campaign_id == camp.id, PlacementMetricDaily.date == date(2026, 2, 10)
        )
    )).scalars().all()
    assert len(p_empty) == 0

    # Verify genuine placement report ingestion via upsert_placement_report_metrics
    placement_records = [
        {"campaignId": "amzn_1001", "date": "2026-02-10", "placementClassification": "Top of Search on-Amazon", "impressions": 800, "clicks": 40, "cost": 120.0, "purchases7d": 3, "sales7d": 1200.0},
        {"campaignId": "amzn_1001", "date": "2026-02-10", "placementClassification": "Detail Page on-Amazon", "impressions": 400, "clicks": 20, "cost": 60.0, "purchases7d": 1, "sales7d": 400.0},
    ]
    p_cnt = await provider.upsert_placement_report_metrics(mock_account, [camp], placement_records)
    assert p_cnt == 2

    p_res = await db_session.execute(
        select(PlacementMetricDaily).where(
            PlacementMetricDaily.campaign_id == camp.id, PlacementMetricDaily.date == date(2026, 2, 10)
        )
    )
    placements = p_res.scalars().all()
    assert len(placements) == 2
    assert sum(p.clicks for p in placements) == 60
    assert round(sum(p.spend for p in placements), 2) == 180.0


# ---------------------------------------------------------------------------
# 7. Ownership Isolation & Tenant Security
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_ownership_isolation_sync(client_b, mock_account):
    # User B cannot sync User A's account
    resp_sync = await client_b.post(f"/ads-accounts/{mock_account.id}/sync")
    assert resp_sync.status_code == 404

    # User B cannot query sync status of User A's account
    resp_status = await client_b.get(f"/ads-accounts/{mock_account.id}/sync-status")
    assert resp_status.status_code == 404


# ---------------------------------------------------------------------------
# 8. Concurrency Lock & Cooldown
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_sync_concurrency_lock_and_cooldown(client_a, db_session, mock_account):
    # Set sync_status='syncing' with an active run
    mock_account.sync_status = "syncing"
    run = SyncRun(
        ads_account_id=mock_account.id,
        status="running",
        started_at=datetime.now(timezone.utc),
    )
    db_session.add(run)
    await db_session.commit()

    resp = await client_a.post(f"/ads-accounts/{mock_account.id}/sync")
    assert resp.status_code == 409
    assert "already running" in resp.json()["detail"]

    # Cooldown check: sync completed 30 seconds ago
    mock_account.sync_status = "idle"
    mock_account.last_synced_at = datetime.now(timezone.utc) - timedelta(seconds=30)
    await db_session.commit()

    resp_cooldown = await client_a.post(f"/ads-accounts/{mock_account.id}/sync")
    assert resp_cooldown.status_code == 429
    assert "cooldown active" in resp_cooldown.json()["detail"].lower()


# ---------------------------------------------------------------------------
# 9. invalid_grant Sets reauth_required
# ---------------------------------------------------------------------------
@pytest.mark.asyncio
async def test_invalid_grant_sets_reauth_required(db_session, mock_account, monkeypatch):
    provider = AmazonAdsProvider(db_session)

    def mock_lwa_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "The refresh token has expired or is invalid."},
        )

    transport = httpx.MockTransport(mock_lwa_handler)
    monkeypatch.setattr(httpx, "AsyncClient", make_mock_client_factory(transport))

    with pytest.raises(HTTPException) as exc_info:
        await provider.get_access_token(mock_account)

    assert exc_info.value.status_code == 401
    await db_session.refresh(mock_account)
    assert mock_account.connection_status == "reauth_required"
    assert mock_account.sync_status == "failed"


@pytest.mark.asyncio
async def test_sync_cancelled_clears_sync_status_lock(db_session, mock_account, monkeypatch):
    """If client disconnect / CancelledError aborts sync_account_data, sync_status resets to 'failed' (never stuck 409)."""
    provider = AmazonAdsProvider(db_session)

    async def cancelled_fetch(account):
        raise asyncio.CancelledError()

    monkeypatch.setattr(provider, "fetch_sp_campaigns", cancelled_fetch)

    with pytest.raises(asyncio.CancelledError):
        await provider.sync_account_data(mock_account.id, force=True)

    await db_session.refresh(mock_account)
    assert mock_account.sync_status == "failed"


@pytest.mark.asyncio
async def test_sync_background_mode_returns_started(client_a, db_session, mock_account, monkeypatch):
    """POST /ads-accounts/{id}/sync?background=true returns immediately and runs sync via background task."""
    import app.routers.ads_accounts as ads_accounts_router

    called = {}

    async def fake_bg_sync(account_id: int, force: bool, days_back: int):
        called["args"] = (account_id, force, days_back)

    monkeypatch.setattr(ads_accounts_router, "_run_background_sync", fake_bg_sync)
    mock_account.sync_status = "idle"
    mock_account.last_synced_at = None
    await db_session.commit()

    resp = await client_a.post(f"/ads-accounts/{mock_account.id}/sync?background=true")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "started"
    assert body["sync_status"] == "syncing"

    # Let scheduled asyncio task execute
    await asyncio.sleep(0)
    assert called["args"] == (mock_account.id, False, 30)


@pytest.mark.asyncio
async def test_report_425_duplicate_reuses_existing_report_id(db_session, mock_account, monkeypatch):
    """Amazon 425 duplicate report response reuses the existing reportId for polling."""
    provider = AmazonAdsProvider(db_session)
    monkeypatch.setattr(provider, "get_access_token", AsyncMock(return_value="mock_access_token"))
    monkeypatch.setattr(asyncio, "sleep", AsyncMock(return_value=None))

    sample_rows = [
        {
            "campaignId": "c_dup_1",
            "date": "2026-12-20",
            "impressions": 100,
            "clicks": 5,
            "cost": 12.5,
            "purchases7d": 1,
            "sales7d": 99.0,
        }
    ]
    gz_bytes = gzip.compress(json.dumps(sample_rows).encode("utf-8"))

    def mock_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/reporting/reports") and request.method == "POST":
            return httpx.Response(
                425,
                json={"code": "425", "detail": "The Request is a duplicate of : rep_dup_999"},
            )
        elif "/reporting/reports/rep_dup_999" in path:
            return httpx.Response(
                200,
                json={
                    "reportId": "rep_dup_999",
                    "status": "COMPLETED",
                    "url": "https://mock-s3.amazon.com/rep_dup_999.gz",
                },
            )
        elif "mock-s3.amazon.com" in str(request.url):
            return httpx.Response(200, content=gz_bytes)
        return httpx.Response(404)

    transport = httpx.MockTransport(mock_handler)
    monkeypatch.setattr(httpx, "AsyncClient", make_mock_client_factory(transport))

    today = date.today()
    records = await provider.request_and_download_report(
        mock_account, start_date=today - timedelta(days=5), end_date=today - timedelta(days=1)
    )
    assert len(records) == 1
    assert records[0]["campaignId"] == "c_dup_1"


@pytest.mark.asyncio
async def test_sync_keywords_targets_negatives_and_504_partial(db_session, mock_account, monkeypatch):
    """Syncing inside-campaign entities (ad groups, keywords, targets, negatives) works and keeps structure if report times out."""
    provider = AmazonAdsProvider(db_session)
    monkeypatch.setattr(provider, "get_access_token", AsyncMock(return_value="mock_access_token"))

    def mock_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/sp/campaigns/list"):
            return httpx.Response(200, json={"campaigns": [{"campaignId": "c_1", "name": "Test Camp", "state": "ENABLED", "targetingType": "MANUAL", "budget": {"budget": 500.0}}]})
        if path.endswith("/sp/adGroups/list"):
            return httpx.Response(200, json={"adGroups": [{"adGroupId": "ag_1", "campaignId": "c_1", "name": "AG 1", "defaultBid": 10.0, "state": "ENABLED"}]})
        if path.endswith("/sp/keywords/list"):
            return httpx.Response(200, json={"keywords": [{"keywordId": "kw_1", "adGroupId": "ag_1", "campaignId": "c_1", "keywordText": "kurta men", "matchType": "EXACT", "state": "ENABLED", "bid": 5.5}]})
        if path.endswith("/sp/targets/list"):
            return httpx.Response(200, json={"targetingClauses": [{"targetId": "tg_1", "adGroupId": "ag_1", "campaignId": "c_1", "expression": [{"type": "QUERY_HIGH_REL_MATCHES"}], "state": "ENABLED", "bid": 4.0}]})
        if path.endswith("/sp/negativeKeywords/list"):
            return httpx.Response(200, json={"negativeKeywords": [{"keywordId": "nk_1", "adGroupId": "ag_1", "campaignId": "c_1", "keywordText": "free", "matchType": "NEGATIVE_EXACT", "state": "ENABLED"}]})
        if path.endswith("/sp/campaignNegativeKeywords/list"):
            return httpx.Response(200, json={"campaignNegativeKeywords": []})
        return httpx.Response(404)

    transport = httpx.MockTransport(mock_handler)
    monkeypatch.setattr(httpx, "AsyncClient", make_mock_client_factory(transport))

    async def timeout_report(*args, **kwargs):
        raise HTTPException(status_code=504, detail="Amazon report generation timed out after 300s")

    monkeypatch.setattr(provider, "request_and_download_report", timeout_report)

    res = await provider.sync_account_data(mock_account.id, force=True)
    assert res["status"] == "partial"
    assert res["campaigns_synced"] == 1

    from app.models.keyword import Keyword
    from app.models.negative_keyword import NegativeKeyword
    from app.models.target import Target
    from sqlalchemy import select

    kws = (await db_session.execute(select(Keyword))).scalars().all()
    tgs = (await db_session.execute(select(Target))).scalars().all()
    negs = (await db_session.execute(select(NegativeKeyword))).scalars().all()
    assert len(kws) == 1 and kws[0].keyword_text == "kurta men"
    assert len(tgs) == 1 and tgs[0].expression_type == "CLOSE_MATCH" and tgs[0].external_id == "tg_1"
    assert len(negs) == 1 and negs[0].keyword_text == "free"


@pytest.mark.asyncio
async def test_nonblocking_pending_reports_and_poll_endpoint(client_a, db_session, mock_account, monkeypatch):
    """Non-blocking background sync saves pending reportIds and poll-pending ingests metrics + search terms + derived KPIs cleanly."""
    from app.models.ad_group import AdGroup
    from app.models.keyword import Keyword
    from app.models.search_term import SearchTerm

    camp = Campaign(
        ads_account_id=mock_account.id,
        amazon_campaign_id="c_live_1",
        external_id="amzn_c_live_1",
        name="Live Campaign",
        daily_budget=500.0,
        state="ENABLED",
        targeting_type="MANUAL",
    )
    db_session.add(camp)
    await db_session.flush()
    ag = AdGroup(campaign_id=camp.id, external_id="ag_live_1", name="AG Live", default_bid=10.0)
    db_session.add(ag)
    await db_session.flush()
    kw = Keyword(ad_group_id=ag.id, external_id="kw_live_1", keyword_text="cotton shirt", match_type="EXACT", bid=5.0)
    db_session.add(kw)
    await db_session.commit()

    # Step 1: Queue reports while Amazon reports are PENDING
    provider = AmazonAdsProvider(db_session)
    monkeypatch.setattr(provider, "get_access_token", AsyncMock(return_value="mock_token"))

    is_ready = False
    sp_camp_gz = gzip.compress(json.dumps([
        {"campaignId": "c_live_1", "date": date.today().isoformat(), "impressions": 1000, "clicks": 50, "cost": 200.0, "purchases7d": 5, "sales7d": 1000.0}
    ]).encode("utf-8"))
    sp_st_gz = gzip.compress(json.dumps([
        {"campaignId": "c_live_1", "adGroupId": "ag_live_1", "keywordId": "kw_live_1", "searchTerm": "mens cotton shirt", "date": date.today().isoformat(), "impressions": 400, "clicks": 20, "cost": 80.0, "purchases7d": 2, "sales7d": 500.0}
    ]).encode("utf-8"))

    def mock_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/sp/campaigns/list"):
            return httpx.Response(200, json={"campaigns": [{"campaignId": "c_live_1", "name": "Live Campaign", "state": "ENABLED", "targetingType": "MANUAL", "budget": {"budget": 500.0}}]})
        if path.endswith("/sp/adGroups/list"):
            return httpx.Response(200, json={"adGroups": [{"adGroupId": "ag_live_1", "campaignId": "c_live_1", "name": "AG Live", "defaultBid": 10.0, "state": "ENABLED"}]})
        if path.endswith("/reporting/reports") and request.method == "POST":
            body = json.loads(request.content.decode("utf-8"))
            rt = body["configuration"]["reportTypeId"]
            gb = body["configuration"]["groupBy"][0]
            rid = f"rep_{rt}_{gb}"
            return httpx.Response(200, json={"reportId": rid, "status": "PENDING"})
        if "/reporting/reports/" in path and request.method == "GET":
            rid = path.split("/")[-1]
            if not is_ready:
                return httpx.Response(200, json={"reportId": rid, "status": "PENDING"})
            return httpx.Response(200, json={"reportId": rid, "status": "COMPLETED", "url": f"https://s3.mock/{rid}.gz"})
        if str(request.url).endswith("rep_spCampaigns_campaign.gz"):
            return httpx.Response(200, content=sp_camp_gz)
        if str(request.url).endswith("rep_spSearchTerm_searchTerm.gz"):
            return httpx.Response(200, content=sp_st_gz)
        if "s3.mock/" in str(request.url):
            return httpx.Response(200, content=gzip.compress(b"[]"))
        return httpx.Response(404)

    monkeypatch.setattr(httpx, "AsyncClient", make_mock_client_factory(httpx.MockTransport(mock_handler)))

    res1 = await provider.sync_account_data(mock_account.id, force=True, wait_for_reports=False)
    assert res1["status"] == "awaiting_reports"
    assert res1["pending_reports_count"] == 4

    # Step 2: Amazon finishes reports; poll-pending ingests cleanly without recreating reports
    is_ready = True
    monkeypatch.setattr(AmazonAdsProvider, "get_access_token", AsyncMock(return_value="mock_token"))
    poll_resp = await client_a.post(f"/ads-accounts/{mock_account.id}/sync/poll-pending")
    assert poll_resp.status_code == 200
    assert poll_resp.json()["status"] == "completed"
    assert poll_resp.json()["pending_count"] == 0
    assert poll_resp.json()["ingested_rows"] == 2

    st_rows = (await db_session.execute(select(SearchTerm).where(SearchTerm.campaign_id == camp.id))).scalars().all()
    assert len(st_rows) == 1 and st_rows[0].search_term == "mens cotton shirt"

    # Verify KPI summary endpoint returns current/previous/deltas + exact ACOS/ROAS/CTR/CPC/CVR
    sum_resp = await client_a.get(f"/campaigns/summary?ads_account_id={mock_account.id}")
    assert sum_resp.status_code == 200
    sum_data = sum_resp.json()
    cur = sum_data["current"]
    assert cur["spend"] == 200.0
    assert cur["sales"] == 1000.0
    assert cur["acos"] == 20.0
    assert cur["roas"] == 5.0
    assert cur["ctr"] == 5.0
    assert cur["cpc"] == 4.0
    assert cur["cvr"] == 10.0

