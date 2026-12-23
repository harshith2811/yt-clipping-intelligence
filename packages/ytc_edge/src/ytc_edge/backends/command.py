"""Zero-code Command Backend Plugin (Architecture V3.1, §5.4).

Wraps any external renderer or compute CLI. The command line lives *only* in the
workstation's own ``backends.toml``; a cloud job can fill in declared, typed
parameters and nothing else. Without a local template there is no capability.

    [backends.command.blender]
    capabilities = ["render.blender"]
    argv = ["blender", "-b", "{input}", "-o", "{output}", "-f", "{param.frame:int}"]
    outputs = ["{param.clip_id}.mp4"]        # written to <name>.part, verified, then promoted
    probe_cmd = ["blender", "--version"]
"""

from __future__ import annotations

import logging
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Type

from pydantic import BaseModel

from ytc_protocol.job_spec import CommandInputs, StepSpec

from ..backend_api import Backend, ProbeResult, StepContext, StepResult
from ..files import validate_safe_name

logger = logging.getLogger("ytc.edge.backends.command")

_PLACEHOLDER_RE = re.compile(r"\{(workdir|input|output(?:\.\d+)?|param\.[A-Za-z0-9_]+(?::(?:str|int|float|bool))?)\}")
# No leading dash (option injection), no separators that could escape a directory.
_SAFE_STR_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 _.,:+=@%-]{0,255}$")
_VIDEO_SUFFIXES = (".mp4", ".mov", ".mkv", ".webm")
_STDOUT_TAIL = 4000


class CommandBackend(Backend):
    """Executes one pre-configured local CLI tool."""

    def __init__(
        self,
        name: str,
        capabilities: List[str],
        argv_template: List[str],
        probe_cmd: Optional[List[str]] = None,
        outputs: Optional[List[str]] = None,
    ) -> None:
        if not argv_template or not all(isinstance(a, str) for a in argv_template):
            raise ValueError(f"command backend '{name}' needs a non-empty argv list")
        if not capabilities:
            raise ValueError(f"command backend '{name}' declares no capabilities")
        for token in [*argv_template, *(outputs or [])]:
            leftover = _PLACEHOLDER_RE.sub("", token)
            if "{" in leftover or "}" in leftover:
                raise ValueError(f"command backend '{name}': unknown placeholder in {token!r}")
        self.name = name
        self._capabilities = list(capabilities)
        self._argv_template = list(argv_template)
        self._outputs = list(outputs or [])
        self._probe_cmd = list(probe_cmd) if probe_cmd else [argv_template[0]]

    def probe(self) -> ProbeResult:
        binary = self._probe_cmd[0]
        if shutil.which(binary) is None:
            return ProbeResult(self.name, False, [], {"reason": f"executable '{Path(binary).name}' not found"})
        if len(self._probe_cmd) > 1:
            try:
                subprocess.run(self._probe_cmd, capture_output=True, stdin=subprocess.DEVNULL, timeout=20, check=True)
            except (OSError, subprocess.SubprocessError) as exc:
                return ProbeResult(self.name, False, [], {"reason": f"probe failed: {type(exc).__name__}"})
        return ProbeResult(self.name, True, self._capabilities)

    def input_model(self, capability: str) -> Type[BaseModel]:
        return CommandInputs

    @staticmethod
    def _param(spec: str, params: Mapping[str, Any]) -> str:
        name, _, kind = spec[len("param."):].partition(":")
        if name not in params:
            raise ValueError(f"missing parameter '{name}'")
        value = params[name]
        kind = kind or "str"
        if kind == "bool":
            if not isinstance(value, bool):
                raise ValueError(f"parameter '{name}' must be a boolean")
            return "true" if value else "false"
        if kind in ("int", "float"):
            if isinstance(value, bool) or not isinstance(value, (int, float)) or (kind == "int" and value != int(value)):
                raise ValueError(f"parameter '{name}' must be {kind}")
            return str(int(value) if kind == "int" else float(value))
        if not isinstance(value, str) or not _SAFE_STR_RE.match(value) or ".." in value:
            raise ValueError(f"parameter '{name}' contains characters that are not allowed")
        return value

    def _expand(self, token: str, values: Mapping[str, str], params: Mapping[str, Any]) -> str:
        def replace(match: "re.Match[str]") -> str:
            key = match.group(1)
            if key.startswith("param."):
                return self._param(key, params)
            if key not in values:
                raise ValueError(f"placeholder '{{{key}}}' is not available for this step")
            return values[key]

        return _PLACEHOLDER_RE.sub(replace, token)

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        inputs = CommandInputs.model_validate(step.inputs)
        names = [validate_safe_name(self._expand(o, {}, inputs.params)) for o in self._outputs]
        parts = [ctx.artifacts.open_part(n) for n in names]
        values: Dict[str, str] = {"workdir": str(ctx.workdir)}
        if inputs.input_ref is not None:
            values["input"] = str(ctx.resolve_input(inputs.input_ref))
        for index, part in enumerate(parts):
            values[f"output.{index}"] = str(part)
            if index == 0:
                values["output"] = str(part)
        argv = [self._expand(token, values, inputs.params) for token in self._argv_template]

        ctx.progress(10, f"Running {self.name}")
        try:
            result = await ctx.run_subprocess(argv)
        except subprocess.CalledProcessError as exc:
            tail = (exc.stderr or exc.stdout or "").strip()[-500:]
            return StepResult(step.id, "failed", error=f"{self.name} exited with {exc.returncode}: {tail}")
        except subprocess.TimeoutExpired:
            return StepResult(step.id, "failed", error=f"{self.name} exceeded its deadline", error_code="STEP_TIMEOUT")

        outputs: Dict[str, Any] = {"stdout": (result.stdout or "")[-_STDOUT_TAIL:]}
        for index, name in enumerate(names):
            info = await ctx.promote(name, "ffprobe" if name.lower().endswith(_VIDEO_SUFFIXES) else "sha256")
            outputs[f"output_{index}"] = str(info.path)
            outputs[f"sha256_{index}"] = info.sha256
        ctx.progress(100, f"{self.name} finished")
        return StepResult(step.id, "completed", outputs)
