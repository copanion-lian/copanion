"""Select the Entra token audience for an Azure-compatible endpoint."""
from urllib.parse import urlparse

def token_scope_for_endpoint(endpoint: str) -> str:
    if (urlparse(endpoint).hostname or "").lower() == "trapi.research.microsoft.com":
        return "api://trapi/.default"
    return "https://cognitiveservices.azure.com/.default"
