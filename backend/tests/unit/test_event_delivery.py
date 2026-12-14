import asyncio
from unittest.mock import AsyncMock, Mock
import pytest

from app.services import event_bus_service as events
from config.settings import settings


@pytest.mark.asyncio
async def test_failed_start_cleans_up_and_can_retry(monkeypatch):
    monkeypatch.setattr(settings, "KAFKA_BROKERS", "fixture")
    monkeypatch.setattr(events, "_AIOKAFKA_AVAILABLE", True)
    failed, ready = AsyncMock(), AsyncMock()
    failed.start.side_effect = ConnectionError("unreachable")
    factory = Mock(side_effect=[failed, ready])
    monkeypatch.setattr(events, "AIOKafkaProducer", factory)
    bus = events.KafkaEventBus()
    with pytest.raises(ConnectionError):
        await bus.start()
    failed.stop.assert_awaited_once()
    assert bus.producer is None
    await asyncio.gather(bus.start(), bus.start())
    assert bus.producer is ready and factory.call_count == 2
    await bus.stop()
    ready.stop.assert_awaited_once()


@pytest.mark.asyncio
async def test_broker_failure_is_not_acknowledged(monkeypatch):
    monkeypatch.setattr(settings, "KAFKA_BROKERS", "fixture")
    monkeypatch.setattr(events, "_AIOKAFKA_AVAILABLE", True)
    service = events.EventBusService(backend="kafka")
    service.bus.publish = AsyncMock(side_effect=TimeoutError)
    with pytest.raises(TimeoutError):
        await service.publish(Mock())


def test_production_requires_a_durable_backend(monkeypatch):
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    with pytest.raises(RuntimeError):
        events.EventBusService(backend="memory")
    with pytest.raises(ValueError):
        events.EventBusService(backend="typo")
