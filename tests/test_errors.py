"""v0.5 error policy."""


import pytest

from simple_evals_mm import errors


@pytest.mark.parametrize("msg,cause", [
    ("Error code: 400 - data_inspection_failed", errors.REFUSED),
    ("This model's maximum context length is 8192 tokens", errors.CONTEXT_OVERFLOW),
    (("BadRequestError: Error code: 400 - {'error': {'message': 'The total text input size exceeds 8 MB', 'code': 400}, "
      "'user_id': 'org_x'}"), errors.CONTEXT_OVERFLOW),
    ("Your input was flagged by moderation", errors.REFUSED),
    ("user_blocked: content policy", errors.PROVIDER_FAILED),
    (("PermissionDeniedError: Error code: 403 - {'error': {'message': 'Gemini blocked the request: OTHER', 'code': 403, "
      "'metadata': {'provider_name': 'Google AI Studio', 'provider_error_code': 'OTHER'}}}"), errors.REFUSED),
    (("BadRequestError: Error code: 400 - {'error': {'message': 'Provider returned error', 'code': 400, 'metadata': "
      "{'raw': '{\"error\":{\"code\":\"invalid_parameter_error\",\"message\":\"Range of input length should be [1, "
      "1048576]\",\"type\":\"invalid_request_error\"}}', 'provider_name': 'Alibaba'}}}"), errors.CONTEXT_OVERFLOW),
    ("502 Bad Gateway", errors.PROVIDER_FAILED),
    ("Error code: 404 - {'error': {'message': 'No endpoints found for qwen/qwen3.8-27b.', 'code': 404}}", errors.ENDPOINT_UNAVAILABLE),
    ("No endpoints found matching your data policy (Free model training)", errors.ENDPOINT_UNAVAILABLE),
    ("No allowed providers are available for the selected model.", errors.ENDPOINT_UNAVAILABLE),
    ("upstream error: {'code': 'model_not_found', 'message': 'The model does not exist'}", errors.ENDPOINT_UNAVAILABLE),
    ("Error code: 404 - DeploymentNotFound", errors.ENDPOINT_UNAVAILABLE),
    (("Error code: 400 - {'error': {'message': 'The decoder prompt (length 22541) is longer than the maximum model "
      "length of 16384. Make sure that `max_model_len` is no smaller than the number of text tokens plus multimodal "
      "tokens.', 'type': 'BadRequestError', 'param': None, 'code': 400}}"), errors.CONTEXT_OVERFLOW),
])
def test_classify_error(msg, cause):
    assert errors.classify_error(msg) == cause
    assert errors.SamplerError(msg).cause == cause


def test_router_context_filtered():
    """OpenRouter's routing 404: the context-length step removed the pinned endpoint (or, unpinned, left none); not the
    tier / guardrail / fallback steps every such 404 lists, not a plain "No endpoints found"."""
    msg = ("Error code: 404 - {'error': {'message': 'No endpoints found for deepseek/x. Every candidate endpoint was "
           "removed during routing: Filter by Tier Endpoint Rows removed a/flex (Excluded tier endpoint rows the request "
           "did not opt into); Filter by Guardrails removed deepseek (Paid model training violation (guardrail)); Filter "
           "by Context Length removed inference-net/us, alibaba, venice/fp8; Filter by Fallback removed wafer/us, "
           "together.', 'code': 404, 'metadata': {'failed_routing_step': 'Filter by Fallback'}}}")
    assert errors.router_context_filtered(msg, ["alibaba"]) and errors.router_context_filtered(msg, ["venice/fp8"])
    for pin in (["deepseek"], ["a/flex"], ["together"], ["inference-net"]):  # another step, or not that endpoint
        assert not errors.router_context_filtered(msg, pin), pin
    assert not errors.router_context_filtered(msg)  # unpinned: the fallback step left no endpoint
    last = msg.replace("; Filter by Fallback removed wafer/us, together.", ".").replace(
        "'Filter by Fallback'", "'Filter by Context Length'")
    assert errors.router_context_filtered(last) and errors.router_context_filtered(last, ["venice/fp8"])
    assert errors.router_context_filtered(last.replace("'", '"'))  # the raw JSON body
    assert not errors.router_context_filtered("Error code: 404 - No endpoints found for deepseek/x.", ["alibaba"])
    assert not errors.router_context_filtered("Filter by Context Length removed alibaba", ["alibaba"])  # not a 404 text
    # without the pin known (classify_error) the text stays endpoint_unavailable: the sampler decides
    assert errors.classify_error(msg) == errors.ENDPOINT_UNAVAILABLE


@pytest.mark.parametrize("finish,cause", [("length", errors.BUDGET_EXHAUSTED), ("content_filter", errors.REFUSED),
                                          ("stop", None), ("", None)])
def test_classify_finish(finish, cause):
    assert errors.classify_finish(finish) == cause


def test_policy_table():
    assert [c for c, p in errors.POLICY.items() if p.retry] == [errors.PROVIDER_FAILED, errors.SANDBOX_FAILED, errors.JUDGE_FAILED]
    assert all(errors.POLICY[c].reward == 0.0 for c in (errors.BUDGET_EXHAUSTED, errors.REFUSED, errors.CONTEXT_OVERFLOW))


def test_endpoint_unavailable_policy():
    p = errors.POLICY[errors.ENDPOINT_UNAVAILABLE]
    assert (p.retry, p.counts_in_score, p.reward) == (False, False, None)
    assert not errors.retryable(errors.ENDPOINT_UNAVAILABLE) and not errors.counts_in_score(errors.ENDPOINT_UNAVAILABLE)


def test_config_errors_are_told_from_refusals_and_transient_failures():
    for msg in ("Error code: 401 - {'error': {'message': 'User not found.', 'code': 401}}",
                "Incorrect API key provided: sk-...", "400 API key not valid. Please pass a valid API key.",
                "Error code: 402 - Insufficient credits", "No auth credentials found"):
        assert errors.classify_error(msg) == errors.CONFIG_ERROR, msg
    assert errors.classify_error("Error code: 403 - Your input was flagged by moderation (requires moderation)") == errors.REFUSED
    assert errors.classify_error("Error code: 503 - upstream unavailable") == errors.PROVIDER_FAILED
    p = errors.POLICY[errors.CONFIG_ERROR]
    assert not p.retry and not p.counts_in_score and errors.CONFIG_ERROR in errors.NEXT_STEP
    assert set(errors.NEXT_STEP) == set(errors.POLICY)  # every cause explains itself in `sem job show`


def test_gemini_content_stops_match_the_finish_reason_enum():
    """The content-policy finish reasons of Gemini (refused through OpenRouter and the native sampler) are members of
    google-genai's FinishReason; every other member is named here as not a content stop, so a new member fails."""
    from google.genai import types

    names = {m.name.lower() for m in types.FinishReason}
    not_content = {"finish_reason_unspecified", "stop", "max_tokens", "language", "other", "malformed_function_call",
                   "unexpected_tool_call", "too_many_tool_calls", "no_image", "image_other"}
    assert errors.GEMINI_CONTENT_STOPS <= names
    assert names - errors.GEMINI_CONTENT_STOPS <= not_content
