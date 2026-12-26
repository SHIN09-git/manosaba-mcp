import time

import pytest
from pydantic import ValidationError

from manosaba_mcp.companion_store import BudgetStop, Chat, CompanionStore, Preferences, Start
from manosaba_mcp.models import NewCase
from manosaba_mcp.subscriptions import Quota


def q(percent=81, short=100):
    return Quota(percent, int(time.time()) + 86400, short, int(time.time()) + 5000)


@pytest.mark.parametrize(
    "args",
    [
        {"primary": "api"},
        {"primary": "astra", "advisor": "astra"},
        {"primary": "helium", "advisor": "helium"},
        {"advisor_mode": "auto"},
        {"route_sensitivity": "high"},
        {"route_questions": "yes"},
        {"route_questions": 1},
        {"late_to_panel": 1},
        {"late_to_panel": "no"},
        {"neon_effort": "turbo"},
        {"helium_effort": "turbo"},
        {"pace": "instant"},
        {"position": "bottom"},
        {"overlay_style": "glass"},
        {"typewriter": 1},
        {"typewriter": "yes"},
        {"reply_hotkey": "Enter"},
        {"reply_hotkey": "Space"},
        {"reply_hotkey": "Esc"},
        {"reply_hotkey": "Alt+F4"},
        {"reply_hotkey": "Alt+Tab"},
        {"per_hour": 0},
        {"per_hour": True},
        {"per_hour": 241},
        {"advice_per_hour": 11},
        {"deep_per_hour": 0},
        {"deep_per_hour": 81},
        {"deep_per_hour": True},
        {"seconds": 4},
        {"neon_week": 100},
        {"bridge": "yes"},
        {"extra_key": "x"},
    ],
)
def test_reject_invalid_limits(args):
    with pytest.raises(ValidationError):
        Preferences(**args)


def test_no_blank_or_ambiguous_consent():
    with pytest.raises(ValidationError):
        Chat(case_id=1, text="  ")
    with pytest.raises(ValidationError):
        Chat(case_id=1, text="a" * 361)
    with pytest.raises(ValidationError):
        Start(case_id=1, prefs={}, confirm=1)


def test_visibility_and_cross_case_caps_survive_restart(db):
    assert Preferences().neon_effort == "high"
    prefs = Preferences(
        per_hour=2, advice_per_hour=1, advisor="astra", neon_effort="medium", bridge=True
    )
    store = CompanionStore(db)
    store.save(prefs)
    store.check_request(1, prefs, "neon", False, q())
    assert not store.usage()["budget"]
    assert not store.usage()["main"]
    first = store.begin_request(1, prefs, "neon", False, q())
    store.finish(first, "spoken", 150, 75)
    second = store.begin_request(1, prefs, "neon", False, q())
    store.finish(second, "cancelled")
    third = store.begin_request(1, prefs, "astra", True, q())
    store.finish(third, "quiet", 110, 25)
    db.switch(NewCase(title="场外"))
    other = CompanionStore(db)
    assert other.load() == prefs
    stats = other.usage()
    assert (
        stats["main"],
        stats["advisor"],
        stats["tokens"],
        stats["cached"],
        stats["unknown"],
    ) == (2, 1, 260, 100, 1)
    with pytest.raises(BudgetStop, match="主聊"):
        other.begin_request(2, prefs, "astra", False, q())
    with pytest.raises(BudgetStop, match="协助"):
        other.begin_request(2, prefs, "neon", True, q())
    with db.connect() as conn:
        conn.execute("UPDATE companion_requests SET at=at-3601")
    assert other.usage()["main"] == 0
    assert other.begin_request(2, prefs, "astra", False, q()) > third


def test_weekly_guard_across_roles_and_reset(db):
    store = CompanionStore(db)
    prefs = Preferences(astra_week=10, neon_week=20)
    store.begin_request(1, prefs, "astra", True, q(62))
    store.begin_request(1, prefs, "astra", False, q(52.1))
    store.begin_request(1, prefs, "astra", False, q(59))
    assert store.usage()["budget"]["astra"]["lowest"] == 52.1
    with pytest.raises(BudgetStop, match="保护线"):
        store.begin_request(1, prefs, "astra", False, q(52))
    store.begin_request(1, prefs, "neon", False, q(22.5))
    with pytest.raises(BudgetStop, match="保护线"):
        store.begin_request(1, prefs, "helium", False, q(2.5))
    with db.connect() as conn:
        conn.execute("UPDATE companion_allowance SET reset=1")
    store.begin_request(1, prefs, "astra", False, q(14))
    assert store.usage()["budget"]["astra"]["initial"] == 14


def test_reserve_and_old_quota(db):
    store = CompanionStore(db)
    for limits in [q(2), q(80, 5), Quota(89, 10), Quota(89, int(time.time()) + 180, 98, 1)]:
        with pytest.raises(BudgetStop):
            store.begin_request(1, Preferences(), "neon", False, limits)
    assert store.usage()["main"] == 0


def test_routing_mode_uses_deep_per_hour_cap_and_properties(db):
    defaults = Preferences()
    assert defaults.position == "random"
    assert defaults.overlay_style == "transparent"
    assert defaults.typewriter is True
    assert defaults.reply_hotkey == "B"

    chatty_max = Preferences(
        pace="chatty",
        per_hour=240,
        deep_per_hour=80,
        overlay_style="card",
        typewriter=False,
        reply_hotkey="alt + r",
    )
    assert chatty_max.pace == "chatty"
    assert chatty_max.per_hour == 240 and chatty_max.deep_per_hour == 80
    assert chatty_max.overlay_style == "card" and chatty_max.typewriter is False
    assert chatty_max.reply_hotkey == "Alt+R"
    assert Preferences(reply_hotkey="  ").reply_hotkey == ""

    single = Preferences(primary="helium", advisor=None, advisor_mode="route")
    assert not single.routing and not single.reviewing
    assert single.effort_for("astra") == "medium"

    route = Preferences(
        primary="helium",
        advisor="neon",
        advisor_mode="route",
        advice_per_hour=1,
        deep_per_hour=2,
        helium_effort="low",
        neon_effort="xhigh",
    )
    assert route.routing and not route.reviewing
    assert route.effort_for("helium") == "low"
    assert route.effort_for("neon") == "xhigh"

    store = CompanionStore(db)
    first = store.begin_request(1, route, "neon", True, q())
    store.finish(first, "spoken", 120, 40)
    second = store.begin_request(1, route, "neon", True, q())
    store.finish(second, "spoken", 130, 50)
    with pytest.raises(BudgetStop, match="深度推理"):
        store.begin_request(1, route, "neon", True, q())

    review = route.model_copy(update={"advisor_mode": "review"})
    assert review.reviewing and not review.routing
    with pytest.raises(BudgetStop, match="协助"):
        store.check_request(1, review, "neon", True, q())


def test_legacy_and_corrupted_preferences_load_safely(db):
    store = CompanionStore(db)
    # v0.2 style JSON missing newer fields (helium_effort, routing fields, late_to_panel).
    legacy_v02 = '{"primary":"neon","advisor":"astra","pace":"lively","position":"left"}'
    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO state VALUES('companion_preferences',?)", (legacy_v02,)
        )
    loaded = store.load()
    assert loaded.primary == "neon" and loaded.advisor == "astra"
    assert loaded.position == "left"
    assert loaded.overlay_style == "transparent" and loaded.typewriter is True
    assert loaded.reply_hotkey == "B"
    assert loaded.advisor_mode == "review" and loaded.route_sensitivity == "focused"
    assert loaded.route_questions is True and loaded.deep_per_hour == 12
    assert loaded.late_to_panel is False and loaded.helium_effort == "high"

    # JSON containing unknown/deprecated extra fields still retains all valid known fields.
    extra_fields = (
        '{"primary":"helium","advisor":"neon","advisor_mode":"route",'
        '"helium_effort":"low","legacy_flag":true,"removed_option":99}'
    )
    with db.connect() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO state VALUES('companion_preferences',?)", (extra_fields,)
        )
    loaded = store.load()
    assert loaded.primary == "helium" and loaded.advisor == "neon"
    assert loaded.routing and loaded.helium_effort == "low"

    # Corrupted or non-object payloads degrade gracefully to defaults instead of crashing startup.
    for broken in ("{not valid json", "[1, 2, 3]", '{"primary":"invalid_engine"}'):
        with db.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO state VALUES('companion_preferences',?)", (broken,)
            )
        assert store.load() == Preferences()


def test_legacy_companion_chat_table_migrates_deep_column_idempotently(tmp_path):
    from manosaba_mcp.store import Ledger

    ledger = Ledger(tmp_path / "legacy.db")
    # Create old pre-0.3.2 companion_chat table without the `deep` column and seed one row.
    with ledger.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE companion_chat (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                case_id INTEGER NOT NULL REFERENCES cases(id),
                role TEXT NOT NULL,
                mode TEXT NOT NULL,
                text TEXT NOT NULL,
                refs TEXT NOT NULL,
                provider TEXT,
                elapsed_ms INTEGER,
                at INTEGER NOT NULL
            );
            INSERT INTO companion_chat
                (case_id,role,mode,text,refs,provider,elapsed_ms,at)
            VALUES (1,'partner','clue','旧版普通短评','[]','neon',1200,1700000000000);
            """
        )

    # First and second CompanionStore init must migrate idempotently without error.
    store = CompanionStore(ledger)
    store2 = CompanionStore(ledger)
    with ledger.connect() as conn:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(companion_chat)")}
    assert "deep" in cols
    rows = store2.chat(1)
    assert len(rows) == 1 and rows[0]["deep"] is False and rows[0]["text"] == "旧版普通短评"

    store.append(1, "partner", "clue", "新版深度推理", [], "neon", 6100, deep=True)
    store.append(1, "partner", "moment", "新版日常吐槽", [], "helium", 1400, deep=False)
    rows = store.chat(1)
    assert [r["deep"] for r in rows] == [False, True, False]
