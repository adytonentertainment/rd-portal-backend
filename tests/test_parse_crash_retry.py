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
    def __init__(self, fn):
        self._fn = fn

    def result(self):
        return self._fn()


def _fake_pool(crashes_alone):
    class Pool:
        def __init__(self, max_workers=None):
            assert max_workers == 1  # retries never share a process
        def __enter__(self):
            return self
        def __exit__(self, *exc):
            return False
        def submit(self, fn, sid, paths, db_url):
            def run():
                if sid in crashes_alone:
                    raise concurrent.futures.process.BrokenProcessPool("killed")
                return (sid, 3, None)
            return _Future(run)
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

    monkeypatch.setattr(concurrent.futures, "ProcessPoolExecutor", _fake_pool({bad.id}))
    worker._retry_crashed_alone(
        [good.id, bad.id], {good.id: (None, None), bad.id: (None, None)}, "sqlite://", upload.id, session
    )

    session.expire_all()
    assert session.get(Statement, good.id).parse_status == ParseStatus.PENDING  # the child owns success
    failed = session.get(Statement, bad.id)
    assert failed.parse_status == ParseStatus.FAILED
    assert failed.parse_error.startswith("worker crashed on this file alone:")
