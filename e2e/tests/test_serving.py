# Copyright 2026 The Modelplane Authors.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests that requests and responses cross the InferenceGateway intact."""

import collections.abc
import dataclasses
import json

import pytest

from e2e import gateway, kube, wait


def test_chat_completion(serving: gateway.Serving, control_plane_client: gateway.Client) -> None:
    """An OpenAI chat completion comes back in the shape the OpenAI API promises."""
    r = control_plane_client.request(
        f"{serving.openai}/chat/completions",
        gateway.BEARER,
        {"model": serving.model, "messages": [{"role": "user", "content": "ping"}]},
    )
    assert r.status == 200
    got = r.json()
    assert got["object"] == "chat.completion"
    assert len(got["choices"]) == 1
    assert got["choices"][0]["message"]["role"] == "assistant"
    assert got["choices"][0]["message"]["content"]
    assert got["choices"][0]["finish_reason"] == "stop"
    assert "usage" in got


def test_message(serving: gateway.Serving, control_plane_client: gateway.Client) -> None:
    """An Anthropic message comes back in the shape the Messages API promises."""
    r = control_plane_client.request(
        f"{serving.anthropic}/messages",
        {"x-api-key": gateway.CALLER_KEY, "anthropic-version": "2023-06-01"},
        {"model": serving.model, "max_tokens": 16, "messages": [{"role": "user", "content": "ping"}]},
    )
    assert r.status == 200
    got = r.json()
    assert got["type"] == "message"
    assert got["role"] == "assistant"
    assert got["content"][0]["type"] == "text"
    assert got["content"][0]["text"]
    assert got["stop_reason"] == "end_turn"
    assert {"input_tokens", "output_tokens"} <= got["usage"].keys()


def test_last_user_turn(serving: gateway.Serving, control_plane_client: gateway.Client) -> None:
    """The engine sees the caller's last user turn, so the gateway forwards the body intact."""
    messages = [
        {"role": "user", "content": "first"},
        {"role": "assistant", "content": "an earlier answer"},
        {"role": "user", "content": "marker-4d91"},
    ]
    r = control_plane_client.request(
        f"{serving.openai}/chat/completions", gateway.BEARER, {"model": serving.model, "messages": messages}
    )
    assert r.status == 200
    assert "marker-4d91" in r.json()["choices"][0]["message"]["content"]


def test_streaming(serving: gateway.Serving, control_plane_client: gateway.Client) -> None:
    """A streamed chat completion comes back as event-stream frames, not one buffered body."""
    r = control_plane_client.request(
        f"{serving.openai}/chat/completions",
        gateway.BEARER,
        {"model": serving.model, "messages": [{"role": "user", "content": "one two"}], "stream": True},
    )
    assert r.status == 200
    assert r.content_type.startswith("text/event-stream"), r
    frames = [line.removeprefix("data: ") for line in r.body.splitlines() if line.startswith("data: ")]
    assert len(frames) > 1, r
    assert frames[-1] == "[DONE]"
    chunks = [json.loads(f) for f in frames[:-1]]
    assert {c["object"] for c in chunks} == {"chat.completion.chunk"}
    assert "one two" in "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)


# The size of the audio a transcription test uploads: over 1MiB, so the body
# reaches the gateways and the picker in several chunks.
AUDIO_BYTES = 2 << 20

# The endpoint picker pods of the ModelDeployment the tests route to.
PICKER_SELECTOR = "modelplane.ai/deployment=mock-demo,modelplane.ai/role=picker"


def make_audio(c: gateway.Client) -> str:
    """Write AUDIO_BYTES of random bytes to /tmp/audio.wav in the client's pod, and return their sha256.

    Random bytes stand in for the audio, so a hop that re-encodes the body as
    text or cuts it short changes the digest the engine reports.
    """
    made = c.cluster.exec(
        c.pod,
        c.namespace,
        ["sh", "-c", f"head -c {AUDIO_BYTES} /dev/urandom > /tmp/audio.wav && sha256sum /tmp/audio.wav"],
    )
    assert made.code == 0, made
    return made.stdout.split()[0]


def transcribe(serving: gateway.Serving, c: gateway.Client) -> gateway.Response:
    """Send /tmp/audio.wav in the client's pod as a multipart transcription request."""
    return c.request(
        f"{serving.openai}/audio/transcriptions",
        gateway.BEARER,
        form={"model": serving.model},
        files={"file": "/tmp/audio.wav"},
    )


def test_transcription(serving: gateway.Serving, control_plane_client: gateway.Client) -> None:
    """A multipart transcription request reaches the engine with its audio intact (#692)."""
    digest = make_audio(control_plane_client)
    r = transcribe(serving, control_plane_client)
    assert r.status == 200, r
    assert r.json() == {"text": f"Heard {AUDIO_BYTES} bytes, sha256 {digest}"}


def test_transcription_after_picker_restart(
    serving: gateway.Serving, control_plane_client: gateway.Client, workload: kube.Cluster
) -> None:
    """Transcription requests reach the engine intact straight after the picker's pods restart.

    Restarting the pickers checks that new pickers serve multipart uploads at
    once. It can also make the InferenceGateway retry an upload, which it does
    on resets, connect failures, 429 and 503, and #731 suspects retries of
    breaking the multipart boundary. About one upload in four fails straight
    after the restart, so the test sends 8, which catch it in about nine runs
    in ten. A response whose body has
    `multipart: NextPart` is #731, and the test xfails on it rather than
    failing. Any other mismatch fails. Drop the xfail once #731 is fixed.
    """
    old = workload.core.list_pod_for_all_namespaces(
        label_selector=PICKER_SELECTOR, _request_timeout=kube.TIMEOUT_SECONDS
    ).items
    assert old, f"no picker pods match {PICKER_SELECTOR}"
    for pod in old:
        workload.core.delete_namespaced_pod(
            pod.metadata.name, pod.metadata.namespace, _request_timeout=kube.TIMEOUT_SECONDS
        )
    gone = {pod.metadata.name for pod in old}

    def replaced() -> None:
        pods = workload.core.list_pod_for_all_namespaces(
            label_selector=PICKER_SELECTOR, _request_timeout=kube.TIMEOUT_SECONDS
        ).items
        assert not {p.metadata.name for p in pods} & gone, "an old picker pod is still there"
        ready = [p for p in pods if any(c.type == "Ready" and c.status == "True" for c in p.status.conditions or [])]
        assert len(ready) == len(old), f"{len(ready)} of {len(old)} new picker pods are Ready"

    wait.until(replaced, timeout=3 * 60, what="the picker's pods to be replaced", retry=kube.RETRY)

    digest = make_audio(control_plane_client)
    got = [transcribe(serving, control_plane_client) for _ in range(8)]
    if any(r.status != 200 and "multipart: NextPart" in r.body for r in got):
        pytest.xfail("#731")
    want = [(200, {"text": f"Heard {AUDIO_BYTES} bytes, sha256 {digest}"})] * len(got)
    assert [(r.status, r.json() if r.status == 200 else r.body) for r in got] == want


@dataclasses.dataclass
class Case:
    """A request the InferenceGateway fails rather than serves."""

    name: str
    reason: str
    path: str
    # The request body, given the model the caller names.
    raw: collections.abc.Callable[[str], str]


REJECTED_CASES = [
    Case(
        name="MalformedBody",
        reason="A body that isn't JSON fails, rather than returning a 200.",
        path="/chat/completions",
        raw=lambda _: "not json",
    ),
    Case(
        name="NoMessages",
        reason="A chat completion without messages fails, rather than returning a 200.",
        path="/chat/completions",
        raw=lambda model: json.dumps({"model": model}),
    ),
    Case(
        name="UnknownPath",
        reason="A path no route serves fails, rather than returning a 200.",
        path="/nonexistent",
        raw=lambda model: json.dumps({"model": model, "messages": [{"role": "user", "content": "ping"}]}),
    ),
]


@pytest.mark.parametrize("case", REJECTED_CASES, ids=lambda case: case.name)
def test_rejected(case: Case, serving: gateway.Serving, control_plane_client: gateway.Client) -> None:
    """The InferenceGateway answers a bad request with an error status."""
    r = control_plane_client.request(f"{serving.openai}{case.path}", gateway.BEARER, raw=case.raw(serving.model))
    assert r.status >= 400, case.reason
