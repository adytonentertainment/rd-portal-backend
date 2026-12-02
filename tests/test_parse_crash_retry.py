"""A parser crash must only fail the statement that caused it.

When one child process is killed (memory), Python breaks the whole pool and
every queued statement errors with it. PUB26H2 upload 24 marked 132 statements
"crashed" that had nothing wrong with them. They are now retried one at a time,
and only a statement that crashes on its own is marked failed.
"""
import concurrent.futures

from app.models.statements import (
    BeneficiaryAccount, Catalog, ParseStatus, Publisher, Statement, StatementBatch,
    StatementUpload, Writer,
)
from app.services.statement_ingest import worker


class _Future:
    def __init__(self, value=None, exc=None):
        self._value, self._exc = value, exc

    def result(self):
        if self._exc:
            raise self._exc
        return self._value


def _fifo_pool(crash_on, pools):
    """A one-worker pool as it really fails: calls run in order, and when the
    process dies on `crash_on` that call and every one queued behind it break."""
    class Pool:
        def __init__(self, max_workers=None):
            assert max_workers == 1
            self.dead = False
            pools.append(self)
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def submit(self, fn, sid, paths, db_url):
            if sid in crash_on and not self.dead:
                self.dead = True  # this file kills whatever process runs it
            if self.dead:
                return _Future(exc=concurrent.futures.process.BrokenProcessPool("killed"))
            return _Future(value=(sid, 3, None))
    return Pool


def test_only_the_statement_that_crashes_alone_is_failed(session, monkeypatch):
    pub = Publisher(name="Regalias Digitales")
    upload = StatementUpload(file_count=0, stats={})
    session.add_all([pub, upload])
    session.flush()
    batch = StatementBatch(publisher_id=pub.id, label="YT 2026H2", period_code="PUB26H2",
                           catalog=Catalog.YT, upload_id=upload.id)
    writer = Writer(publisher_id=pub.id, canonical_name="Someone")
    session.add_all([batch, writer])
    session.flush()
    accounts = [BeneficiaryAccount(writer_id=writer.id, account_code=c, catalog=Catalog.YT)
                for c in ("C00001", "C00002")]
    session.add_all(accounts)
    session.flush()
    good, bad = (
        Statement(batch_id=batch.id, account_id=a.id, period_code="PUB26H2", version=1,
                  parse_status=ParseStatus.PENDING)
        for a in accounts
    )
    session.add_all([good, bad])
    session.commit()

    bystander = Statement(batch_id=batch.id, account_id=accounts[0].id, period_code="PUB26H2",
                          version=2, parse_status=ParseStatus.PENDING)
    session.add(bystander)
    session.commit()

    pools = []
    # good runs, bad crashes the process, bystander was queued behind it.
    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", _fifo_pool({bad.id}, pools))
    order = [good.id, bad.id, bystander.id]
    worker._retry_crashed_alone(order, {sid: (None, None) for sid in order}, "sqlite://", upload.id, session)

    session.expire_all()
    failed = session.get(Statement, bad.id)
    assert failed.parse_status == ParseStatus.FAILED
    assert failed.parse_error.startswith("worker crashed on this file alone:")
    # the bystander broke with the process but is NOT blamed: it re-ran in a
    # fresh pool (the child owns success, so it is simply not failed here)
    assert session.get(Statement, bystander.id).parse_status == ParseStatus.PENDING
    assert session.get(Statement, good.id).parse_status == ParseStatus.PENDING
    # round 1 breaks at bad (2nd call: no proof), rounds 2 and 3 crash with bad
    # as the first call (strike 1, strike 2 → convicted), round 4 finishes the
    # bystander. A handful of process starts, not one per statement.
    assert len(pools) == 4


def test_a_statement_that_finished_before_the_crash_is_not_blamed(session, monkeypatch):
    """If the process dies right after a statement committed itself, that
    statement's future breaks too — the row, not the future, is the truth."""
    pub = Publisher(name="RD")
    upload = StatementUpload(file_count=0, stats={})
    session.add_all([pub, upload])
    session.flush()
    batch = StatementBatch(publisher_id=pub.id, label="YT", period_code="PUB26H2", catalog=Catalog.YT, upload_id=upload.id)
    writer = Writer(publisher_id=pub.id, canonical_name="W")
    session.add_all([batch, writer])
    session.flush()
    acc = BeneficiaryAccount(writer_id=writer.id, account_code="C00009", catalog=Catalog.YT)
    session.add(acc)
    session.flush()
    done = Statement(batch_id=batch.id, account_id=acc.id, period_code="PUB26H2", version=1, parse_status=ParseStatus.PARSED)
    bad = Statement(batch_id=batch.id, account_id=acc.id, period_code="PUB26H2", version=2, parse_status=ParseStatus.PENDING)
    session.add_all([done, bad])
    session.commit()

    pools = []
    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", _fifo_pool({done.id}, pools))
    worker._retry_crashed_alone([done.id, bad.id], {done.id: (None, None), bad.id: (None, None)}, "sqlite://", upload.id, session)

    session.expire_all()
    assert session.get(Statement, done.id).parse_status == ParseStatus.PARSED
    # `bad` broke only as collateral; re-run on its own it did not crash, so it
    # is NOT blamed — a verdict needs a crash as a process's first call.
    assert session.get(Statement, bad.id).parse_status == ParseStatus.PENDING


def test_a_shutdown_never_convicts_anyone(session, monkeypatch):
    """A deploy/restart kills the child mid-statement. That must leave the
    statement PENDING for the next worker, not mark a good file as broken."""
    from app.services.statement_ingest import runner
    pub = Publisher(name="RD")
    upload = StatementUpload(file_count=0, stats={})
    session.add_all([pub, upload])
    session.flush()
    batch = StatementBatch(publisher_id=pub.id, label="YT", period_code="PUB26H2", catalog=Catalog.YT, upload_id=upload.id)
    writer = Writer(publisher_id=pub.id, canonical_name="W")
    session.add_all([batch, writer])
    session.flush()
    acc = BeneficiaryAccount(writer_id=writer.id, account_code="C00010", catalog=Catalog.YT)
    session.add(acc)
    session.flush()
    st = Statement(batch_id=batch.id, account_id=acc.id, period_code="PUB26H2", version=1, parse_status=ParseStatus.PENDING)
    session.add(st)
    session.commit()

    pools = []
    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", _fifo_pool({st.id}, pools))
    monkeypatch.setattr(runner._stop, "wait", lambda timeout=None: True)
    monkeypatch.setattr(runner._stop, "is_set", lambda: len(pools) >= 2)  # stop arrives mid-retry
    worker._retry_crashed_alone([st.id], {st.id: (None, None)}, "sqlite://", upload.id, session)

    session.expire_all()
    assert session.get(Statement, st.id).parse_status == ParseStatus.PENDING
