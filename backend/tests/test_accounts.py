import os
import sys
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

os.environ.setdefault('DATABASE_URL', 'sqlite:///:memory:')
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import accounts, database
from app.main import app


@pytest.fixture
def client(monkeypatch, tmp_path):
    engine = create_engine('sqlite:///' + str(tmp_path / 'test.db'))
    database.Base.metadata.create_all(engine)
    sessions = sessionmaker(engine)

    def get_db():
        with sessions() as db:
            yield db

    monkeypatch.setitem(app.dependency_overrides, database.get_db, get_db)
    monkeypatch.setattr(accounts, 'attempts', accounts.deque(maxlen=32))
    with TestClient(app, headers={'X-Weather-Client': 'dashboard'}) as c:
        yield c
    engine.dispose()


def test_account_isolation_and_logout(client):
    base = '/api/account'
    place = dict(city_id=123, name="City", lat=20, lng=88)
    alice = dict(username="Alice", password="sample-long-pass")
    assert client.post(base+'/places', json=place).status_code == 401
    response = client.post(base+'/register', json=alice)
    assert response.json() == dict(username='alice', places=[])
    assert 'HttpOnly' in response.headers['set-cookie']
    original = client.cookies[accounts.COOKIE]
    assert client.post(base+'/register', json=alice).status_code == 409
    assert client.post(base+'/places', json=place).json()['places'] == [place]
    assert client.post(base+'/logout').json()['username'] is None
    assert client.get(base+'/me', headers={'Cookie': accounts.COOKIE+'='+original}).json()['username'] is None
    assert client.post(base+'/register', json=dict(alice, username='Bob')).json()['places'] == []
    assert client.delete(base+'/places/123').json()['places'] == []
    client.post(base+'/logout')
    assert client.post(base+'/login', json=dict(alice, password='incorrect-password')).status_code == 401
    assert client.post(base+'/login', json=alice).json()['places'] == [place]
    assert client.delete(base+'/places/123').json()['places'] == []


def test_account_validation_and_origins(client):
    assert client.post('/api/account/register',json={'username':'abc','password':'short'}).status_code == 422
    for origin, expected in [('http://127.0.0.1:5500', 200), ('https://example.org', 400)]:
        response = client.options('/api/account/me', headers={
            'Origin':origin, 'Access-Control-Request-Method':'GET',
            'Access-Control-Request-Headers':'X-Weather-Client'})
        assert response.status_code == expected
    assert TestClient(app).get('/api/account/me').status_code == 403
