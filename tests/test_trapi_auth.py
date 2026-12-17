from unittest.mock import Mock
import pytest
from copanion.utils.azure_auth import token_scope_for_endpoint
from copanion.llm.openai_client import OpenAIClient

@pytest.mark.parametrize('endpoint,scope', [
    ('https://trapi.research.microsoft.com/gcr/shared', 'api://trapi/.default'),
    ('https://TRAPI.RESEARCH.MICROSOFT.COM/gcr/shared/', 'api://trapi/.default'),
    ('https://example.openai.azure.com/', 'https://cognitiveservices.azure.com/.default'),
    ('https://trapi.research.microsoft.com.example.org/', 'https://cognitiveservices.azure.com/.default'),
])
def test_token_audience_matches_endpoint(endpoint, scope):
    assert token_scope_for_endpoint(endpoint) == scope

def test_trapi_preflight_uses_trapi_audience():
    client = object.__new__(OpenAIClient)
    client.base_url = 'https://trapi.research.microsoft.com/gcr/shared'
    client.api_type = 'EntraID'
    client._entra_credential = Mock()
    client._last_auth_preflight_at = 0
    client._ensure_auth_ready_sync(force=True)
    client._entra_credential.get_token.assert_called_once_with('api://trapi/.default')
