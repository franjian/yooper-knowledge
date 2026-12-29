# The LiteLLM fixture

`tests/fixtures/litellm-1.112.2.pb` is one real OTLP export, captured from the LiteLLM image
in a container with no network and models that answer from `mock_response`. It holds a chat with
60 tools, a streamed chat with a tool call, an image and a session id, a `/v1/messages` call, a
`/v1/responses` call, a failed call and an embedding. Nothing in it is a real prompt.

LiteLLM changes its spans between versions. After an update, check that new calls still arrive
(README, "Check it"); if they do not, capture a new export and compare the `litellm_request` span.
