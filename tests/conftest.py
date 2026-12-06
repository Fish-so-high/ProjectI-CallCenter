import itertools
import os
import re
import uuid
from datetime import datetime as _dt, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


def _load_dotenv_if_present():
    env_path = Path(__file__).resolve().parent.parent / ".env"
    if not env_path.is_file():
        return
    for raw_line in env_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val


_load_dotenv_if_present()

import pytest
from sqlalchemy import create_engine, event, text
from sqlalchemy.engine import make_url

from core import (
    CallCenterEngine, CallEvent, CallResult, CallStatus, CallTag,
    Employee, EngineConfig, EventType, IncomingCall,
)

T0 = _dt(2026, 10, 29, 9, 0, 0)
VN = ZoneInfo("Asia/Ho_Chi_Minh")
_counter = itertools.count(1)
_phone_seq = itertools.count(1)


def sec(n: float) -> timedelta:
    return timedelta(seconds=n)


@pytest.fixture
def make_call():
    def _make(event=CallEvent.SUCCESS, time_call=1.0, phone=None, received_at=T0, **kw):
        phone = phone or f"09{next(_counter):08d}"
        return IncomingCall(phone, event, time_call, received_at, **kw)
    return _make


@pytest.fixture
def make_engine():
    def _make(n_employees=3, max_queue=100, **cfg):
        emps = [Employee(f"E{i}", f"Nhân viên {i}") for i in range(1, n_employees + 1)]
        return CallCenterEngine(emps, EngineConfig(max_queue_size=max_queue, **cfg))
    return _make


@pytest.fixture
def collect():
    def _attach(engine):
        results = []
        engine.dispatcher.subscribe(EventType.CALL_FINISHED, lambda t, r: results.append(r))
        return results
    return _attach


def make_result(
    tag=CallTag.SUCCESS,
    employee="E1",
    ended=None,
    duration=2.0,
    call_id=None,
    received=None,
    started=None,
    phone=None,
):
    ended = ended or _dt(2026, 10, 29, 10, 0, 5)
    has_emp = tag not in (CallTag.REJECTED, CallTag.ABANDONED)
    started = started if started is not None else (ended - timedelta(seconds=duration) if has_emp else None)
    received = received or (started or ended) - timedelta(seconds=1)
    status = {
        CallTag.SUCCESS: CallStatus.COMPLETED,
        CallTag.MISS: CallStatus.MISSED,
        CallTag.BREAK: CallStatus.ABANDONED,
        CallTag.REJECTED: CallStatus.REJECTED,
        CallTag.ABANDONED: CallStatus.ABANDONED,
    }[tag]
    return CallResult(
        call_id or uuid.uuid4().hex,
        phone or f"09{next(_phone_seq):08d}",
        employee if has_emp else None,
        received,
        started,
        ended,
        duration,
        status,
        tag,
    )


# ======================================================================
# TEST DATABASES (PostgreSQL thật hoặc SQLite tương thích PostgreSQL)
# ======================================================================
def _resolve_pg_url():
    raw = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not raw:
        return None
    return make_url(raw)


def _schema_engine(url, schema):
    # Luôn cô lập test trong schema tạm t_<uuid>, tuyệt đối không đụng vào schema public
    return create_engine(url, connect_args={"options": f"-csearch_path={schema}"}, pool_pre_ping=True)


def _normalize_dt_param(v):
    if isinstance(v, _dt):
        if v.tzinfo is None:
            v = v.replace(tzinfo=VN)
        return v.astimezone(VN).isoformat()
    return v


def _translate_pg_sql_to_sqlite(sql: str):
    """Trả về (translated_sql, drop_parameters)."""
    s = sql
    if "pg_advisory_xact_lock" in s:
        # Bỏ qua lock trên SQLite và xóa parameters đi kèm để tránh lỗi lệch số binding
        return "SELECT 1", True

    s = re.sub(r"\bTIMESTAMPTZ\b", "TEXT", s, flags=re.IGNORECASE)
    s = re.sub(r"\bDOUBLE PRECISION\b", "REAL", s, flags=re.IGNORECASE)
    s = re.sub(r"\bNUMERIC\s*\(\s*\d+\s*,\s*\d+\s*\)", "REAL", s, flags=re.IGNORECASE)
    s = re.sub(r"\bCHAR\s*\(\s*(\d+)\s*\)", r"VARCHAR(\1)", s, flags=re.IGNORECASE)
    s = re.sub(r"\bnow\(\)", "strftime('%Y-%m-%dT%H:%M:%f+07:00', 'now', '+7 hours')", s, flags=re.IGNORECASE)
    s = re.sub(r"([a-zA-Z0-9_]+)\s*~\s*('[^']*')", r"\1 REGEXP \2", s)
    s = re.sub(
        r"\(([^(),]+),\s*([^(),]+)\)\s*>\s*\(([^(),]+),\s*([^(),]+)\)",
        r"((\1 > \3) OR (\1 = \3 AND \2 > \4))",
        s,
    )
    s = re.sub(r"::[a-zA-Z0-9_]+", "", s)
    return s, False


def _make_sqlite_pg_compat_engine(db_path: str):
    eng = create_engine(f"sqlite:///{db_path}", connect_args={"check_same_thread": False})

    @event.listens_for(eng, "connect")
    def _on_connect(dbapi_conn, _record):
        dbapi_conn.execute("PRAGMA foreign_keys = ON")
        dbapi_conn.create_function(
            "REGEXP",
            2,
            lambda pattern, val: 1 if (val is not None and re.search(pattern, str(val)) is not None) else 0,
        )

    @event.listens_for(eng, "before_cursor_execute", retval=True)
    def _before_exec(conn, cursor, statement, parameters, context, executemany):
        translated, drop_params = _translate_pg_sql_to_sqlite(statement)
        if drop_params:
            return translated, () if not executemany else []

        if isinstance(parameters, dict):
            parameters = {k: _normalize_dt_param(v) for k, v in parameters.items()}
        elif isinstance(parameters, (list, tuple)):
            if executemany:
                parameters = [
                    {k: _normalize_dt_param(v) for k, v in row.items()} if isinstance(row, dict)
                    else tuple(_normalize_dt_param(v) for v in row)
                    for row in parameters
                ]
            else:
                parameters = tuple(_normalize_dt_param(v) for v in parameters)
        return translated, parameters

    return eng


@pytest.fixture(scope="session")
def pg_admin(tmp_path_factory):
    url = _resolve_pg_url()
    if url is not None:
        eng = create_engine(url, isolation_level="AUTOCOMMIT")
        try:
            with eng.connect() as c:
                c.execute(text("SELECT 1"))
            yield ("pg", url, eng)
            eng.dispose()
            return
        except Exception as exc:
            pytest.fail(f"Không kết nối được TEST_DATABASE_URL: {exc}")

    base_dir = tmp_path_factory.mktemp("sqlite_pg_compat")
    yield ("sqlite", base_dir, None)


@pytest.fixture
def fresh_schema_engine(pg_admin, tmp_path):
    kind, target, admin = pg_admin
    if kind == "pg":
        schema = f"t_{uuid.uuid4().hex[:12]}"
        with admin.connect() as c:
            c.execute(text(f'CREATE SCHEMA "{schema}"'))
        eng = _schema_engine(target, schema)
        yield eng
        eng.dispose()
        with admin.connect() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    else:
        eng = _make_sqlite_pg_compat_engine(str(tmp_path / f"fresh_{uuid.uuid4().hex[:8]}.db"))
        yield eng
        eng.dispose()


@pytest.fixture(scope="session")
def migrated_engine(pg_admin):
    from database.migrate import apply_migrations
    kind, target, admin = pg_admin
    if kind == "pg":
        schema = f"t_{uuid.uuid4().hex[:12]}"
        with admin.connect() as c:
            c.execute(text(f'CREATE SCHEMA "{schema}"'))
        eng = _schema_engine(target, schema)
        apply_migrations(eng)
        yield eng
        eng.dispose()
        with admin.connect() as c:
            c.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
    else:
        eng = _make_sqlite_pg_compat_engine(str(target / "migrated.db"))
        apply_migrations(eng)
        yield eng
        eng.dispose()


@pytest.fixture
def db(migrated_engine):
    from database import Database
    with migrated_engine.begin() as c:
        c.execute(text("DELETE FROM call_records"))
        c.execute(text("DELETE FROM employee_monthly_stats"))
        c.execute(text("DELETE FROM employees"))
    database = Database(migrated_engine, retry_delay=0, sleep=lambda _s: None)
    yield database


@pytest.fixture
def repos(db):
    from database import CallRecordRepository, EmployeeRepository, MonthlyStatsRepository
    emp = EmployeeRepository(db)
    emp.upsert_many([Employee("E1", "Nhân viên 1"), Employee("E2", "Nhân viên 2")])
    return type(
        "Repos",
        (),
        {
            "employees": emp,
            "calls": CallRecordRepository(db, VN),
            "stats": MonthlyStatsRepository(db, VN),
        },
    )()