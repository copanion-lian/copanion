# Model providers and connections

Select a model service, then configure its endpoint, credential and model ID.
Copanion can connect to hosted providers, gateways serving multiple model
families, and local inference servers through its shared compatibility client.

## Choose a provider

| Service | API base URL | Model ID | Credential |
| --- | --- | --- | --- |
| [OpenRouter](https://openrouter.ai/docs/quickstart) | `https://openrouter.ai/api/v1` | Exact catalog slug, such as `anthropic/<model-id>` or `google/<model-id>` | OpenRouter API key |
| [Anthropic Claude](https://platform.claude.com/docs/en/api/openai-sdk) | `https://api.anthropic.com/v1/` | Exact Claude model ID | Workspace-scoped Claude API key |
| [Google Gemini](https://ai.google.dev/gemini-api/docs/openai) | `https://generativelanguage.googleapis.com/v1beta/openai/` | Exact Gemini model ID | Gemini API key |
| [DeepSeek](https://api-docs.deepseek.com/) | `https://api.deepseek.com` | Exact DeepSeek model ID | DeepSeek API key |
| OpenAI | `https://api.openai.com/v1` | Exact GPT model ID | OpenAI API key |
| [Ollama, local](https://docs.ollama.com/api/openai-compatibility) | `http://127.0.0.1:11434/v1` | Installed model tag from `ollama list` | Placeholder for an unauthenticated local server |
| [vLLM](https://docs.vllm.ai/en/latest/serving/online_serving/) | `http://127.0.0.1:8000/v1` by default | Model ID configured on your server | Server API key, if configured |
| Custom compatible gateway | Your gateway's documented API base | Model name exposed by the gateway | Gateway credential |

Copy exact IDs from the service's catalog; `<model-id>` is a placeholder.
An aggregator may require a `provider/model` slug, while a direct provider uses
its own model name. The credential belongs to the service at the selected URL.
Choose a model and endpoint that support tool calling and streaming for agent
work. Endpoint examples follow provider documentation; they are not a claim
that every model or feature has been tested with Copanion.

## Shared configuration

Copy `.env.example` to `.env`, then set:

```env
LLM_PROTOCOL=openai
API_TYPE=APIKey
OPENAI_BASE_URL=https://your-provider.example/v1
OPENAI_API_KEY=your-api-key
OPENAI_MODEL=your-model-id
OPENAI_USE_RESPONSES_API=false
```

Replace the example URL with one from the table or your service documentation.
Use the API base, not a complete `/chat/completions` or `/responses` URL.

`LLM_PROTOCOL=openai` selects the **wire protocol**, not the model company.
The `OPENAI_API_KEY`, `OPENAI_BASE_URL` and `OPENAI_MODEL` names are retained for
configuration compatibility and accept the selected provider's values. You do
not need an OpenAI account to use another provider.

The current runtime implements Chat Completions compatibility and opt-in
Responses. Set `OPENAI_USE_RESPONSES_API=true` only when the selected endpoint
and model support it. `LLM_PROTOCOL=anthropic` and `LLM_PROTOCOL=gemini` are not
implemented native adapters; use the compatibility URLs above or a gateway.

### Gateway example: Claude through OpenRouter

```env
LLM_PROTOCOL=openai
API_TYPE=APIKey
OPENAI_BASE_URL=https://openrouter.ai/api/v1
OPENAI_API_KEY=your-openrouter-api-key
OPENAI_MODEL=anthropic/<model-id-from-openrouter>
OPENAI_USE_RESPONSES_API=false
```

Choose a Claude ID from the OpenRouter catalog. To select another model family
on the same gateway, change the model slug to one listed in that catalog.

### Direct provider example: Gemini

```env
LLM_PROTOCOL=openai
API_TYPE=APIKey
OPENAI_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/
OPENAI_API_KEY=your-gemini-api-key
OPENAI_MODEL=<model-id-from-google>
OPENAI_USE_RESPONSES_API=false
```

Use the Gemini compatibility endpoint, not its native `generateContent` URL.
For DeepSeek or Claude, substitute that service's URL, credential and model ID
from the table.

Claude's compatibility layer has different feature behavior from its native
Messages API. In particular, strict tool schemas and prompt caching are not
preserved. Keys that require an explicit `anthropic-workspace-id` header need
additional header support, which this configuration does not expose; use a
workspace-scoped key or a compatible gateway.

## Local model servers

For a running local Ollama server:

```env
LLM_PROTOCOL=openai
API_TYPE=APIKey
OPENAI_BASE_URL=http://127.0.0.1:11434/v1
OPENAI_API_KEY=ollama
OPENAI_MODEL=<installed-model-tag>
OPENAI_USE_RESPONSES_API=false
```

For vLLM, use its configured host, port, served model ID and API key. A nonsecret
placeholder key is sufficient only when the local server does not require
authentication. Choose a free port if Copanion's API also runs on that machine.
On a remote machine, localhost means that machine.

## Check and launch

After installing Copanion, run from the repository root:

```bash
python scripts/check_llm_provider.py
python scripts/check_llm_provider.py --smoke
python -m copanion.main --chat
```

The default check lists model metadata without generating text. The smoke
option sends one small generation request and consumes model quota. Some
providers restrict model listing; choose a model from their catalog in that
case. Successful text generation does not establish embedding or image support.

Set `COPANION_ENV_FILE` to an existing alternative configuration file to use
it instead of .env. Process environment values override file values. Keep
credentials out of Git and logs.

## Embeddings and other capabilities

Vector memory requires a compatible embedding service. Configure
`MEMORY_EMBEDDING_BASE_URL` and `MEMORY_EMBEDDING_MODEL` when the chat endpoint
does not provide embeddings. Authentication currently inherits `API_TYPE`
and `OPENAI_API_KEY`; select a service compatible with those settings.
Configure vision and image-generation models separately when needed.

See [Configuration](../configuration.md) and
[.env.example](../../.env.example) for the complete settings reference.
