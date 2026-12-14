import pytest
from tigerbeetle import CreateAccountStatus, CreateAccountResult, CreateTransferStatus, CreateTransferResult
from app.infrastructure.tigerbeetle_client import _failures

@pytest.mark.parametrize("status,row",[(CreateAccountStatus,CreateAccountResult),(CreateTransferStatus,CreateTransferResult)])
def test_complete_results(status,row):
    success = row(1,status.CREATED)
    failure = row(0,status.LINKED_EVENT_FAILED)
    assert not _failures([success],1,status.CREATED)
    assert _failures([success,failure],2,status.CREATED) == [failure]
    with pytest.raises(RuntimeError):
        _failures([],1,status.CREATED)
