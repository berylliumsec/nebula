"""Only vendor-reported numeric windows can trigger Butler quota thresholds."""

from __future__ import annotations
import pytest
from tests.v3.async_test_support import (
    anyio_backend as anyio_backend,
    close_database_handles as close_database_handles,
)

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from claude_agent_sdk.types import RateLimitEvent, RateLimitInfo, ResultMessage

from nebula.v3.claude_account_usage import claude_cli_account_usage
from nebula.v3.domain import HarnessKind, HarnessProfile
from nebula.v3.harness_quota import (
    claude_quota_snapshot,
    claude_quota_snapshots,
    claude_usage_snapshots,
    codex_quota_snapshots,
    grok_quota_snapshots,
)
from nebula.v3.harnesses import (
    ClaudeAgentSdkAdapter,
    ClaudeAgentSdkConnection,
    CodexAppServerAdapter,
    HarnessTransportError,
    GrokAcpAdapter,
)
from nebula.v3.runtime_usage import (
    RuntimeUsageService,
    parse_claude_usage,
    parse_codex_usage,
    parse_grok_usage,
)
from nebula.v3.storage import NebulaStore


OBSERVED = datetime(2026, 10, 15, 12, 0, tzinfo=timezone.utc)


def test_codex_numeric_account_windows_keep_source_reset_and_window_identity():
    payload = {
        "rateLimits": {"primary": {"usedPercent": 99}},
        "rateLimitsByLimitId": {
            "weekly": {
                "limitName": "Included usage",
                "primary": {
                    "usedPercent": 80,
                    "windowDurationMins": 300,
                    "resetsAt": 1_800_000_000,
                },
                "secondary": {"usedPercent": 12.5},
            }
        },
    }
    snapshots = codex_quota_snapshots(payload, observed_at=OBSERVED)
    assert [(item.window_id, item.remaining_percent) for item in snapshots] == [
        ("weekly:primary", 20),
        ("weekly:secondary", 87.5),
    ]
    assert snapshots[0].source == "codex.account/rateLimits/read"
    assert snapshots[0].basis == "vendor_used_percent"
    assert snapshots[0].observed_at == OBSERVED
    assert snapshots[0].resets_at == datetime.fromtimestamp(
        1_800_000_000, tz=timezone.utc
    )
    assert snapshots[0].window_duration_minutes == 300
    assert parse_codex_usage(payload).quota_snapshots[0].remaining_percent == 20


def test_codex_usage_or_invalid_percent_never_becomes_quota():
    for value in (None, True, -1, 101, float("nan"), "80"):
        payload = {
            "tokenUsage": {"total": 1_000_000},
            "rateLimits": {"primary": {"usedPercent": value}},
        }
        assert codex_quota_snapshots(payload) == []


def test_claude_numeric_utilization_is_consumed_fraction_not_remaining():
    info = RateLimitInfo(
        status="allowed_warning",
        rate_limit_type="five_hour",
        utilization=0.81,
        resets_at=1_800_000_000,
    )
    snapshot = claude_quota_snapshot(info, observed_at=OBSERVED)
    assert snapshot is not None
    assert snapshot.harness_kind == HarnessKind.CLAUDE_AGENT_SDK
    assert snapshot.window_id == "five_hour"
    assert snapshot.remaining_percent == 19
    assert snapshot.basis == "vendor_utilization_fraction"
    assert snapshot.resets_at == datetime.fromtimestamp(1_800_000_000, tz=timezone.utc)


def test_claude_rejected_status_without_numeric_utilization_is_not_zero_percent():
    assert (
        claude_quota_snapshot(RateLimitInfo(status="rejected", resets_at=1_800_000_000))
        is None
    )
    assert claude_quota_snapshot({"status": "rejected", "utilization": True}) is None
    assert claude_quota_snapshot({"utilization": float("inf")}) is None
    assert claude_quota_snapshot({"utilization": 1.01}) is None
    assert claude_quota_snapshot({"overage_status": "rejected"}) is None


def test_grok_billing_percentage_and_period_are_vendor_scoped():
    payload = {
        "config": {
            "creditUsagePercent": 1.25,
            "isUnifiedBillingUser": True,
            "currentPeriod": {
                "type": "USAGE_PERIOD_TYPE_WEEKLY",
                "end": "2026-10-26T12:00:00Z",
            },
            "used": {"val": 999999},
        }
    }
    snapshots = grok_quota_snapshots(payload, observed_at=OBSERVED)
    assert len(snapshots) == 1
    assert snapshots[0].remaining_percent == 98.75
    assert snapshots[0].window_id == "included_credits:weekly"
    assert snapshots[0].source == "grok._x.ai/billing"
    assert snapshots[0].resets_at == datetime(2026, 10, 26, 12, tzinfo=timezone.utc)
    assert "Shared" in snapshots[0].window_label
    assert parse_grok_usage(payload).quota_snapshots[0].remaining_percent == 98.75
    for invalid in (None, True, -1, 101, float("nan"), "1.25"):
        assert (
            grok_quota_snapshots(
                {"config": {**payload["config"], "creditUsagePercent": invalid}}
            )
            == []
        )
    assert grok_quota_snapshots({"usage": {"inputTokens": 1000}}) == []


async def test_profile_read_returns_numeric_codex_and_grok_or_explicit_unknown(
    tmp_path, monkeypatch
):
    store = NebulaStore(tmp_path / "quota.db")
    (
        await store.create(
            HarnessProfile(
                id="codex",
                name="Codex",
                kind=HarnessKind.CODEX_APP_SERVER,
                executable="/bin/true",
            )
        )
    )
    (
        await store.create(
            HarnessProfile(
                id="grok",
                name="Grok",
                kind=HarnessKind.GROK_ACP,
                executable="/bin/true",
            )
        )
    )
    calls = []
    response = {
        "rateLimits": {
            "primary": {"usedPercent": 80},
            "credits": {"balance": "5.25", "hasCredits": True},
        }
    }
    grok_response = {
        "config": {
            "creditUsagePercent": 45,
            "prepaidBalance": {"val": "3.75"},
            "currentPeriod": {"type": "USAGE_PERIOD_TYPE_WEEKLY"},
        }
    }

    async def account_read(self, profile, credentials):
        calls.append(profile.id)
        return response

    monkeypatch.setattr(CodexAppServerAdapter, "read_account_usage", account_read)

    async def grok_read(self, profile, credentials):
        calls.append(profile.id)
        return grok_response

    monkeypatch.setattr(GrokAcpAdapter, "read_account_usage", grok_read)
    service = RuntimeUsageService(store, object())

    async def scenario():
        codex = await service.read_harness_quota("codex", refresh=True)
        grok = await service.read_harness_quota("grok", refresh=True)
        return codex, grok

    codex, grok = await scenario()
    assert calls == ["codex", "grok"]
    assert codex.state == "available"
    assert codex.snapshots[0].remaining_percent == 20
    assert codex.balances[0].remaining == 5.25
    assert grok.state == "available"
    assert grok.snapshots[0].remaining_percent == 55
    assert grok.balances[0].remaining == 3.75
    grok_response["config"].pop("creditUsagePercent")
    unknown = await service.read_harness_quota("grok", refresh=True)
    assert unknown.state == "available" and unknown.snapshots == []
    assert unknown.balances[0].remaining == 3.75
    response["rateLimits"]["primary"].pop("usedPercent")
    without_numeric = await service.read_harness_quota("codex", refresh=True)
    assert without_numeric.state == "available"
    assert without_numeric.snapshots == []
    assert without_numeric.balances[0].remaining == 5.25
    grok_response["config"].pop("prepaidBalance")
    truly_unknown = await service.read_harness_quota("grok", refresh=True)
    assert truly_unknown.state == "unavailable"
    assert calls == ["codex", "grok", "grok", "codex", "grok"]


async def test_claude_adapter_attaches_only_numeric_quota_to_rate_limit_notice(
    tmp_path,
):
    class Client:
        def __init__(self):
            self.messages: asyncio.Queue[object] = asyncio.Queue()

        async def query(self, prompt):
            self.messages.put_nowait(
                RateLimitEvent(
                    rate_limit_info=RateLimitInfo(
                        status="allowed_warning",
                        rate_limit_type="seven_day",
                        utilization=0.85,
                    ),
                    uuid="quota-1",
                    session_id="claude-session",
                )
            )
            self.messages.put_nowait(
                RateLimitEvent(
                    rate_limit_info=RateLimitInfo(status="rejected"),
                    uuid="quota-2",
                    session_id="claude-session",
                )
            )
            self.messages.put_nowait(
                ResultMessage(
                    subtype="success",
                    duration_ms=1,
                    duration_api_ms=1,
                    is_error=False,
                    num_turns=1,
                    session_id="claude-session",
                    result="done",
                )
            )

        async def receive_messages(self):
            while True:
                yield await self.messages.get()

        async def disconnect(self):
            return None

    async def permission(_request):
        raise AssertionError("unexpected permission")

    async def scenario():
        connection = ClaudeAgentSdkConnection(
            Client(),
            permission_handler=permission,
            sdk=SimpleNamespace(),
            external_session_id=None,
            workspace=tmp_path,
        )
        try:
            return [
                event async for event in connection.run_turn("status", model="test")
            ]
        finally:
            await connection.close()

    events = await scenario()
    notices = [event for event in events if event.title == "Claude rate limit"]
    assert len(notices) == 2
    assert [item.remaining_percent for item in notices[0].quota_snapshots] == [15]
    assert notices[1].quota_snapshots == []
    assert notices[1].summary == "rejected"
    assert notices[1].reason_code == "rate_limited"



def test_claude_event_reports_every_window_even_below_warning_threshold():
    # An account far from its limits: no top-level utilization, but the CLI
    # still reports each window in unifiedWindows on every event.
    info = RateLimitInfo(
        status="allowed",
        rate_limit_type="seven_day",
        raw={
            "status": "allowed",
            "rateLimitType": "seven_day",
            "unifiedWindows": {
                "five_hour": {"utilization": 0.03, "resetsAt": 1_800_000_000},
                "seven_day": {"utilization": 0.16, "resetsAt": 1_800_500_000},
                "seven_day_overage_included": {"utilization": 1.2, "resetsAt": 1},
                "broken": {"utilization": "16"},
            },
        },
    )
    snapshots = {
        item.window_id: item
        for item in claude_quota_snapshots(info, observed_at=OBSERVED)
    }
    assert set(snapshots) == {"five_hour", "seven_day", "seven_day_overage_included"}
    assert snapshots["five_hour"].used_percent == 3
    assert snapshots["five_hour"].window_label == "5-hour limit"
    assert snapshots["seven_day"].remaining_percent == 84
    assert snapshots["seven_day"].resets_at == datetime.fromtimestamp(
        1_800_500_000, tz=timezone.utc
    )
    # Usage past a window's cap is a full window, not malformed data.
    assert snapshots["seven_day_overage_included"].used_percent == 100
    assert all(item.source == "claude.RateLimitEvent" for item in snapshots.values())


def test_claude_event_top_level_window_wins_over_its_unified_copy():
    info = RateLimitInfo(
        status="allowed_warning",
        rate_limit_type="seven_day",
        utilization=0.94,
        raw={"unifiedWindows": {"seven_day": {"utilization": 0.5, "resetsAt": 1}}},
    )
    snapshots = claude_quota_snapshots(info, observed_at=OBSERVED)
    assert [(item.window_id, item.used_percent) for item in snapshots] == [
        ("seven_day", 94)
    ]
    assert claude_quota_snapshots(RateLimitInfo(status="rejected")) == []


# Trimmed from a real get_usage answer; unknown keys must be ignored.
CLAUDE_USAGE = {
    "subscription_type": "max",
    "rate_limits_available": True,
    "rate_limits": {
        "five_hour": {"utilization": 5, "resets_at": "2026-11-30T03:00:00.417731+00:00"},
        "seven_day": {"utilization": 94, "resets_at": "2026-12-05T15:59:59+00:00"},
        "seven_day_opus": None,
        "seven_day_sonnet": {"utilization": 130, "resets_at": None},
        "model_scoped": [
            {"display_name": "Fable", "utilization": 0, "resets_at": "2026-12-05T16:00:00Z"},
            {"display_name": "", "utilization": 10, "resets_at": None},
        ],
        "extra_usage": {"is_enabled": False, "utilization": 0.6},
        "tangelo": None,
    },
}


def test_claude_get_usage_windows_are_percentages_with_resets():
    snapshots = claude_usage_snapshots(CLAUDE_USAGE, observed_at=OBSERVED)
    assert [(item.window_id, item.window_label, item.used_percent) for item in snapshots] == [
        ("five_hour", "5-hour limit", 5),
        ("seven_day", "Weekly limit", 94),
        ("seven_day_sonnet", "Weekly Sonnet limit", 100),
        ("seven_day_model:fable", "Weekly Fable limit", 0),
    ]
    assert snapshots[1].remaining_percent == 6
    assert snapshots[1].resets_at == datetime(2026, 12, 5, 15, 59, 59, tzinfo=timezone.utc)
    assert snapshots[2].resets_at is None
    assert {item.source for item in snapshots} == {"claude.get_usage"}
    assert claude_usage_snapshots({"rate_limits": None}) == []
    assert claude_usage_snapshots("nope") == []


def test_claude_usage_without_plan_limits_is_unavailable_not_zero():
    usage = parse_claude_usage(
        {"subscription_type": None, "rate_limits_available": False, "rate_limits": None}
    )
    assert usage.state == "unavailable"
    assert usage.quota_snapshots == []
    live = parse_claude_usage(CLAUDE_USAGE)
    assert live.state == "available"
    assert live.source == "Claude account"
    assert [window.used_percent for window in live.windows] == [5, 94, 100, 0]


FAKE_CLAUDE_CLI = r"""#!/usr/bin/env python3
import json, os, sys
here = os.path.dirname(os.path.abspath(sys.argv[0]))
mode_file = os.path.join(here, "mode")
mode = open(mode_file).read().strip() if os.path.exists(mode_file) else "ok"
with open(os.path.join(here, "args.json"), "w") as handle:
    json.dump({"argv": sys.argv[1:], "config": os.environ.get("CLAUDE_CONFIG_DIR")}, handle)
for line in sys.stdin:
    request = json.loads(line)
    print("not json", flush=True)
    if mode == "exit":
        sys.exit(0)
    if mode == "hang":
        continue
    subtype = request["request"]["subtype"]
    if subtype == "initialize":
        body = {"subtype": "success", "request_id": request["request_id"], "response": {}}
    elif mode == "error":
        body = {"subtype": "error", "request_id": request["request_id"], "error": "no"}
    else:
        body = {"subtype": "success", "request_id": request["request_id"],
                "response": {"rate_limits_available": True, "request": request["request"],
                             "rate_limits": {"seven_day": {"utilization": 16, "resets_at": None}}}}
    print(json.dumps({"type": "control_response", "response": body}), flush=True)
"""


async def test_claude_account_read_uses_get_usage_without_a_model_turn(
    tmp_path, monkeypatch
):
    # Core scrubs ambient variables, so the fake reads its mode from a file.
    cli = tmp_path / "claude"
    cli.write_text(FAKE_CLAUDE_CLI)
    cli.chmod(0o755)
    account = tmp_path / "account"
    account.mkdir()
    args = tmp_path / "args.json"
    profile = HarnessProfile(
        id="claude",
        name="Claude",
        kind=HarnessKind.CLAUDE_AGENT_SDK,
        executable=str(cli),
        home_directory=str(account),
    )
    result = await ClaudeAgentSdkAdapter().read_account_usage(profile, object())
    assert result["request"] == {"subtype": "get_usage", "skip_behaviors": True}
    assert claude_usage_snapshots(result)[0].used_percent == 16
    launched = __import__("json").loads(args.read_text())
    # Control mode only: no prompt, settings, plugins or MCP servers.
    assert "-p" not in launched["argv"] and "--print" not in launched["argv"]
    assert launched["argv"][launched["argv"].index("--setting-sources") + 1] == ""
    assert "--strict-mcp-config" in launched["argv"]
    assert launched["config"] == str(account)
    for mode in ("error", "exit"):
        (tmp_path / "mode").write_text(mode)
        with pytest.raises(HarnessTransportError):
            await claude_cli_account_usage(str(cli), profile)
    (tmp_path / "mode").write_text("hang")
    monkeypatch.setattr(
        "nebula.v3.claude_account_usage.CLAUDE_ACCOUNT_USAGE_TIMEOUT_SECONDS", 0.5
    )
    with pytest.raises(HarnessTransportError, match="within"):
        await claude_cli_account_usage(str(cli), profile)


async def test_claude_profile_read_is_live_and_falls_back_to_the_last_report(
    tmp_path, monkeypatch
):
    from nebula.v3.harness_quota_observations import record_quota_observation

    store = NebulaStore(tmp_path / "quota.db")
    await store.create(
        HarnessProfile(
            id="claude",
            name="Claude",
            kind=HarnessKind.CLAUDE_AGENT_SDK,
            executable="/bin/true",
        )
    )
    answers: list[object] = [CLAUDE_USAGE]

    async def account_read(self, profile, credentials):
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(ClaudeAgentSdkAdapter, "read_account_usage", account_read)
    service = RuntimeUsageService(store, object())
    live = await service.read_harness_quota("claude", refresh=True)
    assert live.state == "available"
    assert [item.window_id for item in live.snapshots][:2] == ["five_hour", "seven_day"]
    assert {item.source for item in live.snapshots} == {"claude.get_usage"}

    answers.append(HarnessTransportError("down"))
    failed = await service.read_harness_quota("claude", refresh=True)
    assert failed.state == "error" and failed.snapshots == []

    await record_quota_observation(
        store,
        engagement_id="project",
        profile_id="claude",
        snapshot=claude_quota_snapshot(
            RateLimitInfo(status="allowed_warning", rate_limit_type="seven_day", utilization=0.9),
            observed_at=OBSERVED,
        ),
    )
    answers.append(HarnessTransportError("down"))
    fallback = await service.read_harness_quota("claude", refresh=True)
    assert fallback.state == "available"
    assert [item.source for item in fallback.snapshots] == ["claude.RateLimitEvent"]
    assert fallback.checked_at == OBSERVED


async def test_butler_quota_refresh_reads_claude_accounts_and_records_them(
    tmp_path, monkeypatch
):
    from nebula.v3.butler_harness_resources import HarnessQuotaObserver

    store = NebulaStore(tmp_path / "quota.db")
    await store.create(
        HarnessProfile(
            id="claude",
            name="Claude",
            kind=HarnessKind.CLAUDE_AGENT_SDK,
            executable="/bin/true",
        )
    )
    calls = []

    async def account_read(self, profile, credentials):
        calls.append(profile.id)
        return CLAUDE_USAGE

    recorded = []

    async def record(store, *, profile_id, snapshot):
        recorded.append((profile_id, snapshot.window_id))
        return 0

    monkeypatch.setattr(ClaudeAgentSdkAdapter, "read_account_usage", account_read)
    monkeypatch.setattr(
        "nebula.v3.butler_harness_resources.record_harness_quota", record
    )
    observer = HarnessQuotaObserver(store, RuntimeUsageService(store, object()))
    first = await observer.refresh("claude", force=True)
    assert first.state == "available" and calls == ["claude"]
    assert ("claude", "seven_day") in recorded
    # A read in the last minute is reused unless Butler asks to refresh.
    await observer.refresh("claude")
    assert calls == ["claude"]
    await observer.refresh("claude", force=True)
    assert calls == ["claude", "claude"]


pytestmark = pytest.mark.anyio
