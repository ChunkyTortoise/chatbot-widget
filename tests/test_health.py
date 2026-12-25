async def test_health_reports_healthy(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "healthy", "db_ok": True, "redis_ok": True}


async def test_health_reports_a_failing_database(client, mock_db):
    mock_db.execute.side_effect = ConnectionError("database is down")

    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "degraded", "db_ok": False, "redis_ok": True}
