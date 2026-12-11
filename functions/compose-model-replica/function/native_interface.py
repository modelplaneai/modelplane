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

"""Recognize the native interface needed by a generated Dynamo runtime.

Keep this file identical in compose-model-deployment and compose-model-replica:
placement must reject the same native interfaces as lowering. Functions ship
independently, as cache_pvc_name does, rather than importing another function.
"""

import re
import shlex
from dataclasses import dataclass

_MAX_PORT = 65535
_MAX_CONTEXT = 4294967295
_SHELL_ARGC = 3


@dataclass(frozen=True)
class Interface:
    backend: str
    grpc_port: int | None
    model_path: str | None = None
    context_length: str | None = None


def argv(container: dict) -> list[str]:
    """Tokenize an authored shell script, retaining direct exec arguments verbatim."""
    tokens = [*(container.get("command") or []), *(container.get("args") or [])]
    if len(tokens) >= _SHELL_ARGC and tokens[0].rsplit("/", 1)[-1] in {"sh", "bash", "dash"} and "c" in tokens[1]:
        lexer = shlex.shlex(tokens[2], posix=True, punctuation_chars=";&|")
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)
    return tokens


def _launches(tokens: list[str]) -> list[tuple[int, str]]:
    found = []
    for i, token in enumerate(tokens):
        if token.startswith("-") and token != "-m":
            continue
        command = token.rsplit("/", 1)[-1]
        following = tokens[i + 1] if i + 1 < len(tokens) else ""
        if command in {"vllm", "vllm-rs"} and following == "serve":
            found.append((i, "vllm"))
        elif command == "sglang-server":
            found.append((i, "sglang"))
        elif command == "trtllm-serve":
            found.append((i, "trtllm"))
        elif token == "-m":
            for module, framework in (
                ("vllm", "vllm"),
                ("sglang", "sglang"),
                ("tensorrt_llm.commands.serve", "trtllm"),
            ):
                if following == module or (framework != "trtllm" and following.startswith(module + ".")):
                    found.append((max(i - 1, 0), framework))
    return found


def backend(container: dict) -> str | None:
    """An explicit native launcher takes precedence over an image repository name."""
    tokens = argv(container)
    if any(
        token == "-m" and tokens[i + 1 : i + 2] and tokens[i + 1].startswith("dynamo.")
        for i, token in enumerate(tokens)
    ):
        raise ValueError("Dynamo requires native engine launches, not python -m dynamo backends")
    found = {name for _, name in _launches(tokens)}
    if not found:
        image = container["image"].split("@", 1)[0]
        repository, _, name = image.rpartition("/")
        image = f"{repository}/{name.split(':', 1)[0]}".lower()
        for name, pattern in (("vllm", "vllm"), ("sglang", "sglang"), ("trtllm", "(?:tensorrt[-_]?llm|trtllm)")):
            if re.search(rf"(?:^|[/_-]){pattern}(?:$|[/_-])", image):
                found.add(name)
    if len(found) > 1:
        raise ValueError("Native engine launch or image identifies multiple backends")
    return next(iter(found), None)


def _native_tokens(container: dict) -> list[str]:
    """Exclude setup commands such as Ray so their flags do not describe the engine."""
    tokens = argv(container)
    launches = _launches(tokens)
    start = launches[-1][0] if launches else 0
    end = next((i for i in range(start, len(tokens)) if tokens[i] in {";", "&&", "||", "|", "&"}), len(tokens))
    return tokens[start:end]


def needs_runtime(member: dict) -> bool:
    """TRT DP workers expose OpenEngine; TP followers and vLLM/SGLang workers do not."""
    if member.get("role") != "Worker":
        return True
    container = next(c for c in member["template"]["spec"]["containers"] if c["name"] == "engine")
    if backend(container) != "trtllm":
        return False
    return (
        "--grpc" in _native_tokens(container)
        or any(p.get("name") == "grpc" for p in container.get("ports") or [])
        or bool(container.get("readinessProbe", {}).get("grpc"))
    )


def flag(tokens: list[str], name: str) -> str | None:
    """Read one unambiguous flag value without changing the engine launch."""
    values = set()
    for i, token in enumerate(tokens):
        if token == name:
            if i + 1 == len(tokens) or tokens[i + 1].startswith("--"):
                raise ValueError(f"Native {name} requires a value")
            values.add(tokens[i + 1])
        elif token.startswith(name + "="):
            values.add(token[len(name) + 1 :])
    if len(values) > 1:
        raise ValueError(f"Native {name} values must agree")
    return next(iter(values), None)


def _argument(value: str, container: dict) -> str:
    """Translate simple shell environment references for generated exec-form arguments."""
    command = container.get("command") or []
    if command and command[0].rsplit("/", 1)[-1] in {"sh", "bash", "dash"}:
        value = re.sub(
            r"\$\{([A-Za-z_][A-Za-z_0-9]*)\}|\$([A-Za-z_][A-Za-z_0-9]*)", lambda m: f"$({m[1] or m[2]})", value
        )
    if "`" in value or re.search(r"\$\((?![A-Za-z_][A-Za-z_0-9]*\))", value):
        raise ValueError("TensorRT-LLM model arguments require a concrete value or an environment variable")
    return value


def _grpc_port(container: dict, framework: str, tokens: list[str]) -> int | None:
    port_flag = "--grpc-port"
    if framework == "trtllm":
        if "--grpc" not in tokens or flag(tokens, "--grpc-protocol") != "openengine":
            raise ValueError("TensorRT-LLM requires --grpc --grpc-protocol openengine")
        port_flag = "--port"
    declared = {p["containerPort"] for p in container.get("ports") or [] if p.get("name") == "grpc"}
    value = flag(tokens, port_flag)
    if value is not None:
        try:
            declared.add(int(value))
        except ValueError as err:
            if not declared:
                raise ValueError(f"Native {port_flag} must be concrete or declare the named grpc port") from err
    if len(declared) > 1:
        raise ValueError(f"The named grpc port and native {port_flag} must agree")
    if not declared and (probe := container.get("readinessProbe", {}).get("grpc")):
        declared.add(probe["port"])
    port = next(iter(declared), None)
    if port is not None and not 1 <= port <= _MAX_PORT:
        raise ValueError("The native gRPC port must be between 1 and 65535")
    return port


def _context_length(container: dict, tokens: list[str]) -> str | None:
    context = flag(tokens, "--max_seq_len")
    if context is None:
        return None
    context = _argument(context, container)
    if not re.fullmatch(r"\$\([A-Za-z_][A-Za-z_0-9]*\)", context):
        try:
            if not 1 <= int(context) <= _MAX_CONTEXT:
                raise ValueError
        except ValueError as err:
            raise ValueError(
                "TensorRT-LLM --max_seq_len must be an integer in 1..4294967295 or environment variable"
            ) from err
    return context


def _model_path(container: dict, tokens: list[str]) -> str:
    args = container.get("args") or []
    for i, token in enumerate(tokens):
        if token.rsplit("/", 1)[-1] == "trtllm-serve":
            args = tokens[i + 1 :]
            break
        if token == "-m" and tokens[i + 1 : i + 2] == ["tensorrt_llm.commands.serve"]:
            args = tokens[i + 2 :]
            break
    if args and args[0] == "serve":
        args = args[1:]
    model = flag(tokens, "--model-path") or flag(tokens, "--model")
    if model is None and args and not args[0].startswith("-"):
        model = args[0]
    if not model:
        raise ValueError("TensorRT-LLM requires an identifiable native model argument for its runtime sidecar")
    return _argument(model, container)


def inspect(container: dict) -> Interface:
    """Resolve native gRPC and the extra TensorRT-LLM model metadata arguments."""
    framework = backend(container)
    if framework is None:
        raise ValueError("Cannot identify one native vLLM, SGLang or TensorRT-LLM backend")
    tokens = _native_tokens(container)
    port = _grpc_port(container, framework, tokens)
    model = _model_path(container, tokens) if framework == "trtllm" else None
    context = _context_length(container, tokens) if framework == "trtllm" else None
    return Interface(framework, port, model, context)


def system_port(pod: dict, interface: Interface) -> int:
    """Reserve declared listeners, native HTTP and numeric probes before binding the runtime."""
    containers = [*pod["containers"], *(pod.get("initContainers") or [])]
    used = {p["containerPort"] for c in containers for p in c.get("ports") or []}
    for container in containers:
        for name in ("readinessProbe", "livenessProbe", "startupProbe"):
            probe = container.get(name) or {}
            for kind in ("httpGet", "tcpSocket", "grpc"):
                port = probe.get(kind, {}).get("port")
                if isinstance(port, int):
                    used.add(port)
    engine = next(c for c in pod["containers"] if c["name"] == "engine")
    tokens = argv(engine)
    for i, token in enumerate(tokens):
        value = tokens[i + 1] if token == "--port" and i + 1 < len(tokens) else token.removeprefix("--port=")
        if (token == "--port" or token.startswith("--port=")) and value.isdecimal():
            used.add(int(value))
    if interface.grpc_port is not None:
        used.add(interface.grpc_port)
    for number in range(9090, 9100):
        if number not in used:
            return number
    raise ValueError("No free Dynamo system port in 9090..9099")


def model_env(container: dict, *, include_mounts: bool = False, arguments: list[str] | None = None) -> list[dict]:
    """Preserve model credentials and ordered dependencies used by generated arguments/mounts."""
    env = container.get("env") or []
    names = {"HF_TOKEN", "HUGGING_FACE_HUB_TOKEN", "HF_ENDPOINT"}
    names.update(entry["name"] for entry in env if entry.get("valueFrom", {}).get("secretKeyRef"))
    texts = list(arguments or [])
    if include_mounts:
        texts.extend(m.get("subPathExpr", "") for m in container.get("volumeMounts") or [])
    names.update(name for value in texts for name in re.findall(r"\$\(([A-Za-z_][A-Za-z_0-9]*)\)", value))
    for _ in env:
        dependencies = {
            name
            for entry in env
            if entry["name"] in names
            for name in re.findall(r"\$\(([A-Za-z_][A-Za-z_0-9]*)\)", entry.get("value", ""))
        }
        if dependencies.issubset(names):
            break
        names.update(dependencies)
    aliases = [
        {"name": "MODELPLANE_LEADER_ADDRESS", "value": "$(DYNAMO_LEADER_ADDRESS)"},
        {"name": "MODELPLANE_RANK", "value": "$(DYNAMO_RANK)"},
    ]
    return [
        *(entry for entry in aliases if entry["name"] in names and not any(e["name"] == entry["name"] for e in env)),
        *(entry for entry in env if entry["name"] in names),
    ]


def frontend_env(spec: dict) -> list[dict]:
    env: dict[str, dict] = {}
    for engine in spec["engines"]:
        for member in engine["members"]:
            if member.get("role") == "Worker":
                continue
            container = next(c for c in member["template"]["spec"]["containers"] if c["name"] == "engine")
            for entry in model_env(container):
                name = entry["name"]
                if name in env and env[name] != entry:
                    raise ValueError("Dynamo model-hub credential settings must agree across serving members")
                env[name] = entry
    return list(env.values())


def runtime_args(interface: Interface, phase: str | None) -> list[str]:
    args = ["--grpc-endpoint", f"127.0.0.1:{interface.grpc_port}"]
    if interface.model_path is not None:
        args.extend(["--model-path", interface.model_path])
    if interface.context_length is not None:
        args.extend(["--context-length", interface.context_length])
    if phase:
        args.extend(["--disaggregation-mode", phase.lower()])
    return args


def _validate_member(engine_name: str, member: dict, *, cached: bool) -> Interface | None:
    template = member["template"]
    if "dynamo.nvidia.com/gpu-power-limit" in template.get("metadata", {}).get("annotations", {}):
        raise ValueError("Dynamo gpu-power-limit annotations are incompatible with Modelplane DRA claims")
    pod = template["spec"]
    containers = [*pod["containers"], *(pod.get("initContainers") or [])]
    if any(c["name"] in {"main", "runtime"} for c in containers):
        raise ValueError("Dynamo reserves container names main and runtime for generated containers")
    container = next(c for c in pod["containers"] if c["name"] == "engine")
    names = {p.get("name") for p in container.get("ports") or []}
    for name in ("readinessProbe", "livenessProbe", "startupProbe"):
        probe = container.get(name) or {}
        target = (probe.get("httpGet") or probe.get("tcpSocket") or {}).get("port")
        if isinstance(target, str) and target not in names:
            raise ValueError("Dynamo engine probes using named ports must explicitly declare those ports")
    if not needs_runtime(member):
        return None
    if backend(container) is None:
        raise ValueError(
            f"Cannot identify one native vLLM, SGLang or TensorRT-LLM backend for engine {engine_name}; "
            "use a recognizable native server command or engine image"
        )
    interface = inspect(container)
    if interface.grpc_port is None:
        role = member.get("role", "Standalone").lower()
        raise ValueError(
            f"Dynamo member {engine_name}/{role} must enable native gRPC "
            "and declare its grpc port, gRPC readiness probe or --grpc-port"
        )
    system_port(pod, interface)
    arguments = [interface.model_path or "", interface.context_length or ""]
    required = {name for value in arguments for name in re.findall(r"\$\(([A-Za-z_][A-Za-z_0-9]*)\)", value)}
    available = {e["name"] for e in container.get("env") or []} | {
        "MODELPLANE_RANK",
        "MODELPLANE_LEADER_ADDRESS",
        "MODELPLANE_SERVED_MODEL_NAME",
    }
    if cached:
        available.add("HF_HUB_CACHE")
    if missing := required - available:
        raise ValueError(f"Declare TensorRT-LLM runtime argument variables in engine.env: {', '.join(sorted(missing))}")
    return interface


def _validate_model_env(spec: dict) -> None:
    for engine in spec["engines"]:
        for member in engine["members"]:
            container = next(c for c in member["template"]["spec"]["containers"] if c["name"] == "engine")
            if not needs_runtime(member):
                continue
            copied = {e["name"] for e in model_env(container, include_mounts=True)}
            if "DYN_SYSTEM_PORT" in copied:
                raise ValueError("Dynamo manages DYN_SYSTEM_PORT for generated runtime sidecars")
            if spec.get("modelCacheRef") and any(e["name"] == "HF_HUB_CACHE" for e in container.get("env") or []):
                raise ValueError("Dynamo manages HF_HUB_CACHE when modelCacheRef is set")


def validate_dynamo(spec: dict) -> str | None:
    """A pre-placement check and lowering use the same Dynamo template contract."""
    serving = spec.get("serving") or {}
    if serving.get("router") == "EndpointPicker":
        return "serving.router: EndpointPicker requires a Standard cluster"
    if serving.get("endpointPicker") is not None:
        return "Dynamo routing does not accept serving.endpointPicker"
    if serving.get("mode") == "PrefillDecode" and serving.get("router") != "Dynamo":
        return "PrefillDecode serving requires an explicit Dynamo or EndpointPicker router"
    try:
        backends = set()
        for engine in spec["engines"]:
            if engine["name"] == "frontend":
                raise ValueError("Dynamo reserves engine name frontend for its router component")
            for member in engine["members"]:
                interface = _validate_member(engine["name"], member, cached=bool(spec.get("modelCacheRef")))
                if interface:
                    backends.add(interface.backend)
        if len(backends) != 1:
            raise ValueError("A Dynamo graph requires one native engine backend across its components")
        _validate_model_env(spec)
        frontend_env(spec)
    except (ValueError, StopIteration, KeyError) as err:
        return str(err) or "Dynamo members require a native engine container"
    return None


def standard_ports(spec: dict) -> str | None:
    """The HTTP contract for Standard's InferencePool; mirrors the two XRDs' CEL rules."""
    port = (spec.get("serving") or {}).get("port", 8000)
    for engine in spec["engines"]:
        for member in engine["members"]:
            if member.get("role") == "Worker":
                continue
            pod = member["template"]["spec"]
            container = next(c for c in pod["containers"] if c["name"] == "engine")
            containers = [
                *pod["containers"],
                *(c for c in pod.get("initContainers") or [] if c.get("restartPolicy") == "Always"),
            ]
            declarations = [c for c in containers if any(p["containerPort"] == port for p in c.get("ports") or [])]
            other_serves = any(c["name"] != "engine" for c in declarations)
            try:
                grpc_only = backend(container) == "trtllm" and "--grpc" in _native_tokens(container)
            except ValueError:
                grpc_only = False
            if grpc_only and not other_serves:
                return "Standard requires HTTP serving; TensorRT-LLM --grpc disables its OpenAI HTTP server"
            other_http = any(
                p.get("name") == "http" and p["containerPort"] != port for p in container.get("ports") or []
            )
            if len(declarations) > 1:
                return (
                    "at most one container in a serving pod may declare the serving port "
                    "(serving.port, 8000 by default)"
                )
            if other_serves and not other_http:
                return (
                    "when another container declares the serving port, the engine container must "
                    "declare its 'http' port on a different port"
                )
            if other_http and not other_serves:
                return (
                    "when the engine container's 'http' port isn't the serving port, another container "
                    "in its pod must declare the serving port"
                )
            if any(
                p["containerPort"] == port and p.get("name") not in {None, "http"} for p in container.get("ports") or []
            ):
                return "the engine container may name the serving port only 'http'"
    return None


def validation_error(spec: dict, stack: str) -> str | None:
    """The stack contract used by placement and replica composition."""
    if stack == "Dynamo":
        return validate_dynamo(spec)
    serving = spec.get("serving") or {}
    if serving.get("router") == "Dynamo":
        return "serving.router: Dynamo requires a Dynamo cluster"
    if serving.get("mode") == "PrefillDecode" and not (
        serving.get("router") == "EndpointPicker" and serving.get("endpointPicker")
    ):
        return "PrefillDecode serving requires serving.router: EndpointPicker and serving.endpointPicker"
    return standard_ports(spec)


def compatible(spec: dict, stack: str) -> bool:
    return validation_error(spec, stack) is None
