from sqlite3 import IntegrityError

from _pytest.tmpdir import tmp_path
import pytest
import db
from tests.helpers import make_transaction, get_row


@pytest.fixture
def conn():
    c = db.connect(":memory:")
    yield c
    c.close()


def test_upsert_twice_keeps_one_row(conn):
    db.upsert_transactions(conn, [make_transaction()])
    db.upsert_transactions(conn, [make_transaction()])
    assert len(db.get_all_transactions(conn)) == 1


def test_empty_database_returns_empty_list(conn):
    assert db.get_all_transactions(conn) == []


def test_data_survives_reconnect(tmp_path):
    path = tmp_path / "test.db"

    first = db.connect(path)
    db.upsert_transactions(first, [make_transaction()])
    first.close()

    second = db.connect(path)
    assert len(db.get_all_transactions(second)) == 1
    second.close()

def test_values_land_correct_columns(conn):
    db.upsert_transactions(conn, [make_transaction()])
    row = get_row(conn, "txn_001")
    assert row["transaction_id"] == "txn_001"
    assert row["name"] ==  "Coffee Shop"
    assert row["amount_cents"] ==  550
    assert row["account_id"] == "acct_12345678abcd"
    assert row["date"] == "2026-06-01"
    assert row["plaid_primary"] == "FOOD_AND_DRINK"
    assert row["plaid_detailed"] == "COFFEE"
    assert row["category"] is None


def test_changed_transaction_updates_existing_row(conn):
    db.upsert_transactions(conn, [make_transaction()])
    updated = make_transaction(
        name="new name",
        merchant_name="new merchant",
        amount=6.60,
        account_id="acct_12345678abcdxyz",
        date_str="2026-06-02",
        detailed_category="TRANSPORTATION_GAS",
        primary_category="TRANSPORTATION",
    )
    db.upsert_transactions(conn, [updated])
    assert len(db.get_all_transactions(conn)) == 1
    row = get_row(conn, "txn_001")
    assert row["transaction_id"] == "txn_001"
    assert row["name"] ==  "new name"
    assert row["amount_cents"] ==  660
    assert row["account_id"] == "acct_12345678abcdxyz"
    assert row["date"] == "2026-06-02"
    assert row["plaid_primary"] == "TRANSPORTATION"
    assert row["plaid_detailed"] == "TRANSPORTATION_GAS"
    assert row["category"] is None
    assert row["merchant_name"] == "new merchant"


def test_user_owned_columns_survive_reupsert(conn):
    # A re-sync from Plaid must never touch the columns that belong to the user/LLM
    db.upsert_transactions(conn, [make_transaction(txn_id="t1")])
    with conn:                                      # pretend the user/LLM filled these in
        conn.execute(
            "UPDATE transactions SET category = ?, category_source = ?, necessity = ?, owner = ? "
            "WHERE transaction_id = ?",
            ("Groceries", "user", "necessary", "me", "t1"),
        )
    db.upsert_transactions(conn, [make_transaction(txn_id="t1", name="changed")])

    row = get_row(conn, "t1")
    assert row["name"] == "changed"                 # Plaid data did update
    assert row["category"] == "Groceries"           # ...but the user-owned columns didn't
    assert row["category_source"] == "user"
    assert row["necessity"] == "necessary"
    assert row["owner"] == "me"



def test_duplicate_ids_in_one_batch_last_one_wins(conn):
    first = make_transaction(txn_id="txn_001", name="First")
    second = make_transaction(txn_id="txn_001", name="Second")
    db.upsert_transactions(conn, [first, second])
    assert len(db.get_all_transactions(conn)) == 1
    row = get_row(conn, "txn_001")
    assert row["name"] == "Second"


def test_empty_list_returns_zero_and_writes_nothing(conn):
    result = db.upsert_transactions(conn, [])
    assert result == 0


# ── 2. Constraints ────────────────────────────────────────────────────────────


def test_bad_row_rolls_back_whole_batch(conn):
    good = make_transaction(txn_id="t1")
    bad = make_transaction(txn_id="t2", name=None)
    with pytest.raises(IntegrityError, match="transactions.name"):
        db.upsert_transactions(conn, [good, bad])
    assert db.get_all_transactions(conn) == []


# ── 3. Data round-trips ───────────────────────────────────────────────────────

@pytest.mark.parametrize("dollars, cents", [
    (5.50, 550),
    (19.99, 1999),
    (0.1, 10),
    (0, 0),
    (-19.99, -1999),
])
def test_amount_stored_as_exact_cents(conn, dollars, cents):
    db.upsert_transactions(conn, [make_transaction(txn_id="t1", amount=dollars)])
    assert get_row(conn, "t1")["amount_cents"] == cents


def test_missing_merchant_name_is_stored_as_null(conn):
    #LLM uses the NULL to identify which rows still need a category.
    db.upsert_transactions(conn, [make_transaction(txn_id="t1", merchant_name=None)])
    row = get_row(conn, "t1")
    assert row["merchant_name"] is None


def test_missing_personal_finance_category_stores_nulls(conn):
    txn = make_transaction(txn_id="t1")
    txn["personal_finance_category"] = None

    db.upsert_transactions(conn, [txn])
    row = get_row(conn, "t1")
    assert row["plaid_detailed"] is None
    assert row["plaid_primary"] is None


@pytest.mark.parametrize("text", ["Café ☕", "Joe's Diner", "日本語のお店", "100% \"quoted\" text"])
def test_unusual_text_round_trips_unchanged(conn, text):
    db.upsert_transactions(conn, [make_transaction(txn_id="t1", name=text)])
    assert get_row(conn, "t1")["name"] == text


# ── 4. SQL injection safety ───────────────────────────────────────────────────

def test_hostile_name_is_stored_literally(conn):
    nasty = "x'); DROP TABLE transactions;--"
    db.upsert_transactions(conn, [make_transaction(txn_id="t1", name=nasty)])
    assert get_row(conn, "t1")["name"] == nasty


# ── 5. Reads and ordering ─────────────────────────────────────────────────────

def test_get_all_transactions_orders_newest_first(conn):
    db.upsert_transactions(conn, [make_transaction(txn_id="t1", date_str="2026-06-01"), make_transaction(txn_id="t2", date_str="2026-06-15"), make_transaction(txn_id="t3", date_str="2026-06-10")])
    rows = db.get_all_transactions(conn)
    assert rows[0]["date"] == "2026-06-15"
    assert rows[2]["date"] == "2026-06-01"


# ── 6. Schema and setup ───────────────────────────────────────────────────────

# def test_expected_columns_exist(conn):
#     rows = conn.execute("PRAGMA table_info(transactions)").fetchall()
#     names = [r["name"] for r in rows]
#     assert names == ["transaction_id",
#                      "date",
#                      "merchant_name",
#                      "amount_cents",
#                      "account_id",
#                      "plaid_primary",
#                      "plaid_detailed",
#                      "category",
#                      "owner",
#                      "name",
#                      "category_source",
#                      "necessity",
#                      "source"
#                      ]

# ── 7. Volume ─────────────────────────────────────────────────────────────────

def test_large_batch_upserts_correctly(conn):
    txns = [make_transaction(txn_id=f"t{i}") for i in range(5000)]
    count = db.upsert_transactions(conn, txns)
    assert count == 5000 and len(db.get_all_transactions(conn)) == 5000


# ── Pure-function tests (no database needed, no fixture) ──────────────────────

@pytest.mark.parametrize("dollars, cents", [(19.99, 1999), (0.1, 10), (0, 0), (-19.99, -1999), (1200.0, 120000)])
def test_dollars_to_cents(dollars, cents):
    assert db.dollars_to_cents(dollars) == cents


def test_cents_to_dollars_round_trip():
    for cents in (0, 1, 1999, -1999, 120000):
        assert db.dollars_to_cents(db.cents_to_dollars(cents)) == cents


def test_to_db_row_flattens_nested_category():
    row = db.to_db_row(make_transaction(detailed_category="X_Y", primary_category="X"))
    assert row["plaid_detailed"] == "X_Y"
    assert row["plaid_primary"] == "X"
    assert isinstance(row["amount_cents"], int)
    with pytest.raises(KeyError):
        row["personal_finance_category"]