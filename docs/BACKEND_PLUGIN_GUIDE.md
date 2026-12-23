# Backend Plugin & Extensibility Guide (Architecture V3.1)

The YTC architecture decouples job coordination from media computation. Any external engine, rendering application, or compute cluster can plug in without changing core code.

---

## 1. How the Architecture Discovers Backends

The edge runner (`ytc-edge`) discovers backends through 3 tiers:

1. **Python Entry Points (`ytc_edge.backends`)**:
   Standard Python packages installed in the environment that register entry points.
2. **Zero-Code Declarations (`backends.toml`)**:
   CLI command templates and remote HTTP microservices configured in `backends.toml`.
3. **Built-in System Backends (`ytc-backends`)**:
   Hardware FFmpeg, Faster-Whisper, YuNet, ASS captions, layout composers, and residential publishers.

---

## 2. Option A: Zero-Code Plugins (`backends.toml`)

Place a `backends.toml` file in:
- Windows: `%LOCALAPPDATA%\YTClipper\backends.toml`
- Linux/Mac: `~/.config/ytclipper/backends.toml`

### Example: External CLI Tool (DaVinci Resolve, Blender, Remotion)
```toml
[backends.command.blender_3d]
capabilities = ["render.3d.blender"]
argv = ["blender", "-b", "{input}", "-o", "{output}", "-f", "{param.frame:int}"]
outputs = ["{param.clip_id}.mp4"]
probe_cmd = ["blender", "--version"]
```

- The command line exists only in this file. A cloud job cannot supply or change it.
- Placeholders: `{workdir}`, `{input}`, `{output}` (or `{output.0}`, `{output.1}`…) and `{param.<name>:str|int|float|bool}`.
- The matching step supplies `{"input_ref": "@source", "params": {"frame": 1, "clip_id": "dQw4w9WgXcQ_c1"}}`. String parameters cannot start with `-` or contain path or shell characters.
- Write to `{output}`. It is verified (video files must decode), hashed and promoted atomically.

### Example: Remote HTTP Microservice / GPU Worker (RunPod, ComfyUI)
```toml
[backends.http.comfyui_flux]
capabilities = ["diffusion.flux.comfyui"]
url = "http://192.168.1.200:8188/api/render"
allow_private = true              # required for LAN addresses; everything else is SSRF-checked
auth_secret = "comfy_token"       # optional, stored with: ytc-edge secret set comfy_token
poll_url = "http://192.168.1.200:8188/api/status/{id}"
result_field = "output_url"       # optional: downloaded from the same origin
output = "clip.mp4"
```
The step supplies only `{"payload": {...}}`. The endpoint, credentials and network reach stay local.

---

## 3. Option B: Python Backend Plugin

Create a Python package with `pyproject.toml`:

```toml
[project]
name = "my-custom-backend"
version = "0.1.0"
dependencies = ["ytc-protocol", "ytc-edge"]

[project.entry-points."ytc_edge.backends"]
my_renderer = "my_custom_backend:MyRendererBackend"
```

Implement the `Backend` protocol:

```python
from typing import Type
from pydantic import BaseModel
from ytc_edge.backend_api import Backend, ProbeResult, StepContext, StepResult
from ytc_protocol.job_spec import StepSpec

class MyRendererBackend(Backend):
    def __init__(self, name: str = "my_renderer"):
        self.name = name

    def probe(self) -> ProbeResult:
        return ProbeResult(
            name=self.name,
            available=True,
            capabilities=["render.custom.special"],
            details={"version": "1.0"},
        )

    def input_model(self, capability: str) -> Type[BaseModel]:
        return BaseModel

    async def run(self, step: StepSpec, ctx: StepContext) -> StepResult:
        ctx.progress(20, "Executing custom render step")

        source = ctx.resolve_input(step.inputs["video_path"])  # confined to the job and media folders
        part_file = ctx.artifacts.open_part("output.mp4")
        # Write your output data to part_file...
        part_file.write_bytes(b"...")

        # Atomically promote with SHA-256 verification
        info = await ctx.promote("output.mp4", verify="sha256")
        ctx.progress(100, "Done")

        return StepResult(
            step_id=step.id,
            status="completed",
            outputs={"artifact_path": str(info.path), "sha256": info.sha256},
        )
```

Install via `pip install -e .` and `ytc-edge` immediately discovers and routes jobs to your backend!

---

## 4. Invariants Every Backend Must Obey

1. **Atomic Artifact Promotion**: Always write in-progress files to `ctx.artifacts.open_part(name)` and promote via `await ctx.promote(name)`. Never write directly to the final filename.
2. **SSRF Guard**: Always use `ctx.http` for outbound network requests. Never use unvalidated sockets or raw HTTP libraries that can reach private IP ranges.
3. **No Shell=True**: Subprocesses must run via `ctx.run_subprocess(argv)` to ensure argument safety and process tree termination on timeout.
4. **VRAM Hygiene**: If your backend allocates GPU VRAM (PyTorch, TensorFlow, CTranslate2), run it inside an isolated child process so VRAM is 100% released when the process terminates.
